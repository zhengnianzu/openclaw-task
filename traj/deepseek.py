"""核对 DeepSeek 的轮次、工具结果和请求上下文，再生成 ACTF。"""

# 来源：Roller 0.8.0（Valen-Team/Roller），Apache-2.0（https://www.apache.org/licenses/LICENSE-2.0）。
# 本项目从 actf/deepseek 提取并调整，仅保留任务端转换所需逻辑。
from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

from .openclaw import openclaw_events_to_actf, tool_call, tool_result


# The native tool result names an image only by attachment id. The model
# receives its bytes in a user message that follows the tool results.
TOOL_IMAGES_HEADER = {"type": "text", "text": "Attached image(s) from tool result:"}


def _request_images(events) -> list[str]:
    """Data URLs of the tool-result images the model received, in request order."""
    images: list[str] = []
    for event in events:
        if event.get("type") != "request":
            continue
        sent = [
            block["image_url"]["url"]
            for message in event["body"].get("messages", [])
            if message.get("role") == "user"
            and isinstance(message.get("content"), list)
            and message["content"][:1] == [TOOL_IMAGES_HEADER]
            for block in message["content"][1:]
            if block.get("type") == "image_url"
        ]
        # Each request resends the history, so the longest list is the full one.
        if len(sent) > len(images):
            images = sent
    return images


def _tool_result_content(blocks, images):
    """Text, or text and image blocks when the result carries image attachments."""
    if not isinstance(blocks, list):
        raise ValueError("DeepSeek tool result content must be a list of blocks")
    content = []
    for block in blocks:
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            content.append({"type": "text", "text": block["text"]})
        elif block.get("type") == "image" and isinstance(block.get("attachment"), dict):
            url = next(images, None)
            if url is None or not url.startswith("data:") or ";base64," not in url:
                raise ValueError(
                    "DeepSeek tool image was not sent to the model as inline data"
                )
            media_type, data = url[5:].split(";base64,", 1)
            content.append({"type": "image", "data": data, "mimeType": media_type})
        else:
            raise ValueError("DeepSeek content cannot be represented in SFT")
    if all(block["type"] == "text" for block in content):
        return "".join(block["text"] for block in content)
    return content


def deepseek_events_to_actf(events: list[dict[str, Any]]) -> dict[str, Any]:
    schemas, systems = {}, []
    for event in events:
        if event.get("type") == "runner_error":
            raise ValueError("DeepSeek journal contains a runner error")
        if event.get("type") != "request":
            continue
        for tool in event["body"].get("tools", []):
            name = tool.get("function", {}).get("name")
            if not name or (name in schemas and schemas[name] != tool):
                raise ValueError("DeepSeek tool schema is missing or changed")
            schemas[name] = deepcopy(tool)
        for message in event["body"].get("messages", []):
            if message.get("role") == "system":
                content = message["content"]
                if not isinstance(content, str):
                    raise ValueError("DeepSeek system prompt must be text")
                if content not in systems:
                    systems.append(content)
    if not systems:
        raise ValueError("DeepSeek journal has no captured system prompt")
    rows, calls, results, turns = [], {}, set(), []
    images = iter(_request_images(events))
    active_turn = None
    for entry in events:
        if entry.get("type") != "notification" or entry.get("method") != "session.event":
            continue
        event = entry["payload"]["event"]
        kind, data = event["type"], event["data"]
        if kind == "turn/start":
            if active_turn is not None:
                raise ValueError("DeepSeek turn boundaries overlap")
            active_turn = data["turn"]
            continue
        if kind == "turn/end":
            if active_turn is None or data["turn"] != active_turn:
                raise ValueError("DeepSeek turn end has no matching start")
            active_turn = None
            turns.append(data["reason"]["kind"])
            continue
        if kind not in {"user/message", "assistant/message", "tool/result"}:
            continue
        timestamp = datetime.fromtimestamp(
            event["time"] / 1000, timezone.utc
        ).isoformat()
        if event.get("surfaceOp") != "append":
            raise ValueError(
                "DeepSeek surface replacement is unsupported by this profile"
            )
        message = data if kind == "user/message" else data["message"]
        if kind == "tool/result":
            # tool/result 的 message 有两种形态:
            #   A) 旧 SDK: content 里是 [{"type":"tool-result","toolCallId":...,"content":[...]}]
            #   B) DSH 0.3.x: 消息本身 role=="tool", 顶层带 toolCallId, content 直接是
            #      [{"type":"text",...}](见 hive_debugs/task_003efe7c993e)。
            # 只按 A 解析会把 B 逐块判成"无匹配调用", 整条轨迹转换失败。
            blocks = message.get("content") or []
            wrapped = [
                block for block in blocks
                if isinstance(block, dict) and block.get("type") == "tool-result"
            ]
            if wrapped:
                for block in wrapped:
                    call_id = block.get("toolCallId")
                    if call_id not in calls or call_id in results:
                        raise ValueError("DeepSeek tool result has no unique matching call")
                    results.add(call_id)
                    result = tool_result(call_id, calls[call_id],
                                         _tool_result_content(block["content"], images),
                                         block.get("isError", False))
                    rows.append({"type": "message", "timestamp": timestamp, "message": result})
                continue
            call_id = message.get("toolCallId")
            if call_id not in calls or call_id in results:
                raise ValueError("DeepSeek tool result has no unique matching call")
            results.add(call_id)
            result = tool_result(call_id, calls[call_id],
                                 _tool_result_content(blocks, images),
                                 message.get("isError", False))
            rows.append({"type": "message", "timestamp": timestamp, "message": result})
            continue
        content = []
        for block in message["content"]:
            block_type = block["type"]
            if block_type == "text" and isinstance(block.get("text"), str):
                content.append(deepcopy(block))
            elif (
                block_type == "reasoning"
                and kind == "assistant/message"
                and isinstance(block.get("text"), str)
            ):
                content.append({"type": "thinking", "thinking": block["text"]})
            elif block_type == "tool-call" and kind == "assistant/message":
                call_id, name = block["id"], block["name"]
                arguments = json.loads(block["arguments"])
                if (
                    not isinstance(arguments, dict)
                    or not call_id
                    or call_id in calls
                    or name not in schemas
                ):
                    raise ValueError(
                        "DeepSeek tool call is invalid or has no captured schema"
                    )
                calls[call_id] = name
                content.append(tool_call(call_id, name, arguments))
            else:
                raise ValueError(
                    f"DeepSeek content would lose data in text-only SFT: {block_type}"
                )
        if data.get("interrupted"):
            raise ValueError("DeepSeek assistant stream was interrupted")
        tokens = data.get("usage") or {}
        # 日志中的块可能是增量，只有完整的 assistant/message 才能作为一次回复。
        row = {
            "role": "user" if kind == "user/message" else "assistant",
            "content": content,
            "usage": {
                "input": tokens.get("inputTokens", 0),
                "output": tokens.get("outputTokens", 0),
                "cacheRead": tokens.get("cacheReadTokens", 0),
                "cacheWrite": tokens.get("cacheWriteTokens", 0),
            },
            "stopReason": "tool_calls" if any(b["type"] == "toolCall" for b in content) else "stop",
        }
        rows.append({"type": "message", "timestamp": timestamp, "message": row})
    if (
        active_turn is not None
        or not turns
        or any(reason != "completed" for reason in turns)
        or set(calls) != results
    ):
        raise ValueError("DeepSeek journal contains incomplete turns or tool calls")
    if next(images, None) is not None:
        raise ValueError(
            "DeepSeek request carries tool images that no tool result declares"
        )
    return openclaw_events_to_actf(
        rows,
        system_prompts=["\n\n".join(systems)],
        tools=list(schemas.values()),
    )
