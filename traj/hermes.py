"""将 Hermes 请求、响应和会话消息还原成 ACTF。"""

# 来源：Roller 0.8.0（Valen-Team/Roller），Apache-2.0（https://www.apache.org/licenses/LICENSE-2.0）。
# 本项目从 actf/hermes 提取并调整，仅保留任务端转换所需逻辑。
from __future__ import annotations

import json
from collections.abc import Iterable
from copy import deepcopy
from typing import Any

from .openclaw import openclaw_events_to_actf, tool_call, tool_result


def _normalize_tool_content(value: Any) -> Any:
    """Normalize OpenAI image_url blocks to ACTF's canonical image block."""
    if not isinstance(value, list):
        return value
    normalized = []
    for block in value:
        if isinstance(block, dict) and block.get("type") == "image_url":
            image_url = block.get("image_url")
            url = image_url.get("url") if isinstance(image_url, dict) else image_url
            normalized.append({"type": "image", "data": url})
        else:
            normalized.append(block)
    return normalized


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for block in value:
            if (
                not isinstance(block, dict)
                or block.get("type") != "text"
                or not isinstance(block.get("text"), str)
            ):
                raise ValueError(
                    "Hermes assistant/user content is non-text; ACTF conversion would lose data"
                )
            parts.append(block["text"])
        return "\n".join(parts)
    raise ValueError("Hermes message content must be text or text blocks")


def hermes_events_to_actf(events: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """请求提供系统提示词和工具定义。只用实际落盘的消息构建步骤，避免压缩历史导致重复。"""
    rows, tools, systems, call_names = [], {}, [], {}
    for event in events:
        kind = event.get("type")
        if kind == "request":
            for tool in event.get("tools", []):
                name = tool.get("function", {}).get("name")
                if not name:
                    raise ValueError("Hermes tool schema is missing its function name")
                if name in tools and tools[name] != tool:
                    raise ValueError(
                        f"Hermes tool schema changed during the trajectory: {name}"
                    )
                tools[name] = deepcopy(tool)
            for message in event.get("messages", []):
                if message.get("role") == "system":
                    text = _text(message.get("content"))
                    if text and text not in systems:
                        systems.append(text)
            continue
        if kind != "message":
            continue
        message = deepcopy(event["message"])
        role = message.get("role")
        if role == "system":
            text = _text(message.get("content"))
            if text and text not in systems:
                systems.append(text)
            continue
        if role == "assistant":
            content = []
            text = _text(message.get("content"))
            reasoning = (
                message.get("reasoning_content") or message.get("reasoning") or ""
            )
            if not isinstance(reasoning, str):
                raise ValueError("Hermes reasoning must be text")
            if text:
                content.append({"type": "text", "text": text})
            if reasoning:
                content.append({"type": "thinking", "thinking": reasoning})
            for call in message.get("tool_calls") or []:
                function = call["function"]
                arguments = function.get("arguments", {})
                if isinstance(arguments, str):
                    arguments = json.loads(arguments)
                if not isinstance(arguments, dict):
                    raise ValueError("Hermes tool arguments must encode a JSON object")
                call_id, name = call.get("id"), function.get("name")
                if not isinstance(call_id, str) or not call_id or call_id in call_names:
                    raise ValueError("Hermes tool call ID is missing or repeated")
                if name not in tools:
                    raise ValueError(f"Hermes tool call has no recorded schema: {name}")
                call_names[call_id] = name
                content.append(tool_call(call_id, name, arguments))
            usage = event.get("usage") or {}
            # OpenAI 的输入用量已含缓存，先扣除再交给 OpenClaw 共用逻辑计算。
            cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
            message = {
                "role": "assistant",
                "content": content,
                "usage": {
                    "input": (usage.get("prompt_tokens") or 0) - cached,
                    "output": usage.get("completion_tokens", 0),
                    "cacheRead": cached,
                },
                "stopReason": event.get("finish_reason", ""),
            }
        elif role == "tool":
            call_id = message.get("tool_call_id")
            if call_id not in call_names:
                raise ValueError(f"Hermes tool result has no preceding call: {call_id}")
            message = tool_result(
                call_id, call_names[call_id], _normalize_tool_content(message.get("content", "")),
                bool(message.get("is_error")),
            )
        elif role == "user":
            value = message.get("content")
            if isinstance(value, list) and any(isinstance(b, dict) and b.get("type") == "image_url" for b in value):
                message["content"] = _normalize_tool_content(value)
            else:
                message["content"] = _text(value)
        else:
            raise ValueError(f"unsupported Hermes message role: {role}")
        rows.append(
            {"type": "message", "timestamp": event.get("timestamp"), "message": message}
        )
    return openclaw_events_to_actf(
        rows,
        system_prompts=["\n\n".join(systems)],
        tools=list(tools.values()),
    )
