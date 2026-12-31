"""任务统计完成后，直接从沙箱主会话和 logs_proxy 生成 Roller 产物。

支持 OpenClaw、OpenClaw TUI、Hermes、Claude Code、Codex、Pi、DSH、TaiChu、OpenCode 和 Jiuwen Dev。
原生 JSONL 直接复制，SQLite 按序还原，Hermes 和 DSH 转为事件流。
普通和分段 SFT 分开汇总，只有核实过的真实上下文才能进入训练样本。
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from itertools import chain
from pathlib import Path
from tempfile import TemporaryDirectory

import zstandard

from .claude_code import combine_session_files, convert_claude_code_trace, extract_anthropic_wire_context
from .codex import _content_text, convert_codex_trace, tool_snapshot
from .deepseek import deepseek_events_to_actf
from .hermes import hermes_events_to_actf
from .openclaw import _assistant_parts, _text, extract_wire_tools, openclaw_events_to_actf, tool_result
from .pi import convert_pi_session_trace, read_pi_session, verify_pi_session_sft
from .sft import INCOMPLETE_STOPS, SFTConversionError, actf_to_sft, build_segments
from .storage import atomic_write_json, read_jsonl, safe_component, write_jsonl


_RAW_SCHEMAS = {
    "openclaw": "openclaw-session-jsonl", "hermes": "roller.hermes-events/v1",
    "claude-code": "claude-code-session-jsonl", "codex": "codex-session-jsonl",
    "pi": "pi-session-jsonl", "dsh": "roller.deepseek-events/v1",
    "opencode": "roller.chat-events/v1", "jiuwenswarm-dev": "roller.chat-events/v1",
}


def _proxy_rows(task: Path, response_ids: set[str] | None = None):
    """流式读取代理记录。OpenClaw、Claude 只接受本会话的响应 ID。"""
    # None 表示由调用方按协议匹配。空集合表示该会话没有可匹配的响应，不能放宽为全量。
    if response_ids is not None and not response_ids:
        return
    for path in sorted((task / "logs_proxy/traj/data").glob("*.jsonl")):
        with path.open("rb") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict) or not isinstance(row.get("req"), dict):
                    continue
                res = row.get("res") or {}
                if not res or res.get("status_code") not in (None, 200):
                    continue
                if response_ids is None:
                    yield row
                    continue
                # 流式与非流式协议的响应 ID 可能在外层，也可能位于某个事件的子对象中。
                for part in res.get("chunks") or [res.get("json")]:
                    if not isinstance(part, dict):
                        continue
                    if any(isinstance(x, dict) and x.get("id") in response_ids
                           for x in (part, part.get("message"), part.get("response"), part.get("item"))):
                        yield row
                        break


def _open_db(path: Path):
    # 有 WAL 时要读到尚未合并的最新记录；没有时避免只读查询额外创建 -wal 和 -shm 文件。
    flags = "?mode=ro" if Path(f"{path}-wal").exists() else "?mode=ro&immutable=1"
    return closing(sqlite3.connect(path.as_uri() + flags, uri=True))


def _openclaw(task: Path, path: Path, sid: str, tmp: Path):
    """主会话提供消息和用量，运行事件提供系统提示词，代理记录补齐实际发送的工具定义。"""
    events = []
    if path.suffix == ".sqlite":
        # 新版 TUI 会将同一个会话的事件分存为明文和 Zstd 压缩块，必须按 seq 合并。
        with _open_db(path) as db:
            columns = {r[1] for r in db.execute("PRAGMA table_info(transcript_events)")}
            blob = "event_zstd" if "event_zstd" in columns else "NULL"
            zstd = zstandard.ZstdDecompressor()
            rows = [json.loads(text or zstd.decompress(data)) for text, data in db.execute(
                f"SELECT event_json, {blob} FROM transcript_events WHERE session_id=? ORDER BY seq", (sid,))]
            if db.execute("PRAGMA table_info(trajectory_runtime_events)").fetchone():
                events = [json.loads(r[0]) for r in db.execute(
                    "SELECT event_json FROM trajectory_runtime_events WHERE session_id=? "
                    "AND event_json IS NOT NULL ORDER BY seq", (sid,))]
    else:
        rows = read_jsonl(path)
        sidecar = path.with_suffix(".trajectory.jsonl")
        if sidecar.is_file():
            events = read_jsonl(sidecar)
    replies = [r["message"] for r in rows if r.get("type") == "message"
               and r["message"].get("role") == "assistant"]
    contexts = [e["data"] for e in events if e["type"] == "context.compiled"]
    prompts = [c["systemPrompt"] for c in contexts if isinstance(c.get("systemPrompt"), str) and c["systemPrompt"]]
    ids = {m["responseId"] for m in replies if m.get("responseId")}
    # 只暂存当前会话命中的代理请求，供工具定义、系统提示词和图片匹配复用。
    wire = tmp / "wire.jsonl"
    write_jsonl(wire, ({"body": r["req"]} for r in _proxy_rows(task, ids)))
    tools = extract_wire_tools(wire)
    with wire.open(encoding="utf-8") as stream:
        bodies = (json.loads(line)["body"] for line in stream)
        prompt, schemas = extract_anthropic_wire_context(bodies) or ("", None)
    # Anthropic 的工具参数使用 input_schema，需转换为 Roller 的 function.parameters。
    if schemas and any("input_schema" in t for t in tools or []):
        tools = schemas
    if not prompts:
        # TUI 可能只保存了截断标记。此时只用实际发送的系统消息。
        with wire.open("rb") as stream:
            system = prompt or next((m["content"] for line in stream
                                     for m in json.loads(line)["body"].get("messages", [])
                                     if m.get("role") == "system" and isinstance(m.get("content"), str)), "")
        if system:
            prompts.append(system)
    if not tools and contexts and contexts[0].get("tools"):
        tools = [{"type": "function", "function": t} for t in contexts[0]["tools"]]
    if path.suffix == ".sqlite":
        path = tmp / "trace.jsonl"
        write_jsonl(path, rows)
    actf = openclaw_events_to_actf(rows, system_prompts=prompts, tools=tools, wire_trace=wire)
    reason = None
    # 网关可能以 stop 写入压缩失败等提示。这些消息保留在轨迹中，不能作为模型答案训练。
    if any(m.get("provider") == "openclaw" and m.get("model") == "gateway-injected" for m in replies):
        reason = "含 OpenClaw 网关注入的非模型回复"
    elif replies and replies[-1].get("stopReason") in {"error", "aborted", "length"}:
        reason = "会话异常终止"
    elif any(":subagent:" in e.get("sessionKey", "") for e in events):
        reason = "子 Agent 会话"
    elif any(r.get("type") == "compaction" for r in rows) or any(
        e["type"] == "model.completed" and e["data"].get("compactionCount") for e in events
    ):
        reason = "上下文已压缩"
    elif not prompts:
        reason = "缺少可核对的系统提示词"
    model = next((m["model"] for m in replies if m.get("model")), "unknown")
    return actf, model, reason, path


def _chat_response(res):
    """合并 Chat Completions 流，普通轨迹和分段校验共用。"""
    response = res.get("json") or {}
    if res.get("chunks"):
        # SSE 的工具参数和思考文本可能跨多个 delta，不能取最后一个块。
        msg, tools, finish = {}, {}, None
        for part in res["chunks"]:
            for field in ("id", "model", "created", "system_fingerprint", "usage"):
                if field in part and (field != "usage" or part[field]):
                    response[field] = part[field]
            if part.get("object") == "chat.completion.chunk":
                response["object"] = "chat.completion"
            for choice in part.get("choices") or []:
                if choice.get("index") != 0:
                    continue
                finish = choice.get("finish_reason") or finish
                delta = choice.get("delta") or {}
                if delta.get("role"):
                    msg["role"] = delta["role"]
                for field in ("content", "reasoning_content", "reasoning"):
                    if delta.get(field) is not None:
                        msg[field] = msg.get(field, "") + delta[field]
                # 同一轮可并行调用多个工具，按 index 合并各自的名称和参数片段。
                for call in delta.get("tool_calls") or []:
                    tool = tools.setdefault(call["index"], {"function": {}})
                    tool.update({k: call[k] for k in ("id", "type") if call.get(k)})
                    for k, v in (call.get("function") or {}).items():
                        if v:
                            tool["function"][k] = tool["function"].get(k, "") + v
        if not finish:
            return None
        if tools:
            msg["tool_calls"] = [tools[i] for i in sorted(tools)]
        response["choices"] = [{"index": 0, "message": msg, "finish_reason": finish}]
    if len(response.get("choices") or []) != 1:
        return None
    return response


def _hermes_calls(task: Path, session: dict, session_tools=()):
    """按工具调用 ID 或唯一的回复正文关联。只还原能与会话互证的 Chat 响应。"""
    # 每个键只允许匹配一次。重复键记为 None，避免把重试或另一轮的响应套到当前消息上。
    calls = {}
    for row in _proxy_rows(task):
        req, res = row["req"], row["res"]
        if req.get("model") != session.get("model") or not req.get("messages"):
            continue
        if row["path"].split("?")[0].endswith("/messages"):
            # Anthropic 的原始响应不是 Hermes SDK 返回的 Chat 对象，只回填可核对的用量。
            parts = res.get("chunks") or []
            ids = tuple(c["content_block"]["id"] for c in parts
                        if (c.get("content_block") or {}).get("type") == "tool_use")
            usage = next((c["usage"] for c in parts if c.get("type") == "message_delta" and c.get("usage")), {})
            if ids and "input_tokens" in usage and "output_tokens" in usage:
                cached = usage.get("cache_read_input_tokens", 0)
                tokens = {"prompt_tokens": usage["input_tokens"] + cached + usage.get("cache_creation_input_tokens", 0),
                          "completion_tokens": usage["output_tokens"]}
                if "cache_read_input_tokens" in usage:
                    tokens["prompt_tokens_details"] = {"cached_tokens": cached}
                calls[ids] = None if ids in calls else (None, None, None, tokens)
            continue
        if not row["path"].endswith("/completions"):
            continue
        response = _chat_response(res)
        if not response:
            continue
        msg = response["choices"][0]["message"]
        key = tuple(t["id"] for t in msg.get("tool_calls") or []) or msg.get("content")
        if not key or not isinstance(key, (str, tuple)):
            continue
        # 长会话的系统提示词可能更新。纯文本回复还可用请求中本会话的工具结果 ID 互证。
        if isinstance(key, str) and not any(
            (m.get("role") == "system" and m.get("content") == session.get("system_prompt"))
            or (m.get("role") == "tool" and m.get("tool_call_id") in session_tools)
            for m in req["messages"]
        ):
            continue
        calls[key] = None if key in calls else (row.get("id"), row.get("ts"), req, response)
    return calls


def _hermes_query(profile: Path, session: dict):
    """压缩后的快照可能只剩末轮。发现会话和关联评审都用同一条原始首问。"""
    database = profile / "state.db"
    if database.is_file():
        with _open_db(database) as db:
            sid = session["session_id"]
            columns = {r[1] for r in db.execute("PRAGMA table_info(sessions)")}
            if {"id", "source", "parent_session_id"} <= columns and db.execute(
                "SELECT 1 FROM sessions WHERE id=? AND (source='subagent' OR parent_session_id != '')", (sid,)
            ).fetchone():
                return ""
            columns = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
            if {"id", "session_id", "role", "content"} <= columns:
                first = db.execute("SELECT content FROM messages WHERE session_id=? AND role='user' "
                                   "ORDER BY id LIMIT 1", (sid,)).fetchone()
                if first:
                    return _text(first[0]).strip()
    return next((_text(m.get("content")).strip() for m in session["messages"] if m.get("role") == "user"), "")


def _hermes(task: Path, path: Path, captured: list):
    """会话快照可能只有首轮或末轮。用同一会话的数据库还原历史，用实际请求确定每个训练窗口。"""
    session = json.loads(path.read_bytes())
    sid = session["session_id"]
    profile = path.parents[1]
    reason = None
    log = profile / "logs/agent.log"
    if log.is_file():
        with log.open(encoding="utf-8", errors="replace") as stream:
            if any(f"[{sid}]" in line and "context compression started" in line.lower() for line in stream):
                reason = "上下文已压缩"

    # 评审轨迹只用来核对问答，不从评分文本、摘要或模拟用户的请求补写模型消息。
    histories = []
    for file in (task / "logs/trajectories").glob("*/*.json"):
        try:
            history = json.loads(file.read_bytes())
        except (OSError, ValueError):
            reason = "无法核对实际问答"
            continue
        if history.get("agent_name") == profile.name and history.get("turns"):
            histories.append(history)
    if len(histories) > 1:
        query = _hermes_query(profile, session)
        matches = [h for h in histories if query and _text(h.get("query")).strip() == query]
        if len(matches) == 1:
            histories = matches
    turns = histories[0]["turns"] if len(histories) == 1 else []
    messages = session["messages"]
    calls = None
    times = {}
    zone = None
    db_path = profile / "state.db"
    if db_path.is_file():
        with _open_db(db_path) as db:
            # 代理 ts 是沙箱本地时间。只在同一会话的本地起点与 Unix 时间可互证时换算。
            session_columns = {r[1] for r in db.execute("PRAGMA table_info(sessions)")}
            if session.get("session_start") and {"id", "started_at"} <= session_columns:
                start = db.execute("SELECT started_at FROM sessions WHERE id=?", (sid,)).fetchone()
                local = datetime.fromisoformat(session["session_start"])
                if start and start[0] and local.tzinfo is None:
                    delta = local.replace(tzinfo=timezone.utc).timestamp() - start[0]
                    # 按 15 分钟取整。起点误差达到 1 分钟或偏移超过 14 小时就不推断时区。
                    offset = round(delta / 900) * 900
                    if abs(delta - offset) < 60 and abs(offset) <= 14 * 3600:
                        zone = timezone(timedelta(seconds=offset))
            columns = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
            if ((len(turns) > 1 or reason == "上下文已压缩")
                    and {"id", "session_id", "role", "content", "tool_call_id", "tool_calls", "timestamp"} <= columns):
                db.row_factory = sqlite3.Row
                session_tools = {r[0] for r in db.execute(
                    "SELECT tool_call_id FROM messages WHERE session_id=? AND role='tool' AND tool_call_id != ''", (sid,)
                )}
                calls = _hermes_calls(task, session, session_tools)
                recovered, seen = [], set()
                timeline, users, results = [], [], {}
                questions = {t["user_input"] for t in turns}
                # 压缩可能缩写工具结果。只要实际请求回放过，就核对首次回放和数据库原文。
                replay = {}
                for call in calls.values():
                    if call and call[2]:
                        for msg in call[2]["messages"]:
                            if msg.get("role") == "tool":
                                replay.setdefault(msg.get("tool_call_id"), msg.get("content"))
                for row in db.execute("SELECT * FROM messages WHERE session_id=? ORDER BY id", (sid,)):
                    m = {k: row[k] for k in ("role", "content", "tool_call_id", "tool_calls", "tool_name",
                         "reasoning", "reasoning_content", "finish_reason") if k in columns and row[k] is not None}
                    if "tool_calls" in m:
                        m["tool_calls"] = json.loads(m["tool_calls"])
                    role, text = m["role"], m.get("content", "")
                    key = m.get("tool_call_id") or tuple(t["id"] for t in m.get("tool_calls") or []) or text
                    # 压缩摘要可能包着上一轮回复。纯历史不算新回复，带实际工具调用的记录仍保留。
                    if role == "assistant" and not m.get("tool_calls") and not calls.get(key) and text.startswith(
                        ("[CONTEXT COMPACTION — REFERENCE ONLY]", "[PRIOR CONTEXT — for reference only; not a new message]")
                    ):
                        continue
                    if role != "user" or text in questions:
                        if (role, key) in seen:
                            continue
                        seen.add((role, key))
                    m["_timestamp"] = row["timestamp"]
                    recovered.append(m)
                    if role == "tool":
                        results[key] = m
                        if key in replay and replay[key] != text:
                            reason = "工具结果无法与实际请求核对"
                    elif role == "user":
                        users.append(m)
                    elif role == "assistant":
                        call = calls.get(key)
                        if call and call[2] and re.fullmatch(r"\d{17}", str(call[1])):
                            timeline.append((str(call[1]), call[2]["messages"], m))
                        else:
                            reason = "历史消息没有唯一匹配的代理请求"
                if recovered:
                    messages = recovered
                # Hermes 的验证提示和前一条回复可能延迟落盘。按请求发出顺序排列回复，
                # 将每条用户消息放在第一次实际携带它的请求前，工具结果仍紧跟原调用。
                if timeline and reason in (None, "上下文已压缩"):
                    ordered = []
                    unreplayed = results.keys() - replay.keys()
                    for stamp, prompt, reply in sorted(timeline, key=lambda t: t[0]):
                        for item in prompt:
                            if users and item["role"] == "user" and item.get("content") == users[0]["content"]:
                                user = users.pop(0)
                                # 验证提示有时和上一条回复一起补写，落盘时刻已晚于携带它的请求。
                                if zone and user["_timestamp"] and datetime.fromtimestamp(
                                    user["_timestamp"], zone
                                ).strftime("%Y%m%d%H%M%S%f")[:17] > stamp:
                                    user.pop("_timestamp")
                                # 换轮时末次工具结果可能没有再发给模型。只在确认下一轮首问时放行，
                                # 结果保留在 ACTF，分段 SFT 仍只取实际请求，不补写这条结果。
                                if user["content"] in questions and ordered:
                                    unreplayed.discard(ordered[-1].get("tool_call_id"))
                                ordered.append(user)
                        ordered.append(reply)
                        ordered.extend(results[t["id"]] for t in reply.get("tool_calls") or [] if t["id"] in results)
                    if unreplayed:
                        reason = "工具结果无法与实际请求核对"
                    if len(ordered) == len(recovered) and not users:
                        messages = ordered
                    else:
                        reason = "无法核对历史消息的先后顺序"
            elif {"session_id", "role", "content", "tool_call_id", "tool_calls", "timestamp"} <= columns:
                for role, text, tid, tools, ts in db.execute(
                    "SELECT role,content,tool_call_id,tool_calls,timestamp FROM messages WHERE session_id=?", (sid,)
                ):
                    key = role, tid or tuple(t["id"] for t in json.loads(tools or "[]") or []) or text
                    times[key] = None if key in times else ts

    if calls is None:
        calls = _hermes_calls(task, session)
    if len(histories) > 1:
        reason = "无法唯一关联多份评审轨迹"
    elif turns:
        # 顺序核对每轮输入及结尾回复，允许中间穿插工具消息、框架提示。
        remaining = iter(messages)
        for turn in turns:
            if not all(any(m["role"] == role and m.get("content") == turn[field] for m in remaining)
                       for role, field in (("user", "user_input"), ("assistant", "agent_content"))):
                reason = "会话未覆盖全部实际问答"
                break
        if histories[0].get("outcome") == "failed":
            reason = "任务执行失败"
    events = []
    for m in messages:
        msg = {k: v for k, v in m.items() if not k.startswith("_")}
        role = msg["role"]
        if role == "tool" and msg.get("tool_name") == msg.get("name"):
            msg.pop("tool_name", None)
        key = msg.get("tool_call_id") or tuple(t["id"] for t in msg.get("tool_calls") or []) or msg.get("content")
        # 多模态内容可能是列表，不能用作关联键，仍保留原始消息。
        can_match = isinstance(key, (tuple, str))
        event = {"type": "message", "message": msg}
        ts = m.get("_timestamp") or (times.get((role, key)) if can_match else None)
        if ts:
            event["timestamp"] = datetime.fromtimestamp(ts, timezone.utc).isoformat()
        if role == "assistant":
            call = calls.pop(key, None) if can_match else None
            if "finish_reason" in msg:
                event["finish_reason"] = msg.pop("finish_reason")
            # Anthropic 分支只返回用量，不能用它拼出 Chat 请求和响应。
            if call and call[2] is None:
                event["usage"] = call[3]
            elif call:
                call_id, stamp, req, response = call
                choice = response["choices"][0]
                if len(turns) > 1 or reason == "上下文已压缩":
                    if choice.get("finish_reason") not in {"stop", "tool_calls"}:
                        reason = "模型响应未正常结束"
                    else:
                        captured.append((call_id, req, choice["message"], False, None))
                if "content" in msg:
                    choice["message"].setdefault("content", msg["content"])
                request = {k: req[k] for k in ("messages", "tools", "model", "reasoning_effort", "enable_thinking")
                           if k in req}
                if zone and re.fullmatch(r"\d{17}", str(stamp)):
                    sent = datetime.strptime(str(stamp), "%Y%m%d%H%M%S%f").replace(tzinfo=zone)
                    # 延迟写入的数据库时间不代表回复时间，保留已核实的请求时间，不猜测结束时间。
                    if ts and ts - sent.timestamp() >= 900:
                        event.pop("timestamp", None)
                    if ts and ts >= sent.timestamp():
                        request["timestamp"] = sent.astimezone(timezone.utc).isoformat()
                events.append({"type": "request", **request})
                result = {"type": "response", "response": response}
                if response.get("created"):
                    result["timestamp"] = datetime.fromtimestamp(response["created"], timezone.utc).isoformat()
                events.append(result)
                event.update(message=choice["message"], finish_reason=choice.get("finish_reason"))
                if response.get("usage"):
                    event["usage"] = response["usage"]
        events.append(event)
    if not any(e["type"] == "request" for e in events):
        # 旧会话只有会话级上下文，不能据此合成逐次响应和用量。
        context = [{"role": "system", "content": session["system_prompt"]}] if session.get("system_prompt") else []
        events.insert(0, {"type": "request", "model": session.get("model"), "tools": session.get("tools") or [],
                          "messages": context})
    if len(turns) > 1 and not captured and not reason:
        reason = "多轮会话缺少真实请求"
    return hermes_events_to_actf(events), session.get("model") or "unknown", reason, events


def _dsh(task: Path, path: Path):
    """将 SDK 保存的 DeepSeek 事件还原为 Roller 的请求和 session.event 通知。"""
    events = []
    model = "unknown"
    reason = None
    request_at = None
    requests = {}
    for row in _proxy_rows(task):
        res = row["res"]
        parts = res.get("chunks") or [res.get("json")]
        # 同一响应的多个分块可重复携带 ID。只有跨请求重复的 ID 才算歧义。
        ids = {(part.get("message") or part).get("id") for part in parts if isinstance(part, dict)}
        for rid in ids - {None, ""}:
            requests[rid] = None if rid in requests else row["req"]
    opener = zstandard.open if path.suffix == ".zstd" else open
    with opener(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            event = json.loads(line)
            kind = event["type"]
            if kind == "session" and event.get("id"):
                events.append({"type": "metadata", "schema": "roller.deepseek-events/v1", "session_id": event["id"]})
            elif kind == "request/header":
                model = event["data"]["header"]["config"]["model"]
                if events and events[0]["type"] == "metadata":
                    events[0]["model"] = model
            elif "data" in event:
                if kind == "step/start":
                    request_at = None
                # 最终消息才携带响应 ID。先记住首个响应块的位置，无分块时用最终消息的位置。
                if request_at is None and kind in {
                    "assistant/chunk", "reasoning-chunks", "text-chunks", "tool-call-chunks", "assistant/message",
                }:
                    request_at = len(events)
                if kind == "assistant/message":
                    # request/header 只是会话级定义。用 SDK 保存的响应 ID 逐轮取真实请求。
                    source = event["data"]["message"].get("source") or {}
                    rid = (source.get("replayState") or {}).get("response", {}).get("responseId")
                    req = requests.pop(rid, None)
                    if not req or req.get("model") != model or not req.get("messages"):
                        raise ValueError("DSH 缺少唯一匹配的代理请求")
                    # Roller 的 DeepSeek 转换器从 messages 和 function 读取系统提示词与工具。
                    # 仅转换 Anthropic 请求中实际存在的字段，保留原有的 Chat 工具定义。
                    body = dict(req)
                    system = body.pop("system", None)
                    if system:
                        if isinstance(system, list):
                            system = "\n".join(block["text"] for block in system)
                        body["messages"] = [{"role": "system", "content": system}, *req["messages"]]
                    if "tools" in body:
                        body["tools"] = []
                        for tool in req["tools"]:
                            if "input_schema" in tool:
                                function = {"name": tool["name"], "parameters": tool["input_schema"]}
                                if "description" in tool:
                                    function["description"] = tool["description"]
                                tool = {"type": "function", "function": function}
                            body["tools"].append(tool)
                    request = {"type": "request", "turn": event["data"]["turn"], "body": body}
                    events.insert(request_at, request)
                    request_at = None
                if kind.startswith("compaction/"):
                    reason = "上下文已压缩"
                op = event.get("surfaceOp")
                if isinstance(op, dict):
                    event["surfaceOp"] = op["op"]
                events.append({"type": "notification", "method": "session.event", "payload": {"event": event}})
    try:
        return deepseek_events_to_actf(events), model, reason, events
    except ValueError as exc:
        # Roller 拒绝历史替换等事件。保留原始语义，不跳过事件强行拼接。
        for entry in reversed(events):
            event = entry.get("payload", {}).get("event", {})
            if event.get("type") == "turn/end":
                end = event["data"].get("reason") or {}
                error = end.get("error")
                if end.get("kind") == "error" and isinstance(error, dict) and error.get("code"):
                    return None, model, f"{error['code']}：{exc}", events
                break
        return None, model, str(exc), events


def _taichu(path: Path):
    """只投影真实的输入、模型回复和工具结果，跳过重复的消息引用和运行检查点。"""
    rows = []
    model = "unknown"
    context = None
    reason = None
    with path.open("rb") as stream:
        for line in stream:
            if not line.strip():
                continue
            event = json.loads(line)
            kind, data = event["event"], event["payload"]
            if kind == "model_input" and context is None:
                context = data
                continue
            if kind == "context_compaction":
                reason = "上下文已压缩"
                continue

            # 账本对同一回复有多种记录，只从 model_output 和 tool_result 各取一次。
            if kind == "message" and data.get("role") == "user":
                msg = data
            elif kind == "model_output":
                msg = dict(data["assistant"], role="assistant")
                model = msg["model"]
                usage = msg.get("usage") or {}
                cache_read = usage.get("cache_read", 0)
                cache_write = usage.get("cache_write", 0)
                cached = cache_read + cache_write
                # TaiChu 的 input 可能已含缓存。用总量反推含缓存输入，再扣除 Roller 会加回的部分。
                msg["usage"] = dict(usage, cacheRead=cache_read, cacheWrite=cache_write)
                if cached:
                    prompt_tokens = usage["total_tokens"] - usage["output"]
                    if prompt_tokens < cached or prompt_tokens not in (usage["input"], usage["input"] + cached):
                        raise ValueError("TaiChu 输入与缓存用量不一致")
                    msg["usage"]["input"] = prompt_tokens - cached
            elif kind == "tool_result":
                msg = tool_result(data["tool_call_id"], data["tool_name"], data["content"], data["is_error"])
            else:
                continue
            rows.append({"type": "message", "timestamp": event.get("timestamp"), "message": msg})
    if context is None:
        raise ValueError("缺少 TaiChu 模型输入")
    tools = [{"type": "function", "function": t} for t in context["tools"]]
    actf = openclaw_events_to_actf(rows, system_prompts=[context["system_prompt"]], tools=tools)
    return actf, model, reason, path


def _jiuwen_rounds(path: Path):
    """history.json 实际为 JSONL。按原生轮次核对工具 ID 或最终回复，排除旁路请求。"""
    rounds = []
    with path.open("rb") as stream:
        for event in map(json.loads, stream):
            kind = event.get("event_type")
            if kind == "chat.usage_metadata":
                usage = event.get("metadata", {}).get("usage_metadata", {})
                rounds.append((usage.get("input_tokens"), usage.get("output_tokens")))
            elif kind == "chat.tool_call":
                if not rounds:
                    raise ValueError("Jiuwen 工具调用缺少对应的模型轮次")
                # 同一轮可能先输出 chat.final 文本，再调用工具，按工具 ID 匹配整轮。
                if not isinstance(rounds[-1], list):
                    rounds[-1] = []
                rounds[-1].append(event["tool_call"]["tool_call_id"])
            elif kind == "chat.final" and rounds and isinstance(rounds[-1], tuple):
                rounds[-1] = event["content"]
    return rounds


def _convert(task: Path, kind: str, path: Path, sid: str, tmp: Path, captured: list):
    """返回 ACTF、模型名、跳过 SFT 的原因和轨迹来源（文件路径或还原后的事件列表）。"""
    if kind in {"opencode", "jiuwenswarm-dev"}:
        rounds = _jiuwen_rounds(path) if kind == "jiuwenswarm-dev" else None
        events, pending = [], set()
        model = retry = stop = None
        for row in _proxy_rows(task):
            req = row["req"]
            if not row["path"].split("?")[0].endswith("/chat/completions"):
                continue
            if kind == "opencode":
                # 标题生成和主任务共用 session id，但没有主任务的工具定义。
                if (row.get("headers") or {}).get("x-session-id") != sid or not req.get("tools"):
                    continue
            response = _chat_response(row["res"])
            if not response:
                if pending:
                    retry = req["messages"]
                continue
            choice = response["choices"][0]
            reply = choice["message"]
            ids = [c["id"] for c in reply.get("tool_calls") or []]
            finish = choice.get("finish_reason")
            if rounds is not None:
                if len(captured) == len(rounds):
                    break
                expected = rounds[len(captured)]
                if isinstance(expected, list):
                    # 并行工具的原生事件可能乱序，实际训练顺序仍取代理响应。
                    if sorted(expected) != sorted(ids):
                        if pending and ids:
                            retry = req["messages"]
                        continue
                elif isinstance(expected, tuple):
                    # 只有用量、没有原生回复时，用主请求的双向 token 数定位边界，不训练该轮。
                    usage = response.get("usage") or {}
                    if (not req.get("tools") or None in expected
                            or expected != (usage.get("prompt_tokens"), usage.get("completion_tokens"))):
                        continue
                    stop = "missing_reply"
                elif ids or not reply.get("content") or not expected:
                    continue
                elif expected != reply["content"]:
                    # 仅识别 Jiuwen 附加的重试和待办提示，不把提示写入模型回复。
                    text = re.sub(r"^(?:\n\n⚠️ 模型调用异常 \[流式超时\]，将在 [\d.]+ 秒后进行第 \d+/\d+ 次重试\.\.\.)+", "", expected)
                    if text.partition("\n\n本轮仍未完成的待办：")[0] != reply["content"]:
                        continue
            if finish in {"length", "max_tokens"}:
                stop = finish
            elif finish not in {"stop", "tool_calls"}:
                raise ValueError("主会话回复未完整结束")
            messages = req["messages"]
            # 仅投影本轮新增消息。完整的历史窗口由 build_segments 按请求重新读取。
            start = next((i + 1 for i in range(len(messages) - 1, -1, -1)
                          if messages[i]["role"] == "assistant"), 0)
            if not events:
                model = req["model"]
                events.append({"session_id": sid, "type": "request", "tools": req.get("tools", []),
                               "messages": [m for m in messages if m["role"] == "system"]})
            new = [m for m in messages[start:] if m["role"] in {"user", "tool"}]
            # 重试可能插入无工具的 assistant。只复用两次请求都有的同一批结果。
            if retry and not any(m["role"] == "tool" for m in new):
                previous = [m for m in retry if m["role"] == "tool" and m["tool_call_id"] in pending]
                if previous == [m for m in messages[:start] if m["role"] == "tool" and m["tool_call_id"] in pending]:
                    new = previous + new
            retry = None
            results = [m["tool_call_id"] for m in new if m["role"] == "tool"]
            if len(results) != len(pending) or set(results) != pending or (not stop and len(ids) != len(set(ids))):
                raise ValueError("工具调用与下一轮结果不匹配")
            if stop:
                events.extend({"type": "message", "message": m} for m in new if m["role"] == "tool")
                break
            pending = set(ids)
            events.extend({"type": "message", "message": m} for m in new)
            created = response.get("created")
            events.append({"type": "message", "message": reply, "usage": response.get("usage"),
                           "finish_reason": choice["finish_reason"], "timestamp": created * 1000 if created else None})
            captured.append((row["id"], reply, None))
        if not captured or (rounds is not None and not stop and len(captured) != len(rounds)):
            raise ValueError("主会话与代理记录无法逐轮匹配")
        return hermes_events_to_actf(events), model, stop, events
    if kind == "openclaw":
        return _openclaw(task, path, sid, tmp)
    if kind == "hermes":
        return _hermes(task, path, captured)
    if kind == "dsh":
        return _dsh(task, path)
    if kind == "taichu":
        return _taichu(path)
    if kind == "pi":
        session = read_pi_session(path, session_id=sid)
        actf = convert_pi_session_trace(session)
        model = next((m["model"] for m in session.messages() if m.get("model")), "unknown")
        # Pi 的 SFT 按模型调用分段。这里只校验并记录不可用原因，不把分段混入普通 SFT。
        try:
            verify_pi_session_sft(session, path)
        except SFTConversionError as exc:
            actf["sft_unavailable_reason"] = str(exc)
        return actf, model, actf.get("sft_unavailable_reason") or "Pi 仅支持逐次调用分段", path

    if kind == "claude-code":
        # 子 Agent 的记录合并进主轨迹，匹配代理请求时仍只认主会话的响应 ID。
        children = sorted(p for p in (path.with_suffix("") / "subagents").rglob("*.jsonl") if not p.is_symlink())
        if children:
            rows = combine_session_files([path, *children], tmp / "trace.jsonl")
            path = tmp / "trace.jsonl"
        else:
            rows = read_jsonl(path)
        replies = [r["message"] for r in rows if r.get("type") == "assistant" and not r.get("isSidechain")]
        ids = {m["id"] for m in replies if m.get("id")}
        requests = (row["req"] for row in _proxy_rows(task, ids))
        actf = convert_claude_code_trace(rows, requests, ordered=bool(children))
        model = next((m["model"] for m in replies if m.get("model") and m["model"] != "<synthetic>"), "unknown")
        compacted = any(r.get("subtype") == "compact_boundary" and not r.get("isSidechain") for r in rows)
        reason = "上下文已压缩" if compacted else None
        if actf["tools"] is None:
            reason = "缺少可核对的工具定义"
        return actf, model, reason, path

    # Codex 的工具定义属于每一次 Responses 请求，包括没有工具调用的最后一轮。
    rows = read_jsonl(path)
    session_id = rows[0]["payload"]["id"]
    boundaries = [r["payload"] for r in rows if r["type"] == "compacted"]
    pending = iter(boundaries)
    compact = next(pending, None)
    boundary = None
    snapshots = []
    for row in _proxy_rows(task):
        if not session_id or not row["path"].split("?")[0].endswith("/responses"):
            continue
        # Codex 的父子请求共用 prompt_cache_key，只有 thread-id 能分开。旧版未记录时沿用原匹配。
        headers = {k.lower(): v for k, v in (row.get("headers") or {}).items()}
        if (headers.get("thread-id") or row["req"].get("prompt_cache_key")) != session_id:
            continue
        res = row["res"]
        completed = next((c for c in res.get("chunks") or [] if c.get("type") == "response.completed"), None)
        response = (completed or {}).get("response") or res.get("json") or {}
        if not completed and response.get("status") != "completed":
            continue
        if boundaries:
            # 用原生压缩事件核对摘要回复，不能把无工具的普通回答一并过滤。
            output = response.get("output") or []
            text = _content_text(output[-1].get("content")) if output else ""
            if (compact and text and not row["req"].get("tools")
                    and (compact.get("message") or "").endswith(text)):
                boundary = compact.get("window_id")
                if boundary:
                    compact = next(pending, None)
                continue
            captured.append((row.get("id"), output, boundary))
            boundary = None
        snapshots.append({"seq": len(snapshots) + 1, "snapshot": tool_snapshot(row["req"])})
    events = [r["payload"].get("type") for r in rows if r["type"] == "event_msg"]
    actf = convert_codex_trace(rows, snapshots)
    model = next((r["payload"]["model"] for r in rows if r["type"] == "turn_context"
                  and r["payload"].get("model")), "unknown")
    reason = None
    if boundaries:
        reason = "上下文已压缩"
        if (compact or boundary or len(captured) != len(actf["steps"])
                or actf["tools_capture"]["status"] not in {"captured", "changed"}):
            reason = "压缩会话的模型请求或工具定义无法完整核对"
    if "turn_aborted" in events:
        reason = "会话中断"
    return actf, model, reason, path


def _segment_calls(task, trace, steps, kind, *, prefix=False):
    """按主会话响应 ID 读取真实请求。流式处理，避免同时载入所有带图片的请求。"""
    if kind == "taichu":
        # 账本省略图片或脱敏参数时，只采用逐轮核对过的真实请求。
        with trace.open("rb") as stream:
            omitted = any(b"[image payload omitted]" in line for line in stream)
        redacted = any(isinstance(v, dict) and v.get("redacted") is True
                       for step in steps for c in step["assistant_content"]["tool_calls"] if c["name"] == "edit"
                       for edit in c["arguments"].get("edits", [c["arguments"]])
                       for v in (edit.get("old_text"), edit.get("new_text")))
        if omitted or redacted:
            matched = 0
            for row in _proxy_rows(task):
                if not row["path"].split("?")[0].endswith("/chat/completions"):
                    continue
                response = _chat_response(row["res"])
                if not response:
                    continue
                choice = response["choices"][0]
                reply = choice["message"]
                expected = steps[matched]["assistant_content"]
                ids = [c["id"] for c in reply.get("tool_calls") or []]
                if ids != [c["id"] for c in expected["tool_calls"]] or (
                        not ids and reply.get("content") != expected["content"]):
                    continue
                if choice.get("finish_reason") not in {"stop", "tool_calls"}:
                    raise SFTConversionError("TaiChu 代理回复未完整结束")
                # 仅还原同一 edit 调用中类型、长度都吻合的脱敏字段，其余参数仍逐项校验。
                for call, tool in zip(reply.get("tool_calls") or [], expected["tool_calls"]):
                    fn = call["function"]
                    if fn["name"] != "edit" or tool["name"] != "edit":
                        continue
                    args, raw = tool["arguments"], json.loads(fn["arguments"])
                    # TaiChu 账本只保存 schema 内的字段。同一调用保留模型实际传入的参数，包括失败的编辑。
                    if set(args) == {"path"} and args["path"] == raw.get("path"):
                        args.update({k: raw[k] for k in ("oldText", "newText") if k in raw})
                    for edit, original in zip(args.get("edits", [args]), raw.get("edits", [raw])):
                        if "all" in original and "all" not in edit and "edits" in args:
                            edit["all"] = original["all"]
                        for key in ("old_text", "new_text"):
                            text = original.get(key)
                            if (isinstance(text, str)
                                    and edit.get(key) == {"redacted": True, "kind": "string", "chars": len(text)}):
                                edit[key] = text
                yield row["id"], row["req"], reply, False, None
                matched += 1
                if matched == len(steps):
                    return
            raise SFTConversionError(f"TaiChu 仅匹配 {matched}/{len(steps)} 次调用")
        # 即使没有 context_compaction，TaiChu 也可能把旧工具结果改成节选。
        # 逐次使用账本中的真实输入，按 attempt_id 配对，检查点不算新回复。
        request = boundary = None
        with trace.open("rb") as stream:
            for event in map(json.loads, (line for line in stream if line.strip())):
                data = event["payload"]
                if event["event"] == "context_compaction":
                    boundary = event.get("entryId")
                elif event["event"] == "model_input":
                    request = data
                elif event["event"] == "model_output":
                    if not request or not data.get("attempt_id") or data["attempt_id"] != request.get("attempt_id"):
                        raise SFTConversionError("TaiChu 请求和回复无法配对")
                    # ACTF 已跳过空的失败尝试。只跳过同一 attempt_id 的空错误，压缩边界留给重试。
                    if data["assistant"].get("stop_reason") == "error" and not data["assistant"].get("content"):
                        request = None
                        continue
                    messages = [{"role": "system", "content": request["system_prompt"]}]
                    for msg in request["messages"]:
                        if msg["role"] == "toolResult":
                            msg = dict(msg, role="tool")
                        elif msg["role"] == "assistant":
                            text, thinking, calls = _assistant_parts(msg["content"])
                            msg = dict(msg, content=text, reasoning_content=thinking, tool_calls=calls)
                        messages.append(msg)
                    text, thinking, calls = _assistant_parts(data["assistant"]["content"])
                    reply = dict(role="assistant", content=text, reasoning_content=thinking, tool_calls=calls)
                    tools = [{"type": "function", "function": t} for t in request["tools"]]
                    yield data["attempt_id"], dict(messages=messages, tools=tools), reply, False, boundary
                    request = boundary = None
        return
    ids = []
    if kind == "claude-code":
        if any(s["extra"].get("is_sidechain") or s["extra"].get("model") == "<synthetic>" for s in steps):
            raise SFTConversionError("Claude 主会话混入子会话或非模型回复")
        ids = [s["extra"]["message_id"] for s in steps]
    # 以原生事件顺序定位压缩后的首条回复，避免将代理本地时间与会话 UTC 时间直接比较。
    boundaries, cwd, boundary = {}, {}, None
    for event in read_jsonl(trace):
        if event.get("isSidechain"):
            continue
        if kind == "openclaw":
            msg = event.get("message") or {}
            if event.get("type") == "compaction":
                boundary = event["id"]
            elif msg.get("role") == "assistant" and msg.get("responseId"):
                ids.append(msg["responseId"])
                if boundary:
                    boundaries[ids[-1]] = boundary
                    boundary = None
                if prefix and len(ids) == len(steps):
                    break
            elif prefix and msg.get("role") == "assistant":
                raise SFTConversionError("截断前的回复缺少响应 ID")
        elif kind == "dsh":
            native = event.get("payload", {}).get("event", {})
            if native.get("type") == "assistant/message":
                ids.append(native["data"]["message"]["source"]["replayState"]["response"]["responseId"])
        elif event.get("subtype") == "compact_boundary":
            boundary = event["uuid"]
        elif event.get("type") == "assistant" and event["message"].get("id"):
            rid = event["message"]["id"]
            cwd[rid] = event.get("cwd")
            if boundary:
                boundaries[rid] = boundary
                boundary = None
    if len(ids) != len(steps) or len(set(ids)) != len(ids) or not all(ids):
        raise SFTConversionError("主会话响应 ID 无法逐步匹配")
    for i, row in enumerate(_proxy_rows(task, set(ids))):
        if i >= len(ids):
            raise SFTConversionError("主会话响应 ID 重复")
        res = row["res"]
        if row["path"].split("?")[0].endswith("/completions"):
            response = _chat_response(res)
            if not response or response.get("id") != ids[i] or response["choices"][0].get("finish_reason") not in {"stop", "tool_calls"}:
                raise SFTConversionError(f"第 {i+1} 步 Chat 响应不完整或顺序不符")
            yield row["id"], row["req"], response["choices"][0]["message"], False, boundaries.get(ids[i])
            continue
        if not row["path"].split("?")[0].endswith("/messages"):
            raise SFTConversionError("无法验证该协议的分段请求")
        reply = res.get("json") or {}
        if res.get("chunks"):
            blocks, args, complete = {}, {}, False
            for chunk in res["chunks"]:
                chunk_type, index = chunk.get("type"), chunk.get("index")
                if chunk_type == "message_start":
                    reply = dict(chunk["message"])
                elif chunk_type == "content_block_start":
                    blocks[index] = dict(chunk["content_block"])
                elif chunk_type == "content_block_delta":
                    delta = chunk["delta"]
                    if "partial_json" in delta:
                        args[index] = args.get(index, "") + delta["partial_json"]
                    for key in ("text", "thinking"):
                        if key in delta:
                            blocks[index][key] = blocks[index].get(key, "") + delta[key]
                elif chunk_type == "message_delta":
                    reply.update(chunk["delta"])
                elif chunk_type == "message_stop":
                    complete = True
            if not complete:
                raise SFTConversionError("Anthropic 代理响应没有完整结束")
            for index, raw in args.items():
                if raw:
                    blocks[index]["input"] = json.loads(raw)
            reply["content"] = [blocks[j] for j in sorted(blocks)]
        if reply.get("id") != ids[i]:
            raise SFTConversionError(f"第 {i+1} 步 Anthropic 响应 ID 不匹配")
        if reply.get("stop_reason") not in {"end_turn", "tool_use", "stop_sequence"}:
            raise SFTConversionError(f"第 {i+1} 步 Anthropic 响应未正常结束（{reply.get('stop_reason')}）")
        # Claude Code 落盘时可能省略当前目录的 cd，或把 Write 正文中的 Unicode 转义解成字符。
        # 只在变换后与落盘值完全一致时恢复模型原文，其他差异仍交给分段校验。
        if kind == "claude-code":
            directory = cwd.get(ids[i])
            tools = {(b["id"], b["name"]): b["input"] for b in reply["content"] if b["type"] == "tool_use"}
            for tool in steps[i]["assistant_content"]["tool_calls"]:
                args = tools.get((tool["id"], tool["name"]))
                if not isinstance(args, dict):
                    continue
                recorded = tool["arguments"]
                if tool["name"] == "Bash" and directory and isinstance(args.get("command"), str):
                    raw = args["command"]
                    if re.sub(r"(^|; )cd " + re.escape(directory) + r" && ", r"\1", raw, count=1) == recorded.get("command"):
                        recorded["command"] = raw
                elif tool["name"] == "Write" and isinstance(args.get("content"), str):
                    raw = args["content"]
                    if raw != recorded.get("content") and re.sub(
                        r"(?<!\\)\\u([0-9a-fA-F]{4})", lambda m: chr(int(m[1], 16)), raw
                    ) == recorded.get("content"):
                        recorded["content"] = raw
        yield row["id"], row["req"], reply, True, boundaries.get(ids[i])


def _sessions(stats: dict, task: Path, codex_children=None):
    """统计只选一条轨迹。多问题任务按本次执行记录补齐同一主助手的会话。"""
    kind = stats["harness"]
    runs = {}
    for file in (task / "logs/trajectories").glob("*/*.json"):
        try:
            record = json.loads(file.read_bytes())
            runs[file.stem + "_" + file.parent.name] = (record["agent_name"], record["query"].strip())
        except (OSError, ValueError, KeyError, AttributeError, TypeError):
            continue
    for agent in stats["agents"]:
        if not agent["trajectory"]:
            continue
        path = Path(agent["trajectory"]).resolve()
        if kind == "opencode":
            with _open_db(path) as db:
                for sid, in db.execute("SELECT id FROM session WHERE agent=? AND parent_id IS NULL",
                                       (agent["agent"],)):
                    yield path, sid
            continue
        if path.suffix == ".sqlite":
            with _open_db(path) as db:
                for sid, in db.execute("SELECT DISTINCT session_id FROM transcript_events ORDER BY session_id"):
                    yield path, sid
            continue
        queries = {key: text for key, (name, text) in runs.items() if name == agent.get("agent") and text}
        paths = {path}
        # Codex、DSH 的工作目录带有会话名和 run_id；其余框架用首条用户输入核对归属。
        if kind == "codex":
            # 子线程与父线程共用 cwd，统计选中的最新文件可能是子线程。沿明确的父 ID 回溯，
            # 缺少父文件或 ID 冲突时不能把子线程当作主会话，也不能按时间另猜一个。
            sessions = next((p for p in path.parents if p.name == "sessions"), path.parent)
            threads, parents = {}, {}
            paths.clear()
            for p in sessions.rglob("rollout-*.jsonl"):
                if p.is_symlink():
                    continue
                try:
                    with p.open("rb") as stream:
                        meta = json.loads(stream.readline())["payload"]
                    tid = meta["id"]
                    source = meta.get("source")
                    child = source.get("subagent") if isinstance(source, dict) else None
                    spawn = child.get("thread_spawn") if isinstance(child, dict) else None
                    parent = meta.get("parent_thread_id") or (spawn or {}).get("parent_thread_id")
                    if child is not None or parent:
                        parents[p] = parent
                    elif len(queries) > 1 and Path(meta["cwd"]).name in queries:
                        paths.add(p)
                    threads[tid] = None if tid in threads else p
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    continue
            if codex_children is not None:
                for child_path, parent in parents.items():
                    if parent and threads.get(parent):
                        codex_children.setdefault(threads[parent], set()).add((child_path, parent))
            seen = set()
            while path in parents and path not in seen:
                seen.add(path)
                path = threads.get(parents[path])
            if path and path not in seen:
                paths.add(path)
            else:
                print("[roller] Codex 无法唯一定位父会话，跳过该子线程", file=sys.stderr)
        elif len(queries) > 1 and kind == "dsh":
            # 布局: <sessions>/<encoded-cwd>/<agent>-<session_name>/session.v4.jsonl.zstd
            # 会话名在叶子目录里(agent-<session_name>), 路径上没有 <agent>/<session_name>/ 两层。
            agent_name = agent.get("agent") or ""
            root = next((p for p in path.parents if p.name == "sessions"), None)
            if root is not None:
                for p in root.glob("*/*/session*.jsonl.zst*"):
                    leaf = p.parent.name
                    session = (
                        leaf[len(agent_name) + 1:]
                        if agent_name and leaf.startswith(agent_name + "-") else leaf
                    )
                    if p.is_symlink():
                        continue
                    if session in queries or any(session.startswith(q + "_") for q in queries):
                        paths.add(p)
        elif len(queries) > 1:
            if kind == "taichu" and path.parent.name == "session-transcripts":
                candidates = path.parents[3].glob("*_workspace/.taichu/session-transcripts/*.jsonl")
            else:
                candidates = path.parent.glob("session_*.json" if kind == "hermes" else "*.jsonl")
            for p in candidates:
                if p in paths or p.is_symlink() or p.name.endswith((".trajectory.jsonl", ".calls.jsonl")):
                    continue
                try:
                    with p.open("rb") as stream:
                        if kind == "hermes":
                            if _hermes_query(p.parents[1], json.load(stream)) in queries.values():
                                paths.add(p)
                            continue
                        for event in (json.loads(line) for line in stream if line.strip()):
                            if event.get("isSidechain"):
                                break
                            msg = event.get("message") or event.get("payload") or event
                            if isinstance(msg, dict) and msg.get("role") == "user":
                                if _text(msg.get("content")).strip() in queries.values():
                                    paths.add(p)
                                break
                except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
                    continue  # 相邻文件可能未写完，不能影响已有主会话。
        for candidate in sorted(paths):
            sid = candidate.parent.name if kind == "jiuwenswarm-dev" else ""
            if kind == "pi":
                with candidate.open("rb") as stream:
                    sid = json.loads(stream.readline())["id"]
            elif kind == "dsh" and len(paths) > 1:
                # 同名文件 session.v4.jsonl.zstd 无法区分样本目录, 用叶子目录 <agent>-<session>。
                sid = candidate.parent.name
            yield candidate, sid


def _subagent_events(kind, path, steps, codex_children):
    """只导出能核实归属的子会话，原生记录单独保存，不参与主助手的 SFT 和评分。"""
    if kind == "codex":
        for child, parent in sorted(codex_children.get(path, ())):
            events = read_jsonl(child)
            for event in events:
                yield {"parent_session_id": parent, "session_id": events[0]["payload"]["id"], "record": event}
    elif kind == "openclaw" and path.suffix == ".jsonl":
        # 主会话的委派结果只有 childSessionKey，子会话的运行日志才把这个 key 映射到文件 ID。
        keys = set()
        for step in steps:
            for result in step.get("observation", []):
                if result.get("toolName") != "sessions_spawn":
                    continue
                try:
                    data = json.loads(_text(result.get("content")))
                except ValueError:
                    continue
                if isinstance(data, dict) and data.get("childSessionKey"):
                    keys.add(data["childSessionKey"])
        if not keys:
            return
        for sidecar in sorted(path.parent.glob("*.trajectory.jsonl")):
            child = sidecar.with_name(sidecar.name.removesuffix(".trajectory.jsonl") + ".jsonl")
            if child == path or child.is_symlink() or sidecar.is_symlink() or not child.is_file():
                continue
            try:
                with sidecar.open("rb") as stream:
                    header = json.loads(stream.readline())
            except (OSError, ValueError):
                continue
            if not isinstance(header, dict) or header.get("sessionKey") not in keys or header.get("sessionId") != child.stem:
                continue
            for event in read_jsonl(child):
                yield {"parent_session_id": path.stem, "session_id": child.stem,
                       "session_key": header["sessionKey"], "record": event}
    elif kind == "hermes":
        db_path = path.parents[1] / "state.db"
        if not db_path.is_file():
            return
        with _open_db(db_path) as db:
            columns = {r[1] for r in db.execute("PRAGMA table_info(sessions)")}
            if not {"id", "source", "parent_session_id"} <= columns:
                return
            # 数据库只证明父子关系。并行派发时不能靠时间推断每条 delegate_task 的归属。
            parent = json.loads(path.read_bytes())["session_id"]
            db.row_factory = sqlite3.Row
            for row in db.execute("SELECT m.* FROM messages m JOIN sessions s ON m.session_id=s.id "
                                  "WHERE s.source='subagent' AND s.parent_session_id=? ORDER BY m.id", (parent,)):
                msg = {k: row[k] for k in ("role", "content", "tool_call_id", "tool_calls", "tool_name",
                       "reasoning", "reasoning_content", "finish_reason") if k in row.keys() and row[k] is not None}
                if msg.get("tool_calls"):
                    msg["tool_calls"] = json.loads(msg["tool_calls"])
                event = {"type": "message", "message": msg}
                if "timestamp" in row.keys() and row["timestamp"] is not None:
                    event["timestamp"] = datetime.fromtimestamp(row["timestamp"], timezone.utc).isoformat()
                yield {"parent_session_id": parent, "session_id": row["session_id"], "record": event}


def _sample_usage(kind: str, steps: list, sample: Path, sid: str) -> dict:
    """只汇总当前样本。任务统计可能包含多个会话，不能直接当作单个样本的用量。"""
    usage = {}
    if kind == "pi":
        # Pi 的 ACTF 不含 token 数，从已导出的原始轨迹中只取选中分支的助手回复。
        session = read_pi_session(sample / "trace.jsonl", session_id=sid)
        for message in session.messages():
            if message["role"] != "assistant" or not isinstance(message.get("usage"), dict):
                continue
            for field, key in (("input", "input_tokens"), ("output", "output_tokens"),
                               ("cacheRead", "cache_read_tokens"), ("cacheWrite", "cache_write_tokens"),
                               ("totalTokens", "total_tokens")):
                value = message["usage"].get(field)
                if type(value) is int and value >= 0:
                    usage[key] = usage.get(key, 0) + value
        return usage

    metrics = [s.get("metric") or {} for s in steps]
    for field, key in (("prompt_tokens_len", "input_tokens"), ("completion_tokens_len", "output_tokens"),
                       ("cache_read_tokens", "cache_read_tokens"), ("cache_write_tokens", "cache_write_tokens")):
        values = [m.get(field, m.get(field + "_len")) for m in metrics]
        if values and all(type(n) is int and n >= 0 for n in values):
            usage[key] = sum(values)
    if "input_tokens" in usage and "output_tokens" in usage:
        usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
    # 这些框架在 ACTF 中已把缓存计入输入，在 Roller 用量表中则单独列出。
    if kind in {"openclaw", "claude-code", "dsh"} and "input_tokens" in usage:
        usage["input_tokens"] -= usage.get("cache_read_tokens", 0) + usage.get("cache_write_tokens", 0)
    return usage


def export_roller(stats: dict, task: Path, output: Path, *, allow_valid_prefix=True) -> None:
    """从任务目录读取代理记录，按主轨迹转换，最后汇总通过校验的 SFT。"""
    kind = stats["harness"]
    if kind == "openclaw-tui":
        kind = "openclaw"
    codex_children = {}
    paths = list(dict.fromkeys(_sessions(stats, task, codex_children)))
    if not paths:
        print(f"[roller] {kind} 未找到主会话，跳过转换")
        return

    sfts = []
    segments = []
    written = 0
    for i, (path, sid) in enumerate(paths):
        try:
            with TemporaryDirectory(prefix="roller-") as temp:
                captured = []
                actf, model, reason, trace = _convert(task, kind, path, sid, Path(temp), captured)
                # 单会话直接展示在 roller/ 下，多会话按模型和会话分目录，避免同名覆盖。
                sample = output
                if len(paths) > 1:
                    name = f"{i:08d}_{safe_component(stats['task'])}__{safe_component(sid or path.stem)}"
                    sample = output / "samples" / safe_component(model) / name
                sample.mkdir(parents=True, exist_ok=True)
                if isinstance(trace, Path):
                    shutil.copyfile(trace, sample / "trace.jsonl")
                else:
                    write_jsonl(sample / "trace.jsonl", trace)
            if actf is None:
                raise ValueError(reason)
            steps = actf["steps"]
            if not steps and kind != "pi":
                raise ValueError("缺少有效的 Assistant 消息")
            # 有效轨迹不一定适合训练。缺少上下文或最后一轮仍在等工具结果时保留 ACTF。
            windows, sft = [], None
            cut = stop = None
            if (allow_valid_prefix and kind in {"opencode", "jiuwenswarm-dev"}
                    and reason in {"length", "max_tokens", "missing_reply"}):
                cut, stop, reason = len(steps), reason, None
            if (allow_valid_prefix and stats["harness"] == "openclaw-tui"
                    and reason in (None, "上下文已压缩", "会话异常终止")):
                # 空的 length 回复会被 ACTF 略过，截断位置以原生事件为准。
                replies = (e["message"] for e in read_jsonl(sample / "trace.jsonl")
                           if e.get("type") == "message" and e["message"].get("role") == "assistant")
                for j, reply in enumerate(replies):
                    if reply.get("stopReason", reply.get("stop_reason")) in {"length", "max_tokens"}:
                        cut, stop = j, reply.get("stopReason", reply.get("stop_reason"))
                        if not cut:
                            reason = "首轮回复截断"
                        break
            if not cut and reason in (None, "上下文已压缩") and steps and (
                steps[-1]["assistant_content"].get("tool_calls")
                or steps[-1]["metric"].get("stop_reason") in INCOMPLETE_STOPS
            ):
                reason = "会话未正常收尾"
            try:
                if cut and kind == "openclaw":
                    # 工具调用丢失时，只保留此前已闭合的步骤。原始 ACTF 保持完整。
                    for j, step in enumerate(steps[:cut]):
                        calls = [c["id"] for c in step["assistant_content"]["tool_calls"]]
                        results = [r["toolCallId"] for r in step["observation"]]
                        if len(set(calls)) != len(calls) or len(calls) != len(results) or set(calls) != set(results):
                            if not j:
                                raise SFTConversionError("首轮工具调用与结果未一一对应")
                            cut, stop = j, "tool_mismatch"
                            break
                    steps = steps[:cut]
                    captured = _segment_calls(task, sample / "trace.jsonl", steps, kind, prefix=True)
                    reason = None
                elif kind == "taichu" or (reason == "上下文已压缩" and kind in {"claude-code", "openclaw", "dsh"}):
                    captured = _segment_calls(task, sample / "trace.jsonl", steps, kind)
                elif kind in {"codex", "opencode", "jiuwenswarm-dev"} and captured:
                    # 长会话的每次请求都带着旧上下文，只缓存响应，按请求 ID 逐条读取输入。
                    replies = {rid: (reply, boundary) for rid, reply, boundary in captured}
                    captured = ((rid, row["req"], replies[rid][0], False, replies[rid][1])
                                for row in _proxy_rows(task) if (rid := row.get("id")) in replies)
                if captured and reason in (None, "上下文已压缩"):
                    windows = build_segments(steps, captured, jiuwen=kind == "jiuwenswarm-dev",
                                             openclaw=stats["harness"] == "openclaw-tui")
                    if len(windows) == 1 and not cut and kind in {"opencode", "jiuwenswarm-dev", "taichu"}:
                        _, sft = windows.pop()
                        sft.pop("target_start_index")
                    elif len(windows) == 1 and not reason and not cut:
                        windows = []
                    reason = None
                if not reason and not windows and sft is None:
                    sft = actf_to_sft(actf)
            except (ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
                reason = f"SFT 校验失败：{exc}"
            atomic_write_json(sample / "trace_ACTF.json", actf)
            written += 1
            if reason:
                print(f"{path} 跳过 SFT：{reason}", file=sys.stderr)
            elif windows:
                for meta, record in windows:
                    atomic_write_json(sample / meta["path"], record)
                    segments.append((sample / meta["path"], {
                        "task_id": stats["task"], "model": model, "model_label": model, "harness": stats["harness"],
                        "sample": sample.relative_to(output).as_posix(), "sample_index": i,
                        "bench": None, "category": None, "score": None, "score_key": None,
                        "segment": meta["path"], "window_index": meta["window_index"],
                    }))
            else:
                atomic_write_json(sample / "trace_SFT.json", sft)
                sfts.append(sample / "trace_SFT.json")
        except (ValueError, KeyError, TypeError, AttributeError, sqlite3.Error, zstandard.ZstdError) as exc:
            print(f"[roller] {path} 转换失败：{exc}", file=sys.stderr)
            continue

        # 与 Roller 离线导入一致，ok 表示轨迹已导入。此时 Hive 还没有判定任务成败。
        timing = {k: actf[k] for k in ("started_at", "finished_at") if actf.get(k)}
        if len(timing) == 2:
            try:
                start, end = (datetime.fromisoformat(str(t).replace("Z", "+00:00")) for t in timing.values())
                if end >= start:
                    timing["elapsed_seconds"] = round((end - start).total_seconds(), 3)
            except (ValueError, TypeError):
                pass  # 时间格式异常或时区不一致时保留原值，不推算耗时。
        runtime = {}
        if cut and windows:
            runtime["trajectory_conversion"] = {"status": "partial", "retained_steps": cut,
                                                "stop_reason": stop}
        if reason:
            runtime["trajectory_conversion"] = {"status": "unavailable", "target": "sft", "error": reason}
        info = {
            "schema_version": "roller.sample/v1", "task_id": stats["task"],
            "request_index": i, "sample_index": i, "sample_count": len(paths),
            "harness": stats["harness"], "model": model, "model_label": model,
            "status": "ok", "error": None, "attempts": [],
            "timing": timing,
            "trajectory": {
                "raw": "trace.jsonl", "raw_schema": _RAW_SCHEMAS.get(kind),
                "actf": "trace_ACTF.json", "actf_schema": actf.get("schema_version"),
                "sft": None if reason or windows else "trace_SFT.json",
                **({"sft_segments": [meta for meta, _ in windows]} if windows else {}),
            },
            "runtime": runtime, "provenance": {"import": {"source_path": str(path)}},
        }
        # 附加信息写入失败时，仍要汇总已生成的训练样本并继续处理下一会话。
        try:
            info["usage"] = _sample_usage(kind, actf["steps"], sample, sid)
            atomic_write_json(sample / "info.json", info)
            children = _subagent_events(kind, path, steps, codex_children)
            first = next(children, None)
            if first:
                write_jsonl(sample / "subagents.jsonl", chain((first,), children))
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            print(f"[roller] {path} 写入样本附加信息失败：{exc}", file=sys.stderr)
    if written:
        # Hive 仍从 logs/ 读取原件。另存同一份统计，单独下载 roller/ 时也能查看。
        try:
            atomic_write_json(output / "traj_stats_result.json", stats)
            # Hive 评分按轮记录，首轮可能没有分数。完整保留失败轮和评审依据。
            reviews = task / "logs/evaluator_use.log"
            if reviews.is_file() and reviews.stat().st_size:
                shutil.copyfile(reviews, output / reviews.name)
        except OSError as exc:
            print(f"[roller] 写入统计或评分副本失败：{exc}", file=sys.stderr)
        if segments:
            write_jsonl(output / "sft_segments.jsonl", (json.loads(p.read_bytes()) for p, _ in segments))
            write_jsonl(output / "sft_segments_index.jsonl", (index for _, index in segments))
        # Pi 等没有普通训练样本的情况，保留空的汇总文件。
        write_jsonl(output / "sft.jsonl", (json.loads(p.read_bytes()) for p in sfts))
    print(f"[roller] 会话 {len(paths)}，ACTF {written}，SFT {len(sfts)}，分段 {len(segments)}，转换失败 {len(paths) - written}")
