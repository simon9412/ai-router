"""Dola 纯 HTTP 聊天（非视频/生图）：OpenAI 兼容 /v1/chat/completions 的实现。

复用 dola-pool 的协议层（BDMS 签名 + 新版请求体 + 新版请求参数），把
`submit_chat_completion(video_ability=False)` 的结果映射为 OpenAI chat 响应。

设计要点：
- 号池复用 BrowserPool：只挑 Cookie 来源的纯 API 账号，支持冷却/风控/限流退避；
- 非流式：等整段 SSE 收完再返回；流式：通过 `on_delta` 边收边推；
- 单账号失败换号重试（`max_attempts`），失败原因写回账号状态；
- 多轮对话暂不保持上游会话（每条消息独立开新会话），避免旧会话串号。
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from typing import Any, Callable

from dola_pool.generation import pure_api_gen
from dola_pool.generation.pure_api_gen import PureApiError, PureLoginExpired
from dola_pool.generation import sites

CHAT_MODELS = {
    # 对外模型 ID → 上游请求参数
    "dola-fast": {"deep_think": 0},
    "dola-pro": {"deep_think": 3},
    # Dola 网页「模型选择」里的 DeepSeek V4.1 Flash（High）。网页选模型时发的是
    # option.model_config / aggregate_params / conversation_init_ext 的 model_item_key，
    # 不是 need_deep_think；模型 key 从网页抓包得到：deepseek-v4.1-flash-dola。
    "deepseek-v4.1-flash-dola": {
        "deep_think": 0,
        "web_model": {
            "model_item_key": "deepseek-v4.1-flash-dola",
            "mode_id": "3",
            "conversation_mode": 2,
            "agent_mode": "1",
            "reasoning_effort": "5",
            "use_deep_think": "10001",
        },
    },
}


def is_chat_model(model: str) -> bool:
    return (model or "").strip().lower() in CHAT_MODELS


def _web_model_hook(web: dict):
    """把普通聊天请求体改造成网页「选模型」发出的形状（DeepSeek 等网页模型需要）。"""
    import json as _json

    key = web["model_item_key"]

    def hook(payload: dict) -> None:
        opt = payload.setdefault("option", {})
        opt["model_config"] = {
            "model_item_key": key,
            "model_extra_params": {},
            "reasoning_effort": int(web["reasoning_effort"]),
        }
        opt["aggregate_params"] = {
            "mention_skill_list": "[]",
            "mention_plugin_list": "[]",
            "mention_ext": "[{}]",
            "conversation_mode": str(web["conversation_mode"]),
            "mode_id": web["mode_id"],
            "model_item_key": key,
            "agent_mode": web["agent_mode"],
            "reasoning_effort": web["reasoning_effort"],
            "provider_id": "",
        }
        opt["conversation_mode"] = web["conversation_mode"]
        opt["agent_mode"] = web["agent_mode"]
        opt["conversation_init_ext"] = {
            "agent_task_param": _json.dumps(
                {"runtime_type": 1, "folder_name": "", "device_name": "", "workspace": "",
                 "local_app_id": "", "local_device_id": ""},
                separators=(",", ":"),
            ),
            "model_item_key": key,
            "reasoning_effort": web["reasoning_effort"],
            "mode_id": web["mode_id"],
        }
        ext = payload.setdefault("ext", {})
        ext["use_deep_think"] = web["use_deep_think"]
        ext["agent_mode"] = web["agent_mode"]
        ext["conversation_init_option"] = _json.dumps(
            {"project_id": "", "need_ack_conversation": True}, separators=(",", ":"))
        ext["sub_conv_firstmet_type"] = "1"
        ext["is_finish"] = "1"
        ext["commerce_credit_config_enable"] = "0"
        messages = payload.get("messages") or []
        th_local = messages[-1].get("local_message_id", "") if messages else ""
        gtp = {
            "action": 0,
            "thread_local_message_id": [th_local],
            "project_id": "",
            "runtime_type": 1,
            "agent_task_param": {"runtime_type": 1, "folder_name": "", "device_name": "",
                                 "workspace": "", "local_app_id": "", "local_device_id": ""},
            "server_do_compare": True,
            "task_input_json": _json.dumps(
                {"agents_md": {"files": [], "state": 2}, "schema_version": 1,
                 "localConnectors": [], "project_context": {}},
                separators=(",", ":"),
            ),
        }
        opt["general_task_param"] = gtp
        opt["conversation_init_option"] = {"project_id": "", "need_ack_conversation": True}
        ext["general_task_param"] = _json.dumps(gtp, separators=(",", ":"))

    return hook


CHAT_WARMUP_TTL = max(0, int(os.getenv("DOLA_CHAT_WARMUP_TTL", "600")))
_WARMED_AT: dict[tuple[str, str], float] = {}
_WARM_LOCK = threading.Lock()


def _drop_warmup(account: str) -> None:
    with _WARM_LOCK:
        for k in [key for key in _WARMED_AT if key[0] == account]:
            _WARMED_AT.pop(k, None)


def _needs_warmup(account: str, proxy: str) -> bool:
    if CHAT_WARMUP_TTL <= 0:
        return True
    key = (account, proxy or "")
    with _WARM_LOCK:
        last = _WARMED_AT.get(key, 0.0)
    return (time.time() - last) >= CHAT_WARMUP_TTL


def _mark_warmed(account: str, proxy: str) -> None:
    if CHAT_WARMUP_TTL <= 0:
        return
    with _WARM_LOCK:
        _WARMED_AT[(account, proxy or "")] = time.time()


def _chat_payload_hook(deep_think: int, web_model: dict | None):
    """按模型配置生成 submit_chat_completion 的 payload_hook。"""
    if web_model:
        return _web_model_hook(web_model)
    level = int(deep_think or 0)
    if level > 0:
        def hook(payload: dict) -> None:
            payload.setdefault("option", {})["need_deep_think"] = level
            payload.setdefault("ext", {})["use_deep_think"] = str(level)
        return hook
    return None


def _pick_accounts(pool, *, tried: set[str]) -> list[dict[str, Any]]:
    """可接聊天单的纯 API 号：与生图一致，跳过风控/待激活/异常/限流/忙号。"""
    rows = [
        a for a in pool._sorted_accounts()
        if a.get("site") == sites.DOLA
        and a["name"] not in tried
        and a.get("group") not in pool.BLOCKED_GROUPS
        and a["scheduling"]
        and a["login_ok"] != 0
        and not a["cooling"]
        and pool.is_pure_account(a["name"])
        and pool.egress_throttle_remaining(a["name"]) <= 0
    ]
    return rows


async def chat_completion(
    pool,
    *,
    prompt: str,
    model: str = "dola-fast",
    on_delta: Callable[[str], None] | None = None,
    max_attempts: int = 3,
    timeout: float = 300,
) -> dict[str, Any]:
    """跑一次聊天补全，返回 {text, account, conversation_id, model, elapsed}。"""
    if not prompt.strip():
        raise ValueError("messages must contain text")
    model = (model or "dola-fast").strip().lower()
    if model not in CHAT_MODELS:
        raise ValueError(f"unknown chat model {model!r}")
    deep_think = CHAT_MODELS[model]["deep_think"]
    tried: set[str] = set()
    last_err: Exception | None = None
    started = time.time()

    async with pool.semaphore:
        while len(tried) < max(1, max_attempts) and time.time() - started < timeout:
            rows = _pick_accounts(pool, tried=tried)
            if not rows:
                break
            free = [a for a in rows if not pool._locks.setdefault(a["name"], asyncio.Lock()).locked()]
            if not free:
                await asyncio.sleep(0.25)
                continue
            account = free[0]["name"]
            async with pool._use_account(account, "chatting"):
                tried.add(account)
                emitted = False

                def wrapped_on_delta(chunk: str) -> None:
                    nonlocal emitted
                    emitted = True
                    on_delta(chunk)  # type: ignore[misc]

                try:
                    result = await asyncio.to_thread(
                        _run_one,
                        pool=pool,
                        account=account,
                        prompt=prompt,
                        deep_think=deep_think,
                        on_delta=wrapped_on_delta if on_delta is not None else None,
                        timeout=timeout,
                        web_model=CHAT_MODELS.get(model, {}).get("web_model"),
                    )
                except PureLoginExpired as exc:
                    _drop_warmup(account)
                    pool.set_login_status(account, False)
                    last_err = exc
                    if emitted:
                        raise
                    continue
                except Exception as exc:  # noqa: BLE001
                    message = str(exc)
                    from dola_pool.scheduling.browser_pool import classify_upstream_failure
                    if classify_upstream_failure(message) == "transient":
                        pool.note_egress_throttle(account, message)
                        pool.note_account_throttle(account, message)
                    last_err = exc
                    if emitted:
                        raise
                    continue
                # 成功：记一次使用、清风控/限流退避
                touch = getattr(pool, "touch_last_used", None)
                if callable(touch):
                    touch(account)
                else:
                    pool._conn.execute(
                        "UPDATE accounts_meta SET last_used_at=? WHERE name=?",
                        (time.time(), account),
                    )
                    pool._conn.commit()
                pool.clear_egress_throttle(account)
                return {
                    "text": result.get("text", ""),
                    "account": account,
                    "conversation_id": result.get("conversation_id", ""),
                    "model": model,
                    "elapsed": round(time.time() - started, 2),
                }

    if not tried:
        raise RuntimeError("号池里没有能聊天的 dola 纯 API 号（需要 Cookie 导入、已激活、未被风控/限流）")
    raise RuntimeError(f"聊天失败（依次尝试：{'、'.join(sorted(tried))}）：{str(last_err or '')[:600]}")


def _run_one(
    *,
    pool,
    account: str,
    prompt: str,
    deep_think: int,
    on_delta: Callable[[str], None] | None,
    timeout: float,
    web_model: dict | None = None,
) -> dict[str, Any]:
    """在一个账号上跑一次纯 API 聊天（同步，放线程池）。"""
    import config
    from protocol import dola_pure_api as dola

    pure_api_gen.install()  # 幂等：装持久 BDMS 签名器
    state_file = pool._pure_state(account)
    if not state_file:
        raise PureApiError(f"{account} 没有 cookie_state.json")
    pure_api_gen._load_state(state_file)
    proxy = pool._proxy_url_for(account)
    session, ctx, headers = dola.setup_session(
        region=config.PURE_API_REGION,
        pc_version=config.PURE_API_PC_VERSION,
        proxy=proxy or "",
        login_pure=True,
        login_state_file=str(state_file),
    )
    try:
        if _needs_warmup(account, proxy or ""):
            try:
                dola.warmup_login_session(session, headers)
            except Exception:
                pass
            try:
                dola.dola_api_post_json(session, ctx, "/alice/user/get_web_anon_id", {}, label="get_web_anon_id")
            except Exception:
                pass
            try:
                dola.dola_api_post_json(session, ctx, "/alice/user/launch", {}, label="launch")
            except Exception:
                pass
            _mark_warmed(account, proxy or "")
        wait_submit = getattr(pool, "wait_for_egress_submit", None)
        if callable(wait_submit):
            wait_submit(account)
        result = dola.submit_chat_completion(
            session, ctx, headers,
            images=[], audios=[], prompt=prompt, duration=5, model="", ratio=None,
            timeout_sec=int(timeout), video_ability=False,
            on_delta=on_delta,
            payload_hook=_chat_payload_hook(deep_think, web_model),
        )
        if getattr(result, "error", ""):
            msg = f"{result.error_code or 'upstream'}: {result.error}"
            if any(k in msg.lower() for k in ("login", "登录", "未登录", "anonymous", "710012001")):
                raise PureLoginExpired(f"{account} 会话失效: {msg[:200]}")
            raise PureApiError(f"{account} 聊天提交失败: {msg[:300]}")
        texts = [str(t).strip() for t in (getattr(result, "reply_texts", None) or []) if str(t).strip()]
        final_text = (getattr(result, "final_reply_text", "") or "").strip()
        text = final_text or (max(texts, key=len) if texts else "")
        if not text:
            raise PureApiError(f"{account} 聊天请求已结束，但上游没有返回文本内容")
        return {"text": text, "conversation_id": getattr(result, "conversation_id", "") or ""}
    finally:
        try:
            session.close()
        except Exception:
            pass
