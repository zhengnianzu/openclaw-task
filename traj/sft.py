"""把 ACTF 转换成普通 SFT 训练样本，校验角色顺序、图像、工具定义及调用配对。"""

# 来源：Roller 0.8.0（Valen-Team/Roller），Apache-2.0（https://www.apache.org/licenses/LICENSE-2.0）。
# 本项目从 sft 提取并调整，仅保留任务端转换所需逻辑。
from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from .codex import tool_index


class SFTConversionError(ValueError):
    """Raised when an ACTF trajectory cannot form a valid SFT conversation."""


class SFTUnsupportedContentError(SFTConversionError):
    """Raised when valid ACTF content cannot be represented without data loss."""


# 纯文本通常写成字符串。图片只接受可校验的内联数据，和文字一起按原顺序输出。
_IMAGE_MEDIA_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})


def _string(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise SFTConversionError(f"{field} must be a string")
    return value


def _normalize_tools(value: Any) -> list[dict[str, Any]]:
    # 没采集到定义且没有调用时允许空列表。有调用时仍要逐一核对工具名。
    if value is None:
        return []
    if not isinstance(value, list):
        raise SFTConversionError("tools must be a list or null")

    tools: list[dict[str, Any]] = []
    names: set[str] = set()
    for index, tool in enumerate(value):
        if not isinstance(tool, dict) or tool.get("type") != "function":
            raise SFTConversionError(f"tools[{index}] must be a function tool")
        function = tool.get("function")
        if function is None:
            # 有些请求把函数名和参数平铺在工具上，统一为 Chat 的 function 结构。
            function = {key: item for key, item in tool.items() if key != "type"}
        elif not isinstance(function, dict):
            raise SFTConversionError(f"tools[{index}].function must be an object")
        name = function.get("name")
        if not isinstance(name, str) or not name:
            raise SFTConversionError(f"tools[{index}].function.name must be non-empty")
        if name in names:
            raise SFTConversionError(f"duplicate tool name: {name}")
        names.add(name)
        tools.append({"type": "function", "function": deepcopy(function)})
    return tools


def _arguments_json(value: Any, field: str) -> str:
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise SFTConversionError(f"{field} must contain valid JSON") from exc
    else:
        parsed = value
    if not isinstance(parsed, dict):
        raise SFTConversionError(f"{field} must encode a JSON object")
    try:
        return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise SFTConversionError(f"{field} is not JSON-serializable") from exc


def _normalize_tool_call(call: Any, field: str) -> dict[str, Any]:
    if not isinstance(call, dict):
        raise SFTConversionError(f"{field} must be an object")
    call_id = call.get("id")
    if not isinstance(call_id, str) or not call_id:
        raise SFTConversionError(f"{field}.id must be non-empty")

    function = call.get("function")
    if not isinstance(function, dict):
        function = call
    name = function.get("name")
    arguments = function.get("arguments", {})
    if not isinstance(name, str) or not name:
        raise SFTConversionError(f"{field} tool name must be non-empty")
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": _arguments_json(arguments, f"{field}.arguments"),
        },
    }


def _responses_tool_call(call: Any, field: str) -> dict[str, Any]:
    if isinstance(call, dict) and call.get("native_type") == "custom_tool_call":
        call_id = call.get("id")
        name = call.get("name")
        value = call.get("input")
        if not all(isinstance(x, str) and x for x in (call_id, name)) or not isinstance(
            value, str
        ):
            raise SFTConversionError(f"{field} has invalid custom tool input")
        result = {
            "id": call_id,
            "type": "custom",
            "custom": {"name": name, "input": value},
        }
    else:
        result = _normalize_tool_call(call, field)
    if isinstance(call, dict) and "namespace" in call:
        namespace = call["namespace"]
        if not isinstance(namespace, str) or not namespace:
            raise SFTConversionError(f"{field}.namespace must be a non-empty string")
        result[result["type"]]["namespace"] = namespace
    return result


def _image_media_type(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise SFTConversionError(f"{field} must be a string")
    media_type = value.strip().lower()
    if media_type not in _IMAGE_MEDIA_TYPES:
        supported = ", ".join(sorted(_IMAGE_MEDIA_TYPES))
        raise SFTConversionError(f"{field} must be one of {supported}; got {value!r}")
    return media_type


def _image_data_uri(block: Any, field: str) -> str:
    """按来源解析图片并统一成 base64 数据 URI。禁止从路径或网址补取内容。"""
    if not isinstance(block, dict):
        raise SFTConversionError(f"{field} must be an object")
    source = block.get("source")
    if isinstance(source, dict):
        if source.get("type") != "base64":
            raise SFTConversionError(f"{field}.source.type must be 'base64'")
        media_type = _image_media_type(
            source.get("media_type"), f"{field}.source.media_type"
        )
        payload = source.get("data")
    elif isinstance(block.get("data"), str):
        payload = block["data"]
        if payload.startswith("data:"):
            header, separator, encoded = payload.partition(",")
            if not separator or not header.endswith(";base64"):
                raise SFTConversionError(f"{field}.data must be a base64 data URI")
            media_type = _image_media_type(header[5:-7], f"{field}.data media type")
            payload = encoded
        else:
            media_type = _image_media_type(
                block.get("mimeType", block.get("mime_type")), f"{field}.mimeType"
            )
    else:
        raise SFTConversionError(
            f"{field} must carry base64 image bytes in source.data or data"
        )
    if not isinstance(payload, str) or not payload:
        raise SFTConversionError(f"{field} image data must be non-empty base64")
    try:
        decoded = base64.b64decode(payload, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise SFTConversionError(f"{field} image data is not valid base64") from exc
    # Decoding accepts some redundant padding; never persist it verbatim.
    canonical = base64.b64encode(decoded).decode("ascii")
    return f"data:{media_type};base64,{canonical}"


def _message_content(
    value: Any, field: str, *, preserve_text_parts: bool = False
) -> str | list[dict[str, Any]]:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        raise SFTConversionError(f"{field} must be a string or content-block list")

    parts: list[dict[str, Any]] = []
    has_image = False
    for index, block in enumerate(value):
        block_field = f"{field}[{index}]"
        if isinstance(block, str):
            parts.append({"type": "text", "text": block})
            continue
        if not isinstance(block, dict):
            raise SFTUnsupportedContentError(
                f"{block_field} is non-text; SFT export would lose data"
            )
        if block.get("type") == "text":
            text = block.get("text")
            parts.append({"type": "text", "text": _string(text, f"{block_field}.text")})
        elif block.get("type") in ("image", "image_url"):
            if block["type"] == "image_url":
                image = block.get("image_url")
                if not isinstance(image, dict):
                    raise SFTConversionError(f"{block_field}.image_url must be an object")
                block = {"data": image.get("url")}
            # 生成时完成类型、媒体格式和 Base64 校验，写入前无需再次解码。
            uri = _image_data_uri(block, block_field)
            parts.append({"type": "image_url", "image_url": {"url": uri}})
            has_image = True
        elif block.get("type") == "tool_reference":
            # 工具搜索结果通过引用声明新工具，需保留完整内容。
            parts.append(
                {"type": "text", "text": json.dumps(block, ensure_ascii=False)}
            )
        else:
            raise SFTUnsupportedContentError(
                f"{block_field} is non-text; SFT export would lose data"
            )
    if not has_image and not preserve_text_parts:
        return "\n".join(part["text"] for part in parts)
    return parts


def actf_to_sft(trajectory: Mapping[str, Any]) -> dict[str, Any]:
    """逐步校验并生成普通 SFT。每条输出只包含 messages 和 tools。"""

    if trajectory.get("sft_unavailable_reason"):
        raise SFTConversionError(str(trajectory["sft_unavailable_reason"]))
    system_prompt = _string(trajectory.get("system_prompt", ""), "system_prompt")
    responses_tools = trajectory.get("tools_format") == "responses"
    native_names: dict[tuple[str, str], str] = {}
    if responses_tools:
        capture = trajectory.get("tools_capture", {})
        if not isinstance(capture, Mapping):
            raise SFTConversionError("Codex tools_capture must be an object")
        # 仅允许真实请求快照或会话中明确声明的工具，不从调用参数推断定义。
        if capture.get("status") != "captured" and not (
            capture.get("source") == "session" and capture.get("status") == "captured_merged"
        ):
            raise SFTConversionError(
                capture.get("error")
                or "Codex tools were not captured; schema inference is disabled"
            )
        tools = deepcopy(trajectory.get("tools"))
        try:
            native_names = tool_index(tools)
        except ValueError as exc:
            raise SFTConversionError(str(exc)) from exc
        normalize_call = _responses_tool_call
    else:
        tools = _normalize_tools(trajectory.get("tools"))
        tool_names = {tool["function"]["name"] for tool in tools}
        normalize_call = _normalize_tool_call

    steps = trajectory.get("steps")
    if not isinstance(steps, list):
        raise SFTConversionError("steps must be a list")

    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    seen_call_ids: set[str] = set()
    has_user = False

    for step_index, step in enumerate(steps):
        prefix = f"steps[{step_index}]"
        if not isinstance(step, dict):
            raise SFTConversionError(f"{prefix} must be an object")

        extra = step.get("extra")
        if isinstance(extra, Mapping):
            if extra.get("is_sidechain"):
                raise SFTConversionError("mixed subagent steps cannot be exported as one assistant")
            if extra.get("model") == "<synthetic>":
                raise SFTConversionError("synthetic assistant is not a model output")
        user_content = _message_content(
            step.get("user_content", ""),
            f"{prefix}.user_content",
            preserve_text_parts=isinstance(extra, Mapping)
            and bool(extra.get("user_attachments")),
        )
        if user_content:
            messages.append({"role": "user", "content": user_content})
            has_user = True

        assistant = step.get("assistant_content")
        if not isinstance(assistant, dict):
            raise SFTConversionError(f"{prefix}.assistant_content must be an object")
        reasoning = _string(
            assistant.get("reasoning_content", ""),
            f"{prefix}.assistant_content.reasoning_content",
        )
        content = _string(
            assistant.get("content", ""), f"{prefix}.assistant_content.content"
        )
        raw_calls = assistant.get("tool_calls", [])
        if not isinstance(raw_calls, list):
            raise SFTConversionError(
                f"{prefix}.assistant_content.tool_calls must be a list"
            )
        calls = [
            normalize_call(call, f"{prefix}.assistant_content.tool_calls[{index}]")
            for index, call in enumerate(raw_calls)
        ]
        if not reasoning and not content and not calls:
            raise SFTConversionError(f"{prefix} contains an empty assistant message")

        call_names: dict[str, str] = {}
        for call in calls:
            call_id = call["id"]
            details = call[call["type"]]
            name = details["name"]
            if call_id in seen_call_ids:
                raise SFTConversionError(f"duplicate tool call id: {call_id}")
            if responses_tools:
                key = (details.get("namespace", ""), name)
                if key not in native_names and not key[0] and "." in name:
                    namespace, leaf = name.rsplit(".", 1)
                    key = (namespace, leaf)
                if key not in native_names:
                    raise SFTConversionError(
                        f"tool call references missing captured schema: {name}"
                    )
                kind = native_names[key]
                if (kind == "custom") != (call["type"] == "custom"):
                    raise SFTConversionError(
                        f"tool call type differs from captured schema: {name}"
                    )
            elif name not in tool_names:
                raise SFTConversionError(f"tool call references missing schema: {name}")
            seen_call_ids.add(call_id)
            call_names[call_id] = name

        observations = step.get("observation", [])
        if not isinstance(observations, list):
            raise SFTConversionError(f"{prefix}.observation must be a list")
        results_by_id: dict[str, tuple[dict[str, Any], str]] = {}
        for observation_index, observation in enumerate(observations):
            field = f"{prefix}.observation[{observation_index}]"
            if not isinstance(observation, dict):
                raise SFTConversionError(f"{field} must be an object")
            call_id = observation.get("toolCallId", observation.get("tool_call_id"))
            if not isinstance(call_id, str) or not call_id:
                raise SFTConversionError(f"{field}.toolCallId must be non-empty")
            if call_id in results_by_id:
                raise SFTConversionError(f"duplicate tool result for call id: {call_id}")
            if call_id not in call_names:
                raise SFTConversionError(f"tool result has no matching call: {call_id}")
            observed_name = observation.get("toolName")
            if (
                isinstance(observed_name, str)
                and observed_name
                and observed_name != call_names[call_id]
            ):
                raise SFTConversionError(
                    f"tool result name {observed_name} does not match call {call_names[call_id]}"
                )
            results_by_id[call_id] = (observation, field)
        missing = call_names.keys() - results_by_id.keys()
        if missing:
            raise SFTConversionError(f"tool calls missing results: {', '.join(sorted(missing))}")

        messages.append({
            "role": "assistant",
            "reasoning_content": reasoning,
            "content": content,
            "tool_calls": calls,
        })
        # 并行工具可能乱序返回，按调用 ID 配对，再按模型发起调用的顺序写入。
        for call_id in call_names:
            observation, field = results_by_id[call_id]
            messages.append({
                "role": "tool",
                "tool_call_id": call_id,
                "content": _message_content(observation.get("content", []), f"{field}.content"),
            })

    if not has_user:
        raise SFTConversionError("trajectory contains no user message")
    return {"messages": messages, "tools": tools}
