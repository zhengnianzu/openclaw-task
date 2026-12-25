"""核对 Codex 逐轮工具定义并把 Responses 会话转换为 ACTF。"""

# 来源：Roller 0.8.0（Valen-Team/Roller），Apache-2.0（https://www.apache.org/licenses/LICENSE-2.0）。
# 本项目从 actf/codex、codex_tools 提取并调整，仅保留任务端转换所需逻辑。
from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from copy import deepcopy
from typing import Any

from .openclaw import (
    actf_record, actf_step, actf_time, append_user_content, tool_call, tool_result, usage_number, user_content,
)


def tool_snapshot(body: Mapping[str, Any]) -> dict[str, Any]:
    """Record only tool-related request fields, never message text or headers."""
    snapshot = {
        key: deepcopy(body[key])
        for key in ("tools", "tool_choice", "parallel_tool_calls")
        if key in body
    }
    items = body.get("input")
    snapshot["additional_tools"] = (
        [
            deepcopy(item)
            for item in items
            if isinstance(item, dict) and item.get("type") == "additional_tools"
        ]
        if isinstance(items, list)
        else []
    )
    snapshot["tool_search_outputs"] = (
        [
            deepcopy(item)
            for item in items
            if isinstance(item, dict) and item.get("type") == "tool_search_output"
        ]
        if isinstance(items, list)
        else []
    )
    return snapshot


def _tool_capture(requests: list[dict[str, Any]], expected: int) -> dict[str, Any]:
    """核对已完成的 Responses 请求与 token_count，拒绝把缺失快照标为完整。"""
    capture = {"source": "responses_request", "status": "missing", "requests": requests}
    if not requests:
        capture["error"] = (
            "Codex tool definitions were not captured; use --api-base and "
            "--wire-trace actf/full with HTTP transport"
        )
        return capture
    if len(requests) != expected:
        capture.update(
            status="invalid",
            error="Cannot read Codex tool capture: Codex tool capture is incomplete: missing completion record",
        )
        return capture
    snapshots = [r["snapshot"] for r in requests]
    if any(not isinstance(s.get("tools", []), list) for s in snapshots):
        capture.update(status="invalid", error="Responses tools must be a list")
    elif any(s.get("additional_tools") for s in snapshots):
        # Programmatic tools can contain a different schema language. Keep the
        # exact input items rather than pretending they are function schemas.
        capture.update(
            status="unsupported",
            error="Responses additional_tools items require a programmatic-tool "
            "SFT representation; exact items are retained in tools_capture.requests",
        )
    elif any(s.get("tool_search_outputs") for s in snapshots):
        capture.update(
            status="unsupported",
            error="Responses tool_search_output loads dynamic tool schemas; "
            "a static SFT tools list cannot preserve loading order. Exact "
            "definitions are retained in tools_capture.requests and call contexts",
        )
    elif any(
        s.get("tools", []) != snapshots[0].get("tools", []) for s in snapshots[1:]
    ):
        capture.update(
            status="changed",
            error="Codex tools changed across requests; a single SFT tools list "
            "cannot represent them faithfully",
        )
    else:
        capture["status"] = "captured"
    return capture


def tool_index(tools: Any) -> dict[tuple[str, str], str]:
    """Validate native definitions and index callable names; do not rewrite them."""
    if not isinstance(tools, list):
        raise ValueError("Responses tools must be a list")
    names: dict[tuple[str, str], str] = {}

    def visit(items: list[Any], namespace: str = "") -> None:
        for tool in items:
            if not isinstance(tool, dict) or not isinstance(tool.get("type"), str):
                raise ValueError("Responses tool definition must have a string type")
            kind = tool["type"]
            if kind == "namespace":
                name = tool.get("name")
                children = tool.get("tools")
                if (
                    namespace
                    or not isinstance(name, str)
                    or not name
                    or not isinstance(children, list)
                ):
                    raise ValueError("Invalid Responses tool namespace")
                visit(children, name)
                continue
            name = tool.get("name") if kind in {"function", "custom"} else kind
            if not isinstance(name, str) or not name:
                raise ValueError("Responses tool definition has no callable name")
            key = (namespace, name)
            if key in names:
                raise ValueError(f"Duplicate Responses tool: {key}")
            names[key] = kind

    visit(tools)
    return names


def _content_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return "" if value is None else str(value)
    parts: list[str] = []
    for block in value:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, Mapping):
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "".join(parts)


def _instruction_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        text = value.get("text")
        if isinstance(text, str):
            return text
    if isinstance(value, list):
        return "\n".join(part for item in value if (part := _instruction_text(item)))
    return ""


def _reasoning_text(payload: Mapping[str, Any]) -> str:
    content = payload.get("content")
    visible_parts: list[str] = []
    if isinstance(content, list):
        for item in content:
            if isinstance(item, str):
                visible_parts.append(item)
            elif isinstance(item, Mapping) and isinstance(item.get("text"), str):
                visible_parts.append(item["text"])
    if visible_parts:
        return "\n".join(part for part in visible_parts if part)

    summary = payload.get("summary")
    if not isinstance(summary, list):
        return ""
    parts: list[str] = []
    for item in summary:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, Mapping) and isinstance(item.get("text"), str):
            parts.append(item["text"])
    return "\n".join(part for part in parts if part)


def _arguments(payload: Mapping[str, Any]) -> tuple[dict[str, Any], Any]:
    raw = payload.get("arguments" if payload.get("type") == "function_call" else "input")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {"input": raw}, raw
    else:
        parsed = raw
    if isinstance(parsed, dict):
        return deepcopy(parsed), raw
    if parsed is None:
        return {}, raw
    return {"value": deepcopy(parsed)}, raw


_OUTPUT_TEXT_BLOCK_TYPES = frozenset({"text", "input_text", "output_text"})
_OUTPUT_IMAGE_BLOCK_TYPES = frozenset({"image", "input_image"})
_OUTPUT_UNSUPPORTED_BLOCK_TYPES = frozenset({"input_file", "input_audio"})


def _output_block_kind(value: Any) -> str | None:
    """Classify a declared output block without validating its fields.

    Field validation belongs to the ACTF-to-SFT converter, which can report
    malformed or unsupported media instead of silently turning a recognizable
    typed block into JSON text.
    """

    if not isinstance(value, Mapping):
        return None
    block_type = value.get("type")
    if block_type in _OUTPUT_TEXT_BLOCK_TYPES:
        return "text"
    if block_type in _OUTPUT_IMAGE_BLOCK_TYPES:
        return "image"
    if block_type in _OUTPUT_UNSUPPORTED_BLOCK_TYPES:
        return "unsupported"
    return None


def _is_output_content_block_list(value: Any) -> bool:
    # JSON 字符串里的空数组和原生内容块列表要分开处理。
    if not isinstance(value, list) or not value:
        return False
    # 有图片时保留各个块。未知字段由 SFT 校验处理，避免把图片降级成文本。
    block_kinds = [_output_block_kind(item) for item in value]
    return all(kind is not None for kind in block_kinds) or "image" in block_kinds


def _json_text_block(value: Any) -> dict[str, Any]:
    return {"type": "text", "text": json.dumps(value, ensure_ascii=False)}


def _normalize_output_block(value: Any) -> dict[str, Any]:
    """Normalize one member of a recognized content-block list."""

    if isinstance(value, str):
        return {"type": "text", "text": value}

    block_kind = _output_block_kind(value)
    if block_kind == "text":
        return {"type": "text", "text": deepcopy(value.get("text"))}
    if block_kind == "image":
        image = deepcopy(dict(value))
        image["type"] = "image"
        image_url = image.pop("image_url", None)
        if "data" not in image and image_url is not None:
            image["data"] = image_url
        return image
    if block_kind == "unsupported":
        # 保留不支持的音频和文件块，让 SFT 校验明确拒绝该样本。
        return deepcopy(dict(value))
    return _json_text_block(value)


def _output_content_blocks(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, str):
        return [{"type": "text", "text": value}]
    if isinstance(value, list):
        if not value:
            return []
        if not _is_output_content_block_list(value):
            return [_json_text_block(value)]
        return [_normalize_output_block(item) for item in value]
    if value is None:
        return [{"type": "text", "text": ""}]
    if isinstance(value, Mapping) and _output_block_kind(value) is not None:
        return [_normalize_output_block(value)]
    return [_json_text_block(value)]


def _output_content(value: Any) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """保留原始 JSON 数组的含义，同时识别 Codex 的 output/metadata 封装。"""
    decoded_from_json_string = False
    if isinstance(value, str):
        try:
            value = json.loads(value)
            decoded_from_json_string = True
        except json.JSONDecodeError:
            pass
    output, metadata = value, None
    if isinstance(value, Mapping):
        output = value.get("output", value)
        if output is None:
            output = json.dumps(value, ensure_ascii=False)
        if isinstance(value.get("metadata"), dict):
            metadata = value["metadata"]
    if (
        decoded_from_json_string
        and isinstance(output, list)
        and not _is_output_content_block_list(output)
    ):
        # 例如字符串 "[]" 仍是一段工具输出，不能丢成空列表。
        output = json.dumps(output, ensure_ascii=False)
    return _output_content_blocks(output), metadata


def _user_image_blocks(value: Any) -> list[dict[str, Any]] | None:
    """Text and image blocks of a user message that carries an image, else None."""

    if not isinstance(value, list):
        return None
    kinds = [_output_block_kind(item) for item in value]
    if "image" not in kinds:
        return None
    return [
        _normalize_output_block(item)
        for item, kind in zip(value, kinds)
        if kind in {"text", "image"}
    ]


def session_tools(events: Iterable[Mapping[str, Any]]) -> tuple[list[Any], str] | None:
    """只合并会话实际记录的工具，按首次出现的顺序保留每个工具的最后一版定义。"""
    versions: set[str] = set()
    merged: dict[str, dict[str, Any]] = {}
    children: dict[str, dict[str, Any]] = {}
    for event in events:
        payload = event.get("payload")
        if event.get("type") != "response_item" or not isinstance(payload, Mapping):
            continue
        if payload.get("type") != "additional_tools":
            continue
        versions.add(json.dumps(payload.get("tools"), sort_keys=True))
        for tool in payload.get("tools") or []:
            name = tool.get("name") or tool.get("type")
            merged[name] = tool
            if tool.get("type") == "namespace":
                group = children.setdefault(name, {})
                for child in tool.get("tools") or []:
                    group[child.get("name") or child.get("type")] = child
    if not versions:
        # 调用参数无法还原完整的工具定义，交给 _tool_capture 记录缺失。
        return None
    tools = []
    for name, tool in merged.items():
        if tool.get("type") != "namespace":
            tools.append(tool)
        elif name == "functions":
            tools.extend(children[name].values())
        else:
            tools.append({**tool, "tools": list(children[name].values())})
    return tools, "captured_merged" if len(versions) > 1 else "captured"


def convert_codex_trace(events: list[dict[str, Any]], requests: list[dict[str, Any]]) -> dict[str, Any]:
    """以 token_count 结束一轮。工具结果可能晚于该事件，最后按 call_id 回填。"""
    pending_user: str | list[Any] = ""
    pending_user_time: str | None = None
    pending_reasoning: list[str] = []
    # 用有序字典按首次出现的顺序去重系统指令。
    system_parts: dict[str, None] = {}
    groups: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    calls_by_id: dict[str, dict[str, Any]] = {}
    first_time: str | None = None
    last_time: str | None = None

    def add_system(value: Any) -> None:
        text = _instruction_text(value).strip()
        if text:
            system_parts[text] = None

    def group(timestamp: str | None = None) -> dict[str, Any]:
        nonlocal current, pending_user, pending_user_time, pending_reasoning
        if current is None:
            current = {
                "user_content": pending_user,
                "user_time": pending_user_time,
                "started_at": pending_user_time or timestamp or first_time or "",
                "finished_at": timestamp or pending_user_time or first_time or "",
                "content": [],
                "reasoning": pending_reasoning,
                "tool_calls": [],
                "metric": {},
            }
            pending_user = ""
            pending_user_time = None
            pending_reasoning = []
            groups.append(current)
        elif pending_reasoning:
            current["reasoning"].extend(pending_reasoning)
            pending_reasoning = []
        if timestamp:
            current["finished_at"] = timestamp
        return current

    def close_group(payload: Mapping[str, Any], timestamp: str | None) -> None:
        nonlocal current
        if current is None:
            return
        info = payload.get("info")
        last_usage = info.get("last_token_usage") if isinstance(info, Mapping) else None
        if isinstance(last_usage, Mapping):
            current["metric"] = {
                "prompt_tokens_len": usage_number(last_usage.get("input_tokens")),
                "completion_tokens_len": usage_number(last_usage.get("output_tokens")),
                "reasoning_tokens_len": usage_number(last_usage.get("reasoning_output_tokens")),
                "cache_read_tokens_len": usage_number(last_usage.get("cached_input_tokens")),
                "cache_write_tokens_len": usage_number(last_usage.get("cache_write_input_tokens")),
            }
        if timestamp:
            current["finished_at"] = timestamp
        current = None

    for event in events:
        timestamp = actf_time(event.get("timestamp"))
        first_time = first_time or timestamp
        last_time = timestamp or last_time
        event_type = event.get("type")
        payload = event.get("payload")
        if not isinstance(payload, Mapping):
            payload = {}

        if event_type == "session_meta":
            add_system(payload.get("base_instructions"))
            add_system(payload.get("instructions"))
            continue

        if event_type == "event_msg":
            payload_type = payload.get("type")
            if payload_type == "token_count":
                close_group(payload, timestamp)
            elif payload_type == "web_search_end":
                call_id = payload.get("call_id")
                if isinstance(call_id, str) and call_id:
                    action = payload.get("action")
                    arguments: dict[str, Any] = {}
                    if isinstance(payload.get("query"), str):
                        arguments["query"] = payload["query"]
                    if action is not None:
                        arguments["action"] = deepcopy(action)
                    record = {
                        "call": tool_call(call_id, "web_search", arguments),
                        "output": _output_content_blocks(json.dumps(payload.get("results", []), ensure_ascii=False)),
                        "output_time": timestamp,
                    }
                    group(timestamp)["tool_calls"].append(record)
                    calls_by_id[call_id] = record
            continue

        if event_type == "compacted":
            # 压缩前的摘要回复不属于任务步骤，移除后还原等待回复的用户输入。
            summary = payload.get("message")
            last = groups[-1] if groups else None
            if (
                isinstance(summary, str)
                and last is not None
                and not last["tool_calls"]
                and last["content"]
                and summary.endswith(last["content"][-1])
            ):
                groups.pop()
                current = None
                if last["user_content"]:
                    pending_user, pending_user_time = (
                        last["user_content"],
                        last["user_time"],
                    )
            pending_reasoning = []
            continue

        if event_type != "response_item":
            continue

        payload_type = payload.get("type")
        if payload_type == "reasoning":
            reasoning = _reasoning_text(payload)
            if reasoning:
                pending_reasoning.append(reasoning)
            continue

        if payload_type == "message":
            role = payload.get("role")
            content = _content_text(payload.get("content"))
            if role in {"developer", "system"}:
                add_system(content)
            elif role == "user" and content:
                image_blocks = _user_image_blocks(payload.get("content"))
                value = user_content(image_blocks) if image_blocks is not None else content
                pending_user = append_user_content(pending_user, value)
                pending_user_time = pending_user_time or timestamp
            elif role == "assistant":
                target = group(timestamp)
                if content:
                    target["content"].append(content)
            continue

        if payload_type in {"function_call", "custom_tool_call"}:
            call_id = payload.get("call_id")
            name = payload.get("name")
            if not isinstance(call_id, str) or not call_id:
                continue
            if not isinstance(name, str) or not name:
                name = "unknown_tool"
            arguments, raw_arguments = _arguments(payload)
            call = tool_call(call_id, name, arguments)
            if payload.get("namespace"):
                call["namespace"] = payload["namespace"]
            if payload_type == "custom_tool_call":
                call.update(native_type=payload_type, input=raw_arguments)
            # 模型请求结束后工具仍可返回。保留同一条记录的引用，避免重复构造调用。
            record = {"call": call}
            group(timestamp)["tool_calls"].append(record)
            calls_by_id[call_id] = record
            continue

        if payload_type in {"function_call_output", "custom_tool_call_output"}:
            call_id = payload.get("call_id")
            record = calls_by_id.get(call_id) if isinstance(call_id, str) else None
            if record is None:
                continue
            output, metadata = _output_content(payload.get("output"))
            exit_code = metadata.get("exit_code") if metadata else None
            record.update(output=output, output_time=timestamp, is_error=type(exit_code) is int and exit_code != 0)

    if current is not None:
        current["finished_at"] = last_time or current["finished_at"]

    saved = session_tools(events) if not requests else None
    if saved is not None:
        tools, status = saved
        capture = {"source": "session", "status": status}
    else:
        # 压缩时会重复发送累计 token_count。摘要和空计数都不对应任务回复。
        expected = len(groups) if any(e["type"] == "compacted" for e in events) else sum(
            e["type"] == "event_msg" and e["payload"].get("type") == "token_count" for e in events
        )
        capture = _tool_capture(requests, expected)
        tools = requests[0]["snapshot"].get("tools", []) if capture["status"] == "captured" else None
    steps: list[dict[str, Any]] = []
    for raw_group in groups:
        calls: list[dict[str, Any]] = []
        observations: list[dict[str, Any]] = []
        for record in raw_group["tool_calls"]:
            call = record["call"]
            calls.append(call)
            content = record.get("output")
            if content is None:
                # 未返回的工具只写 Roller 的固定错误标记，不生成执行结果。
                content = [{"type": "text", "text": "[Codex trace ended before this tool returned]"}]
                is_error = True
            else:
                is_error = record.get("is_error", False)
            observation = tool_result(call["id"], call["name"], content, is_error)
            if record.get("output_time"):
                observation["timestamp"] = record["output_time"]
            observations.append(observation)
        reasoning = "\n\n".join(
            item for item in raw_group["reasoning"] if isinstance(item, str) and item
        )
        metric = {
            "prompt_tokens_len": 0,
            "completion_tokens_len": 0,
            "llm_infer_ms": None,
            "env_action_ms": None,
            "stop_reason": "tool_use" if calls else "stop",
            **raw_group["metric"],
        }
        steps.append(actf_step(
            len(steps) + 1, raw_group["user_content"], metric, raw_group["started_at"], raw_group["finished_at"],
            content="\n\n".join(raw_group["content"]), reasoning=reasoning, calls=calls, observations=observations,
        ))

    return actf_record(
        "\n\n".join(system_parts), tools, steps, first_time, last_time,
        tools_format="responses", tools_capture=capture,
    )
