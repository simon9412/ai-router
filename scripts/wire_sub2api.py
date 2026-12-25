#!/usr/bin/env python3
"""把 WorkBuddy / Dola 两个适配器接入 Sub2API。

前置条件：
  1. 已在 Sub2API 管理台（默认 http://127.0.0.1:18080）用 .env 里的管理员账号登录，
     并接受管理员合规声明（这是管理员本人的确认，脚本不会代签）。
  2. WorkBuddy 适配器已有可用账号（否则请求能通到适配器但上游会报无可用账号）。
  3. .env 里有 WB_API_KEY 与 DOLA_CLIENT_KEY。

脚本行为（可重复执行）：
  - 在 Sub2API 里创建/更新两个 OpenAI 类型的 API Key 账号：
      workbuddy    -> http://workbuddy:8788/v1
      dola-unified -> http://dola:8000/v1
  - 在 openai-default 分组下创建名为 router 的客户端 Key（若不存在），
    并把明文 Key 写入 .env 的 ROUTER_API_KEY。
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_PATH = os.path.join(ROOT, ".env")


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    with open(ENV_PATH, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip("'\"")
    return env


def set_env(key: str, value: str) -> None:
    with open(ENV_PATH, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    replaced = False
    out = []
    for line in lines:
        if line.startswith(key + "="):
            out.append(f"{key}={value}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"{key}={value}")
    with open(ENV_PATH, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")
    os.chmod(ENV_PATH, 0o600)


def call(base: str, method: str, path: str, body: dict | None = None, token: str | None = None):
    data = None if body is None else json.dumps(body).encode()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"raw": raw[:500]}
        return exc.code, payload


def items_of(payload: dict) -> list:
    data = payload.get("data")
    if isinstance(data, dict):
        return data.get("items") or data.get("list") or []
    if isinstance(data, list):
        return data
    return []


def fetch_model_ids(url: str, api_key: str) -> list[str]:
    """从适配器 /v1/models 取模型 ID，用来给 Sub2API 账号建精确的模型白名单。"""
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + api_key})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode())
    except (urllib.error.URLError, ValueError) as exc:
        raise RuntimeError(f"读取 {url} 失败：{exc}") from exc
    data = payload.get("data")
    if not isinstance(data, list):
        raise RuntimeError(f"{url} 返回格式不对：{str(payload)[:200]}")
    return [m["id"] for m in data if isinstance(m, dict) and m.get("id")]


def main() -> int:
    env = load_env()
    host = env.get("ROUTER_BIND_HOST", "127.0.0.1")
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    base = f"http://{host}:{env.get('SUB2API_PORT', '18080')}"

    for name in ("ADMIN_EMAIL", "ADMIN_PASSWORD", "WB_API_KEY", "DOLA_CLIENT_KEY"):
        if not env.get(name):
            print(f"[!] .env 缺少 {name}")
            return 1

    status, payload = call(
        base, "POST", "/api/v1/auth/login",
        {"email": env["ADMIN_EMAIL"], "password": env["ADMIN_PASSWORD"]},
    )
    if status != 200 or not payload.get("data", {}).get("access_token"):
        print(f"[!] 登录 Sub2API 失败：HTTP {status} {str(payload)[:300]}")
        return 1
    token = payload["data"]["access_token"]

    # 管理接口需要管理员先接受合规声明；未接受时返回 HTTP 423
    status, payload = call(base, "GET", "/api/v1/admin/accounts?page=1&page_size=100", token=token)
    if status == 423 or payload.get("code") == "ADMIN_COMPLIANCE_ACK_REQUIRED":
        print("[!] Sub2API 管理员合规声明尚未确认。")
        print(f"    请打开 {base} → 用 .env 里的 ADMIN_EMAIL / ADMIN_PASSWORD 登录 → 按页面提示确认后再运行本脚本。")
        return 2
    if status != 200:
        print(f"[!] 读取 Sub2API 账号列表失败：HTTP {status} {str(payload)[:300]}")
        return 1
    accounts = items_of(payload)

    status, payload = call(base, "GET", "/api/v1/groups/available", token=token)
    groups = items_of(payload) if status == 200 else []
    openai_group = next((g for g in groups if g.get("platform") == "openai"), None)
    if not openai_group:
        print("[!] 没有找到 openai 平台分组，无法创建客户端 Key。")
        return 1
    group_id = openai_group["id"]

    # 自动确保 openai 默认分组允许生图；若接口格式/权限不支持则仅提示不中断
    if not openai_group.get("allow_image_generation"):
        g_status, g_detail = call(base, "GET", f"/api/v1/admin/groups/{group_id}", token=token)
        if g_status == 200 and isinstance(g_detail.get("data"), dict):
            group_payload = dict(g_detail["data"])
            group_payload["allow_image_generation"] = True
            u_status, u_payload = call(
                base, "PUT", f"/api/v1/admin/groups/{group_id}", group_payload, token=token,
            )
        else:
            u_status, u_payload = call(
                base, "PUT", f"/api/v1/admin/groups/{group_id}",
                {"allow_image_generation": True}, token=token,
            )
        if u_status in (200, 201):
            print(f"[ok] 已为分组 {openai_group.get('name')} 开启 allow_image_generation")
        else:
            print(f"[i] 自动开启分组 allow_image_generation 未生效（HTTP {u_status}），如需生图请到管理台手动开启：{str(u_payload)[:200]}")

    host_http = f"http://{host}"
    upstreams = [
        (
            "workbuddy",
            "http://workbuddy:8788/v1",
            env["WB_API_KEY"],
            f"{host_http}:{env.get('WB_PORT', '8788')}/v1/models",
        ),
        (
            "dola-unified",
            "http://dola:8000/v1",
            env["DOLA_CLIENT_KEY"],
            f"{host_http}:{env.get('DOLA_PORT', '18081')}/v1/models",
        ),
    ]
    existing = {a.get("name"): a for a in accounts}
    for name, base_url, api_key, models_url in upstreams:
        # 两个上游同属 openai 平台，公共号池里都能“收下”任何模型名；
        # 用 model_mapping 白名单把每个模型钉死到对应账号，避免请求被调度到错误上游。
        try:
            model_ids = fetch_model_ids(models_url, api_key)
        except RuntimeError as exc:
            print(f"[!] {exc}")
            return 1
        creds = {
            "api_key": api_key,
            "base_url": base_url,
            "model_mapping": {mid: mid for mid in model_ids},
        }
        if name == "dola-unified":
            # Seedance（视频）在 Sub2API 走 Ark 任务接口，要求账号显式声明 seedance 能力；
            # 同时声明 openai_responses 与 chat_completions，使 Sub2API 可直接透传 /v1/responses。
            creds["openai_capabilities"] = ["openai_responses", "chat_completions", "seedance"]
        elif name == "workbuddy":
            # 同时支持 Responses API 与 Chat Completions，兼容所有客户端。
            creds["openai_capabilities"] = ["openai_responses", "chat_completions"]
        current = existing.get(name)
        if current:
            status, payload = call(
                base, "PUT", f"/api/v1/admin/accounts/{current['id']}",
                {"name": name, "credentials": creds}, token=token,
            )
            action = "更新"
        else:
            status, payload = call(
                base, "POST", "/api/v1/admin/accounts",
                {
                    "name": name,
                    "platform": "openai",
                    "type": "apikey",
                    "credentials": creds,
                    "concurrency": 3,
                },
                token=token,
            )
            action = "创建"
        if status not in (200, 201):
            print(f"[!] {action}账号 {name} 失败：HTTP {status} {str(payload)[:300]}")
            return 1
        print(f"[ok] {action} Sub2API 账号 {name} -> {base_url}（模型白名单 {len(model_ids)} 个）")

    status, payload = call(base, "GET", "/api/v1/keys?page=1&page_size=100", token=token)
    keys = items_of(payload) if status == 200 else []
    router_key = next((k for k in keys if k.get("name") == "router"), None)
    if not router_key:
        status, payload = call(
            base, "POST", "/api/v1/keys",
            {"name": "router", "group_id": group_id},
            token=token,
        )
        if status not in (200, 201):
            print(f"[!] 创建客户端 Key 失败：HTTP {status} {str(payload)[:300]}")
            return 1
        router_key = payload.get("data") or {}
        print(f"[ok] 已创建 Sub2API 客户端 Key（分组 {openai_group.get('name')}）")
    else:
        print(f"[ok] 已存在 Sub2API 客户端 Key（分组 {openai_group.get('name')}）")

    secret = router_key.get("key") or router_key.get("api_key")
    if secret:
        set_env("ROUTER_API_KEY", secret)
        print("[ok] 已将客户端 Key 写入 .env 的 ROUTER_API_KEY")
    else:
        print("[i] 列表里没有返回明文 Key，请到 Sub2API 管理台「API Keys」复制。")

    print()
    print("客户端接入：")
    print(f"  Base URL : {base}/v1")
    print("  API Key  : .env 中的 ROUTER_API_KEY")
    print("  模型名   : /v1/models 或适配器面板里的模型 ID（如 dola-fast、deepseek-v4.1-flash-dola）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
