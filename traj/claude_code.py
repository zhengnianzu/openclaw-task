"""合并 Claude Code 主会话与子会话，按消息 ID 还原工具调用与观测。"""

# 来源：Roller 0.8.0（Valen-Team/Roller），Apache-2.0（https://www.apache.org/licenses/LICENSE-2.0）。
# 本项目从 actf/claude_code、harnesses/claude_code、tool_id_identity 提取并调整，仅保留任务端转换所需逻辑。
from __future__ import annotations

import base64
import json
from collections.abc import Iterable, Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

from .openclaw import (
    actf_record, actf_step, actf_time, append_user_content, token_metric, tool_call, tool_result,
    usage_number, user_content,
)


CLAUDE_COMPACTION_SFT_REASON = (
    "Claude context compaction cannot be represented by the linear ACTF projection; "
    "use captured per-call contexts instead"
)


def _ordered_rows(events: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 UUID 去重并稳定排序，相同时间的事件保留原始顺序。"""
    rows, seen = [], set()
    for row in events:
        uid = row.get("uuid")
        if isinstance(uid, str) and uid:
            if uid in seen:
                continue
            seen.add(uid)
        rows.append(row)
    return sorted(rows, key=lambda row: str(row.get("timestamp", "")))


def combine_session_files(files: list[Path], destination: Path) -> list[dict[str, Any]]:
    events = []
    for path in files:
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict):
                    events.append(event)
    rows = _ordered_rows(events)
    # 合并的原生 JSONL 使用默认分隔符，和训练集的紧凑 JSONL 格式不同。
    with destination.open("w", encoding="utf-8") as stream:
        for event in rows:
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")
    return rows


def scope_claude_tool_ids(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Claude 可能复用已结束的调用 ID。为后续调用和对应结果一起改名，保留原 ID。
    同一消息的分块仍算一次调用。上一次调用尚未返回时无法确定对应关系，直接报错。
    """

    native_ids = {
        block["id"]
        for row in rows
        for block in _blocks(row)
        if block.get("type") == "tool_use" and isinstance(block.get("id"), str)
    }
    used: set[str] = set()
    calls: dict[tuple[Any, str], str] = {}
    pending: dict[str, str] = {}
    scoped: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        renames: list[tuple[int, str, str]] = []
        message = row.get("message")
        identity = (
            (message.get("id") if isinstance(message, dict) else None)
            or row.get("uuid")
            or ("event", index)
        )
        for position, block in enumerate(_blocks(row)):
            if row.get("type") == "assistant" and block.get("type") == "tool_use":
                native = block.get("id")
                if not isinstance(native, str) or not native:
                    continue
                key = (identity, native)
                if key not in calls:
                    if native in pending:
                        raise ValueError(
                            f"Claude tool ID is reused before its result: {native}"
                        )
                    unique, count = native, 2
                    while unique in used or (unique != native and unique in native_ids):
                        unique = f"{native}__occurrence_{count}"
                        count += 1
                    calls[key] = pending[native] = unique
                    used.add(unique)
                if calls[key] != native:
                    renames.append((position, "id", calls[key]))
            elif row.get("type") == "user" and block.get("type") == "tool_result":
                native = block.get("tool_use_id")
                unique = pending.pop(native, None) if isinstance(native, str) else None
                if unique is not None and unique != native:
                    renames.append((position, "tool_use_id", unique))
        if renames:
            row = deepcopy(row)
            for position, field, unique in renames:
                block = row["message"]["content"][position]
                block["roller_original_tool_id"] = block[field]
                block[field] = unique
        scoped.append(row)
    return scoped


def _blocks(row: dict[str, Any]) -> list[dict[str, Any]]:
    """Content blocks of a root session row, with list positions preserved."""

    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if row.get("isSidechain") or not isinstance(content, list):
        return []
    return [block if isinstance(block, dict) else {} for block in content]


def _stringify(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def _content_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return "" if value is None else _stringify(value)
    parts: list[str] = []
    for block in value:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, Mapping) and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif block is not None:
            parts.append(_stringify(block))
    return "\n\n".join(part for part in parts if part)


def _openrouter_redacted_reasoning(data: Any) -> str | None:
    prefix = "openrouter.reasoning:"
    if not isinstance(data, str) or not data.startswith(prefix):
        return None
    try:
        decoded = base64.b64decode(data[len(prefix) :] + "==").decode(
            "utf-8", "replace"
        )
        payload = json.loads(decoded)
    except (ValueError, json.JSONDecodeError):
        return None
    text = payload.get("text") if isinstance(payload, Mapping) else None
    return text if isinstance(text, str) and text else None


def _assistant_parts(
    content: Any,
) -> tuple[str, str, list[dict[str, Any]]]:
    if isinstance(content, str):
        return content, "", []
    if not isinstance(content, list):
        return "", "", []

    visible: list[str] = []
    reasoning: list[str] = []
    calls: list[dict[str, Any]] = []
    for block in content:
        if isinstance(block, str):
            visible.append(block)
            continue
        if not isinstance(block, Mapping):
            continue
        block_type = block.get("type")
        if block_type == "text" and isinstance(block.get("text"), str):
            visible.append(block["text"])
            continue
        if block_type in {"thinking", "reasoning", "analysis"}:
            value = block.get("text", block.get("thinking", block.get("reasoning")))
            if isinstance(value, str) and value:
                reasoning.append(value)
            continue
        if block_type == "redacted_thinking":
            decoded = _openrouter_redacted_reasoning(block.get("data"))
            if decoded:
                reasoning.append(decoded)
            continue
        if block_type != "tool_use":
            continue
        call_id = block.get("id", block.get("tool_use_id"))
        name = block.get("name")
        if not isinstance(call_id, str) or not call_id or not isinstance(name, str) or not name:
            continue
        arguments = block.get("input", {})
        if not isinstance(arguments, dict):
            arguments = {"input": arguments}
        call = tool_call(call_id, name, deepcopy(arguments))
        if "roller_original_tool_id" in block:
            call["original_tool_call_id"] = block["roller_original_tool_id"]
        calls.append(call)
    return "\n\n".join(visible), "\n\n".join(reasoning), calls


def _tool_result_content(block: Mapping[str, Any]) -> list[Any]:
    """Keep non-text blocks visible so text-only SFT validation cannot lose them."""

    content = block.get("content")
    if not isinstance(content, list):
        text = "" if content is None else _stringify(content)
        return [{"type": "text", "text": text}]
    blocks: list[Any] = []
    for item in content:
        if isinstance(item, str):
            blocks.append({"type": "text", "text": item})
        elif isinstance(item, Mapping) and isinstance(item.get("text"), str):
            blocks.append({"type": "text", "text": item["text"]})
        else:
            blocks.append(deepcopy(item))
    return blocks


def _normalize_tool(tool: Any) -> dict[str, Any] | None:
    if not isinstance(tool, Mapping):
        return None
    if tool.get("type") == "function" and isinstance(tool.get("function"), Mapping):
        function = deepcopy(tool["function"])
    else:
        name = tool.get("name")
        if not isinstance(name, str) or not name:
            return None
        parameters = tool.get(
            "input_schema", tool.get("inputSchema", tool.get("parameters", {}))
        )
        if not isinstance(parameters, Mapping):
            parameters = {"type": "object", "additionalProperties": True}
        function = {
            "name": name,
            "description": (
                tool.get("description")
                if isinstance(tool.get("description"), str)
                else "Tool exposed by the Claude Code harness."
            ),
            "parameters": deepcopy(parameters),
        }
    name = function.get("name")
    if not isinstance(name, str) or not name:
        return None
    return {"type": "function", "function": function}


def extract_anthropic_wire_context(
    requests: Iterable[dict[str, Any]], notifications: dict[str, str] | None = None,
) -> tuple[str, list[dict[str, Any]] | None] | None:
    """取首次非空的系统提示词和工具定义。只有 Claude 需要继续查找后续的任务通知。"""
    found = False
    system_prompt, tools = "", None
    for body in requests:
        found = True
        if not system_prompt:
            system_prompt = _content_text(body.get("system"))
        if tools is None and isinstance(body.get("tools"), list):
            tools = [tool for raw in body["tools"] if (tool := _normalize_tool(raw)) is not None] or None
        if notifications is None:
            if system_prompt and tools is not None:
                break
            continue
        for message in body.get("messages", []):
            if not isinstance(message, Mapping) or message.get("role") != "user":
                continue
            content = message.get("content")
            if isinstance(content, str):
                texts = [content]
            elif isinstance(content, list):
                texts = (block.get("text") for block in content if isinstance(block, Mapping))
            else:
                continue
            for text in texts:
                if (isinstance(text, str) and text.startswith("[SYSTEM NOTIFICATION - NOT USER INPUT]\n")
                        and "<task-notification>" in text):
                    notifications[text[text.index("<task-notification>"):]] = text
    return (system_prompt, tools) if found else None


def session_request_context(
    events: Iterable[Mapping[str, Any]],
) -> tuple[str, list[dict[str, Any]] | None]:
    """无代理记录时，按会话中的实际请求合并工具。后加载的定义覆盖先前版本。"""
    system_prompt: str | None = None
    tools: dict[str, dict[str, Any]] = {}
    for event in events:
        shape = event.get("shape") if event.get("type") == "api-request-shape" else None
        if not isinstance(shape, Mapping):
            continue
        if system_prompt is None:
            system_prompt = _content_text(shape.get("system"))
        for raw_tool in shape.get("tools") or []:
            if (tool := _normalize_tool(raw_tool)) is not None:
                tools[tool["function"]["name"]] = tool
    if system_prompt is None:
        return "", None
    return system_prompt, list(tools.values())


def convert_claude_code_trace(
    events: list[dict[str, Any]], requests: Iterable[dict[str, Any]], *, ordered: bool = False,
) -> dict[str, Any]:
    """同一 message.id 的文本、思考和工具分块属于一个步骤，用最后一次上报的用量。"""
    notification_inputs = {}
    context = extract_anthropic_wire_context(requests, notification_inputs)
    system_prompt, tools = context if context is not None else session_request_context(events)
    rows = scope_claude_tool_ids(events if ordered else _ordered_rows(events))

    pending_user: str | list[Any] = ""
    pending_user_time: str | None = None
    turns: list[dict[str, Any]] = []
    turns_by_message_id: dict[str, dict[str, Any]] = {}
    pending_calls: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    completed_calls: set[str] = set()

    last_usage_by_id: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        if row.get("type") != "assistant":
            continue
        message = row.get("message")
        if not isinstance(message, Mapping):
            continue
        message_id = message.get("id")
        usage = message.get("usage")
        if isinstance(message_id, str) and isinstance(usage, Mapping):
            last_usage_by_id[message_id] = usage

    for event_index, row in enumerate(rows):
        message = row.get("message")
        if not isinstance(message, Mapping):
            continue
        event_type = row.get("type")
        timestamp = actf_time(row.get("timestamp"))
        # 子会话只进入原始轨迹，不能扁平化成主模型的步骤。
        if row.get("isSidechain") or message.get("model") == "<synthetic>":
            continue

        if event_type == "assistant":
            visible, reasoning, calls = _assistant_parts(message.get("content"))
            message_id = message.get("id")
            key = (
                message_id
                if isinstance(message_id, str) and message_id
                else f"event-{event_index}"
            )
            turn = turns_by_message_id.get(key)
            if turn is None:
                usage = (
                    last_usage_by_id.get(message_id, message.get("usage"))
                    if isinstance(message_id, str)
                    else message.get("usage")
                )
                if not isinstance(usage, Mapping):
                    usage = {}
                stop = message.get("stop_reason")
                metric = token_metric(
                    usage_number(usage.get("input_tokens")), usage_number(usage.get("output_tokens")),
                    usage_number(usage.get("cache_read_input_tokens")),
                    usage_number(usage.get("cache_creation_input_tokens")),
                    stop if isinstance(stop, str) else "",
                )
                start = timestamp or pending_user_time or ""
                turn = actf_step(0, pending_user, metric, start, start)
                turn["extra"] = {"is_sidechain": False, "model": message.get("model"), "message_id": message_id}
                pending_user = ""
                pending_user_time = None
                turns.append(turn)
                turns_by_message_id[key] = turn
            assistant = turn["assistant_content"]
            for field, part in (("content", visible), ("reasoning_content", reasoning)):
                if part:
                    assistant[field] = f"{assistant[field]}\n\n{part}" if assistant[field] else part
            existing_ids = {call["id"] for call in assistant["tool_calls"]}
            for call in calls:
                call_id = call["id"]
                if call_id in existing_ids or call_id in completed_calls:
                    continue
                assistant["tool_calls"].append(call)
                # 分段校验会用网关原文还原 Bash 命令。两处引用同一次调用，避免参数不一致。
                turn["tools"].append(call)
                pending_calls[call_id] = (turn, call)
                existing_ids.add(call_id)
            turn["finished_at"] = timestamp or turn["finished_at"]
            stop_reason = message.get("stop_reason")
            if isinstance(stop_reason, str):
                turn["metric"]["stop_reason"] = stop_reason
            continue

        if event_type != "user":
            continue
        content = message.get("content")
        tool_results: list[Mapping[str, Any]] = []
        text_parts: list[str] = []
        # Text and image blocks in native order; other block types stay raw-only.
        user_blocks: list[Any] = []
        has_image = False
        if isinstance(content, str):
            text_parts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, Mapping) and block.get("type") == "tool_result":
                    tool_results.append(block)
                elif isinstance(block, Mapping) and block.get("type") == "text":
                    text = block.get("text")
                    if isinstance(text, str):
                        text_parts.append(text)
                        user_blocks.append(block)
                elif isinstance(block, Mapping) and block.get("type") == "image":
                    user_blocks.append(block)
                    has_image = True
                elif isinstance(block, str):
                    text_parts.append(block)
                    user_blocks.append(block)

        for block in tool_results:
            call_id = block.get("tool_use_id")
            if not isinstance(call_id, str) or not call_id:
                continue
            pending = pending_calls.pop(call_id, None)
            if pending is None or call_id in completed_calls:
                continue
            turn, call = pending
            details: dict[str, Any] = {"raw_tool_result": deepcopy(block)}
            tool_use_result = row.get("toolUseResult")
            if isinstance(tool_use_result, Mapping):
                details["toolUseResult"] = deepcopy(tool_use_result)
            result = tool_result(call_id, call["name"], _tool_result_content(block), bool(block.get("is_error")))
            result.update(timestamp=timestamp, details=details)
            turn["observation"].append(result)
            turn["finished_at"] = timestamp or turn["finished_at"]
            completed_calls.add(call_id)

        if tool_results:
            continue
        raw_text = "\n\n".join(part for part in text_parts if part)
        if not raw_text.strip():
            continue
        selected = raw_text
        if (
            isinstance(row.get("origin"), Mapping)
            and row["origin"].get("kind") == "task-notification"
        ):
            # 原生通知只有任务片段，优先还原模型实际收到的完整文本。
            selected = notification_inputs.get(raw_text, raw_text)
        pending_user = append_user_content(
            pending_user,
            user_content(user_blocks, selected) if has_image else selected,
        )
        pending_user_time = pending_user_time or timestamp

    steps: list[dict[str, Any]] = []
    for turn in turns:
        assistant = turn["assistant_content"]
        if not any(assistant.values()):
            continue
        turn["step_id"] = len(steps) + 1
        steps.append(turn)

    # 请求和会话两种来源均已规范化工具。无工具调用时允许明确的空列表。
    if tools is None and not any(step["tools"] for step in steps):
        tools = []
    first_time = last_time = None
    if not steps:
        first_time = next((ts for row in rows if (ts := actf_time(row.get("timestamp")))), None)
        last_time = next((ts for row in reversed(rows) if (ts := actf_time(row.get("timestamp")))), None)
    result = actf_record(system_prompt, tools, steps, first_time, last_time)
    if any(row.get("subtype") == "compact_boundary" for row in rows):
        result["sft_unavailable_reason"] = CLAUDE_COMPACTION_SFT_REASON
    return result
