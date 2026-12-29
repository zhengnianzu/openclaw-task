"""从 ACTF 生成普通 SFT，从逐次核实的模型请求生成带训练起点的分段 SFT。"""

# 来源：Roller 0.8.0（Valen-Team/Roller），Apache-2.0（https://www.apache.org/licenses/LICENSE-2.0）。
# 本项目从 sft 提取并调整，仅保留任务端转换所需逻辑。
from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from .codex import _content_text, _normalize_output_block, _reasoning_text, tool_index

INCOMPLETE_STOPS = {"length", "max_tokens", "error", "aborted"}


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
    value: Any, field: str, *, preserve_text_parts: bool = False, separator: str = "\n"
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
        return separator.join(part["text"] for part in parts)
    return parts


def _captured_messages(messages, anthropic):
    """按 Roller compaction_parsers 还原请求。历史消息必须取自当次请求，不能从 ACTF 倒推。"""
    for message in messages:
        role, value = message["role"], message.get("content")
        if role not in {"system", "developer", "user", "assistant", "tool"}:
            raise SFTConversionError(f"无法转换消息角色 {role}")
        if role == "assistant":
            reasoning = message.get("reasoning_content") or ""
            tools = message.get("tool_calls") or []
            if anthropic and isinstance(value, list):
                if any(b["type"] not in {"text", "thinking", "tool_use"} for b in value):
                    raise SFTConversionError("无法无损转换 Anthropic 助手消息")
                tools = [{"id": b["id"], "name": b["name"], "arguments": b["input"]}
                         for b in value if b["type"] == "tool_use"]
                reasoning = "\n\n".join(b["thinking"] for b in value if b["type"] == "thinking")
                value = "\n\n".join(b["text"] for b in value if b["type"] == "text")
            elif isinstance(value, list):
                value = "".join(b["text"] for b in value)
            yield {"role": role, "reasoning_content": _string(reasoning, "reasoning_content"),
                   "content": _string("" if value is None else value, "content"),
                   "tool_calls": [_normalize_tool_call(c, "tool_calls") for c in tools]}
        elif anthropic and role == "user" and isinstance(value, list):
            # Anthropic 把工具结果嵌在 user 内。按 Roller 默认布局将返回的图片放在紧随其后的 user 中。
            parts = []
            for block in value:
                if block["type"] != "tool_result":
                    parts.append(block)
                    continue
                if parts:
                    yield {"role": "user", "content": _message_content(parts, role, separator="")}
                    parts = []
                content = _message_content(block.get("content", ""), "tool", separator="")
                images = []
                if isinstance(content, list):
                    images = [p for p in content if p["type"] == "image_url"]
                    content = "".join(p["text"] for p in content if p["type"] == "text")
                yield {"role": "tool", "tool_call_id": block["tool_use_id"], "content": content}
                if images:
                    yield {"role": "user", "content": images}
            if parts:
                yield {"role": "user", "content": _message_content(parts, role, separator="")}
        else:
            sep = "" if anthropic or role in {"system", "developer"} else "\n"
            result = {"role": role, "content": _message_content(value, role, separator=sep)}
            if role == "tool":
                result["tool_call_id"] = message["tool_call_id"]
            yield result


def _responses_messages(items, instructions=""):
    """Responses 把思考、文本、工具调用拆成多个 item。按一次回复合并，保留请求重放的摘要。"""
    system = [instructions.strip()] if instructions else []
    messages = []
    for item in items:
        kind, role = item["type"], item.get("role")
        if kind == "message" and role in {"developer", "system"}:
            system.append(_content_text(item["content"]).strip())
        elif kind in {"function_call_output", "custom_tool_call_output"} or role == "user":
            value = item["content"] if role == "user" else item["output"]
            if isinstance(value, list):
                value = [_normalize_output_block(block) for block in value]
            msg = {"role": "user" if role == "user" else "tool", "content": _message_content(value, kind, separator="")}
            if msg["role"] == "tool":
                msg["tool_call_id"] = item["call_id"]
            messages.append(msg)
        elif kind in {"reasoning", "function_call", "custom_tool_call"} or role == "assistant":
            if not messages or messages[-1]["role"] != "assistant":
                messages.append(dict(role="assistant", content="", reasoning_content="", tool_calls=[]))
            msg = messages[-1]
            if kind in {"function_call", "custom_tool_call"}:
                call = dict(item, id=item["call_id"], native_type=kind)
                msg["tool_calls"].append(_responses_tool_call(call, kind))
            else:
                field = "reasoning_content" if kind == "reasoning" else "content"
                text = _reasoning_text(item) if kind == "reasoning" else _content_text(item["content"])
                msg[field] = "\n\n".join(filter(None, (msg[field], text)))
        else:
            raise SFTConversionError(f"无法无损转换 Responses 的 {kind}")
    if system:
        messages.insert(0, {"role": "system", "content": "\n\n".join(system)})
    return messages


def _same_calls(sent, recorded):
    # Harness 重放时可能重写 ID、补默认参数。模型实际发出的每个参数都必须保留。
    if len(sent) != len(recorded):
        return False
    for a, b in zip(sent, recorded):
        if "custom" in a or "custom" in b:
            if a != b:
                return False
            continue
        left, right = a["function"], b.get("function", b)
        if left["name"] != right["name"] or left.get("namespace") != right.get("namespace"):
            return False
        args = json.loads(_arguments_json(right.get("arguments", {}), "arguments"))
        if any(k not in args or args[k] != v for k, v in json.loads(left["arguments"]).items()):
            return False
    return True


def _window_break(previous, prompt, tools):
    """仅当新请求完整重放上个窗口，且新增部分没有其他助手回复，才合并训练目标。"""
    if tools != previous["tools"]:
        return {"reason": "tools_changed"}
    for i, old in enumerate(previous["messages"]):
        difference = "missing"
        if i < len(prompt):
            new = prompt[i]
            if old == new:
                continue
            if old["content"] != new["content"]:
                images = [[p for p in v if p["type"] == "image_url"] if isinstance(v, list) else []
                          for v in (old["content"], new["content"])]
                difference = "image" if images[0] != images[1] else "text"
            else:
                a, b = old.get("tool_calls", []), new.get("tool_calls", [])
                if (old["role"] == new["role"] and old.get("reasoning_content") == new.get("reasoning_content")
                        and _same_calls(a, b)):
                    continue
                # Roller 的诊断按原始参数字符串比较，仅忽略重放时可能变化的工具 ID。
                if [c[c["type"]] for c in a] != [c[c["type"]] for c in b]:
                    difference = "tool_calls"
                elif old.get("reasoning_content") != new.get("reasoning_content"):
                    difference = "reasoning"
                else:
                    difference = "other"
        return {"reason": "message_differs", "message_index": i, "role": old["role"], "difference": difference}
    for i in range(len(previous["messages"]), len(prompt)):
        if prompt[i]["role"] == "assistant":
            return {"reason": "assistant_beyond_prefix", "message_index": i}


def _check_reply(step, index):
    # 后续重试成功也不能把中途截断的回复当作训练目标。原始事件和 ACTF 仍完整保留。
    reason = (step.get("metric") or {}).get("stop_reason")
    if reason in INCOMPLETE_STOPS:
        raise SFTConversionError(f"第 {index + 1} 步回复未正常结束（{reason}）")


def _storage_mask(raw, saved):
    """OpenClaw 存储脱敏只替换字符串片段，键和未遮盖的内容必须一致。"""
    if raw == saved:
        return True
    if isinstance(raw, dict) and isinstance(saved, dict):
        return raw.keys() == saved.keys() and all(_storage_mask(raw[k], v) for k, v in saved.items())
    if not isinstance(raw, str) or not isinstance(saved, str) or len(saved) > len(raw):
        return False
    parts = re.split(r"\*\*\*|…", saved)
    if len(parts) == 1 or not raw.startswith(parts[0]) or not raw.endswith(parts[-1]):
        return False
    pos = len(parts[0])
    for part in parts[1:-1]:
        at = raw.find(part, pos + 1)
        if at < 0:
            return False
        pos = at + len(part)
    return pos < len(raw) - len(parts[-1])


def build_segments(steps, calls, *, jiuwen=False, openclaw=False):
    """逐次核对主会话响应。全部步骤匹配后才允许写文件，避免把半条轨迹交给训练。"""
    windows, masked = [], {}
    seen = set()
    for i, (call_id, request, reply, anthropic, boundary) in enumerate(calls):
        if i >= len(steps) or not call_id or call_id in seen:
            raise SFTConversionError("主会话代理请求缺少唯一标识或数量不符")
        seen.add(call_id)
        _check_reply(steps[i], i)
        expected = steps[i]["assistant_content"]
        tools = request.get("tools", [])
        if "input" in request and isinstance(reply, list):
            prompt = _responses_messages(request["input"], request.get("instructions"))
            target, = _responses_messages(reply)
            recorded = [_responses_tool_call(c, "tool_calls") for c in expected.get("tool_calls", [])]
            same_calls = target.get("tool_calls") == recorded
            if recorded and not tools:
                raise SFTConversionError(f"第 {i + 1} 步 Codex 缺少工具定义")
        else:
            target, = _captured_messages([reply], anthropic)
            sent, recorded = target["tool_calls"], expected.get("tool_calls", [])
            if openclaw:
                if target["content"] == expected["content"] + "\n\n[[reply_to_current]]":
                    target["content"] = expected["content"]
                for call, native in zip(sent, recorded):
                    cid = call["id"].replace("_", "")
                    fn, args = call["function"], native["arguments"]
                    if cid == native["id"].replace("_", "") and fn["name"] == native["name"]:
                        raw = json.loads(fn["arguments"])
                        if raw != args and _storage_mask(raw, args):
                            fn["arguments"] = _arguments_json(args, "arguments")
                            masked[cid] = fn["name"], raw, fn["arguments"]
            same_calls = _same_calls(sent, recorded)
            messages = request["messages"]
            if anthropic:
                if request.get("system"):
                    messages = [{"role": "system", "content": request["system"]}, *messages]
                tools = [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
                          "parameters": t.get("input_schema", {})}} for t in tools]
            prompt = list(_captured_messages(messages, anthropic))
            # 后续请求重放的是未脱敏参数，不能让它覆盖已核对的脱敏版本。
            if masked:
                for msg in prompt:
                    for call in msg.get("tool_calls", ()):
                        saved = masked.get(call["id"].replace("_", ""))
                        if saved:
                            name, raw, safe = saved
                            fn = call["function"]
                            if fn["name"] != name or json.loads(fn["arguments"]) not in (raw, json.loads(safe)):
                                raise SFTConversionError("脱敏工具重放参数不匹配")
                            fn["arguments"] = safe
        if target["role"] != "assistant" or target["content"] != expected["content"] or not same_calls:
            raise SFTConversionError(f"第 {i + 1} 步与代理响应不一致")
        target["reasoning_content"] = expected.get("reasoning_content", target["reasoning_content"])
        if not prompt or not isinstance(tools, list):
            raise SFTConversionError("分段缺少真实输入或工具定义格式异常")
        previous = windows[-1][1] if windows and not boundary else None
        change = _window_break(previous, prompt, tools) if previous else None
        if jiuwen and change:
            # 只在合并成功时使用对齐后的副本，切段仍保留当次请求的真实历史。
            aligned = prompt.copy()
            pos = previous["target_start_index"] - 1
            old = previous["messages"][pos]
            text = prompt[-1]["content"]
            moved = (pos < len(prompt) - 1 and prompt[pos]["role"] == "assistant"
                     and old["role"] == prompt[-1]["role"] == "user"
                     and all(isinstance(s, str) and s.startswith("<system-reminder>")
                             and s.rstrip().endswith("</system-reminder>") for s in (old["content"], text)))
            if moved:
                aligned.insert(pos, aligned.pop())
                # 仅张数变化时，合并窗口不再声明某一轮的具体张数。
                if text != old["content"]:
                    count = r"(?m)^- 本次请求附带图片：\d+ 张(?=，已作为图像内容直接提供，可直接查看像素作答。$)"
                    neutral = re.sub(count, "- 本次请求附带图片", text)
                    if neutral == re.sub(count, "- 本次请求附带图片", old["content"]):
                        previous = dict(previous, messages=previous["messages"].copy())
                        previous["messages"][pos] = aligned[pos] = dict(old, content=neutral)
            # 仅当同一调用的重放参数只少了 call_goal 时，保留本段内模型原始输出。
            for j in range(pos + 1, min(len(previous["messages"]), len(aligned))):
                before = previous["messages"][j].get("tool_calls", [])
                after = aligned[j].get("tool_calls", [])
                if before == after:
                    continue
                after = after.copy()
                for k, (a, b) in enumerate(zip(before, after)):
                    if a == b or a["id"] != b["id"] or a["function"]["name"] != b["function"]["name"]:
                        continue
                    args = json.loads(a["function"]["arguments"])
                    if not isinstance(args.pop("call_goal", None), str):
                        continue
                    replay = json.loads(b["function"]["arguments"])
                    if json.dumps(args, sort_keys=True) == json.dumps(replay, sort_keys=True):
                        after[k] = a
                aligned[j] = dict(aligned[j], tool_calls=after)
            change = _window_break(previous, aligned, tools)
            if not change:
                prompt = aligned
            elif moved and (at := change.get("message_index")) is not None and at >= pos:
                change["next_message_index"] = len(prompt) - 1 if at == pos else at - 1
        if not windows or boundary or change:
            meta = {"path": f"sft_segments/{len(windows)+1:04d}.json", "window_index": len(windows),
                    "boundary_source": "native_boundary" if boundary else "observed_context_change" if change else "initial",
                    "boundary_event_id": boundary, "first_call_id": call_id}
            if change:
                meta["window_break"] = change
            windows.append((meta, {"messages": [], "tools": tools, "target_start_index": len(prompt)}))
        # 合并时用最近一次请求中的真实上下文，训练起点仍是本窗口首个助手回复。
        windows[-1][0]["last_call_id"] = call_id
        windows[-1][1]["messages"] = [*prompt, target]
    if len(seen) != len(steps) or not windows:
        raise SFTConversionError(f"主会话只匹配到 {len(seen)}/{len(steps)} 个请求")
    return windows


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
        _check_reply(step, step_index)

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
