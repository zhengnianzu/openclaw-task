"""
harness 轨迹落盘位置 (沙箱内路径, 脚本在沙箱里被 harness_automation 调用):
  - openclaw   : ~/.openclaw/agents/<agent-name>/sessions/
  - hermes     : ~/.hermes/profiles/<agent-name>/sessions/session_*.json
  - claude-code: ~/.claude/projects/<encoded-cwd>/<session-uuid>.jsonl
                 (主 agent 目录名不含 "evaluator"; evaluator 目录名含 "evaluator")
  - codebuddy  : ~/.codebuddy/projects/<encoded-cwd>/<session-id>.jsonl
                 (事件流: message/function_call/function_call_result; evaluator 目录名含
                  workspace-evaluator; token 多数挂在 step 最后一个 function_call 的
                  providerData.usage/rawUsage，按 providerData.messageId 去重)
  - dsh        : ~/.dsh/sessions/<encoded-cwd>/<agent>-<session_name>/
                 session.v4.jsonl.zstd  (zstd 压缩事件流)
                 <encoded-cwd> 是会话 workspace 的编码路径(不是 agent 名):
                 /home/ma-user/.dsh/workspace/.sessions/query1_<run_id>
                 → --home-ma-user-.dsh-workspace-.sessions-query1_<run_id>--
                 故 main/evaluator 靠 workspace[-<agent>] 区分, 不是 ~/.dsh/sessions/<agent>/。
                 旧版 0.1.x 为 session.jsonl.zstd / session.jsonl。
  - opencode   : <HOME>/.local/share/opencode/opencode.db (SQLite, 所有 session 共用一个库)
                 harness 把 HOME 改到 workspace 父级, 所以实际是
                 ~/.config/opencode/.local/share/opencode/opencode.db;
                 旧版客户端(未改 HOME)才是 ~/.local/share/opencode/opencode.db。
                 main / evaluator 靠 session.agent 字段区分, 工具调用在 part 表
                 (type=='tool' 行), 逐轮文本/工具在 message+part 表
  - pi         : ~/.pi/agent/sessions/*.jsonl, 工具调用在 content 部件 type=='toolCall'
  - grok       : ~/.grok/sessions/<url-encoded-cwd>/<uuid>/chat_history.jsonl (扁平逐行,
                 type=assistant 行顶层 tool_calls; token 在同级 updates.jsonl 的
                 turn_completed 事件里; agent 靠 encoded-cwd 解码后的 workspace[-<agent>] 段区分)
  - openjiuwen : ~/.openjiuwen/sessions/<session_name>_<run_id>.trajectory.jsonl
                 (逐行 jsonl、OpenAI 风格消息: 工具调用在顶层 tool_calls, token 在
                 usage_metadata; 文件名 base 来自 task_config queries[].session_name,
                 evaluator 多一层 eval_ 前缀; 同目录 <session>.json 只存对话记录不统计)
  - jiuwenswarm-dev: ~/.jiuwenswarm/service_default/agent_default/agent/sessions/<session_id>/history.json
  - jiuwenswarm-xiaoyi: ~/.jiuwenswarm/agent/sessions/<session_id>/history.jsonl
                 (metadata.json.project_dir 区分 main/evaluator/其他 agent；dev 使用
                 chat.usage_metadata，xiaoyi 使用消息事件和 chat.final 顶层 usage)
  - taichu     : $TAICHU_HOME/user/agent_instances/<persona>/session_workspaces/
                 <session_id>_workspace/.taichu/session-transcripts/<session_id>.jsonl
                 (persona: main→sys_celia_main；按 session 累计全部 run；缺失时退回
                 $TAICHU_HOME/evidence/<agent>/native/taichu-session-ledger.jsonl。
                 工具调用 = model_output.payload.assistant.content 里的 toolCall 块)
  - codex      : ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl
                 (session_meta.payload.cwd 里的 workspace[-<agent>] 区分 agent；
                 response_item 含 message/function_call，token 取每轮最后的 token_count)
  (其余 harness 走「基类 HarnessAdapter」兜底: 不解析轨迹, 只靠 evaluator_use.log +
   run.log 给大致结果, 分级忽略 ge3 门槛, 结果带 "fallback": True)
"""


from __future__ import annotations

import argparse
import json
import logging
import os
import re
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote
import sqlite3
try:
    import zstandard
except ImportError:  # 部署环境缺 zstandard 时降级:DSH 轨迹解析返回空,其余 harness 不受影响
    zstandard = None

evaluator_agent = "evaluator"
logger = logging.getLogger("harness_automation")
_EVAL_COMP_RE = re.compile(r'"completion"\s*:\s*(null|-?[0-9.]+)')


def _verdict_from_text(txt: str) -> Tuple[bool, Optional[float]]:
    """从裁决原文里正则抓 completion（与 task_status 同口径）。"""
    matches = _EVAL_COMP_RE.findall(txt or "")
    if not matches:
        return True, None
    value = matches[-1]
    return True, (None if value == "null" else float(value))


def _eval_traj_rounds_from_jsonl(path: Path) -> List[str]:
    """按轮聚合通用 jsonl 轨迹的 assistant 文本（基类兜底用）。

    openclaw 行 type=message + message.role；claude-code 行 type=assistant +
    message.role。CodeBuddy 使用顶层 role，走自己的 override。
    """
    rounds: Dict[Any, str] = {}
    order: List[Any] = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line_idx, line in enumerate(f):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict) or obj.get("type") not in ("assistant", "message"):
                continue
            msg = obj.get("message") or {}
            if msg.get("role") != "assistant":
                continue
            key = msg.get("id")
            if key is None:
                key = f"__line{line_idx}"
            content = msg.get("content")
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = "\n".join(
                    block.get("text", "")
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                )
            else:
                text = ""
            if key not in rounds:
                rounds[key] = text
                order.append(key)
            else:
                rounds[key] += "\n" + text
    return [rounds[key] for key in order]


# ============================================================================
# harness 适配器
# ============================================================================
def _first_verdict_round(round_texts: List[str]) -> Tuple[bool, Optional[float]]:
    """从按顺序的各轮裁决文本里取「首轮裁决」(第一条同时含 rubric_checks+inclination 的轮),
    正则抓 completion。
    """
    for txt in round_texts:
        if "rubric_checks" in txt and "inclination" in txt:
            return _verdict_from_text(txt)
    return False, None


class HarnessAdapter:
    """单个 harness 的轨迹采集适配器 (基类)。

    子类需实现:
      find_trajectory(self, agent_name)   : 定位主 agent 轨迹文件 (无则 None)
      analyze(self, path)                 : 分析轨迹, 返回 metrics dict (含 token 字段)
      extract_eval_traj_verdict(self, p)  : 从 evaluator 轨迹兜底解析裁决 (has_verdict, completion)

    find_eval_traj 默认实现 = find_trajectory(evaluator_agent)。

    基类自身即可作为未识别 harness 的兜底：兜底采用忽略 ge3 门槛的分级, 给出大致档。

    task_config: 可选的任务配置原始 dict。子类需要 task_config 推算落盘路径时
    (如 openjiuwen 的 session 文件名 = query.session_name + run_id) 通过
    ``self.task_config`` 读取;None 时子类应退回启发式。由 get_adapter 在构造时注入。
    """

    name: str = "base"

    def __init__(self, task_config: Optional[Dict[str, Any]] = None) -> None:
        self._task_config: Dict[str, Any] = task_config if isinstance(task_config, dict) else {}

    @property
    def task_config(self) -> Dict[str, Any]:
        """任务配置原始 dict(未注入则为 {})。"""
        return self._task_config

    def find_trajectory(self, agent_name: str) -> Optional[Path]:
        return None

    def analyze(self, path: Path, agent_name: str) -> Dict[str, int]:
        return {
            "tool_calls": 0, "plain_rounds": 0, "assistant_rounds": 0,
            "input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
            "total_tokens": 0,
        }

    def find_eval_traj(self) -> Optional[Path]:
        """默认: evaluator 轨迹 = 主 agent 轨迹同布局, agent 名换成 evaluator_agent。

        兜底下 find_trajectory 恒 None, 故这里也 None (不解析 evaluator 轨迹, 让
        resolve_first_verdict 只用 evaluator_use.log + run.log 两级裁决)。
        """
        return self.find_trajectory(evaluator_agent)

    def extract_eval_traj_verdict(self, path: Optional[Path]) -> Tuple[bool, Optional[float]]:
        """默认实现: 从 evaluator 轨迹 jsonl 兜底解析「首轮」裁决。
        """
        if not path or not os.path.isfile(path):
            return False, None
        return _first_verdict_round(_eval_traj_rounds_from_jsonl(path))


class OpenclawAdapter(HarnessAdapter):
    name = "openclaw"

    # openclaw-tui 沙箱内 sqlite 路径: ~/.openclaw/agents/<agent>/agent/openclaw-agent.sqlite
    # transcript_events.event_json 与 openclaw jsonl 行同形态 (含 type/message 字段)。
    def _sqlite_path(self, agent_name: str) -> Optional[Path]:
        p = Path(f"~/.openclaw/agents/{agent_name}/agent/openclaw-agent.sqlite").expanduser()
        return p if p.is_file() else None

    @staticmethod
    def _iter_sqlite_events(db_path: Path):
        """逐条 yield transcript_events.event_json (解析为 dict), 失败行跳过。"""
        try:
            con = sqlite3.connect(str(db_path))
        except sqlite3.Error:
            return
        try:
            for (raw,) in con.execute(
                "SELECT event_json FROM transcript_events WHERE event_json IS NOT NULL ORDER BY seq"
            ):
                try:
                    yield json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    continue
        except sqlite3.Error:
            return
        finally:
            con.close()

    def find_trajectory(self, agent_name: str) -> Optional[Path]:
        """定位指定 agent 的 assistant 轨迹。
        优先 sessions/ 下的 .jsonl (openclaw 主流程), 取「文件最大者」;
        缺失时回退 openclaw-tui 的 agent/openclaw-agent.sqlite。
        """
        sessions_dir = Path(f"~/.openclaw/agents/{agent_name}/sessions").expanduser()
        if sessions_dir.is_dir():
            cands = [
                p for p in sorted(sessions_dir.iterdir())
                if p.suffix == ".jsonl" and "trajectory" not in p.name
            ]
            if cands:
                return max(cands, key=lambda p: p.stat().st_size)
        return self._sqlite_path(agent_name)

    @staticmethod
    def _sqlite_runtime_final_rounds(db_path: Path, transcript_texts: List[str]) -> int:
        """统计 trajectory_runtime_events 里 model.completed 的「纯文本收尾轮」数。

        openclaw 8.x (openclaw-tui) 每轮的最终答复消息只进 trajectory_runtime_events
        的 model.completed 事件 (data.assistantTexts / stopReason), **不落
        transcript_events** —— 只扫 transcript_events 会把最终答复轮全部漏掉,
        plain_rounds 恒 0, L1 门槛 (≥3 工具调用 + ≥1 纯文本轮) 永远过不了,
        整个任务被误判 L0 (即便 evaluator 已裁决完成度 1.0)。

        判定: type==model.completed 且未中断 (aborted/externalAbort/timedOut 均否,
        promptErrorSource 为空)、stopReason=='stop' (本轮以纯文本收尾, 未再请求工具)、
        assistantTexts 末条非空 —— 每个这样的事件计 1 轮纯文本收尾。

        transcript_texts 为 transcript_events 里出现过的 assistant 文本清单:
        老布局(或某些版本)会把最终答复也写进 transcript_events, 此时同一轮已被
        上面主循环统计过, 按文本包含关系去重跳过, 不双计。
        """
        try:
            con = sqlite3.connect(str(db_path))
        except sqlite3.Error:
            return 0
        try:
            rows = con.execute(
                "SELECT event_json FROM trajectory_runtime_events "
                "WHERE event_json IS NOT NULL ORDER BY seq"
            ).fetchall()
        except sqlite3.Error:
            return 0
        finally:
            con.close()
        count = 0
        for (raw,) in rows:
            try:
                obj = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            if obj.get("type") != "model.completed":
                continue
            data = obj.get("data") or {}
            if data.get("aborted") or data.get("externalAbort") or data.get("timedOut"):
                continue
            if data.get("promptErrorSource"):
                continue
            if data.get("stopReason") != "stop":
                continue
            texts = data.get("assistantTexts") or []
            final_text = texts[-1] if texts and isinstance(texts[-1], str) else ""
            if not final_text.strip():
                continue
            if any(final_text in t for t in transcript_texts):
                continue    # 该轮已作为 transcript_events 的 assistant 消息统计过
            count += 1
        return count

    def analyze(self, path: Path, agent_name: str) -> Dict[str, int]:
        """分析一条 assistant 轨迹并提取 token 用量。

        返回 dict: {tool_calls, plain_rounds, assistant_rounds,
                    input_tokens, output_tokens, reasoning_tokens, total_tokens}
          tool_calls       : 全轨迹中 toolCall 的总次数
          plain_rounds     : 不带工具调用的 assistant 轮数 (只有 thinking / text)
          assistant_rounds : assistant 消息轮数
          *_tokens         : 各 assistant 消息 usage 字段累加 (无 usage 时 = 0)

        path 后缀为 .sqlite 时走 sqlite 分支 (openclaw-tui 沙箱布局):
        先扫 transcript_events, 再补 trajectory_runtime_events 里 model.completed
        的纯文本收尾轮 (最终答复消息不落 transcript_events, 见
        _sqlite_runtime_final_rounds —— token 仍只按 transcript_events 口径,
        model.completed 的 usage 是整 run 聚合值, 加进来会双计)。
        """
        tool_calls = 0
        plain_rounds = 0
        assistant_rounds = 0
        input_tk = output_tk = reasoning_tk = 0
        assistant_texts: List[str] = []   # transcript_events 里的 assistant 文本(去重用)

        if path.suffix == ".sqlite":
            events = self._iter_sqlite_events(path)
        else:
            events = self._iter_jsonl_events(path)

        for obj in events:
            if obj.get("type") != "message":
                continue
            msg = obj.get("message") or {}
            if msg.get("role") != "assistant":
                continue

            assistant_rounds += 1
            usage = msg.get("usage")
            if isinstance(usage, dict):
                input_tk += usage.get("input") or 0
                output_tk += usage.get("output") or 0
                reasoning_tk += usage.get("reasoningTokens") or 0

            content = msg.get("content")
            if isinstance(content, str):
                parts_types = ["text"] if content else []
                assistant_texts.append(content)
            elif isinstance(content, list):
                parts_types = [p.get("type") for p in content if isinstance(p, dict)]
                for p in content:
                    if isinstance(p, dict) and p.get("type") == "text" and p.get("text"):
                        assistant_texts.append(p.get("text"))
            else:
                parts_types = []

            n_tc = parts_types.count("toolCall")
            tool_calls += n_tc
            if n_tc == 0:
                plain_rounds += 1

        # sqlite 布局: 补上只存在于 trajectory_runtime_events 的最终纯文本轮
        if path.suffix == ".sqlite":
            finals = self._sqlite_runtime_final_rounds(path, assistant_texts)
            plain_rounds += finals
            assistant_rounds += finals

        return {
            "tool_calls": tool_calls,
            "plain_rounds": plain_rounds,
            "assistant_rounds": assistant_rounds,
            "input_tokens": input_tk,
            "output_tokens": output_tk,
            "reasoning_tokens": reasoning_tk,
            "total_tokens": input_tk + output_tk + reasoning_tk,
        }

    @staticmethod
    def _iter_jsonl_events(path: Path):
        """逐行 yield jsonl 行解析结果, 失败行跳过。"""
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue

    def extract_eval_traj_verdict(self, path: Optional[Path]) -> Tuple[bool, Optional[float]]:
        """sqlite 时按 transcript_events 重放 assistant 文本走 _first_verdict_round,
        否则沿用基类 jsonl 路径。"""
        if not path:
            return False, None
        if path.suffix != ".sqlite":
            return super().extract_eval_traj_verdict(path)
        if not path.is_file():
            return False, None
        rounds: Dict[Any, str] = {}
        order: List[Any] = []
        # 与 task_status._eval_traj_rounds_from_jsonl 同口径: 按 message.id 去重分轮
        from scripts.task_status import _round_key, _assistant_text
        for i, obj in enumerate(self._iter_sqlite_events(path)):
            if obj.get("type") != "message":
                continue
            msg = obj.get("message") or {}
            if msg.get("role") != "assistant":
                continue
            key = _round_key(msg.get("id"), i)
            txt = _assistant_text(msg.get("content"))
            if key not in rounds:
                rounds[key] = txt
                order.append(key)
            else:
                rounds[key] += "\n" + txt
        return _first_verdict_round([rounds[k] for k in order])


class HermesAdapter(HarnessAdapter):
    name = "hermes"

    def find_trajectory(self, agent_name: str) -> Optional[Path]:
        """定位指定 agent 的 Hermes 轨迹 (profiles/<agent>/sessions/session_*.json)。
        多条候选时取「时间最晚者」: session 文件名形如 session_YYYYMMDD_HHMMSS_<hex>.json,
        """
        sessions_dir = Path(f"~/.hermes/profiles/{agent_name}/sessions").expanduser()
        if not sessions_dir.is_dir():
            return None
        cands = [
            p for p in sessions_dir.iterdir()
            if p.suffix == ".json" and p.name.startswith("session_")
        ]
        if not cands:
            return None
        return max(cands, key=lambda p: p.name)

    def read_hermes_state_db(self, agent_name: str):
        db_path = Path(f"~/.hermes/profiles/{agent_name}/state.db").expanduser()
        if not os.path.isfile(db_path):
            return None
        try:
            con = sqlite3.connect(db_path)
            con.row_factory = sqlite3.Row
            row = con.execute(
                "SELECT input_tokens, output_tokens, reasoning_tokens "
                "FROM sessions LIMIT 1"
            ).fetchone()
            con.close()
            if not row:
                return None
            inp = row["input_tokens"] or 0
            out = row["output_tokens"] or 0
            reas = row["reasoning_tokens"] or 0
            return {
                "input_tokens": inp,
                "output_tokens": out,
                "reasoning_tokens": reas,
                "total_tokens": inp + out + reas,
            }
        except Exception:
            return None

    def analyze(self, path: Path, agent_name: str) -> Dict[str, int]:
        """分析 Hermes profiles session json (OpenAI 风格 event-stream {messages: [...]}).

        返回 {tool_calls, plain_rounds, assistant_rounds, *_tokens}:
          tool_calls       : assistant 消息 tool_calls 字段里工具调用总数
                             (Hermes/OpenAI 风格: content 是纯文本字符串, 工具调用挂在
                             msg["tool_calls"] = [{type:"function", function:{...}}, ...],
                             不在 content)
          plain_rounds     : 不带 tool_calls 的 assistant 消息数 (只有 content/reasoning)
          assistant_rounds : assistant 消息总数
          *_tokens         : Hermes session 无 usage 字段, 读 state.db
        """
        tool_calls = plain_rounds = assistant_rounds = 0
        token_info = self.read_hermes_state_db(agent_name) or {
            "input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0, "total_tokens": 0,
        }
        with open(path, encoding="utf-8", errors="replace") as f:
            data = json.load(f)

        for msg in (data.get("messages") or []):
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            assistant_rounds += 1
            # 工具调用在 msg["tool_calls"] (OpenAI 风格 list), 不在 content 部件里
            tcs = msg.get("tool_calls") or []
            n_tc = len(tcs) if isinstance(tcs, list) else 0
            tool_calls += n_tc
            if n_tc == 0:
                plain_rounds += 1
        return {
            "tool_calls": tool_calls,
            "plain_rounds": plain_rounds,
            "assistant_rounds": assistant_rounds,
            **token_info,
        }


    def extract_eval_traj_verdict(self, json_path: Optional[Path]) -> Tuple[bool, Optional[float]]:
        """从 hermes evaluator session json 兜底解析「首轮」裁决。

        容器是 OpenAI 风格 {messages:[{role, content, ...}]} (单个 JSON, 非逐行 jsonl),
        """
        if not json_path or not os.path.isfile(json_path):
            return False, None
        try:
            with open(json_path, encoding="utf-8", errors="replace") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            return False, None
        round_texts = [
            msg.get("content") if isinstance(msg.get("content"), str) else ""
            for msg in (data.get("messages") or [])
            if isinstance(msg, dict) and msg.get("role") == "assistant"
        ]
        return _first_verdict_round(round_texts)


class ClaudeCodeAdapter(HarnessAdapter):
    name = "claude-code"

    def find_trajectory(self, agent_name: str) -> Optional[Path]:
        """定位 claude-code session .jsonl。

        agent_name == "evaluator" -> evaluator 侧目录; 否则 -> 主 agent 侧。
        只取顶层 *.jsonl(不进子目录), 按文件大小取最大者。无则 None。
        """
        projects = Path("~/.claude/projects").expanduser()
        if not projects.is_dir():
            return None
        want_eval = (agent_name == evaluator_agent)
        cands: List[Path] = []
        for d in projects.iterdir():
            if not d.is_dir():
                continue
            is_eval = evaluator_agent in d.name.lower()
            if is_eval != want_eval:
                continue
            cands.extend(p for p in d.iterdir() if p.is_file() and p.suffix == ".jsonl")
        if not cands:
            return None
        return max(cands, key=lambda p: p.stat().st_size)

    def analyze(self, path: Path, agent_name: str) -> Dict[str, int]:
        """分析 claude-code transcript jsonl (主 agent 轨迹)。

        返回 {tool_calls, plain_rounds, assistant_rounds, *_tokens}, 口径同 openclaw:
          tool_calls       : content 中 type=="tool_use" 部件的总数
          plain_rounds     : 不带 tool_use 的 assistant 轮数 (只有 thinking/text)
          assistant_rounds : assistant 轮数 —— 按 message.id 去重 (一轮可能拆成多行分段)
          *_tokens         : 每轮 usage 累加一次(同 id 多行只算一次, 避免分段重复计数);
        """
        tool_calls = 0
        plain_rounds = 0
        assistant_rounds = 0
        input_tk = output_tk = 0
        seen_ids: set = set()
        # 每轮(按 message.id)的工具调用数, 用于判定该轮是否 plain
        round_tool: Dict[Any, int] = {}

        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") != "assistant":
                    continue
                msg = obj.get("message") or {}
                if msg.get("role") != "assistant":
                    continue
                mid = msg.get("id")
                is_new_round = mid not in seen_ids
                if is_new_round:
                    seen_ids.add(mid)
                    assistant_rounds += 1
                    # token 用量: 同 id 多行只累加一次
                    usage = msg.get("usage")
                    if isinstance(usage, dict):
                        input_tk += usage.get("input_tokens") or 0
                        output_tk += usage.get("output_tokens") or 0

                content = msg.get("content")
                if isinstance(content, list):
                    n_tu = 0
                    for part in content:
                        if isinstance(part, dict) and part.get("type") == "tool_use":
                            n_tu += 1
                            tool_calls += 1
                    if mid is not None:
                        round_tool[mid] = round_tool.get(mid, 0) + n_tu

        plain_rounds = sum(1 for n in round_tool.values() if n == 0)
        # message.id 缺失的轮次(无法归类)若 content 也无 tool_use, 计入 plain
        plain_rounds += sum(1 for mid in seen_ids if mid not in round_tool)

        return {
            "tool_calls": tool_calls,
            "plain_rounds": plain_rounds,
            "assistant_rounds": assistant_rounds,
            "input_tokens": input_tk,
            "output_tokens": output_tk,
            "reasoning_tokens": 0,
            "total_tokens": input_tk + output_tk,
        }


def _read_dsh_events(zst_path: Path) -> List[Dict[str, Any]]:
    """读取 DSH SDK 会话事件流(``session.v4.jsonl.zstd`` 或未压缩 ``session.v4.jsonl``)。

    DSH 0.3.x 的 runtime 只落压缩版(见 ``docs/DEEPSEEK_HARNESS_INTEGRATION.md``),
    旧 0.1.x 落未压缩 ``session.jsonl``; 两者都是逐行 JSON 事件, 统一按行解析,
    坏行跳过(会话被强杀时末行常被截断)。
    """
    if not os.path.isfile(zst_path):
        return []
    try:
        if str(zst_path).endswith((".zstd", ".zst")):
            if zstandard is None:
                return []
            dctx = zstandard.ZstdDecompressor()
            with open(zst_path, "rb") as f:
                text = dctx.stream_reader(f).read().decode("utf-8", errors="replace")
        else:
            with open(zst_path, encoding="utf-8", errors="replace") as f:
                text = f.read()
    except (OSError, ValueError) as exc:
        logger.debug("读取 DSH 会话失败 %s: %s", zst_path, exc)
        return []
    except Exception as exc:  # zstandard.ZstdError 及解压中途损坏
        logger.debug("解压 DSH 会话失败 %s: %s", zst_path, exc)
        return []
    events: List[Dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events


def _dsh_message_parts(msg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """取 assistant/tool 消息的 content 部件列表(统一成 list[dict])。"""
    content = msg.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return [p for p in content if isinstance(p, dict)]
    return []


class CodebuddyAdapter(HarnessAdapter):
    """CodeBuddy (codebuddy-agent-sdk) 轨迹适配器。

    沙箱落盘: ``~/.codebuddy/projects/<encoded-cwd>/<session-id>.jsonl``
    (每行一个事件；cwd 为 session 独立目录，目录名含 workspace-evaluator 的是
    evaluator 轨迹)。

    事件形态:
      - ``type=message, role=assistant``: 一轮模型回复，content 为
        ``[{"type":"output_text","text":...}]``；providerData 带 messageId/stepSeq/model。
      - ``type=function_call``: 工具调用，name/arguments/callId；同一 step 的多个
        工具调用共享 providerData.messageId。
      - ``type=function_call_result``: 工具结果，按 callId 与 function_call 配对。
      - token 用量不一定落在 assistant message 上：多数版本挂在**该 step 最后一个**
        function_call 的 ``providerData.usage`` / ``rawUsage`` / ``message.usage``；
        所以按 providerData.messageId 去重，assistant 与 function_call 两处都收。
    """

    name = "codebuddy"

    def find_trajectory(self, agent_name: str) -> Optional[Path]:
        """定位指定 agent 最大的 session jsonl；evaluator 目录名含 evaluator。"""
        projects = Path("~/.codebuddy/projects").expanduser()
        if not projects.is_dir():
            return None
        want_eval = (agent_name == evaluator_agent)
        cands: List[Path] = []
        for d in projects.iterdir():
            if not d.is_dir():
                continue
            is_eval = evaluator_agent in d.name.lower()
            if is_eval != want_eval:
                continue
            cands.extend(
                p for p in d.iterdir()
                if p.is_file() and p.suffix == ".jsonl"
            )
        if not cands:
            return None
        return max(cands, key=lambda p: p.stat().st_size)

    @staticmethod
    def _usage_numbers(obj: Dict[str, Any]) -> Optional[Tuple[int, int, int]]:
        """从一条事件里提取 (input, output, reasoning)。

        兼容三种形态:
          - message.usage: {input_tokens, output_tokens}
          - providerData.usage: {inputTokens, outputTokens, outputTokensDetails}
          - providerData.rawUsage: {prompt_tokens, completion_tokens,
            completion_tokens_details.reasoning_tokens, completion_thinking_tokens}
        """
        provider = obj.get("providerData") or {}
        candidates: List[Dict[str, Any]] = []
        msg_usage = (obj.get("message") or {}).get("usage")
        if isinstance(msg_usage, dict):
            candidates.append(msg_usage)
        if isinstance(provider.get("usage"), dict):
            candidates.append(provider["usage"])
        if isinstance(provider.get("rawUsage"), dict):
            candidates.append(provider["rawUsage"])

        primary: Optional[Dict[str, Any]] = None
        for usage in candidates:
            has_input = any(k in usage for k in ("input_tokens", "inputTokens", "prompt_tokens"))
            has_output = any(k in usage for k in ("output_tokens", "outputTokens", "completion_tokens"))
            if has_input or has_output:
                primary = usage
                break
        if primary is None:
            return None

        inp = int(
            primary.get("input_tokens")
            or primary.get("inputTokens")
            or primary.get("prompt_tokens")
            or 0
        )
        out = int(
            primary.get("output_tokens")
            or primary.get("outputTokens")
            or primary.get("completion_tokens")
            or 0
        )
        # reasoning 可能只出现在 rawUsage / providerData.usage 的 details 里，
        # 而 message.usage 只有 input/output；逐个候选取最大值，避免漏计或重复。
        reasoning_values: List[int] = []
        for usage in candidates:
            details = usage.get("completion_tokens_details")
            if isinstance(details, dict):
                reasoning_values.append(int(details.get("reasoning_tokens") or 0))
            reasoning_values.append(int(usage.get("completion_thinking_tokens") or 0))
            out_details = usage.get("outputTokensDetails")
            if isinstance(out_details, list):
                reasoning_values.append(sum(
                    int(d.get("reasoning_tokens") or 0)
                    for d in out_details if isinstance(d, dict)
                ))
            reasoning_values.append(int(usage.get("reasoning_tokens") or 0))
        reasoning = max(reasoning_values or [0])
        return inp, out, reasoning

    def analyze(self, path: Path, agent_name: str) -> Dict[str, int]:
        """统计 assistant 轮数、工具调用与 token；口径对齐 ClaudeCodeAdapter。"""
        tool_calls = 0
        assistant_rounds = 0
        round_tools: Dict[str, int] = {}
        round_usage: Dict[str, Tuple[int, int, int]] = {}
        seen_rounds: set = set()

        with open(path, encoding="utf-8", errors="replace") as f:
            for line_idx, line in enumerate(f):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                provider = obj.get("providerData") or {}
                etype = obj.get("type")

                if etype == "message" and obj.get("role") == "assistant":
                    # API 失败占位消息不是有效回复，不计轮次/用量。
                    if provider.get("error") or provider.get("skipRun"):
                        continue
                    key = str(
                        provider.get("messageId")
                        or obj.get("id")
                        or f"__line{line_idx}"
                    )
                    if key not in seen_rounds:
                        seen_rounds.add(key)
                        assistant_rounds += 1
                        round_tools.setdefault(key, 0)
                    if key not in round_usage:
                        numbers = self._usage_numbers(obj)
                        if numbers is not None:
                            round_usage[key] = numbers
                    continue

                if etype == "function_call":
                    tool_calls += 1
                    key = str(
                        provider.get("messageId")
                        or obj.get("id")
                        or f"__line{line_idx}"
                    )
                    round_tools[key] = round_tools.get(key, 0) + 1
                    if key not in seen_rounds:
                        # 极端情况下该 step 只落了 function_call：仍算一个 assistant 轮。
                        seen_rounds.add(key)
                        assistant_rounds += 1
                    if key not in round_usage:
                        numbers = self._usage_numbers(obj)
                        if numbers is not None:
                            round_usage[key] = numbers

        plain_rounds = sum(
            1 for key in seen_rounds if round_tools.get(key, 0) == 0
        )
        input_tk = sum(v[0] for v in round_usage.values())
        output_tk = sum(v[1] for v in round_usage.values())
        reasoning_tk = sum(v[2] for v in round_usage.values())
        return {
            "tool_calls": tool_calls,
            "plain_rounds": plain_rounds,
            "assistant_rounds": assistant_rounds,
            "input_tokens": input_tk,
            "output_tokens": output_tk,
            "reasoning_tokens": reasoning_tk,
            "total_tokens": input_tk + output_tk + reasoning_tk,
        }

    def extract_eval_traj_verdict(self, path: Optional[Path]) -> Tuple[bool, Optional[float]]:
        """从 evaluator 的 assistant output_text 里取首轮裁决。

        CodeBuddy 的 assistant 行是顶层 ``role=assistant``，不是 claude/openclaw
        的 ``message.role``，基类 jsonl 解析器识别不到，这里单独实现。
        """
        if not path or not os.path.isfile(path):
            return False, None
        rounds: Dict[str, str] = {}
        order: List[str] = []
        with open(path, encoding="utf-8", errors="replace") as f:
            for line_idx, line in enumerate(f):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("type") != "message" or obj.get("role") != "assistant":
                    continue
                provider = obj.get("providerData") or {}
                if provider.get("error") or provider.get("skipRun"):
                    continue
                key = str(
                    provider.get("messageId")
                    or obj.get("id")
                    or f"__line{line_idx}"
                )
                content = obj.get("content")
                text = "\n".join(
                    block.get("text", "")
                    for block in content
                    if isinstance(block, dict)
                    and block.get("type") in ("output_text", "text")
                ) if isinstance(content, list) else (content if isinstance(content, str) else "")
                if key not in rounds:
                    rounds[key] = text
                    order.append(key)
                else:
                    rounds[key] += "\n" + text
        return _first_verdict_round([rounds[k] for k in order])


class DshAdapter(HarnessAdapter):
    """DeepSeek Harness (DSH) 0.3.x 会话事件流适配器。

    沙箱落盘(实测 ``hive_debugs/task_003efe7c993e``、``task_0042012248d7``)::

        ~/.dsh/sessions/<encoded-cwd>/<agent>-<session_name>/session.v4.jsonl.zstd

    * ``<encoded-cwd>`` 是**会话 workspace 的编码路径**, 不是 agent 名::

          /home/ma-user/.dsh/workspace/.sessions/query1_<run_id>
        → ``--home-ma-user-.dsh-workspace-.sessions-query1_<run_id>--``

      所以 main / evaluator 是靠 workspace 名区分(``workspace`` vs
      ``workspace-evaluator``), 旧实现的 ``~/.dsh/sessions/<agent>/`` 目录
      在本版本根本不存在 —— 这正是之前 DSH 任务全部 statistics 为 0 的原因。
    * 事件文件按 SDK 版本两代: 0.3.x = ``session.v4.jsonl.zstd``(zstd),
      0.1.x = ``session.jsonl.zstd`` / ``session.jsonl``。同目录的
      ``session.lock`` 不是数据文件。
    * 事件形态(逐行 JSON, 顶层 ``type``):
        - ``session``            : 会话头, 带 ``id`` / ``cwd`` / ``createdAt``
        - ``assistant/message``  : 一整轮模型回复, ``data.message.content`` 是部件数组,
                                   ``type=="text"`` / ``"reasoning"`` / ``"tool-call"``;
                                   token 用量在 ``data.usage``
                                   (``inputTokens`` / ``outputTokens`` /
                                   ``cacheReadTokens`` / ``totalTokens``)
        - ``tool/call``          : 工具发起(``data.name`` / ``arguments`` / ``callId``)
        - ``tool/result``        : 工具结果(``data.message`` 为 role=tool 消息)
        - ``step/start``|``step/end``|``turn/start``|``turn/end`` : 轮次边界
        - ``llm/retry``          : 传输层重试(不是一轮回复, 不计数)
        - ``deliverables/presented`` : agent 声明的交付物清单
    """

    name = "dsh"

    # 会话事件文件名: 新版优先(zstd), 再退旧版未压缩
    _SESSION_FILE_NAMES = ("session.v4.jsonl.zstd", "session.jsonl.zstd", "session.v4.jsonl", "session.jsonl")

    def _sessions_root(self) -> Path:
        """DSH 会话根; 允许 ``DSH_HOME`` 覆盖(与 dsh_client.resolve_dsh_home 同口径)。"""
        home = Path(os.environ.get("DSH_HOME") or "~/.dsh").expanduser()
        return home / "sessions"

    # -- 路径/归属 ---------------------------------------------------------

    @staticmethod
    def _is_session_file(path: Path) -> bool:
        if path.name in DshAdapter._SESSION_FILE_NAMES:
            return True
        # 兼容未来 vN: session.v<N>.jsonl[.zstd] / session.jsonl[.zstd]
        return bool(re.fullmatch(r"session(\.v\d+)?\.jsonl(\.zstd|\.zst)?", path.name))

    @staticmethod
    def _workspace_leaf(agent_name: str) -> str:
        """agent 的 workspace 目录名: main → ``workspace``, 其他 → ``workspace-<agent>``。

        与 dsh_client.DshWorkspaceManager.get_agent_workspace 的命名完全一致。
        """
        return "workspace" if agent_name == "main" else f"workspace-{agent_name}"

    @staticmethod
    def _session_leaf(session_name: str) -> str:
        """会话 workspace 名: ``.sessions/<session_name>``(query1_<run_id> / eval_eval1_<run_id>)。"""
        return f".sessions/{session_name}"

    @staticmethod
    def _match_cwd(cwd: Optional[str], agent_name: str) -> bool:
        """会话 ``cwd`` 是否属于该 agent。

        cwd 形如 ``<DSH_HOME>/<workspace-leaf>/.sessions/<session_name>``;
        编码目录名里 ``.`` 被替换成 ``-``, 解码不可靠, 所以优先用事件头里的
        ``cwd`` 原值判断(旧版本没有 cwd 时退回编码名启发式)。
        """
        if not cwd:
            return False
        parts = Path(cwd).parts
        return DshAdapter._workspace_leaf(agent_name) in parts

    @staticmethod
    def _match_encoded_dir(encoded: str, agent_name: str) -> bool:
        """无 cwd 时按编码目录名判断归属。

        编码规则: 非 ``[A-Za-z0-9_-]`` 一律替换成 ``-``, 首尾各补 ``--``。
        于是 ``<home>/.dsh/workspace/.sessions/q`` →
        ``--home-ma-user-.dsh-workspace-.sessions-q--``; 判断时把
        workspace 叶子名连同两侧 ``-`` 一起匹配, 避免 ``workspace`` 命中
        ``workspace-evaluator``。
        """
        leaf = DshAdapter._workspace_leaf(agent_name)
        if agent_name == "main":
            # main 的叶子名是 workspace 的**前缀**, 必须排除 workspace-<其他 agent>
            return f"-{leaf}-.sessions-" in encoded
        return f"-{leaf}-.sessions-" in encoded

    def _session_candidates(self, agent_name: str) -> List[Tuple[Path, str]]:
        """收集该 agent 的全部候选会话: ``[(session_file, session_id)]``。"""
        root = self._sessions_root()
        if not root.is_dir():
            return []
        found: List[Tuple[Path, str]] = []
        for encoded_dir in root.iterdir():
            if not encoded_dir.is_dir():
                continue
            for leaf in encoded_dir.iterdir():
                if not leaf.is_dir():
                    continue
                for name in self._SESSION_FILE_NAMES:
                    path = leaf / name
                    if path.is_file():
                        found.append((path, leaf.name))
                        break
                else:
                    for path in leaf.iterdir():
                        if path.is_file() and self._is_session_file(path):
                            found.append((path, leaf.name))
                            break
        if not found:
            return []

        # 归属判定: 读会话头的 cwd(只解压一次头部压力大, 这里按需读首个 session 事件);
        # 读不到 cwd 时退回编码目录名启发式。
        by_agent: List[Tuple[Path, str]] = []
        for path, sid in found:
            header = self._session_header(path)
            if header.get("cwd"):
                if self._match_cwd(header.get("cwd"), agent_name):
                    by_agent.append((path, sid))
            elif self._match_encoded_dir(path.parent.parent.name, agent_name):
                by_agent.append((path, sid))
        return by_agent

    @staticmethod
    def _session_header(path: Path) -> Dict[str, Any]:
        """读 ``session`` 头事件(只解析事件流里的第一条 session 行)。"""
        for event in _read_dsh_events(path):
            if event.get("type") == "session":
                return event
        return {}

    @staticmethod
    def _run_start_ms(path: Path) -> int:
        """会话开始时间(ms): 优先 session.createdAt, 其次文件名里的 ``<run_id>``。

        run_id 形如 ``20261230T115609``(executor 的 _RUN_ID), 目录名是
        ``<session_name>_<run_id>``; 同一 agent 多次执行时取最新那次。
        """
        header = DshAdapter._session_header(path)
        created = header.get("createdAt")
        if isinstance(created, (int, float)) and created > 0:
            return int(created)
        m = re.search(r"_(\d{8}T\d{6})$", path.parent.name)
        if m:
            try:
                from datetime import datetime
                return int(datetime.strptime(m.group(1), "%Y%m%dT%H%M%S").timestamp() * 1000)
            except ValueError:
                pass
        try:
            return int(path.stat().st_mtime * 1000)
        except OSError:
            return 0

    def find_trajectory(self, agent_name: str) -> Optional[Path]:
        """返回该 agent **最近一次**运行的会话事件文件。

        一个 task 内可能有多次执行(重试/build 后再跑), 取 ``createdAt`` 最新者;
        同时间戳时按路径名排序取最大, 保证结果稳定。
        """
        cands = self._session_candidates(agent_name)
        if not cands:
            return None
        return max(cands, key=lambda item: (self._run_start_ms(item[0]), str(item[0])))[0]

    def find_eval_traj(self) -> Optional[Path]:
        """evaluator 会话: 与主 agent 同一套布局, 只是 workspace 是 workspace-evaluator。"""
        return self.find_trajectory(evaluator_agent)

    # -- 指标 -------------------------------------------------------------

    def analyze(self, path: Path, agent_name: str) -> Dict[str, int]:
        """统计主 agent 的 DSH 会话事件流。

        口径与其它 harness 对齐:
          tool_calls       : ``assistant/message`` 里 ``type=="tool-call"`` 部件总数
                             (与 ``tool/call`` 事件数实测一致; 用消息侧统计,
                              被中断未落 tool/result 的调用也能计到)
          plain_rounds     : 不带任何 tool-call 部件的 ``assistant/message`` 数
                             ---- 注意 DSH 全流程通常只有**最后一条**纯文本交付轮,
                             中间轮次都带工具(或只有 reasoning 部件)。
                             这与 L1 门槛 "≥3 工具调用 且 有纯文本轮" 一致。
          assistant_rounds : ``assistant/message`` 事件数
          *_tokens         : ``data.usage`` 逐条累加。DSH 的 ``totalTokens``
                             == ``inputTokens + cacheReadTokens + outputTokens``
                             (实测 task_003efe7c993e: 89958+194432+7471=291861),
                             故 ``input_tokens`` 保持 ``inputTokens`` 原值(不含缓存),
                             ``cache_read_tokens`` 单列, ``total`` 三者相加;
                             reasoning 计入 output, 不另加。
        """
        zero = {
            "tool_calls": 0, "plain_rounds": 0, "assistant_rounds": 0,
            "input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
            "total_tokens": 0,
        }
        events = _read_dsh_events(path)
        if not events:
            return dict(zero)

        tool_calls = plain_rounds = assistant_rounds = 0
        input_tk = output_tk = cache_read_tk = 0
        for event in events:
            if event.get("type") != "assistant/message":
                continue
            data = event.get("data") or {}
            msg = data.get("message") or {}
            if msg.get("role") != "assistant":
                continue
            assistant_rounds += 1
            usage = data.get("usage")
            if not isinstance(usage, dict):
                # 个别版本把 usage 挂在 message 上
                usage = msg.get("usage")
            if isinstance(usage, dict):
                input_tk += usage.get("inputTokens") or 0
                output_tk += usage.get("outputTokens") or 0
                cache_read_tk += usage.get("cacheReadTokens") or 0
            parts = _dsh_message_parts(msg)
            n_tc = sum(1 for part in parts if part.get("type") == "tool-call")
            tool_calls += n_tc
            if n_tc == 0:
                plain_rounds += 1

        return {
            "tool_calls": tool_calls,
            "plain_rounds": plain_rounds,
            "assistant_rounds": assistant_rounds,
            "input_tokens": input_tk,
            "output_tokens": output_tk,
            "reasoning_tokens": 0,
            "cache_read_tokens": cache_read_tk,
            "total_tokens": input_tk + cache_read_tk + output_tk,
        }

    # -- evaluator 裁决 ---------------------------------------------------

    @staticmethod
    def _assistant_texts(events: List[Dict[str, Any]]) -> List[str]:
        """按轮取 assistant 的纯文本部件(reasoning 不算裁决文本)。"""
        texts: List[str] = []
        for event in events:
            if event.get("type") != "assistant/message":
                continue
            msg = (event.get("data") or {}).get("message") or {}
            if msg.get("role") != "assistant":
                continue
            texts.append(
                "\n".join(
                    part.get("text") or ""
                    for part in _dsh_message_parts(msg)
                    if part.get("type") == "text"
                )
            )
        return texts

    def extract_eval_traj_verdict(self, path: Optional[Path]) -> Tuple[bool, Optional[float]]:
        """从 DSH evaluator 轨迹解析「首轮」裁决。

        DSH 的 evaluator 在最后一个 step 里一次性输出裁决 JSON(前面几个 step
        都是 reasoning + 工具核验), 因此按轮取首条同时含 ``rubric_checks`` 与
        ``inclination`` 的文本即可; 无 rubric 的任务只有 ``inclination``, 此时退回
        ``_extract_completion_from_eval_text`` 的围栏 JSON 解析。
        """
        if not path or not path.is_file():
            return False, None
        events = _read_dsh_events(path)
        if not events:
            return False, None
        texts = self._assistant_texts(events)
        has_verdict, score = _first_verdict_round(texts)
        if has_verdict:
            return has_verdict, score
        return _extract_completion_from_eval_text(texts)
def _extract_completion_from_eval_text(texts: List[str]) -> Tuple[bool, Optional[float]]:
    """从 evaluator 的若干文本部件里取「首轮裁决」的 completion。

    opencode 的 evaluator 会把「裁决指令模板」和「最终裁决 JSON」都留在 text 部件里:
        故代码块优先、且代码块需真正 parse 出该字段。
    """
    fence_re = re.compile(r"```(?:json)?\s*", re.DOTALL)

    def _json_blocks(t: str):
        """从一段文本里用括号计数逐个提取 ``` 围栏后的完整 JSON 对象。"""
        for fm in fence_re.finditer(t):
            i = fm.end()
            start = t.find("{", i)
            if start < 0:
                continue
            depth = 0
            end = -1
            in_str = False
            esc = False
            for k in range(start, len(t)):
                ch = t[k]
                if in_str:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == '"':
                        in_str = False
                else:
                    if ch == '"':
                        in_str = True
                    elif ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                        if depth == 0:
                            end = k + 1
                            break
            if end < 0:
                continue
            try:
                obj = json.loads(t[start:end])
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                yield obj

    # 优先: 任一 text 部件里的代码块, 第一个含 task_declared_complete 的即为裁决
    for txt in texts:
        for obj in _json_blocks(txt):
            if "task_declared_complete" in obj:
                comp = obj.get("completion")
                if isinstance(comp, (int, float)):
                    return True, float(comp)
                return True, None
    # 次选: 没有合规代码块, 但有裸的 task_declared_complete (无围栏) —— 取末个 completion
    for txt in texts:
        if "task_declared_complete" in txt:
            comp = _EVAL_COMP_RE.findall(txt)
            if comp:
                v = comp[-1]
                return True, (None if v == "null" else float(v))
            return True, None
    # 最后兜底: 通用首轮正则 (含 rubric_checks+inclination 的轮)
    return _first_verdict_round(texts)


class OpencodeAdapter(HarnessAdapter):
    """opencode 轨迹适配器。

    opencode.db库内三张表协作:
      session : 每个 agent 一行, 直接存该 session 的 token 汇总 (tokens_input/output/...)
      message : 每条消息一行 (role=user/assistant), time_created 决定轮序
      part    : 每条消息的内容部件一行 (type=text/tool/step-start/step-finish/reasoning)
    """
    name = "opencode"

    def _db_path(self) -> Path:
        """定位 opencode 的 SQLite 库。

        harness 启动 opencode CLI 时把 HOME 改到了 workspace 的父级
        （opencode_client.execute: env["HOME"] = workspace.parent），所以 CLI 自己的
        数据目录是 ``<workspace 父级>/.local/share/opencode``，而不是用户真实 HOME
        下的 ``~/.local``。opencode 布局的 workspace 父级是 ``~/.config/opencode``，
        因此真正的库在 ``~/.config/opencode/.local/share/opencode/opencode.db``；
        旧版客户端（未改 HOME）才在 ``~/.local/share/opencode/opencode.db``。
        这里逐个探测，取第一个存在的库；都不存在时返回当前布局推导的路径。
        """
        candidates: List[Path] = []
        explicit = os.environ.get("OPENCODE_DB_PATH") or os.environ.get("OPENCODE_DATA_DIR")
        if explicit:
            explicit_path = Path(explicit).expanduser()
            candidates.append(
                explicit_path if explicit_path.name == "opencode.db"
                else explicit_path / "opencode.db"
            )
        candidates.append(
            Path("~/.config/opencode/.local/share/opencode/opencode.db").expanduser()
        )
        candidates.append(Path("~/.local/share/opencode/opencode.db").expanduser())
        for candidate in candidates:
            if os.path.isfile(candidate):
                return candidate
        return candidates[0]

    def _find_session_id(self, agent_name: str) -> Optional[str]:
        """在库里找指定 agent 最新一次 session 的 id。库不可读/无匹配返回 None。"""
        db = self._db_path()
        if not os.path.isfile(db):
            return None
        try:
            con = sqlite3.connect(str(db))
        except sqlite3.Error:
            return None
        try:
            row = con.execute(
                "SELECT id FROM session WHERE agent = ? ORDER BY time_created DESC LIMIT 1",
                (agent_name,),
            ).fetchone()
        except sqlite3.Error:
            row = None
        finally:
            con.close()
        return row[0] if row else None

    def find_trajectory(self, agent_name: str) -> Optional[Path]:
        """定位主 agent 轨迹。opencode 是单库多 session, 返回库路径(命中 session 才返回)。

        与其他 harness 不同: 这里返回的是共享 db 路径, 而非每 agent 独立文件; agent 区分
        交给 analyze/extract_eval_traj_verdict 内部按 agent 名查 session_id。
        """
        if self._find_session_id(agent_name) is None:
            return None
        return self._db_path()

    def analyze(self, path: Path, agent_name: str) -> Dict[str, int]:
        """分析 opencode 主 agent session (SQLite 聚合)。

        返回 {tool_calls, plain_rounds, assistant_rounds, *_tokens}, 口径同其他 harness:
          tool_calls       : part 表中 type=='tool' 行数 (每次工具调用一行)
          plain_rounds     : 不含 tool 部件的 assistant 消息数 (纯文字轮)
          assistant_rounds : message 表中 role=='assistant' 行数
          *_tokens         : session 行的 tokens_input/output/reasoning 汇总 (库已聚合好)
        path 由 find_trajectory 传入 (= db_path); 主 agent session_id 用最近一次 main。
        """
        zero = {
            "tool_calls": 0, "plain_rounds": 0, "assistant_rounds": 0,
            "input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
        }
        if not path or not os.path.isfile(path):
            return dict(zero, total_tokens=0)
        sid = self._find_session_id(agent_name)
        if not sid:
            return dict(zero, total_tokens=0)
        try:
            con = sqlite3.connect(str(path))
        except sqlite3.Error:
            return dict(zero, total_tokens=0)
        try:
            # token: session 行已聚合
            srow = con.execute(
                "SELECT tokens_input, tokens_output, tokens_reasoning "
                "FROM session WHERE id = ?", (sid,),
            ).fetchone()
            input_tk = (srow[0] or 0) if srow else 0
            output_tk = (srow[1] or 0) if srow else 0
            reas_tk = (srow[2] or 0) if srow else 0

            # assistant 消息及其工具部件
            msgs = con.execute(
                "SELECT id FROM message WHERE session_id = ? AND data LIKE '%\"role\":\"assistant\"%'",
                (sid,),
            ).fetchall()
            assistant_ids = [r[0] for r in msgs]
            assistant_rounds = len(assistant_ids)

            # 每条 assistant 消息的工具调用数
            tool_calls = 0
            plain_rounds = 0
            if assistant_ids:
                # 用 IN 批量取 tool 部件, 按消息分组计数
                placeholders = ",".join("?" for _ in assistant_ids)
                tool_rows = con.execute(
                    f"SELECT message_id FROM part WHERE session_id = ? "
                    f"AND message_id IN ({placeholders}) AND data LIKE '%\"type\":\"tool\"%'",
                    (sid, *assistant_ids),
                ).fetchall()
                tool_by_msg = Counter(r[0] for r in tool_rows)
                tool_calls = sum(tool_by_msg.values())
                plain_rounds = sum(1 for mid in assistant_ids if tool_by_msg.get(mid, 0) == 0)
        except sqlite3.Error:
            return dict(zero, total_tokens=0)
        finally:
            con.close()

        return {
            "tool_calls": tool_calls,
            "plain_rounds": plain_rounds,
            "assistant_rounds": assistant_rounds,
            "input_tokens": input_tk,
            "output_tokens": output_tk,
            "reasoning_tokens": reas_tk,
            "total_tokens": input_tk + output_tk + reas_tk,
        }

    def extract_eval_traj_verdict(self, path: Optional[Path]) -> Tuple[bool, Optional[float]]:
        """从 opencode evaluator session 兜底解析「首轮裁决」。

        evaluator 的 text 部件里既有指令模板(含 "completion" 字样说明)又有最终裁决 JSON
        代码块。用 _extract_completion_from_eval_text 找含 task_declared_complete 的
        真实裁决块, 避免误抓指令模板。
        """
        if not path or not os.path.isfile(path):
            return False, None
        sid = self._find_session_id(evaluator_agent)
        if not sid:
            return False, None
        try:
            con = sqlite3.connect(str(path))
        except sqlite3.Error:
            return False, None
        try:
            rows = con.execute(
                "SELECT data FROM part WHERE session_id = ? AND data LIKE '%\"type\":\"text\"%' "
                "ORDER BY time_created",
                (sid,),
            ).fetchall()
        except sqlite3.Error:
            con.close()
            return False, None
        con.close()
        texts: List[str] = []
        for r in rows:
            try:
                pd = json.loads(r[0]) if r[0] else {}
            except json.JSONDecodeError:
                continue
            if isinstance(pd, dict) and pd.get("type") == "text":
                texts.append(pd.get("text") or "")
        if not texts:
            return False, None
        return _extract_completion_from_eval_text(texts)


class PiAdapter(HarnessAdapter):
    """pi 轨迹适配器。

    pi 把所有 agent 的 session (main / evaluator / 其他) 都落到同一个目录
    ~/.pi/agent/sessions/*.jsonl, 区分靠每个session 首行 `type=="session"` 的 `cwd` 字段:
      - main       : cwd 末段 = "workspace"        (agent_name=="main")
      - <其他agent> : cwd 末段 = "workspace-<agent>" (如 main3 -> workspace-main3)
    eval直接复用基类默认实现
    """
    name = "pi"

    @staticmethod
    def _read_session_cwd(path: Path) -> Tuple[Optional[str], Optional[str]]:
        """读 session 首行的 (cwd, timestamp); 无 session 行返回 (None, None)。"""
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if obj.get("type") == "session":
                        return obj.get("cwd"), obj.get("timestamp")
        except OSError:
            pass
        return None, None

    @staticmethod
    def _cwd_matches(cwd: Optional[str], agent_name: str) -> bool:
        """pi session 的 cwd 末段是否对应指定 agent。"""
        if not cwd:
            return False
        leaf = Path(cwd).name
        if agent_name == "main":
            return leaf == "workspace"
        return leaf == f"workspace-{agent_name}"

    def find_trajectory(self, agent_name: str) -> Optional[Path]:
        """定位指定 agent 的 pi session 文件"""
        d = Path("~/.pi/agent/sessions").expanduser()
        if not d.is_dir():
            return None
        cands: List[Tuple[str, Path]] = []
        for p in d.rglob("*.jsonl"):
            if not p.is_file():
                continue
            cwd, ts = self._read_session_cwd(p)
            if self._cwd_matches(cwd, agent_name):
                cands.append((ts or "", p))
        if not cands:
            return None
        cands.sort(key=lambda x: x[0])  # ISO 时间戳字典序 = 时间序
        return cands[-1][1]

    def analyze(self, path: Path, agent_name: str) -> Dict[str, int]:
        """分析 pi 主 agent session (逐行 jsonl)。

        返回 {tool_calls, plain_rounds, assistant_rounds, *_tokens}, 口径同其他 harness:
          tool_calls       : assistant content 中 type=="toolCall" 部件总数
          plain_rounds     : 不带 toolCall 的 assistant 消息数 (只有 text/thinking)
          assistant_rounds : role=="assistant" 的 message 行数
          *_tokens         : 各 assistant 消息 usage.{input,output,reasoning} 累加
        """
        tool_calls = plain_rounds = assistant_rounds = 0
        input_tk = output_tk = reasoning_tk = 0
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") != "message":
                    continue
                msg = obj.get("message") or {}
                if msg.get("role") != "assistant":
                    continue
                assistant_rounds += 1
                usage = msg.get("usage")
                if isinstance(usage, dict):
                    input_tk += usage.get("input") or 0
                    output_tk += usage.get("output") or 0
                    reasoning_tk += usage.get("reasoning") or 0
                content = msg.get("content")
                if isinstance(content, list):
                    n_tc = sum(
                        1 for p in content
                        if isinstance(p, dict) and p.get("type") == "toolCall"
                    )
                else:
                    n_tc = 0
                tool_calls += n_tc
                if n_tc == 0:
                    plain_rounds += 1
        return {
            "tool_calls": tool_calls,
            "plain_rounds": plain_rounds,
            "assistant_rounds": assistant_rounds,
            "input_tokens": input_tk,
            "output_tokens": output_tk,
            "reasoning_tokens": reasoning_tk,
            "total_tokens": input_tk + output_tk + reasoning_tk,
        }


class GrokAdapter(HarnessAdapter):
    """grok 轨迹适配器。

    grok 把每个 (agent, session) 的轨迹落到
      ~/.grok/sessions/<url-encoded-cwd>/<session-uuid>/{chat_history.jsonl, updates.jsonl}
    encoded-cwd 解码后 = /home/ma-user/.grok/workspace[-<agent>]/.sessions/<session_name>,
    agent 区分靠路径里 "workspace" vs "workspace-<agent>" 段

    chat_history.jsonl 是扁平逐行 jsonl: type ∈ {system,user,assistant,tool_result,reasoning},
    token 用量在同级 updates.jsonl 的 turn_completed 事件 params.update.usage 里。
    """
    name = "grok"

    @staticmethod
    def _agent_from_encoded(encoded_dir_name: str) -> Optional[str]:
        """把 encoded-cwd 目录名解出 agent_name。
        取 ".sessions" 前一段: "workspace" -> "main", "workspace-<agent>" -> <agent>。
        """
        decoded = unquote(encoded_dir_name)
        parts = decoded.split("/")
        try:
            i = parts.index(".sessions")
        except ValueError:
            return None
        leaf = parts[i - 1] if i > 0 else ""
        if leaf == "workspace":
            return "main"
        if leaf.startswith("workspace-"):
            return leaf[len("workspace-"):]
        return None

    @staticmethod
    def _session_ts(path: Path) -> str:
        """取 session 目录 (encoded-cwd 名) 的时间排序键。

        session_name 形如 main_20260902T103211, 字典序 = 时间序; 取 encoded 目录名末段。
        """
        return path.parent.parent.name  # encoded-cwd 段 (含 session_name)

    def find_trajectory(self, agent_name: str) -> Optional[Path]:
        """定位指定 agent 的 grok chat_history.jsonl。

        遍历 ~/.grok/sessions/*/<uuid>/chat_history.jsonl, 按 encoded-cwd 解出的 agent 名
        筛选; 多条候选取 session_name 字典序最大者 (= 时间最晚的一次运行)。
        """
        d = Path("~/.grok/sessions").expanduser()
        if not d.is_dir():
            return None
        cands: List[Tuple[str, Path]] = []
        for p in d.rglob("chat_history.jsonl"):
            if not p.is_file():
                continue
            # p = <sessions>/<encoded-cwd>/<uuid>/chat_history.jsonl
            if self._agent_from_encoded(p.parent.parent.name) != agent_name:
                continue
            cands.append((self._session_ts(p), p))
        if not cands:
            return None
        cands.sort(key=lambda x: x[0])
        return cands[-1][1]

    @staticmethod
    def _usage_from_updates(chat_history_path: Path) -> Dict[str, int]:
        """从同级 updates.jsonl 累加各 turn_completed 事件的 usage (input/output/reasoning)。

        chat_history.jsonl 自身无 usage; token 在同级 updates.jsonl 里, 每个 turn_completed
        的 usage 是该轮用量 (非累积), 故逐轮相加。文件缺失/解析失败返回全 0。
        """
        zero = {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0}
        up = chat_history_path.parent / "updates.jsonl"
        if not up.is_file():
            return zero
        inp = out = rea = 0
        try:
            with open(up, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    upd = (obj.get("params") or {}).get("update") or {}
                    if upd.get("sessionUpdate") != "turn_completed":
                        continue
                    usage = upd.get("usage")
                    if not isinstance(usage, dict):
                        continue
                    inp += usage.get("inputTokens") or 0
                    out += usage.get("outputTokens") or 0
                    rea += usage.get("reasoningTokens") or 0
        except OSError:
            return zero
        return {"input_tokens": inp, "output_tokens": out, "reasoning_tokens": rea}

    def analyze(self, path: Path, agent_name: str) -> Dict[str, int]:
        """分析 grok 主 agent chat_history.jsonl (扁平逐行 jsonl)。

        返回 {tool_calls, plain_rounds, assistant_rounds, *_tokens}, 口径同其他 harness:
          tool_calls       : assistant 行顶层 tool_calls list 长度累加
          plain_rounds     : 不带 tool_calls 的 assistant 行数 (只有 content 文字)
          assistant_rounds : type=="assistant" 的行数
          *_tokens         : 同级 updates.jsonl 各 turn_completed.usage 累加
        """
        tool_calls = plain_rounds = assistant_rounds = 0
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") != "assistant":
                    continue
                assistant_rounds += 1
                tcs = obj.get("tool_calls")
                n_tc = len(tcs) if isinstance(tcs, list) else 0
                tool_calls += n_tc
                if n_tc == 0:
                    plain_rounds += 1
        tokens = self._usage_from_updates(path)
        input_tk, output_tk, reasoning_tk = (
            tokens["input_tokens"], tokens["output_tokens"], tokens["reasoning_tokens"]
        )
        return {
            "tool_calls": tool_calls,
            "plain_rounds": plain_rounds,
            "assistant_rounds": assistant_rounds,
            "input_tokens": input_tk,
            "output_tokens": output_tk,
            "reasoning_tokens": reasoning_tk,
            "total_tokens": input_tk + output_tk + reasoning_tk,
        }

    def extract_eval_traj_verdict(self, path: Optional[Path]) -> Tuple[bool, Optional[float]]:
        """从 grok evaluator chat_history.jsonl 兜底解析「首轮裁决」。

        grok 扁平格式 (无 message/role): assistant 行 content 是字符串, 裁决 JSON 以 ```json
        围栏代码块给出, 含 task_declared_complete + completion。
        """
        if not path or not os.path.isfile(path):
            return False, None
        texts: List[str] = []
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if obj.get("type") != "assistant":
                        continue
                    content = obj.get("content")
                    if isinstance(content, str):
                        texts.append(content)
        except OSError:
            return False, None
        if not texts:
            return False, None
        return _extract_completion_from_eval_text(texts)


class OpenjiuwenAdapter(HarnessAdapter):
    """openjiuwen 轨迹适配器。

      session  : ~/.openjiuwen/sessions/<session_name>_<run_id>.trajectory.jsonl
                 —— 逐行 JSONL, 每行是一条 OpenAI 风格消息 ({role, content,
                 tool_calls, usage_metadata}), 工具调用详情、token 用量都在此。
                 (openjiuwen_client._append_tool_call_details 落盘)
                 文件名 = session_name + run_id (两者都来自 task_config, 见 _session_bases):
                   主 agent   : {query.session_name|main}_{run_id}        (executor.py)
                   evaluator  : eval_{eval.session_name|query.session_name|main}_{run_id}
                                                                (evaluator.py, 多一层 eval_ 前缀)
                 故定位必须按 task_config 的 queries[].session_name 匹配。
    """

    name = "openjiuwen"

    def _sessions_dir(self) -> Path:
        return Path("~/.openjiuwen/sessions").expanduser()

    def _session_bases(self, agent_name: str) -> List[str]:
        """按 task_config 算出该 agent 的 session 名 base 候选 (不含 _run_id 后缀)。

        落盘约定:
          主 agent   : {query.session_name|main}_{run_id}
          evaluator  : eval_{eval.session_name|query.session_name|main}_{run_id}
        """
        queries = self.task_config.get("queries") or []
        if not isinstance(queries, list):
            return []
        bases: List[str] = []
        for query in queries:
            if not isinstance(query, dict):
                continue
            base = query.get("session_name") or "main"
            if agent_name == evaluator_agent:
                evaluate = query.get("evaluate")
                if isinstance(evaluate, dict) and evaluate.get("session_name"):
                    base = evaluate["session_name"]
                base = f"eval_{base}"
            if base not in bases:
                bases.append(base)
        return bases

    def find_trajectory(self, agent_name: str) -> Optional[Path]:
        """定位指定 agent 的轨迹文件 (~/.openjiuwen/sessions/*.trajectory.jsonl)。

        有 task_config: 按落盘文件名约定 {base}_{run_id}.trajectory.jsonl 精确匹配
        —— base 取自 queries[].session_name (evaluator 多一层 eval_ 前缀, 见
        _session_bases), run_id 形如 YYYYMMDDTHHMMSS; 多个 base 命中时取文件名
        字典序最大者 (= 时间最晚)。
        无 task_config: 退回旧前缀启发式 (eval_ 前缀 = evaluator)。
        """
        sessions_dir = self._sessions_dir()
        if not sessions_dir.is_dir():
            return None
        cands: List[Path] = []
        bases = self._session_bases(agent_name)
        if bases:
            run_id_re = re.compile(r"^\d{8}T\d{6}$")
            for p in sessions_dir.iterdir():
                if not p.name.endswith(".trajectory.jsonl"):
                    continue
                stem = p.name[: -len(".trajectory.jsonl")]  # {base}_{run_id}
                # 文件名 = {base}_{run_id}; base 本身可含 "_", 故按最长后缀 _run_id 切
                i = stem.rfind("_")
                if i < 0 or not run_id_re.fullmatch(stem[i + 1:]):
                    continue
                if stem[:i] in bases:
                    cands.append(p)
        else:
            want_eval = (agent_name == evaluator_agent)
            cands = [
                p for p in sessions_dir.iterdir()
                if p.name.endswith(".trajectory.jsonl")
                and p.name.startswith("eval_") == want_eval
            ]
        if not cands:
            return None
        return max(cands, key=lambda p: p.name)

    def analyze(self, path: Path, agent_name: str) -> Dict[str, int]:
        """分析 openjiuwen 轨迹 (.trajectory.jsonl, OpenAI 风格逐行 JSONL)。

        返回口径同其他 harness:
          tool_calls       : assistant 消息 tool_calls 列表里工具调用总数
          plain_rounds     : 不带 tool_calls 的 assistant 消息数 (纯文本轮)
          assistant_rounds : role=="assistant" 的消息数
          *_tokens         : 各 assistant 消息 usage_metadata 的 token 字段累加
                             (usage_metadata: {input_tokens, output_tokens,
                             reasoning_tokens, ...}, 逐轮非累积, 累加即总量)
        """
        tool_calls = plain_rounds = assistant_rounds = 0
        input_tk = output_tk = reasoning_tk = 0
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict) or obj.get("role") != "assistant":
                        continue
                    assistant_rounds += 1
                    usage = obj.get("usage_metadata")
                    if isinstance(usage, dict):
                        input_tk += int(usage.get("input_tokens") or 0)
                        output_tk += int(usage.get("output_tokens") or 0)
                        reasoning_tk += int(usage.get("reasoning_tokens") or 0)
                    tcs = obj.get("tool_calls")
                    n_tc = len(tcs) if isinstance(tcs, list) else 0
                    tool_calls += n_tc
                    if n_tc == 0:
                        plain_rounds += 1
        except OSError:
            pass
        return {
            "tool_calls": tool_calls,
            "plain_rounds": plain_rounds,
            "assistant_rounds": assistant_rounds,
            "input_tokens": input_tk,
            "output_tokens": output_tk,
            "reasoning_tokens": reasoning_tk,
            "total_tokens": input_tk + output_tk + reasoning_tk,
        }

    def extract_eval_traj_verdict(self, path: Optional[Path]) -> Tuple[bool, Optional[float]]:
        """从 openjiuwen evaluator 轨迹 (.trajectory.jsonl) 兜底解析「首轮裁决」。

        逐行 JSONL、OpenAI 风格: assistant 行的 content 是纯文本, 用统一的
        _extract_completion_from_eval_text 解析。
        """
        if not path or not os.path.isfile(path):
            return False, None
        texts: List[str] = []
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict) or obj.get("role") != "assistant":
                        continue
                    content = obj.get("content")
                    if isinstance(content, str):
                        texts.append(content)
        except OSError:
            return False, None
        if not texts:
            return False, None
        return _extract_completion_from_eval_text(texts)


class JiuwenSwarmAdapter(HarnessAdapter):
    """JiuwenSwarm dev-stable 原生会话轨迹适配器。

    每个会话目录包含 ``history.json``（NDJSON 事件流）和 ``metadata.json``。
    JiuwenSwarm 的 session id 是随机 UUID，不能靠文件名区分 agent；应使用
    ``metadata.project_dir`` 的 workspace 末段：main 为 ``jiuwenclaw_workspace``，
    其他 agent 为 ``jiuwenclaw_workspace-<agent_name>``。
    """

    name = "jiuwenswarm-dev"

    def _sessions_root(self) -> Path:
        return Path(
            "~/.jiuwenswarm/service_default/agent_default/agent/sessions"
        ).expanduser()

    @staticmethod
    def _workspace_leaf(agent_name: str) -> str:
        if agent_name == "main":
            return "jiuwenclaw_workspace"
        return f"jiuwenclaw_workspace-{agent_name}"

    @staticmethod
    def _metadata(history_path: Path) -> Dict[str, Any]:
        metadata_path = history_path.parent / "metadata.json"
        try:
            with open(metadata_path, encoding="utf-8", errors="replace") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _matches_agent(self, history_path: Path, agent_name: str) -> bool:
        metadata = self._metadata(history_path)
        project_dir = str(metadata.get("project_dir") or "").rstrip("/\\")
        if project_dir:
            return Path(project_dir).name == self._workspace_leaf(agent_name)
        # 旧版 metadata 可能没有 project_dir；evaluator 的标题仍有稳定标记。
        title = str(metadata.get("title") or "").lower()
        return agent_name == evaluator_agent and "evaluator" in title

    def _session_order_key(self, history_path: Path) -> Tuple[float, int, str]:
        metadata = self._metadata(history_path)
        try:
            last_message_at = float(metadata.get("last_message_at") or 0)
        except (TypeError, ValueError):
            last_message_at = 0
        try:
            size = history_path.stat().st_size
        except OSError:
            size = 0
        return last_message_at, size, history_path.parent.name

    def find_trajectory(self, agent_name: str) -> Optional[Path]:
        """定位指定 agent 最新的 ``history.json``。

        根目录与 Hive 的 ``upload_paths`` 保持一致：
        ``~/.jiuwenswarm/service_default/agent_default/agent/sessions``。
        交付件会把该目录映射为任务目录下的 ``sessions``，因此这里只依靠同级
        ``metadata.json.project_dir`` 区分 main/evaluator，不再依赖上级目录名猜测。
        """
        root = self._sessions_root()
        if not root.is_dir():
            return None
        candidates = [
            path for path in root.rglob("history.json")
            if path.is_file() and self._matches_agent(path, agent_name)
        ]
        if not candidates:
            return None
        return max(candidates, key=self._session_order_key)

    def analyze(self, path: Path, agent_name: str) -> Dict[str, int]:
        """分析 JiuwenSwarm ``history.json`` 事件流。

        ``chat.usage_metadata`` 标记一次模型调用的开始；直到下一条 usage 事件前的
        ``chat.tool_call`` 与 ``chat.final`` 都属于同一模型轮。这样可避免把“文字说明
        + 工具调用”的同一轮误算为纯文字轮。token 取 usage_metadata 内的真实用量。
        """
        tool_calls = plain_rounds = assistant_rounds = 0
        input_tk = output_tk = reasoning_tk = 0
        current: Optional[Dict[str, bool]] = None

        def finish_round() -> None:
            nonlocal plain_rounds
            if current and current["has_content"] and not current["has_tool"]:
                plain_rounds += 1

        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    event_type = event.get("event_type")
                    if event_type == "chat.usage_metadata":
                        finish_round()
                        assistant_rounds += 1
                        current = {"has_content": False, "has_tool": False}
                        usage = (event.get("metadata") or {}).get("usage_metadata") or {}
                        if isinstance(usage, dict):
                            input_tk += int(usage.get("input_tokens") or 0)
                            output_tk += int(usage.get("output_tokens") or 0)
                            reasoning_tk += int(usage.get("reasoning_tokens") or 0)
                    elif event_type == "chat.tool_call":
                        tool_calls += 1
                        if current is None:
                            assistant_rounds += 1
                            current = {"has_content": False, "has_tool": False}
                        current["has_tool"] = True
                    elif (event_type == "chat.final"
                          and str(event.get("content") or "").strip()):
                        if current is None:
                            assistant_rounds += 1
                            current = {"has_content": False, "has_tool": False}
                        current["has_content"] = True
        except OSError:
            pass
        finish_round()
        return {
            "tool_calls": tool_calls,
            "plain_rounds": plain_rounds,
            "assistant_rounds": assistant_rounds,
            "input_tokens": input_tk,
            "output_tokens": output_tk,
            "reasoning_tokens": reasoning_tk,
            "total_tokens": input_tk + output_tk + reasoning_tk,
        }

    def extract_eval_traj_verdict(
        self, path: Optional[Path]
    ) -> Tuple[bool, Optional[float]]:
        """从 evaluator history 的 ``chat.final`` 文本兜底提取首轮裁决。"""
        if not path or not path.is_file():
            return False, None
        texts: List[str] = []
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict) or event.get("event_type") != "chat.final":
                        continue
                    content = event.get("content")
                    if isinstance(content, str) and content.strip():
                        texts.append(content)
        except OSError:
            return False, None
        return _extract_completion_from_eval_text(texts) if texts else (False, None)


class JiuwenSwarmXiaoyiAdapter(JiuwenSwarmAdapter):
    """JiuwenSwarm xiaoyi_0.2.4.beta3 会话轨迹适配器。

    沙箱原始路径为 ``~/.jiuwenswarm/agent/sessions/<session_id>``，交付件中
    ``agent/sessions`` 会被映射为任务目录下的 ``sessions``。每个会话包含
    ``metadata.json`` 和消息型 ``history.jsonl``；主/evaluator 依靠
    ``metadata.project_dir`` 的 ``workspace[-<agent>]`` 末段区分。
    """

    name = "jiuwenswarm-xiaoyi"

    def _sessions_root(self) -> Path:
        return Path("~/.jiuwenswarm/agent/sessions").expanduser()

    @staticmethod
    def _workspace_leaf(agent_name: str) -> str:
        if agent_name == "main":
            return "workspace"
        return f"workspace-{agent_name}"

    def find_trajectory(self, agent_name: str) -> Optional[Path]:
        """按 metadata.project_dir 定位指定 agent 最新的 ``history.jsonl``。"""
        root = self._sessions_root()
        if not root.is_dir():
            return None
        candidates = [
            path for path in root.rglob("history.jsonl")
            if path.is_file()
            and ".prewarm" not in path.parts
            and self._matches_agent(path, agent_name)
        ]
        if not candidates:
            return None
        return max(candidates, key=self._session_order_key)

    @staticmethod
    def _tool_call_id(event: Dict[str, Any]) -> str:
        tool_call = event.get("tool_call") or {}
        if not isinstance(tool_call, dict):
            tool_call = {}
        return str(
            tool_call.get("tool_call_id")
            or tool_call.get("call_id")
            or tool_call.get("id")
            or event.get("tool_call_id")
            or event.get("call_id")
            or ""
        )

    def analyze(self, path: Path, agent_name: str) -> Dict[str, int]:
        """分析 Xiaoyi 消息型 ``history.jsonl``。

        一次模型工具轮可能并行产生多条 ``chat.tool_call``，随后逐条产生
        ``chat.tool_result``，因此按 pending tool_call_id 从首个 call 到最后一个
        result 合并成一个 assistant 工具轮。带顶层 ``usage`` 的 ``chat.final`` 是
        请求末尾的纯文本轮，同时携带该请求的汇总 token；中间不带 usage 的
        ``chat.final`` 只是工具循环中的阶段文本，不重复计轮次。
        """
        tool_calls = plain_rounds = assistant_rounds = 0
        input_tk = output_tk = reasoning_tk = total_tk = 0
        pending_tool_ids: set[str] = set()
        tool_round_open = False
        has_usage_final = False
        has_final_content = False

        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict) or event.get("role") != "assistant":
                        continue

                    event_type = event.get("event_type")
                    if event_type == "chat.tool_call":
                        tool_calls += 1
                        if not tool_round_open:
                            assistant_rounds += 1
                            tool_round_open = True
                        call_id = self._tool_call_id(event)
                        if call_id:
                            pending_tool_ids.add(call_id)
                    elif event_type == "chat.tool_result":
                        call_id = self._tool_call_id(event)
                        if call_id:
                            pending_tool_ids.discard(call_id)
                        if not pending_tool_ids:
                            tool_round_open = False
                    elif event_type == "chat.final":
                        has_final_content = has_final_content or bool(
                            str(event.get("content") or "").strip()
                        )
                        usage = event.get("usage")
                        if not isinstance(usage, dict):
                            continue

                        has_usage_final = True
                        assistant_rounds += 1
                        plain_rounds += 1
                        in_tokens = int(usage.get("input_tokens") or 0)
                        out_tokens = int(usage.get("output_tokens") or 0)
                        reason_tokens = int(usage.get("reasoning_tokens") or 0)
                        input_tk += in_tokens
                        output_tk += out_tokens
                        reasoning_tk += reason_tokens
                        total_tk += int(
                            usage.get("total_tokens")
                            or (in_tokens + out_tokens + reason_tokens)
                        )
        except (OSError, TypeError, ValueError):
            pass

        # 兼容没有 usage summary 的未完成/旧版 Xiaoyi 历史：最后的 final 至少是
        # 一轮纯文字回复，但不虚构 token。
        if has_final_content and not has_usage_final:
            assistant_rounds += 1
            plain_rounds += 1

        return {
            "tool_calls": tool_calls,
            "plain_rounds": plain_rounds,
            "assistant_rounds": assistant_rounds,
            "input_tokens": input_tk,
            "output_tokens": output_tk,
            "reasoning_tokens": reasoning_tk,
            "total_tokens": total_tk,
        }

class TaichuAdapter(HarnessAdapter):
    """TaiChu CLI（taichu-cli-linux 沙箱）原生会话轨迹适配器。

    落盘布局（``$TAICHU_HOME`` 默认 ``/home/ma-user/taichu``，与 src/taichu_client.py 一致）::

        $TAICHU_HOME/
        ├── evidence/<agent>/native/taichu-session-ledger.jsonl     # 每轮调用前清空，只剩最后一轮的证据
        └── user/agent_instances/<persona>/session_workspaces/
            └── <session_id>_workspace/.taichu/session-transcripts/<session_id>.jsonl

    persona：``main`` → ``sys_celia_main``，其余 agent 以自身名称为 persona。

    轨迹源优先级：
      1. session transcript —— taichu 原生、按 session 累计全部 run，**不会被每轮清空**，
         多轮 simulator 交互的完整轨迹只在这里；同一 persona 多个 session 时取最新的。
      2. evidence ledger —— 同一份事件格式，单 session 时与 transcript 字节一致；
         transcript 不在（未回收 user/）时兜底。

    两者都是 NDJSON 事件流，``event`` 字段区分：
      - ``model_output``：一次模型调用；``payload.assistant.content`` 的 ``toolCall`` 块计工具调用，
        ``usage.{input,output}`` 计 token（``error_message`` 非空的失败调用不计入 assistant 轮）；
      - ``tool_call`` / ``tool_result``：工具执行事实（与 toolCall 块一一对应，不重复计数）。
    """

    name = "taichu"
    DEFAULT_PERSONA = "sys_celia_main"

    @staticmethod
    def _home() -> Path:
        return Path(os.environ.get("TAICHU_HOME") or "/home/ma-user/taichu").expanduser()

    @classmethod
    def _persona(cls, agent_name: str) -> str:
        return cls.DEFAULT_PERSONA if agent_name == "main" else agent_name

    @staticmethod
    def _read_events(path: Path) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, dict):
                        events.append(obj)
        except OSError:
            pass
        return events

    def _transcripts(self, agent_name: str) -> List[Path]:
        root = (self._home() / "user" / "agent_instances" / self._persona(agent_name)
                / "session_workspaces")
        if not root.is_dir():
            return []
        return [
            p for p in root.glob("*_workspace/.taichu/session-transcripts/*.jsonl")
            if p.is_file()
        ]

    def find_trajectory(self, agent_name: str) -> Optional[Path]:
        """优先取该 persona 最新的 session transcript，缺失时退回 evidence ledger。"""
        transcripts = self._transcripts(agent_name)
        if transcripts:
            return max(transcripts, key=lambda p: (p.stat().st_mtime, p.stat().st_size))
        ledger = self._home() / "evidence" / agent_name / "native" / "taichu-session-ledger.jsonl"
        return ledger if ledger.is_file() else None

    def analyze(self, path: Path, agent_name: str) -> Dict[str, int]:
        """按 ``model_output`` 逐次模型调用统计。

        tool_calls       : toolCall 块总数（同一轮可多个）
        assistant_rounds : 成功的模型调用数（失败调用只有 error_message、无内容、usage 全 0）
        plain_rounds     : 不含 toolCall 的成功模型调用数
        *_tokens         : usage.input / usage.output 累加；taichu 不单独报告 reasoning token
        """
        tool_calls = plain_rounds = assistant_rounds = 0
        input_tk = output_tk = reasoning_tk = 0
        for event in self._read_events(path):
            if event.get("event") != "model_output":
                continue
            assistant = (event.get("payload") or {}).get("assistant") or {}
            if assistant.get("error_message"):
                continue
            blocks = [b for b in (assistant.get("content") or []) if isinstance(b, dict)]
            assistant_rounds += 1
            n_tc = sum(1 for b in blocks if b.get("type") == "toolCall")
            tool_calls += n_tc
            if n_tc == 0:
                plain_rounds += 1
            usage = assistant.get("usage") or {}
            if isinstance(usage, dict):
                input_tk += int(usage.get("input") or 0)
                output_tk += int(usage.get("output") or 0)
                reasoning_tk += int(usage.get("reasoning") or usage.get("reasoning_tokens") or 0)
        return {
            "tool_calls": tool_calls,
            "plain_rounds": plain_rounds,
            "assistant_rounds": assistant_rounds,
            "input_tokens": input_tk,
            "output_tokens": output_tk,
            "reasoning_tokens": reasoning_tk,
            "total_tokens": input_tk + output_tk + reasoning_tk,
        }

    def extract_eval_traj_verdict(self, path: Optional[Path]) -> Tuple[bool, Optional[float]]:
        """从 evaluator 轨迹里各次 ``model_output`` 的 text 块兜底提取首轮裁决。"""
        if not path or not Path(path).is_file():
            return False, None
        texts: List[str] = []
        for event in self._read_events(Path(path)):
            if event.get("event") != "model_output":
                continue
            assistant = (event.get("payload") or {}).get("assistant") or {}
            text = "".join(
                b.get("text", "") for b in (assistant.get("content") or [])
                if isinstance(b, dict) and b.get("type") == "text"
            )
            if text.strip():
                texts.append(text)
        return _extract_completion_from_eval_text(texts) if texts else (False, None)


class CodexAdapter(HarnessAdapter):
    """Codex CLI rollout 原生会话轨迹适配器。

    ``sessions/YYYY/MM/DD/rollout-*.jsonl`` 中的 ``session_meta.payload.cwd``
    用于区分 main/evaluator；同一回合的 response_item 和 event_msg 有镜像
    内容，只解析 response_item，避免工具调用和回复重复统计。
    """

    name = "codex"

    @staticmethod
    def _read_events(path: Path):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(event, dict):
                        yield event
        except OSError:
            return

    @classmethod
    def _session_meta(cls, path: Path) -> Dict[str, Any]:
        for event in cls._read_events(path):
            if event.get("type") == "session_meta":
                payload = event.get("payload")
                return payload if isinstance(payload, dict) else {}
        return {}

    @classmethod
    def _matches_agent(cls, path: Path, agent_name: str) -> bool:
        cwd = str(cls._session_meta(path).get("cwd") or "").rstrip("/\\")
        parts = Path(cwd).parts
        workspace = "workspace" if agent_name == "main" else f"workspace-{agent_name}"
        return workspace in parts

    def find_trajectory(self, agent_name: str) -> Optional[Path]:
        root = Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser() / "sessions"
        if not root.is_dir():
            return None
        candidates = [
            (str(self._session_meta(path).get("timestamp") or ""), path)
            for path in root.rglob("rollout-*.jsonl")
            if path.is_file() and self._matches_agent(path, agent_name)
        ]
        return max(candidates, default=(None, None), key=lambda item: item[0])[1]

    @staticmethod
    def _message_text(payload: Dict[str, Any]) -> str:
        return "\n".join(
            str(part.get("text") or "")
            for part in (payload.get("content") or [])
            if isinstance(part, dict) and part.get("type") == "output_text"
        )

    def analyze(self, path: Path, agent_name: str) -> Dict[str, int]:
        tool_calls = plain_rounds = assistant_rounds = 0
        input_tk = output_tk = reasoning_tk = 0
        # 同一模型调用可能先输出说明文字、再调用多个工具；token_count 是调用
        # 结束边界，last_token_usage 是本次调用的增量（跨用户轮次也可直接累加）。
        round_tool_calls = 0
        round_has_text = False

        def finish_round() -> None:
            nonlocal plain_rounds, assistant_rounds, round_tool_calls, round_has_text
            if round_tool_calls or round_has_text:
                assistant_rounds += 1
                if not round_tool_calls and round_has_text:
                    plain_rounds += 1
            round_tool_calls = 0
            round_has_text = False

        for event in self._read_events(path):
            event_type = event.get("type")
            payload = event.get("payload")
            if not isinstance(payload, dict):
                continue
            if event_type == "event_msg" and payload.get("type") == "token_count":
                info = payload.get("info")
                usage = info.get("last_token_usage") if isinstance(info, dict) else None
                if isinstance(usage, dict):
                    input_tk += int(usage.get("input_tokens") or 0)
                    output_tk += int(usage.get("output_tokens") or 0)
                    reasoning_tk += int(
                        usage.get("reasoning_output_tokens")
                        or usage.get("reasoning_tokens") or 0
                    )
                finish_round()
                continue
            if event_type != "response_item":
                continue
            payload_type = payload.get("type")
            if payload_type in ("function_call", "custom_tool_call"):
                tool_calls += 1
                round_tool_calls += 1
            elif payload_type == "message" and payload.get("role") == "assistant":
                round_has_text = round_has_text or bool(self._message_text(payload).strip())
        # 兼容缺少 token_count 的旧版/中断会话；已有 token_count 的轮次标志已清空。
        finish_round()
        return {
            "tool_calls": tool_calls,
            "plain_rounds": plain_rounds,
            "assistant_rounds": assistant_rounds,
            "input_tokens": input_tk,
            "output_tokens": output_tk,
            "reasoning_tokens": reasoning_tk,
            # Codex 的 output_tokens 已包含 reasoning token，不能再次相加。
            "total_tokens": input_tk + output_tk,
        }

    def extract_eval_traj_verdict(self, path: Optional[Path]) -> Tuple[bool, Optional[float]]:
        if not path or not path.is_file():
            return False, None
        texts = [
            self._message_text(payload)
            for event in self._read_events(path)
            if event.get("type") == "response_item"
            and isinstance((payload := event.get("payload")), dict)
            and payload.get("type") == "message"
            and payload.get("role") == "assistant"
            and self._message_text(payload).strip()
        ]
        return _extract_completion_from_eval_text(texts) if texts else (False, None)


HARNESS_ADAPTER_CLASSES: Dict[str, type] = {
    "openclaw": OpenclawAdapter,
    "openclaw-local": OpenclawAdapter,
    "openclaw-tui": OpenclawAdapter,
    "hermes": HermesAdapter,
    "claude-code": ClaudeCodeAdapter,
    "codebuddy": CodebuddyAdapter,
    "dsh": DshAdapter,
    "opencode": OpencodeAdapter,
    "pi": PiAdapter,
    "grok": GrokAdapter,
    "openjiuwen": OpenjiuwenAdapter,
    "jiuwenswarm": JiuwenSwarmAdapter,
    "jiuwenswarm-dev": JiuwenSwarmAdapter,
    "jiuwenswarm-dev-stable": JiuwenSwarmAdapter,
    "jiuwenswarm-xiaoyi": JiuwenSwarmXiaoyiAdapter,
    "taichu": TaichuAdapter,
    "codex": CodexAdapter,
}


def get_adapter(harness_type: str, task_config: Optional[Dict[str, Any]] = None) -> HarnessAdapter:
    """按 harness_type 构造适配器, 并把 task_config 原始 dict 注入。

    task_config 从哪来: task_status.py 的 compute_task_status 在执行前已经
    json.load 过同一文件(确认存在且合法), 此处传引用即可, 不在 adapter 侧
    重新读文件 —— 避免双读路径与文件不存在的报错分叉。
    task_config 为 None 时 OpenjiuwenAdapter._session_bases 退回旧前缀启发式
    (eval_ 前缀 = evaluator), 其余 adapter 不受影响。
    """
    cls = HARNESS_ADAPTER_CLASSES.get(harness_type, HarnessAdapter)
    return cls(task_config=task_config)
