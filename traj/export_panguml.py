"""在任务目录内复用附件的 PanguML 2.1 转换器，原始轨迹和 Roller 文件只读。"""
from __future__ import annotations

import json
from argparse import Namespace
from collections import Counter, defaultdict
from pathlib import Path

from .export_roller import _proxy_rows, _segment_calls, _sessions
from .panguml import convert_task_outputs_to_panguml as pg
from .pi import read_pi_session
from .sft import INCOMPLETE_STOPS, _responses_tool_call, build_segments
from .storage import atomic_write_json, write_jsonl


def _actf_windows(task, sample, info, sid):
    """Pi 或没有可用 SFT 的会话，直接读取 ACTF 中已有的消息和工具结果。"""
    trace = info["trajectory"]
    actf = json.loads((sample / trace["actf"]).read_bytes())
    system, tools = actf.get("system_prompt"), actf.get("tools")
    injected = set()
    raw = sample / trace["raw"]
    if info["harness"] == "pi":
        session = read_pi_session(raw, session_id=sid)
        # Pi 与 OpenClaw 共用 responseId 和 compaction 事件格式，压缩后优先使用真实的请求窗口。
        if any(e["type"] == "compaction" for e in session.branch):
            steps = actf["steps"]
            try:
                return build_segments(steps, _segment_calls(task, raw, steps, "openclaw")), False
            except ValueError as exc:
                print(f"[panguml] Pi 无法还原分段，保留 ACTF 中的会话记录：{exc}")
        ids = {m["responseId"] for m in session.messages() if m.get("responseId")}
        for row in _proxy_rows(task, ids):
            req = row["req"]
            system = system or req.get("system") or next(
                (m["content"] for m in req.get("messages", []) if m["role"] == "system"), "")
            tools = tools or req.get("tools")
            if system and tools:
                break
    elif info["harness"] in {"openclaw", "openclaw-tui"}:
        with raw.open("rb") as stream:
            for event in map(json.loads, stream):
                msg = event.get("message") or {}
                if msg.get("provider") == "openclaw" and msg.get("model") == "gateway-injected":
                    injected.add(pg._tool_result_text(msg["content"]))

    incomplete = bool(injected)
    messages = [{"role": "system", "content": system or ""}]
    for step in actf["steps"]:
        if (step.get("metric") or {}).get("stop_reason") in INCOMPLETE_STOPS:
            incomplete = True
        if step.get("user_content"):
            messages.append({"role": "user", "content": step["user_content"]})
        reply = step["assistant_content"]
        if reply:
            calls = [_responses_tool_call(c, "tool_calls") for c in reply.get("tool_calls", [])]
            message = {"role": "assistant", "content": reply.get("content", ""),
                       "reasoning_content": reply.get("reasoning_content", ""), "tool_calls": calls}
            if message["content"] in injected:
                message["weight"] = 0
            messages.append(message)
        for result in step.get("observation", []):
            messages.append({"role": "tool", "tool_call_id": result.get("toolCallId", result.get("tool_call_id")),
                             "content": result["content"]})
    return [({}, {"messages": messages, "tools": tools or []})], incomplete


def _roller_segments(task, sample):
    """按真实请求窗口转换。各窗口的系统提示词和工具定义可以不同。"""
    info = json.loads((sample / "info.json").read_bytes())
    path = Path(info["provenance"]["import"]["source_path"])
    trace = info["trajectory"]
    with (sample / trace["raw"]).open("rb") as stream:
        header = json.loads(stream.readline())
    sid = (header.get("session_id") or header.get("id") or (header.get("payload") or {}).get("id")
           or path.stem.removeprefix("session_"))
    windows = trace.get("sft_segments") or [{"path": trace["sft"]}]
    conversion = info.get("runtime", {}).get("trajectory_conversion", {})
    incomplete = conversion.get("status") == "partial"
    if windows[0]["path"]:
        # 长会话按窗口读取，避免同时持有两份完整的分段消息。
        records = (json.loads((sample / meta["path"]).read_bytes()) for meta in windows)
    else:
        # 窗口校验失败时，线性 ACTF 不能还原摘要或被改写的工具结果。
        error = conversion.get("error", "")
        if error and (info["harness"] in {"openclaw-tui", "opencode", "jiuwenswarm-dev"}
                      or info["harness"] in {"codex", "taichu"} and error.startswith(("压缩会话", "SFT 校验失败"))):
            raise ValueError(error)
        pairs, incomplete = _actf_windows(task, sample, info, sid)
        windows, records = zip(*pairs)

    segments, contexts = [], []
    for i, (window, data) in enumerate(zip(windows, records)):
        request_system = None
        # OpenClaw 的普通 SFT 沿用本地脱敏提示词，含缓存分隔符。分段 SFT 已直接来自请求。
        if info["harness"] in {"openclaw", "openclaw-tui"} and not trace.get("sft_segments"):
            with (sample / trace["raw"]).open("rb") as stream:
                ids = {m["responseId"] for event in map(json.loads, stream)
                       if (m := event.get("message") or {}).get("role") == "assistant" and m.get("responseId")}
            req = next((row["req"] for row in _proxy_rows(task, ids)), {})
            request_system = req.get("system") or next(
                (m["content"] for m in req.get("messages", []) if m["role"] == "system"), "")
            data["tools"] = req.get("tools") or []

        # Chat Completions、Responses 和 Anthropic 的工具定义统一成附件所用的 input_schema。
        tools = []
        for tool in data["tools"]:
            namespace = tool["name"] + "." if tool.get("type") == "namespace" else ""
            for item in tool["tools"] if namespace else [tool]:
                fn = item.get("function", item)
                # Codex 的内置工具（如 web_search）只给出 type，不推测其入参。
                name = fn.get("name") or fn["type"]
                tools.append({"name": namespace + name, "description": fn.get("description", ""),
                              "input_schema": fn.get("parameters", fn.get("input_schema", {}))})

        messages = data["messages"]
        for index, msg in enumerate(messages):
            content = msg["content"]
            if not (isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "image_url"
                                                      for b in content)):
                msg["content"] = pg._tool_result_text(content)
            if msg["role"] != "assistant":
                continue
            if index < data.get("target_start_index", 0):
                msg["weight"] = 0
            for call in msg["tool_calls"]:
                if call["type"] == "custom":
                    custom = call.pop("custom")
                    custom["arguments"] = custom.pop("input")
                    call.update(type="function", function=custom)
                fn = call["function"]
                if "namespace" in fn:
                    fn["name"] = fn.pop("namespace") + "." + fn["name"]

        system = messages.pop(0)["content"] if messages[0]["role"] == "system" else ""
        # Jiuwen 压缩后的摘要可能是第二条 system，按原顺序保留在系统提示词中。
        while messages and messages[0]["role"] == "system":
            system += "\n\n" + messages.pop(0)["content"]
        if request_system is not None:
            system = pg._tool_result_text(request_system)
        # Hermes 将摘要写在历史助手消息中。按附件的压缩格式把摘要放在窗口开头，保留同条工具调用。
        first = messages[0]
        if first["role"] == "assistant" and first.get("weight") == 0 and first["content"].startswith(
                ("[CONTEXT COMPACTION", "[PRIOR CONTEXT")):
            summary = {"role": "user", "content": first["content"]}
            if first["tool_calls"] or first["reasoning_content"]:
                first["content"] = ""
                messages.insert(0, summary)
            else:
                messages[0] = summary
        segments.append(pg.TrajectorySegment(
            (info["timing"].get("started_at") or "N/A")[:10], info["model"], pg._normalize_messages(messages),
            None, window.get("boundary_event_id"),
            windows[i + 1].get("boundary_event_id") if i + 1 < len(windows) else None))
        contexts.append((system, tools))
    return path, sid, segments, contexts, incomplete


def _last_review(task, queries):
    """按原始问题关联会话，只在归属唯一时回填该问题最后一次有效评分。"""
    path = task / "logs/evaluator_use.log"
    latest = defaultdict(dict)
    if path.is_file():
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get("agent_name") not in (None, "main"):
                    continue
                # Hive 评审日志通常只有 run_id 和原始问题。相同问题出现在多个会话时不靠顺序推断。
                query = row.get("query")
                if not isinstance(query, str) or not query.strip():
                    continue
                query = query.strip()
                matches = [sid for sid, texts in queries.items() if query in texts]
                if len(matches) != 1:
                    continue
                reviews = latest[matches[0]]
                key = (row.get("run_id"), query)
                reviews.setdefault(key, None)
                evaluation = row.get("evaluation")
                if not row.get("error") and isinstance(evaluation, dict) and type(evaluation.get("completion")) in (int, float):
                    reviews[key] = row
    # 一个会话混有多个独立问题或多次运行时，没有可靠的逐窗口归属。
    return {sid: next(iter(rows.values())) for sid, rows in latest.items() if len(rows) == 1}


def export_panguml(stats: dict, task: Path, output: Path) -> None:
    """Claude Code 直接使用原始主会话，其余框架共用 Roller 的格式适配。"""
    claude = stats["harness"] == "claude-code"
    roller = output.parent / "roller"
    if claude:
        sources = list(dict.fromkeys(path for path, _ in _sessions(stats, task)))
    else:
        sources = [p.parent for p in sorted(roller.rglob("info.json"))]
    if not sources:
        return

    # 与原脚本的命令行默认值一致，不改任务进程的 sys.argv。
    args = Namespace(min_assistant_rounds=0, teacher=None, query_source="synthesized", owner="00809874",
                     category="agent", language=None, response_generate_time=None, response_update_time=None)
    tracks = {"main": [], "fold": [], "l1": [], "truncated": []}
    rules = defaultdict(list)
    filters = pg._new_filter_stats()
    errors = []
    queries = defaultdict(set)
    for source in sources:
        try:
            if claude:
                path, sid = source, source.stem
                segments = pg.convert_trajectory(path)
                # 只取主会话各窗口能匹配到的第一份真实请求，不混入子代理、摘要或评审请求。
                windows = {rid: i for i, seg in enumerate(segments) for rid in seg.response_ids}
                # 只复用已通过分段校验的同一主会话。未生成 Roller 或无法核对时仍按原生会话转换。
                for info_path in roller.rglob("info.json"):
                    try:
                        info = json.loads(info_path.read_bytes())
                        if (info["provenance"]["import"]["source_path"] != str(path)
                                or not info["trajectory"].get("sft_segments")):
                            continue
                        steps = json.loads((info_path.parent / "trace_ACTF.json").read_bytes())["steps"]
                    except (OSError, ValueError, KeyError, TypeError):
                        continue
                    # 只更新本窗口新增的、ID 唯一的调用。重放历史保留当时的参数和权重。
                    calls = [(i, c) for i, seg in enumerate(segments) for msg in seg.messages
                             if msg.get("weight") != 0 for c in msg.get("tool_calls", [])]
                    counts = Counter(c["id"] for _, c in calls)
                    targets = {(i, c["id"], c["function"]["name"]): c["function"]
                               for i, c in calls if c["id"] and counts[c["id"]] == 1}
                    for step in steps:
                        index = windows.get(step["extra"]["message_id"])
                        for call in step["assistant_content"]["tool_calls"]:
                            fn = targets.get((index, call["id"], call["name"]))
                            if fn and call["name"] in {"Bash", "Write"}:
                                fn["arguments"] = pg._json_text(call["arguments"])
                    break
                # 附件脚本会合并相邻回复，重试成功后也可能保留被截断的思考。
                # 用原始消息 ID 定位受影响的窗口，其他窗口仍按附件规则分类。
                truncated = set()
                with path.open(encoding="utf-8-sig", errors="replace") as stream:
                    for line in stream:
                        if '"stop_reason"' not in line:
                            continue
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        msg = row.get("message") if isinstance(row, dict) and row.get("type") == "assistant" else None
                        if isinstance(msg, dict) and msg.get("stop_reason") in INCOMPLETE_STOPS and msg.get("id") in windows:
                            truncated.add(windows[msg["id"]])
                contexts = [("", []) for _ in segments]
                matched = set()
                for row in _proxy_rows(task, windows.keys()):
                    res, req = row["res"], row["req"]
                    reply = next((c["message"] for c in res.get("chunks") or []
                                  if c.get("type") == "message_start"), res.get("json") or {})
                    index = windows.get(reply.get("id"))
                    if index is not None and index not in matched:
                        contexts[index] = (pg._tool_result_text(req.get("system") or ""), req.get("tools") or [])
                        matched.add(index)
            else:
                path, sid, segments, contexts, incomplete = _roller_segments(task, source)
                truncated = set(range(len(segments))) if incomplete else set()
            labels = pg.classify_segments(segments)
            # DSH 会在问题后追加技能提醒，Codex 会在问题前附带运行环境。仅在匹配时去掉这些包装。
            for seg in segments:
                for msg in seg.messages:
                    if msg["role"] == "user" and isinstance(msg["content"], str):
                        text = msg["content"].strip()
                        if stats["harness"] == "codex" and text.startswith("<environment_context>") and "</environment_context>" in text:
                            text = text.partition("</environment_context>")[2].strip()
                        if stats["harness"] == "dsh":
                            text = text.partition("\n\n<system-reminder>")[0].strip()
                        queries[sid].add(text)
        except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
            errors.append({"task": stats["task"], "message": str(exc)})
            continue
        for i, (segment, context, track) in enumerate(zip(segments, contexts, labels), 1):
            if track is None:
                continue
            # 网关报错或未正常结束的回复只保留用于排查。
            if i - 1 in truncated:
                track = "truncated"
            system, tools = context
            try:
                record, _ = pg.build_record(stats["task"], path, system, tools, [], [], args, segment, i, len(segments))
            except ValueError as exc:
                errors.append({"task": stats["task"], "segment": i, "message": str(exc)})
                continue
            # 不拼接附件的示例提示词。只还原从原始用户消息中提取到的提醒。
            record["messages"][0]["content"] = system
            first = segment.messages[0]["content"]
            record["messages"][1]["content"] = first if isinstance(first, list) else (segment.source_reminder or "") + first
            meta = record["meta_info"]
            if meta["session_id"] != sid:
                meta["session_id"] = sid
                meta["unique_info"].pop("uuid")
                pg.ensure_record_uuid(record)
            if track != "truncated":
                hits, has_tools = pg._filter_converted_trajectory(record)
                if pg._update_filter_stats(filters, hits, has_tools):
                    for rule, count in hits.items():
                        if count:
                            rules[rule].append(record)
                    continue
            tracks[track].append(record)

    reviews = _last_review(task, queries)
    for track, records in tracks.items():
        stem = "converted" if track == "main" else f"converted_{track}"
        write_jsonl(output / f"{stem}.jsonl", records)
        target = output / f"{stem}_with_eval.jsonl"
        if not records or track == "truncated":
            target.unlink(missing_ok=True)
            continue
        # 先写原始记录，再给同一会话的各窗口回填评分。没有评分时按附件原样输出。
        for record in records:
            review = reviews.get(record["meta_info"]["session_id"])
            if not review:
                continue
            evaluation = review["evaluation"]
            fields = ("completion", "inclination", "task_declared_complete", "gate_status", "rubric_checks", "violations")
            unique = record["meta_info"]["unique_info"]
            unique["eval_info"] = [{**{k: evaluation.get(k) for k in fields},
                                    "run_id": review.get("run_id"), "timestamp": review.get("timestamp")}]
            result = unique["eval_result"]
            result["eval_rubrics_list"][-1:] = [evaluation]
            result["level"] = pg._determine_eval_level(record["messages"], [evaluation])
        write_jsonl(target, records)
    rule_outputs = {}
    for rule in filters["rules"]:
        dest = output / "rules" / rule / "converted.jsonl"
        if rule in rules:
            write_jsonl(dest, rules[rule])
        else:
            dest.unlink(missing_ok=True)
        rule_outputs[rule] = str(dest) if rule in rules else None
    counts = {name: len(rows) for name, rows in tracks.items()}
    atomic_write_json(output / "filter_stats.json", {
        "filter": filters, "summary": {"tracks": counts, "conversion_errors": len(errors)},
        "errors": errors, "rule_outputs": rule_outputs})
    print(f"[panguml] {counts}，过滤 {filters['filtered']}，转换失败 {len(errors)}")
