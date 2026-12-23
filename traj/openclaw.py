"""解析 OpenClaw 消息，提供共用的 ACTF 时间、工具、步骤和轨迹构造逻辑。"""

# 来源：Roller 0.8.0（Valen-Team/Roller），Apache-2.0（https://www.apache.org/licenses/LICENSE-2.0）。
# 本项目从 actf/openclaw、wire_transforms 提取并调整，仅保留任务端转换所需逻辑。
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .openclaw_delivery import OpenClawDeliveryTracker, OpenClawUsage, block_separator


def _wire_image_block(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    block_type = value.get("type")
    if block_type in {"image_url", "input_image"}:
        image_url = value.get("image_url", value.get("url"))
        if isinstance(image_url, Mapping):
            image_url = image_url.get("url")
        if isinstance(image_url, str) and image_url:
            return {"type": "image", "data": image_url}
        return None
    if block_type != "image":
        return None
    source = value.get("source")
    if isinstance(source, Mapping):
        return {"type": "image", "source": deepcopy(dict(source))}
    data = value.get("data")
    if not isinstance(data, str) or not data:
        return None
    block: dict[str, Any] = {"type": "image", "data": data}
    mime_type = value.get("mimeType", value.get("mime_type"))
    if isinstance(mime_type, str) and mime_type:
        block["mimeType"] = mime_type
    return block


def _request_image_inputs(body: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Return a request's image blocks and the text sent in the same messages."""

    if not isinstance(body, Mapping):
        return [], []
    messages = body.get("messages", body.get("input"))
    if not isinstance(messages, list):
        return [], []
    images: list[dict[str, Any]] = []
    texts: list[str] = []
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        direct = _wire_image_block(message)
        if direct is not None:
            images.append(direct)
        content = message.get("content")
        if not isinstance(content, list):
            continue
        found = [
            image
            for block in content
            if (image := _wire_image_block(block)) is not None
        ]
        if found:
            images.extend(found)
            texts.extend(
                block["text"]
                for block in content
                if isinstance(block, Mapping) and isinstance(block.get("text"), str)
            )
    return images, texts


def wire_text_digest(text: str) -> str:
    return hashlib.sha256(text.strip().encode()).hexdigest()


def _wire_image_requests(path: Path):
    """只读取匹配到本次会话的原始请求，按文字摘要和调用时间核对图片。"""
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            entry = json.loads(line)
            body = entry["body"]
            if body.get("tools"):
                continue
            images, texts = _request_image_inputs(body)
            if images:
                yield {
                    "ts": entry.get("ts"),
                    "images": images,
                    "text_digests": [wire_text_digest(text) for text in texts],
                }


def extract_wire_tools(path: Path) -> list[Any] | None:
    """按工具名合并各轮请求实际发送的工具定义。"""
    merged = {}
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            tools = json.loads(line)["body"].get("tools")
            if not isinstance(tools, list):
                continue
            for tool in tools:
                if not isinstance(tool, dict):
                    continue
                function = tool.get("function")
                source = function if isinstance(function, dict) else tool
                name = source.get("name")
                if isinstance(name, str) and name:
                    merged[name] = tool
    return list(merged.values()) or None


def _event_time(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value) / 1000, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def actf_time(value: Any, *, allow_millis: bool = False) -> str | None:
    """统一输出 UTC 时间。仅 OpenClaw 允许用毫秒数表示时间，其他协议只读 ISO 字符串。"""
    if not allow_millis and not isinstance(value, str):
        return None
    parsed = _event_time(value)
    return parsed.strftime("%Y-%m-%d %H:%M:%S.%f") if parsed is not None else None


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(part for part in parts if part)
    if isinstance(value, dict) and isinstance(value.get("text"), str):
        return value["text"]
    return "" if value is None else str(value)


def user_content(value: Any, expected: str | None = None) -> str | list[Any]:
    """纯文本按段合并。Claude 若提供了完整提示词，只替换文本，保留图片顺序。"""
    if not isinstance(value, list):
        return expected if expected is not None else _text(value)
    blocks = []
    has_media = inserted = False
    for item in value:
        block = {"type": "text", "text": item} if isinstance(item, str) else item
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            if expected is not None:
                if not inserted:
                    blocks.append({"type": "text", "text": expected})
                    inserted = True
                continue
        else:
            has_media = True
        blocks.append(deepcopy(block))
    if not has_media:
        return expected if expected is not None else _text(value)
    if expected is not None and not inserted:
        blocks.insert(0, {"type": "text", "text": expected})
    return blocks


def append_user_content(
    current: str | list[Any], value: str | list[Any]
) -> str | list[Any]:
    if not current:
        return deepcopy(value)
    if not value:
        return current
    if isinstance(current, str) and isinstance(value, str):
        return f"{current}\n\n{value}"

    def blocks(item: str | list[Any]) -> list[Any]:
        if isinstance(item, list):
            return deepcopy(item)
        return [{"type": "text", "text": item}]

    head, tail = blocks(current), blocks(value)
    last, first = head[-1], tail[0]
    if (
        isinstance(last, dict)
        and isinstance(first, dict)
        and last.get("type") == first.get("type") == "text"
    ):
        # Adjacent prompts keep the paragraph break that plain strings get.
        last["text"] = f"{last['text']}\n\n{first['text']}"
        tail = tail[1:]
    return [*head, *tail]


def _attach_wire_images(events: list[dict[str, Any]], wire_trace: Path) -> None:
    """将图片请求匹配回对应工具。并行调用先核对提示词，仍有歧义时只接受相同图片。"""
    requests = list(_wire_image_requests(wire_trace))
    if not requests:
        return
    # 按调用 ID 保存起始时间、提示词摘要、并行数和同提示词的调用数。
    calls: dict[str, tuple[datetime | None, str, int, int]] = {}
    used_requests: set[int] = set()
    for row in events:
        message = _message_event(row)
        if message is None:
            continue
        event_time = _event_time(row.get("timestamp") or message.get("timestamp"))
        if message.get("role") == "assistant":
            content = message.get("content")
            if not isinstance(content, list):
                continue
            prompts = {}
            for block in content:
                if not isinstance(block, dict) or block.get("type") not in {"toolCall", "tool_call"}:
                    continue
                if block.get("name") == "image" and isinstance(block.get("id"), str):
                    args = block.get("arguments")
                    prompt = args.get("prompt") if isinstance(args, dict) else None
                    prompts[block["id"]] = wire_text_digest(_text(prompt))
            for call_id, prompt in prompts.items():
                calls[call_id] = (
                    event_time,
                    prompt,
                    len(prompts),
                    list(prompts.values()).count(prompt),
                )
            continue
        if message.get("role") != "toolResult":
            continue
        call_id = message.get("toolCallId")
        call = calls.get(call_id) if isinstance(call_id, str) else None
        if call is None:
            continue
        content = message.get("content")
        if isinstance(content, list) and any(
            isinstance(block, dict) and block.get("type") == "image"
            for block in content
        ):
            continue
        start, prompt, parallel, same_prompt = call
        candidates: list[int] = []
        for index, request in enumerate(requests):
            if index in used_requests:
                continue
            request_time = _event_time(request.get("ts"))
            # 代理和原生事件的精度可能不同，边界允许不足一秒的截断误差。
            if request_time is not None:
                if start is not None and (start - request_time).total_seconds() >= 1:
                    continue
                if event_time is not None and (request_time - event_time).total_seconds() >= 1:
                    continue
            candidates.append(index)
        matches = [
            index for index in candidates if prompt in requests[index]["text_digests"]
        ]
        # 对无法区分顺序的请求，只有候选图片完全一致时才关联。
        group = matches[:same_prompt] if matches else candidates[:parallel]
        if not group or any(
            requests[index]["images"] != requests[group[0]]["images"] for index in group
        ):
            continue
        selected = group[0]
        used_requests.add(selected)
        images = requests[selected]["images"]
        if isinstance(content, list):
            content.extend(deepcopy(images))
        else:
            text = _text(content)
            message["content"] = [
                *([{"type": "text", "text": text}] if text else []),
                *deepcopy(images),
            ]


def tool_call(call_id: str, name: str, arguments: dict) -> dict[str, Any]:
    return {"type": "toolCall", "id": call_id, "name": name, "arguments": arguments}


def tool_result(call_id: str, name: str, content: Any, is_error: bool) -> dict[str, Any]:
    return {
        "role": "toolResult",
        "toolCallId": call_id,
        "toolName": name,
        "content": content,
        "isError": is_error,
    }


def usage_number(value: Any) -> int:
    """Claude 和 Codex 按 Roller 规则读取数值，排除布尔值。"""
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def token_metric(input_tokens: int | float, output_tokens: int | float, cache_read: int | float,
                 cache_write: int | float, stop_reason: str) -> dict[str, Any]:
    """这里的 input 不含缓存。Codex 用另一套字段，单独处理。"""
    return {
        "prompt_tokens_len": int(input_tokens + cache_read + cache_write),
        "completion_tokens_len": int(output_tokens),
        "llm_infer_ms": None,
        "env_action_ms": None,
        "stop_reason": stop_reason,
        "cache_read_tokens": int(cache_read),
        "cache_write_tokens": int(cache_write),
    }


def actf_step(
    step_id: int, user: str | list, metric: dict, started_at: str, finished_at: str | None, *,
    content: str = "", reasoning: str = "", calls: list | None = None, observations: list | None = None,
) -> dict[str, Any]:
    """各协议先确定分步边界，再按 Roller 的字段顺序组装。Pi 的字段和顺序单独保留。"""
    calls = calls if calls is not None else []
    return {
        "step_id": step_id,
        "assistant_content": {"content": content, "reasoning_content": reasoning, "tool_calls": calls},
        "metric": metric,
        "user_content": user,
        "tools": deepcopy(calls),
        "observation": observations if observations is not None else [],
        "started_at": started_at,
        "finished_at": finished_at,
    }


def actf_record(
    system_prompt: str, tools: list | None, steps: list, first_time: str | None, last_time: str | None, **tool_fields,
) -> dict[str, Any]:
    """有步骤时取步骤起止时间，否则回退到会话时间。Codex 的工具快照紧跟 tools。"""
    return {
        "schema_version": "ACTF_v1.0",
        "system_prompt": system_prompt,
        "tools": deepcopy(tools),
        **tool_fields,
        "steps": steps,
        "started_at": steps[0]["started_at"] if steps else first_time or "",
        "finished_at": steps[-1]["finished_at"] if steps else last_time or first_time or "",
    }


def _assistant_parts(
    content: Any, separator: str = "\n"
) -> tuple[str, str, list[dict[str, Any]]]:
    """Visible text, reasoning and tool calls of one assistant message.

    ``separator`` joins the text blocks and, separately, the reasoning blocks.
    """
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
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type == "text" and isinstance(block.get("text"), str):
            visible.append(block["text"])
        elif block_type in {"thinking", "reasoning"}:
            value = block.get("thinking", block.get("text", block.get("reasoning", "")))
            if isinstance(value, str):
                reasoning.append(value)
        elif block_type in {"toolCall", "tool_call"}:
            arguments = block.get("arguments", {})
            if not isinstance(arguments, dict):
                arguments = {"value": arguments}
            calls.append(tool_call(str(block.get("id", "")), str(block.get("name", "")), deepcopy(arguments)))
    return separator.join(visible), separator.join(reasoning), calls


def _observation(
    message: dict[str, Any], tool_call_namespace: str | None = None
) -> dict[str, Any]:
    content = message.get("content", [])
    if not isinstance(content, list):
        content = [{"type": "text", "text": _text(content)}]
    row = tool_result(
        _tool_call_id(message.get("toolCallId", ""), tool_call_namespace),
        str(message.get("toolName", "")), deepcopy(content), bool(message.get("isError")),
    )
    if message.get("timestamp") is not None:
        row["timestamp"] = message["timestamp"]
    if "details" in message:
        row["details"] = deepcopy(message["details"])
    return row


def _tool_call_id(value: Any, namespace: str | None) -> str:
    identifier = str(value)
    return f"{namespace}:{identifier}" if namespace else identifier


def _message_event(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or raw.get("type") != "message":
        return None
    message = raw.get("message")
    return message if isinstance(message, dict) else None


def openclaw_events_to_actf(
    events: Iterable[dict[str, Any]],
    system_prompts: Iterable[str] | None = None,
    tools: list[Any] | None = None,
    wire_trace: Path | None = None,
) -> dict[str, Any]:
    """将已适配的消息合成步骤，系统提示词和工具定义只在轨迹顶层记录一次。"""

    rows = list(events)
    if wire_trace is not None:
        _attach_wire_images(rows, wire_trace)
    multiple_sessions = sum(row.get("type") == "session" for row in rows) > 1
    session_index = 0
    delivery_tracker = OpenClawDeliveryTracker()
    system_prompt = next(iter(system_prompts or ()), "")
    first_time = next(
        (ts for row in rows if (ts := actf_time(row.get("timestamp"), allow_millis=True))), None
    )
    pending_user: str | list[Any] = ""
    pending_user_attachments: list[dict[str, Any]] = []
    pending_user_time: str | None = None
    retry_after_empty_error = False
    steps: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    last_message_was_dropped_empty_attempt = False

    def finish_current(fallback: str | None = None) -> None:
        nonlocal current
        if current is None:
            return
        if not current.get("finished_at"):
            current["finished_at"] = fallback or current["started_at"]
        steps.append(current)
        current = None

    for row in rows:
        if row.get("type") == "session":
            session_index += 1
        delivery = delivery_tracker.observe(row) if isinstance(row, dict) else None
        message = _message_event(row)
        if message is None:
            continue
        last_message_was_dropped_empty_attempt = False
        role = message.get("role")
        message_time = actf_time(row.get("timestamp") or message.get("timestamp"), allow_millis=True)
        namespace = f"session-{session_index}" if multiple_sessions else None
        if role == "user":
            attachments = message.get("user_attachments")
            value = (
                message["content"]
                if attachments
                else user_content(message.get("content"))
            )
            if retry_after_empty_error and pending_user and value == pending_user:
                # 重试会再次记录同一条用户消息，原始轨迹保留，训练上下文只计一次。
                retry_after_empty_error = False
                continue
            retry_after_empty_error = False
            finish_current(message_time)
            pending_user = append_user_content(pending_user, value)
            if attachments:
                pending_user_attachments.extend(attachments)
            pending_user_time = pending_user_time or message_time
            continue
        if role == "assistant":
            if delivery is not None and delivery.skip_message:
                # CLI 重复投递不能改变实际回复的结束时间。
                continue
            content, reasoning, tool_calls = _assistant_parts(message.get("content"), block_separator(message))
            stop_reason = message.get("stopReason", message.get("stop_reason", ""))
            for call in tool_calls:
                call["id"] = _tool_call_id(call["id"], namespace)
            if not content.strip() and not reasoning.strip() and not tool_calls:
                # 空的失败尝试只留在原始轨迹里，最后一次失败仍影响会话结束时间。
                retry_after_empty_error = bool(message.get("errorMessage"))
                last_message_was_dropped_empty_attempt = stop_reason in {"aborted", "error", "length"}
                continue
            retry_after_empty_error = False
            finish_current(message_time)
            # CLI 有时只补充回复文本，不能重复累计已经结算的用量。
            parsed = None if delivery and delivery.skip_usage else OpenClawUsage.parse(message.get("usage"))
            counts = parsed.counts[:4] if parsed else (0, 0, 0, 0)
            started_at = (
                first_time or pending_user_time or message_time
                if not steps
                else pending_user_time or steps[-1]["finished_at"]
            )
            finished_at = None if tool_calls else message_time or started_at
            current = actf_step(
                len(steps) + 1, pending_user, token_metric(*counts, stop_reason), started_at or "", finished_at,
                content=content, reasoning=reasoning, calls=tool_calls,
            )
            if pending_user_attachments:
                current["extra"] = {"user_attachments": pending_user_attachments}
                pending_user_attachments = []
            pending_user = ""
            pending_user_time = None
            continue
        if role == "toolResult" and current is not None:
            current["observation"].append(_observation(message, namespace))
            current["finished_at"] = message_time or current.get("finished_at")

    last_time = next(
        (ts for row in reversed(rows) if (ts := actf_time(row.get("timestamp"), allow_millis=True))), None
    )
    finish_current(last_time)
    result = actf_record(system_prompt, tools, steps, first_time, last_time)
    if last_message_was_dropped_empty_attempt and last_time:
        result["finished_at"] = last_time
    return result
