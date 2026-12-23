"""还原 Pi 的会话分支，逐次核对保存的模型调用。"""

# 来源：Roller 0.8.0（Valen-Team/Roller），Apache-2.0（https://www.apache.org/licenses/LICENSE-2.0）。
# 本项目从 actf/pi_session、pi_session_sft 提取并调整，仅保留任务端转换所需逻辑。
from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .openclaw import append_user_content, user_content
from .sft import SFTConversionError, _normalize_tool_call
from .storage import read_jsonl


@dataclass
class PiSession:
    header: dict[str, Any]
    branch: list[dict[str, Any]]
    duplicate_response_ids: set[str]

    def messages(self) -> Iterator[dict[str, Any]]:
        for entry in self.branch:
            if entry["type"] == "message":
                yield entry["message"]


def _invalid_constant(value: str) -> None:
    raise ValueError(f"{value} is not valid JSON")


def _record(line: bytes, number: int) -> dict[str, Any]:
    try:
        record = json.loads(line.decode("utf-8"), parse_constant=_invalid_constant)
    except ValueError as exc:
        raise ValueError(f"invalid Pi JSONL at line {number}: {exc}") from exc
    if not isinstance(record, dict):
        raise ValueError(f"expected a Pi object at line {number}")
    return record


def _valid_timestamp(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False


def read_pi_session(path: Path, *, session_id: str) -> PiSession:
    """从最后落盘的节点沿 parentId 回溯，只转换 Pi 实际选中的分支。"""

    with path.open("rb") as stream:
        header = _record(stream.readline(), 1)
        if header.get("type") != "session" or header.get("version") != 3:
            raise ValueError("expected a Pi v3 session header on line 1")
        if header.get("id") != session_id or not isinstance(header.get("id"), str):
            raise ValueError("missing or changed Pi session ID on line 1")
        if not session_id or not _valid_timestamp(header.get("timestamp")):
            raise ValueError("invalid Pi session ID or timestamp on line 1")
        if not isinstance(header.get("cwd"), str) or not header["cwd"]:
            raise ValueError("missing Pi project directory on line 1")

        entries: dict[str, dict[str, Any]] = {}
        response_ids: Counter[str] = Counter()
        leaf = None
        for number, line in enumerate(stream, 2):
            if not line.strip():
                continue
            entry = _record(line, number)
            kind, entry_id, parent = entry.get("type"), entry.get("id"), entry.get("parentId")
            if not isinstance(kind, str) or not kind or kind == "session":
                raise ValueError(f"invalid Pi entry type at line {number}")
            if not isinstance(entry_id, str) or not entry_id or entry_id in entries:
                raise ValueError(f"missing or duplicate Pi entry ID at line {number}")
            # 父节点必须先落盘，同时排除环和悬空引用。
            if "parentId" not in entry or (
                parent is not None
                and (not isinstance(parent, str) or parent not in entries)
            ):
                raise ValueError(f"invalid Pi parentId at line {number}")
            if not _valid_timestamp(entry.get("timestamp")):
                raise ValueError(f"invalid Pi entry timestamp at line {number}")
            if kind == "message":
                message = entry.get("message")
                if not isinstance(message, dict) or not isinstance(message.get("role"), str):
                    raise ValueError(f"invalid Pi message at line {number}")
                content = message.get("content")
                if message["role"] in {"user", "assistant", "toolResult"} and not (
                    isinstance(content, str)
                    or (
                        isinstance(content, list)
                        and all(isinstance(block, dict) for block in content)
                    )
                ):
                    raise ValueError(f"invalid Pi message content at line {number}")
                response_id = message.get("responseId")
                if message["role"] == "assistant" and isinstance(response_id, str):
                    response_ids[response_id] += 1
            entries[entry_id] = entry
            leaf = entry_id

    branch = []
    while leaf is not None:
        entry = entries[leaf]
        branch.append(entry)
        leaf = entry["parentId"]
    branch.reverse()
    return PiSession(
        header, branch, {key for key, count in response_ids.items() if count > 1}
    )


def _assistant_content(content: Any) -> dict[str, Any]:
    if isinstance(content, str):
        return {"content": content, "reasoning_content": "", "tool_calls": []}
    text, reasoning, calls = [], [], []
    for block in content:
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            text.append(block["text"])
        elif kind == "thinking" and isinstance(block.get("thinking"), str):
            reasoning.append(block["thinking"])
        elif kind == "toolCall":
            calls.append(block)
    return {
        "content": "\n".join(text),
        "reasoning_content": "\n".join(reasoning),
        "tool_calls": calls,
    }


def convert_pi_session_trace(session: PiSession) -> dict[str, Any]:
    """按当前会话分支生成 ACTF，原生文件保留上下文变化。"""

    steps: list[dict[str, Any]] = []

    def step_at(timestamp: str) -> dict[str, Any]:
        step = {
            "step_id": len(steps) + 1,
            "user_content": "",
            "assistant_content": {},
            "tools": [],
            "observation": [],
            "metric": {},
            "started_at": timestamp,
            "finished_at": timestamp,
        }
        steps.append(step)
        return step

    current: dict[str, Any] | None = None
    for entry in session.branch:
        if entry["type"] != "message":
            continue
        message, timestamp = entry["message"], entry["timestamp"]
        role = message["role"]
        if role not in {"user", "assistant", "toolResult"}:
            continue
        if role == "toolResult":
            call_id = message.get("toolCallId")
            if current is None or not (
                isinstance(call_id, str)
                and call_id
                and any(call.get("id") == call_id for call in current["tools"])
            ):
                # 没有匹配调用的结果单独保留，不能挂到其他回复上。
                current = step_at(timestamp)
            current["observation"].append(message)
        else:
            if (
                current is None
                or current["assistant_content"]
                or current["observation"]
            ):
                current = step_at(timestamp)
            if role == "user":
                current["user_content"] = append_user_content(
                    current["user_content"], user_content(message["content"])
                )
            else:
                assistant = _assistant_content(message["content"])
                current["assistant_content"] = assistant
                current["tools"] = assistant["tool_calls"]
                if "stopReason" in message:
                    current["metric"]["stop_reason"] = message["stopReason"]
                if "durationMs" in message:
                    current["metric"]["llm_infer_ms"] = message["durationMs"]
        current["finished_at"] = timestamp

    trajectory = {
        "schema_version": "ACTF_v1.0",
        "system_prompt": "",
        "tools": None,
        "started_at": session.header["timestamp"],
        "finished_at": session.branch[-1]["timestamp"]
        if session.branch
        else session.header["timestamp"],
        "steps": steps,
    }
    return trajectory


_CHAT = "openai-chat-completions"
_STOPS = {"stop": "stop", "toolUse": "tool_calls"}
_CHAT_FIELDS = {
    "model",
    "messages",
    "tools",
    "max_tokens",
    "max_completion_tokens",
    "stream",
    "stream_options",
    "store",
    "temperature",
    "prompt_cache_key",
    "prompt_cache_retention",
}
_METADATA = {
    "model_change",
    "thinking_level_change",
    "usage",
    "label",
    "session_info",
    "custom",
}
_EDITABLE = {"user", "assistant", "toolResult"}
# Pi messages.js, COMPACTION_SUMMARY_PREFIX/SUFFIX. The wrapped summary is a
# user message in later requests, not an assistant target.
_SUMMARY = (
    "The conversation history before this point was compacted into the following summary:"
    "\n\n<summary>\n{}\n</summary>"
)


def _text(content: Any, field: str) -> list[str]:
    if isinstance(content, str):
        return [content]
    if isinstance(content, list) and all(
        isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
        for block in content
    ):
        return [block["text"] for block in content]
    raise SFTConversionError(f"{field} has unsupported or missing text content")


def _assistant(message: dict[str, Any]) -> dict[str, Any]:
    content = message.get("content")
    if not isinstance(content, list):
        raise SFTConversionError("Pi assistant reply lacks native content blocks")
    text: list[str] = []
    calls = []
    for block in content:
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            if block["text"].strip():
                text.append(block["text"])
        elif (
            kind == "toolCall"
            and isinstance(block.get("arguments"), dict)
            and "thoughtSignature" not in block
        ):
            calls.append(_normalize_tool_call(block, "Pi tool call"))
        else:
            raise SFTConversionError(
                "Pi assistant has unsupported reasoning or content"
            )
    if not text and not calls:
        raise SFTConversionError("Pi assistant reply has no supervised content")
    if bool(calls) != (message.get("stopReason") == "toolUse"):
        raise SFTConversionError(
            "Pi assistant stop reason does not match its tool calls"
        )
    return {
        "role": "assistant",
        "content": "".join(text),
        **({"tool_calls": calls} if calls else {}),
    }


def _system(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    if not messages:
        raise SFTConversionError("missing Pi system prompt checkpoint")
    content = []
    sections: dict[str, str] = {}
    tools: dict[str, dict[str, Any]] = {}
    for message in messages:
        content.append("\n".join(_text(message.get("content"), "Pi system prompt")))
        changes = message.get("sections", {})
        if not isinstance(changes, dict):
            raise SFTConversionError("invalid Pi system prompt sections")
        for name, text in changes.items():
            if name.isdecimal():
                raise SFTConversionError("unsupported numeric Pi system section name")
            if text is None:
                sections.pop(name, None)
            elif isinstance(text, str):
                sections[name] = text
            else:
                raise SFTConversionError(f"invalid Pi system prompt section {name!r}")
        for key in ("toolsRemoved", "toolsAdded"):
            declarations = message.get(key, [])
            if not isinstance(declarations, list):
                raise SFTConversionError(f"invalid Pi {key} list")
            for tool in declarations:
                name = tool.get("name") if isinstance(tool, dict) else None
                if not isinstance(name, str) or not name:
                    raise SFTConversionError(f"Pi {key} lacks a tool name")
                if key == "toolsRemoved":
                    if name not in tools:
                        raise SFTConversionError(
                            f"missing earlier Pi declaration for removed tool {name!r}"
                        )
                    del tools[name]
                else:
                    sampling = tool.get("constrainedSampling")
                    if not (
                        isinstance(tool.get("description"), str)
                        and isinstance(tool.get("parameters"), dict)
                        and (
                            sampling is None
                            or sampling == {"type": "json_schema", "strict": "prefer"}
                        )
                    ):
                        raise SFTConversionError(
                            f"missing or unsupported Pi declaration for tool {name!r}"
                        )
                    tools[name] = {
                        "type": "function",
                        "function": {
                            key: tool[key]
                            for key in ("name", "description", "parameters")
                        },
                    }
    prompt = "\n\n".join(part for part in [*content, *sections.values()] if part)
    if not prompt.strip():
        raise SFTConversionError("missing Pi system prompt text")
    return prompt, list(tools.values())


def _project(
    branch: list[dict[str, Any]],
    end: int,
    positions: dict[str, int],
    compaction: int | None,
) -> list[dict[str, Any]]:
    # 只还原本次调用可见的最近一次压缩检查点、摘要和保留的消息。
    prefix = branch[:end]
    head = []
    if compaction is not None:
        entry = branch[compaction]
        kept = entry.get("firstKeptEntryId")
        first = positions.get(kept, end) if isinstance(kept, str) else end
        if first > compaction:
            raise SFTConversionError(
                "missing Pi compaction first-kept entry on the branch"
            )
        summary, system = entry.get("summary"), entry.get("systemMessage")
        if not isinstance(summary, str) or not summary.strip():
            raise SFTConversionError("missing Pi compaction summary")
        if not isinstance(system, dict) or system.get("role") != "system":
            raise SFTConversionError(
                "missing Pi compaction system prompt and tool checkpoint"
            )
        head = [
            system,
            {
                "role": "user",
                "content": [{"type": "text", "text": _SUMMARY.format(summary)}],
            },
        ]
        prefix = [
            item
            for item in branch[first:compaction]
            if not (item["type"] == "message" and item["message"]["role"] == "system")
        ] + branch[compaction + 1 : end]

    # 上下文编辑只影响此时可见的分支，不能回写到之前的训练目标。
    edits = {}
    for entry in prefix:
        if entry["type"] == "context_edit":
            target = entry.get("targetId")
            index = positions.get(target, end) if isinstance(target, str) else end
            if (
                index >= positions[entry["id"]]
                or branch[index]["type"] != "message"
                or branch[index]["message"]["role"] not in _EDITABLE
                or "replacement" not in entry
            ):
                raise SFTConversionError(
                    "unsupported Pi context edit target or missing replacement"
                )
            replacement = entry["replacement"]
            if replacement is not None:
                if not isinstance(replacement, dict) or "content" not in replacement:
                    raise SFTConversionError(
                        "missing Pi context edit replacement content"
                    )
                _text(replacement["content"], "Pi context edit")
            edits[target] = replacement
    messages = head
    for entry in prefix:
        if entry["type"] != "message":
            continue
        message = entry["message"]
        if entry["id"] in edits:
            replacement = edits[entry["id"]]
            if replacement is None:
                continue
            content = replacement["content"]
            if isinstance(content, str) and message["role"] in {
                "assistant",
                "toolResult",
            }:
                content = [{"type": "text", "text": content}]
            message = {**message, "content": content}
        messages.append(message)
    return messages


def _prompt(
    messages: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    system, tools = _system(
        [message for message in messages if message["role"] == "system"]
    )
    prompt = [{"role": "system", "content": system}]
    pending: dict[str, str] = {}
    for message in messages:
        role = message["role"]
        if role == "system":
            continue
        if role == "toolResult":
            identifier = message.get("toolCallId")
            if (
                not isinstance(identifier, str)
                or pending.pop(identifier, None) != message.get("toolName")
                or not message.get("toolName")
            ):
                raise SFTConversionError("Pi tool result has no matching saved call")
            content = "\n".join(_text(message.get("content"), "Pi tool result"))
            if not content.strip():
                raise SFTConversionError("Pi tool result lacks saved text")
            prompt.append(
                {"role": "tool", "content": content, "tool_call_id": identifier}
            )
            continue
        if pending:
            raise SFTConversionError("missing Pi tool result before the next message")
        if role == "user":
            raw = message.get("content")
            parts = _text(raw, "Pi user message")
            content = (
                raw
                if isinstance(raw, str)
                else [{"type": "text", "text": part} for part in parts if part]
            )
            if not content:
                raise SFTConversionError("Pi user message lacks saved text")
            prompt.append({"role": "user", "content": content})
        elif role == "assistant":
            assistant = _assistant(message)
            for call in assistant.get("tool_calls", []):
                if call["id"] in pending:
                    raise SFTConversionError("duplicate Pi tool call ID")
                pending[call["id"]] = call["function"]["name"]
            prompt.append(assistant)
        else:
            raise SFTConversionError(f"unsupported Pi context message role {role!r}")
    if pending:
        raise SFTConversionError("missing Pi tool result before the next model call")
    if not any(row["role"] == "user" for row in prompt):
        raise SFTConversionError("missing Pi user input for model call")
    return prompt, tools


def _normalized_assistant(message: Any) -> dict[str, Any]:
    if (
        not isinstance(message, dict)
        or message.get("role") != "assistant"
        or message.keys() - {"role", "content", "tool_calls"}
    ):
        raise SFTConversionError("unsupported captured assistant message")
    content = message.get("content")
    calls = message.get("tool_calls", [])
    if (content is not None and not isinstance(content, str)) or not isinstance(
        calls, list
    ):
        raise SFTConversionError("invalid captured assistant content or tool calls")
    for call in calls:
        if not (
            isinstance(call, dict)
            and call.keys() == {"id", "type", "function"}
            and call["type"] == "function"
            and isinstance(call["function"], dict)
            and call["function"].keys() == {"name", "arguments"}
            and isinstance(call["function"]["arguments"], str)
        ):
            raise SFTConversionError("missing or unsupported captured function call")
        # 只校验，不重写原始参数的字符串表示。
        _normalize_tool_call(call, "captured tool call")
    return {
        "role": "assistant",
        "content": "" if content is None else content,
        **({"tool_calls": calls} if calls else {}),
    }


def _json_key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True)


def _message_key(message: dict[str, Any]) -> str:
    if "tool_calls" in message:
        message = {
            **message,
            "tool_calls": [
                {
                    **call,
                    "function": {
                        **call["function"],
                        "arguments": json.loads(call["function"]["arguments"]),
                    },
                }
                for call in message["tool_calls"]
            ],
        }
    return _json_key(message)


def _verify_call(
    call: dict[str, Any],
    native: dict[str, Any],
    session_id: str,
    prompt: list[dict[str, Any]],
    tools: list[dict[str, Any]],
) -> int:
    if not (
        call.get("schema_version") == "roller.call/v1"
        and call.get("protocol") == _CHAT
        and call.get("http_status") == 200
        and call.get("output_source") == "model"
        and call.get("response_capture_status") == "complete"
        and call.get("execution_status") == "completed"
    ):
        raise SFTConversionError("a complete Chat Completions Call is required")
    identity = call.get("native_identity")
    if identity is not None and (
        not isinstance(identity, dict)
        or identity.get("session_id", session_id) != session_id
    ):
        raise SFTConversionError("captured Call belongs to another Pi session")
    sequence = call.get("request_seq")
    if type(sequence) is not int or sequence < 1:
        raise SFTConversionError("captured Call lacks a request sequence")
    output, context = call["output"], call.get("context")
    if not isinstance(context, dict) or context.get("model") != native["model"]:
        raise SFTConversionError("captured Call is missing or has a different model")
    if output.get("model") != native["model"]:
        raise SFTConversionError("captured response model differs from the Pi reply")
    if extra := context.keys() - _CHAT_FIELDS:
        raise SFTConversionError(
            f"captured Call uses unsupported request fields: {', '.join(sorted(extra))}"
        )
    choices = output.get("choices")
    if (
        not isinstance(choices, list)
        or len(choices) != 1
        or not isinstance(choices[0], dict)
        or choices[0].get("finish_reason") != _STOPS[native["stopReason"]]
    ):
        raise SFTConversionError(
            "captured response does not have the saved Pi stop reason"
        )
    target = _normalized_assistant(choices[0].get("message"))
    if _message_key(target) != _message_key(_assistant(native)):
        raise SFTConversionError(
            "captured response differs from the saved Pi assistant reply"
        )
    wire = context.get("messages")
    if not isinstance(wire, list) or len(wire) != len(prompt):
        raise SFTConversionError(
            "captured request message count differs from native Pi replay"
        )
    for index, (saved, observed) in enumerate(zip(prompt, wire), 1):
        if saved["role"] == "assistant":
            observed = _normalized_assistant(observed)
        if not isinstance(observed, dict) or _message_key(saved) != (
            _message_key(observed)
            if saved["role"] == "assistant"
            else _json_key(observed)
        ):
            raise SFTConversionError(
                f"captured request differs from native Pi replay at message {index} ({saved['role']})"
            )

    wire_tools = context.get("tools", [])
    if not isinstance(wire_tools, list) or len(wire_tools) != len(tools):
        raise SFTConversionError(
            "captured tools differ from saved Pi tool declarations"
        )
    for observed, saved in zip(wire_tools, tools):
        function = observed.get("function") if isinstance(observed, dict) else None
        if not isinstance(function, dict):
            raise SFTConversionError("captured tool has no function declaration")
        # Pi 的 Chat Completions 适配器可能自动添加 strict=false。
        normalized = observed
        if function.get("strict") is False:
            normalized = {**observed, "function": {k: v for k, v in function.items() if k != "strict"}}
        if _json_key(normalized) != _json_key(saved):
            raise SFTConversionError(
                f"captured tool differs from saved Pi declaration for {saved['function']['name']!r}"
            )
    names = {tool["function"]["name"] for tool in tools}
    if any(
        item["function"]["name"] not in names for item in target.get("tool_calls", [])
    ):
        raise SFTConversionError(
            "Pi assistant target calls a tool outside the verified loadout"
        )
    return sequence


def verify_pi_session_sft(session: PiSession, source: Path) -> None:
    """校验所选分支的每次模型调用，失败原因由导出入口记录到 ACTF。"""
    branch = session.branch
    positions = {entry["id"]: index for index, entry in enumerate(branch)}
    try:
        calls = read_jsonl(source.with_name(source.name + ".calls.jsonl"))
    except FileNotFoundError as exc:
        raise SFTConversionError(
            "missing captured Pi model Calls for per-call verification"
        ) from exc
    except (OSError, ValueError) as exc:
        raise SFTConversionError(
            "invalid or unreadable captured Pi model Calls"
        ) from exc
    by_response = defaultdict(list)
    for call in calls:
        output = call.get("output")
        if isinstance(output, dict) and isinstance(output.get("id"), str):
            by_response[output["id"]].append(call)

    last_sequence = 0
    compaction = None
    seen_calls: set[str] = set()
    for index, entry in enumerate(branch):
        kind = entry["type"]
        if kind in {"compaction", "context_edit"}:
            if kind == "compaction":
                compaction = index
            continue
        if kind in _METADATA:
            continue
        if kind != "message":
            raise SFTConversionError(f"unsupported Pi context entry {kind!r}")
        native = entry["message"]
        if native["role"] in {"system", "user", "toolResult"}:
            continue
        if native["role"] != "assistant":
            raise SFTConversionError(f"unsupported Pi message role {native['role']!r}")
        try:
            response_id = native.get("responseId")
            if not isinstance(response_id, str) or not response_id:
                raise SFTConversionError("missing saved Pi response ID")
            if response_id in session.duplicate_response_ids:
                raise SFTConversionError(
                    "ambiguous Pi response ID in the saved session tree"
                )
            if native.get("api") != "openai-completions" or not isinstance(
                native.get("model"), str
            ):
                raise SFTConversionError(
                    "unsupported or missing Pi reply protocol or model"
                )
            stop = native.get("stopReason")
            if not isinstance(stop, str) or stop not in _STOPS:
                raise SFTConversionError(
                    "incomplete or unsupported Pi assistant response"
                )
            matches = by_response[response_id]
            if len(matches) != 1:
                raise SFTConversionError(
                    "missing or ambiguous captured Call for Pi response ID"
                )
            call = matches[0]
            call_id = call.get("call_id")
            if not isinstance(call_id, str) or not call_id or call_id in seen_calls:
                raise SFTConversionError("missing or duplicate captured Call ID")
            prompt, tools = _prompt(_project(branch, index, positions, compaction))
            sequence = _verify_call(
                call, native, session.header["id"], prompt, tools
            )
            if sequence <= last_sequence:
                raise SFTConversionError(
                    "captured Call order differs from the selected Pi branch"
                )
        except SFTConversionError as exc:
            raise SFTConversionError(
                f"Pi assistant entry {entry['id']}: {exc}"
            ) from exc
        last_sequence = sequence
        seen_calls.add(call_id)
    if not seen_calls:
        raise SFTConversionError("selected Pi branch has no saved assistant calls")
