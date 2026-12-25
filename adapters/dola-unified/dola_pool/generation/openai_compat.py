"""OpenAI Chat Completions / Responses API 兼容层（含 Prompt 模拟 Tool Calling）。

用于把只支持纯文本上游的 Dola 网页协议适配到 Codex / dsh / OpenAI SDK 等需要
`/v1/responses` 和 `tools` / `function_call` 的客户端。
"""
from __future__ import annotations

import json
import os
import re
import uuid
from typing import Any

TOOL_CALL_OPEN = "<tool_call>"
TOOL_CALL_CLOSE = "</tool_call>"
_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)


def max_chat_prompt_chars() -> int:
    try:
        return max(1000, int(os.getenv("DOLA_MAX_CHAT_PROMPT_CHARS", "18000")))
    except ValueError:
        return 18000


def estimate_tokens(text: str) -> int:
    s = str(text or "")
    if not s:
        return 0
    return max(1, len(s) // 2)


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for item in content:
            if isinstance(item, str):
                chunks.append(item)
            elif isinstance(item, dict) and item.get("type") in ("text", "input_text", "output_text"):
                chunks.append(str(item.get("text") or ""))
        return "".join(chunks)
    if content is None:
        return ""
    return str(content)


def normalize_tools(tools: Any) -> list[dict[str, Any]]:
    """同时兼容 Chat Completions 与 Responses API 的 function tool 定义。"""
    result: list[dict[str, Any]] = []
    if not isinstance(tools, list):
        return result
    for raw in tools:
        if not isinstance(raw, dict):
            continue
        if raw.get("type") not in (None, "", "function"):
            continue
        fn = raw.get("function") if isinstance(raw.get("function"), dict) else raw
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        desc = str(fn.get("description") or "").strip()
        params = fn.get("parameters")
        if not isinstance(params, dict):
            params = {"type": "object", "properties": {}}
        result.append({
            "name": name,
            "description": desc,
            "parameters": params,
        })
    return result


def build_tool_instructions(tools: list[dict[str, Any]], tool_choice: Any = None) -> tuple[str, list[dict[str, Any]]]:
    """返回 (系统指令文本, 生效的工具列表)。"""
    if not tools:
        return "", []
    if isinstance(tool_choice, str) and tool_choice.strip().lower() == "none":
        return "", []

    forced_name = ""
    must_call = False
    if isinstance(tool_choice, str) and tool_choice.strip().lower() == "required":
        must_call = True
    elif isinstance(tool_choice, dict):
        tc_type = str(tool_choice.get("type") or "").strip().lower()
        if tc_type == "function":
            fn = tool_choice.get("function") if isinstance(tool_choice.get("function"), dict) else tool_choice
            forced_name = str(fn.get("name") or "").strip()
            if forced_name:
                must_call = True
        elif tool_choice.get("name"):
            forced_name = str(tool_choice.get("name") or "").strip()
            if forced_name:
                must_call = True

    lines = [
        "[工具调用协议]",
        "你可以调用下列工具来完成任务。需要调用工具时，必须严格使用如下格式输出（每个调用单独一个标签，不要放在 Markdown 代码块内，也不要伪造工具执行结果）：",
        f'{TOOL_CALL_OPEN}{{"name": "工具名", "arguments": {{...}}}}{TOOL_CALL_CLOSE}',
        "如果要同时调用多个工具，可连续输出多个 <tool_call>...</tool_call> 标签。调用工具后立即停止等待系统返回 <tool_result>。",
        "如果不需要调用工具，请直接给出正常回复。",
    ]
    if forced_name:
        lines.append(f"本轮你必须调用工具：{forced_name}。")
    elif must_call:
        lines.append("本轮你必须至少调用一个工具。")

    lines.append("可用工具列表：")
    for t in tools:
        params_json = json.dumps(t["parameters"], ensure_ascii=False, separators=(",", ":"))
        desc = f" — {t['description']}" if t["description"] else ""
        lines.append(f"- {t['name']}{desc} | parameters: {params_json}")
    return "\n".join(lines), tools


def _truncate_prompt(header: str, body_parts: list[str], max_chars: int | None = None) -> str:
    limit = max_chars if max_chars is not None else max_chat_prompt_chars()
    header = header.strip()
    body = [p.strip() for p in body_parts if p and p.strip()]
    if not body:
        return header[:limit]
    full = (header + "\n\n" if header else "") + "\n".join(body)
    if len(full) <= limit:
        return full.strip()

    marker = "[...较早对话已省略...]"
    if header and len(header) > int(limit * 0.65):
        header = header[: int(limit * 0.65)] + "\n[...工具/系统说明已截断...]"
    budget = max(200, limit - len(header) - len(marker) - 8)
    kept: list[str] = []
    used = 0
    for part in reversed(body):
        add = len(part) + 1
        if used + add > budget:
            if not kept:
                kept.append(part[-budget:])
            break
        kept.append(part)
        used += add
    kept.reverse()
    parts = []
    if header:
        parts.append(header)
    if len(kept) < len(body):
        parts.append(marker)
    parts.extend(kept)
    return "\n".join(parts).strip()


def _format_tool_call_tag(name: str, arguments: Any) -> str:
    if isinstance(arguments, str):
        try:
            args_obj = json.loads(arguments)
        except ValueError:
            args_obj = arguments
    else:
        args_obj = arguments if arguments is not None else {}
    return f"{TOOL_CALL_OPEN}{json.dumps({'name': name, 'arguments': args_obj}, ensure_ascii=False, separators=(',', ':'))}{TOOL_CALL_CLOSE}"


def prompt_from_chat_messages(
    messages: list[Any],
    *,
    tools: Any = None,
    tool_choice: Any = None,
    max_chars: int | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """将 Chat Completions messages/tools 转为 (prompt, active_tools)。"""
    norm_tools = normalize_tools(tools)
    tool_inst, active_tools = build_tool_instructions(norm_tools, tool_choice)

    system_parts: list[str] = []
    body_parts: list[str] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user").strip().lower()
        text = _extract_content_text(m.get("content")).strip()
        if role in ("system", "developer"):
            if text:
                system_parts.append("[系统指令] " + text)
        elif role == "assistant":
            segs: list[str] = []
            if text:
                segs.append(text)
            for tc in m.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                tc_name = str(fn.get("name") or "").strip()
                if tc_name:
                    segs.append(_format_tool_call_tag(tc_name, fn.get("arguments", "{}")))
            if segs:
                body_parts.append("助手：" + "\n".join(segs))
        elif role == "tool":
            call_id = str(m.get("tool_call_id") or "").strip()
            name = str(m.get("name") or "").strip()
            attrs = []
            if call_id:
                attrs.append(f'call_id="{call_id}"')
            if name:
                attrs.append(f'name="{name}"')
            attr_str = (" " + " ".join(attrs)) if attrs else ""
            body_parts.append(f"<tool_result{attr_str}>{text}</tool_result>")
        else:
            if text:
                if len(messages) == 1 and not active_tools and not system_parts:
                    body_parts.append(text)
                else:
                    body_parts.append("用户：" + text)

    header_parts = list(system_parts)
    if tool_inst:
        header_parts.append(tool_inst)
    header = "\n\n".join(header_parts)
    return _truncate_prompt(header, body_parts, max_chars=max_chars), active_tools


def prompt_from_responses_input(
    input_val: Any,
    *,
    instructions: Any = None,
    tools: Any = None,
    tool_choice: Any = None,
    max_chars: int | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """将 Responses API input/instructions/tools 转为 (prompt, active_tools)。"""
    norm_tools = normalize_tools(tools)
    tool_inst, active_tools = build_tool_instructions(norm_tools, tool_choice)

    system_parts: list[str] = []
    if isinstance(instructions, str) and instructions.strip():
        system_parts.append("[系统指令] " + instructions.strip())

    body_parts: list[str] = []
    if isinstance(input_val, str):
        text = input_val.strip()
        if text:
            body_parts.append(text if (not system_parts and not active_tools) else "用户：" + text)
    elif isinstance(input_val, list):
        for item in input_val:
            if isinstance(item, str):
                text = item.strip()
                if text:
                    body_parts.append("用户：" + text)
                continue
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "").strip().lower()
            if itype == "function_call":
                name = str(item.get("name") or "").strip()
                if name:
                    body_parts.append("助手：" + _format_tool_call_tag(name, item.get("arguments", "{}")))
            elif itype == "function_call_output":
                call_id = str(item.get("call_id") or "").strip()
                out = _extract_content_text(item.get("output")).strip()
                attr = f' call_id="{call_id}"' if call_id else ""
                body_parts.append(f"<tool_result{attr}>{out}</tool_result>")
            else:
                role = str(item.get("role") or "user").strip().lower()
                text = _extract_content_text(item.get("content")).strip()
                if not text:
                    continue
                if role in ("system", "developer"):
                    system_parts.append("[系统指令] " + text)
                elif role == "assistant":
                    body_parts.append("助手：" + text)
                else:
                    body_parts.append("用户：" + text)

    header_parts = list(system_parts)
    if tool_inst:
        header_parts.append(tool_inst)
    header = "\n\n".join(header_parts)
    return _truncate_prompt(header, body_parts, max_chars=max_chars), active_tools


def parse_tool_calls(text: str, *, allowed_names: set[str] | None = None) -> tuple[str, list[dict[str, str]]]:
    """从模型输出中提取 `<tool_call>{...}</tool_call>` 并返回 (剩余文本, calls)。"""
    raw = str(text or "")
    if TOOL_CALL_OPEN.lower() not in raw.lower():
        return raw, []

    calls: list[dict[str, str]] = []
    spans_to_strip: list[tuple[int, int]] = []
    for match in _TOOL_CALL_RE.finditer(raw):
        inner = match.group(1).strip()
        fence = _CODE_FENCE_RE.match(inner)
        if fence:
            inner = fence.group(1).strip()
        try:
            obj = json.loads(inner)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        name = str(obj.get("name") or "").strip()
        if not name:
            continue
        if allowed_names is not None and name not in allowed_names:
            continue
        args_val = obj.get("arguments")
        if args_val is None:
            args_val = obj.get("parameters", {})
        if isinstance(args_val, str):
            try:
                args_str = json.dumps(json.loads(args_val), ensure_ascii=False, separators=(",", ":"))
            except ValueError:
                args_str = args_val
        else:
            args_str = json.dumps(args_val, ensure_ascii=False, separators=(",", ":"))
        calls.append({
            "call_id": "call_" + uuid.uuid4().hex[:24],
            "name": name,
            "arguments": args_str,
        })
        spans_to_strip.append(match.span())

    if not calls:
        return raw, []

    parts: list[str] = []
    cursor = 0
    for start, end in spans_to_strip:
        parts.append(raw[cursor:start])
        cursor = end
    parts.append(raw[cursor:])
    cleaned = "".join(parts).strip()
    return cleaned, calls


class ToolStreamSplitter:
    """流式分离前置普通文本与 `<tool_call>` 标签（防跨 chunk 截断标签）。"""

    def __init__(self, *, holdback: int = len(TOOL_CALL_OPEN)) -> None:
        self._holdback = max(1, holdback)
        self._pending = ""
        self._in_tool_mode = False
        self._tool_buffer = ""

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        if self._in_tool_mode:
            self._tool_buffer += chunk
            return ""
        self._pending += chunk
        lower = self._pending.lower()
        idx = lower.find(TOOL_CALL_OPEN)
        if idx != -1:
            safe = self._pending[:idx]
            self._tool_buffer = self._pending[idx:]
            self._pending = ""
            self._in_tool_mode = True
            return safe
        # 若尾部可能是 `<tool_call>` 的前缀，保留最多 holdback - 1 个字符
        keep = min(len(self._pending), self._holdback - 1)
        emit_len = len(self._pending) - keep
        if emit_len <= 0:
            return ""
        safe = self._pending[:emit_len]
        self._pending = self._pending[emit_len:]
        return safe

    def finish(self, *, allowed_names: set[str] | None = None) -> tuple[str, list[dict[str, str]]]:
        tail = self._pending + self._tool_buffer
        self._pending = ""
        self._tool_buffer = ""
        if not tail:
            return "", []
        return parse_tool_calls(tail, allowed_names=allowed_names)


def sse_event(event_name: str, data: dict[str, Any]) -> str:
    return f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def build_response_object(
    *,
    response_id: str,
    created: int,
    model: str,
    text: str,
    tool_calls: list[dict[str, str]] | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    status: str = "completed",
    message_item_id: str = "",
) -> dict[str, Any]:
    calls = tool_calls or []
    output: list[dict[str, Any]] = []
    if text or not calls:
        output.append({
            "id": message_item_id or ("msg_" + uuid.uuid4().hex[:24]),
            "type": "message",
            "status": status,
            "role": "assistant",
            "content": [{
                "type": "output_text",
                "text": text,
                "annotations": [],
            }],
        })
    for tc in calls:
        output.append({
            "id": tc.get("item_id") or ("fc_" + uuid.uuid4().hex[:24]),
            "type": "function_call",
            "status": "completed",
            "call_id": tc["call_id"],
            "name": tc["name"],
            "arguments": tc["arguments"],
        })
    return {
        "id": response_id,
        "object": "response",
        "created_at": created,
        "status": status,
        "model": model,
        "output": output,
        "output_text": text,
        "usage": {
            "input_tokens": prompt_tokens,
            "output_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }
