# -*- coding: utf-8 -*-
"""Unit tests for P0 + P1 Evaluator Rubrics & Runtime Isolation (TEAM-455)."""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import logging
import sys
import types
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

TASK_DIR = Path(__file__).resolve().parents[1]
if str(TASK_DIR) not in sys.path:
    sys.path.insert(0, str(TASK_DIR))

from harness_automation import HarnessAutomation, create_simulator  # noqa: E402
from scripts.task_status import extract_evaluator_use_verdict, extract_run_log_verdict  # noqa: E402
from src.config import ConfigLoader, EvaluateConfig, QueryItem  # noqa: E402
from src.eval_isolation import RuntimeConfigRedactor, is_evaluator_agent  # noqa: E402
from src.evaluator.evaluator import DEFAULT_EVAL_PROMPT, Rubric  # noqa: E402
from src.executor import execute_queries  # noqa: E402
from src.workspace import BaseWorkspaceManager  # noqa: E402


class _StubWorkspaceManager(BaseWorkspaceManager):
    def __init__(self, root: Path):
        self._root = root

    def get_agent_workspace(self, agent_name: str) -> Path:
        ws = self._root / f"ws_{agent_name}"
        ws.mkdir(parents=True, exist_ok=True)
        return ws

    def _copy_agent_configs(self, workspace: Path, config_files, agent_dir: str) -> None:
        pass


def test_p0_flat_layout_isolates_eval_files_before_workspace_copy(tmp_path):
    env_dir = tmp_path / "env_case"
    env_dir.mkdir()
    (env_dir / "rubrics.json").write_text(
        json.dumps({"rubrics": [{"id": "C1", "when": "final", "text": "SECRET_RUBRIC"}]}),
        encoding="utf-8",
    )
    (env_dir / "user_queries.json").write_text(
        json.dumps([{"evaluate": [{"custom_rubrics": [{"id": "C1", "text": "SECRET_UQ"}]}]}]),
        encoding="utf-8",
    )
    (env_dir / "oracle.json").write_text(json.dumps({"answer": "SECRET_ORACLE"}), encoding="utf-8")
    (env_dir / "rendered_prompt.json").write_text(json.dumps({"prompt": "SECRET"}), encoding="utf-8")
    (env_dir / "axes_sampled_with_final_prompt.json").write_text(json.dumps({"axes": {}}), encoding="utf-8")
    (env_dir / "eval_spec.json").write_text(json.dumps({"bucket_map": {"core": ["C1"]}}), encoding="utf-8")
    # Normal business data files MUST remain untouched and copied
    (env_dir / "sales.csv").write_text("col1,col2\n1,2\n", encoding="utf-8")
    (env_dir / "eval_metrics.json").write_text(json.dumps({"accuracy": 0.96}), encoding="utf-8")
    (env_dir / "eval_dataset.json").write_text(json.dumps([{"id": 1, "name": "alpha"}]), encoding="utf-8")

    cfg = ConfigLoader.load_from_dict({
        "harness_type": "claude-code",
        "input_dir": {"user_dir": {"path": str(env_dir), "user_workspace": ""}},
        "agents": [{"name": "main", "config": []}, {"name": "evaluator", "config": []}],
        "queries": [{
            "agent_name": "main",
            "text": "reconcile sales.csv",
            "evaluate": {"agent_name": "evaluator", "rubrics_ref": "rubrics.json#/rubrics"},
        }],
    })
    iso_paths = cfg.isolated_eval_paths()
    assert str((env_dir / "rubrics.json").resolve()) in iso_paths
    assert str((env_dir / "user_queries.json").resolve()) in iso_paths
    assert str((env_dir / "oracle.json").resolve()) in iso_paths
    assert str((env_dir / "eval_spec.json").resolve()) in iso_paths
    assert str((env_dir / "eval_metrics.json").resolve()) not in iso_paths
    assert str((env_dir / "eval_dataset.json").resolve()) not in iso_paths

    with patch("harness_automation.User_simulator") as sim_cls:
        cfg.simulator_config = "dummy.json"
        create_simulator(cfg)
        tree = sim_cls.call_args.kwargs["user_directory"]
    assert "rubrics.json" not in tree
    assert "user_queries.json" not in tree
    assert "sales.csv" in tree

    ws_mgr = _StubWorkspaceManager(tmp_path / "workspaces")
    main_ws = ws_mgr.get_agent_workspace("main")
    (main_ws / "rubrics.json").write_text("STALE", encoding="utf-8")

    stub_auto = SimpleNamespace(
        config=cfg,
        workspace_manager=ws_mgr,
        _resolve_map_file=HarnessAutomation._resolve_map_file,
        _primary_agent_name=lambda: "main",
    )
    asyncio.run(HarnessAutomation._setup_workspaces(stub_auto))

    for name in ("rubrics.json", "user_queries.json", "oracle.json", "rendered_prompt.json", "axes_sampled_with_final_prompt.json", "eval_spec.json"):
        assert not (env_dir / name).exists()
        assert not (main_ws / name).exists()
    assert (main_ws / "sales.csv").is_file()
    assert (main_ws / "eval_metrics.json").is_file()
    assert (main_ws / "eval_dataset.json").is_file()


def test_p0_setup_from_map_excludes_eval_files(tmp_path):
    src_dir = tmp_path / "src"
    (src_dir / "bundle").mkdir(parents=True)
    (src_dir / "bundle" / "input.csv").write_text("x\n1\n", encoding="utf-8")
    (src_dir / "bundle" / "user_queries.json").write_text('{"secret": 1}', encoding="utf-8")
    (src_dir / "rubrics.json").write_text('{"rubrics": []}', encoding="utf-8")
    map_file = tmp_path / "MAP_Linux.json"
    map_file.write_text(json.dumps({"rubrics.json": "~/rubrics.json", "bundle": "~/bundle"}), encoding="utf-8")

    ws_mgr = _StubWorkspaceManager(tmp_path / "workspaces")
    main_ws = ws_mgr.get_agent_workspace("main")
    ws_mgr.setup_from_map(
        str(map_file),
        base_dir=str(src_dir),
        agent_name="main",
        excluded_content=frozenset({str((src_dir / "rubrics.json").resolve())}),
    )
    assert not (main_ws / "rubrics.json").exists()
    assert not (main_ws / "bundle" / "user_queries.json").exists()
    assert (main_ws / "bundle" / "input.csv").is_file()


def test_p0_runtime_config_redactor(tmp_path):
    cfg_path = tmp_path / "case.json"
    original = {
        "harness_type": "claude-code",
        "agents": [{"name": "main"}, {"name": "evaluator"}],
        "queries": [{"agent_name": "main", "text": "q", "evaluate": {"rubrics": ["SECRET_R"]}}],
    }
    cfg_path.write_text(json.dumps(original), encoding="utf-8")
    with RuntimeConfigRedactor([cfg_path], restore=True):
        txt = cfg_path.read_text(encoding="utf-8")
        assert "SECRET_R" not in txt
        assert json.loads(txt)["agents"] == [{"name": "main"}, {"name": "evaluator"}]
    assert json.loads(cfg_path.read_text(encoding="utf-8")) == original


def test_p1_claudecode_and_pi_evaluator_session_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("EVAL_ISOLATION_TMPDIR", str(tmp_path / "iso_root"))
    assert is_evaluator_agent("evaluator", "eval_main_r1") is True

    fake_claude_sdk = types.ModuleType("claude_agent_sdk")
    for cls_name in (
        "AssistantMessage", "ClaudeAgentOptions", "ClaudeSDKClient", "ClaudeSDKError",
        "ResultMessage", "SystemMessage", "TextBlock", "ToolResultBlock", "ToolUseBlock", "UserMessage",
    ):
        setattr(fake_claude_sdk, cls_name, type(cls_name, (), {}))
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", fake_claude_sdk)

    import src.claudecode_client as cc_mod
    importlib.reload(cc_mod)
    monkeypatch.setattr(cc_mod, "_CC_USER_SETTINGS_PATH", tmp_path / "missing_settings.json")

    fake_cli = tmp_path / 'claude'
    fake_cli.write_text('#!/bin/sh', encoding='utf-8')
    monkeypatch.setenv('CLAUDE_CODE_CLI_PATH', str(fake_cli))
    client = cc_mod.ClaudecodeClient(platform=['linux'])
    main_agent = client.get_agent("main", "main_r1")
    eval_agent = client.get_agent("evaluator", "eval_main_r1")
    assert "CLAUDE_CONFIG_DIR" not in main_agent._env
    iso_dir = Path(eval_agent._env["CLAUDE_CONFIG_DIR"])
    assert iso_dir.is_dir()
    assert ".claude" not in iso_dir.parts
    proj_file = iso_dir / "projects" / "eval" / "s1.jsonl"
    proj_file.parent.mkdir(parents=True)
    proj_file.write_text('{"rubric": "SECRET"}\n', encoding="utf-8")
    asyncio.run(eval_agent.cleanup_eval_session())
    assert not proj_file.exists()
    asyncio.run(client.close())
    assert not iso_dir.exists()


def test_p1_deferred_eval_log_and_sanitized_debug_log(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    import src.evaluator.evaluator as ev_mod

    custom_log_dir = tmp_path / "logs"
    monkeypatch.setattr(ev_mod, "log_dir", custom_log_dir)
    eval_log_path = custom_log_dir / "evaluator_use.log"
    for h in list(ev_mod.eval_logger.handlers):
        ev_mod.eval_logger.removeHandler(h)
        h.close()
    new_handler = logging.FileHandler(eval_log_path, encoding="utf-8", delay=True)
    new_handler.setFormatter(logging.Formatter("%(message)s"))
    ev_mod.eval_logger.addHandler(new_handler)

    case_log_path = custom_log_dir / "case_upstream.log"
    custom_log_dir.mkdir(parents=True, exist_ok=True)
    case_handler = logging.FileHandler(case_log_path, encoding="utf-8")
    case_handler.setLevel(logging.DEBUG)
    harness_logger = logging.getLogger("harness_automation")
    harness_logger.setLevel(logging.DEBUG)
    harness_logger.addHandler(case_handler)

    rubrics = [Rubric(id="R1", when="final", evaluator="llm_judge", text="SECRET_UPSTREAM_CRITERION")]
    ev_cfg = EvaluateConfig(agent_name="evaluator", eval_step=1, to_simulator=True)
    ev_cfg.structured_rubrics = rubrics
    ev_cfg.resolve_runtime()

    cleanup_called = []

    class _FakeEvalAgent:
        session_key = "eval_s1"
        async def execute(self, prompt: str):
            return SimpleNamespace(success=True, content=json.dumps({
                "completion": 1.0,
                "inclination": "accept",
                "task_declared_complete": True,
                "rubric_checks": [{"rubric_id": "R1", "criterion": "SECRET_UPSTREAM_CRITERION", "passed": 1, "evidence": "SECRET_EV"}],
                "reason": "ok",
            }))
        async def cleanup_eval_session(self):
            cleanup_called.append(True)

    mid_run = {}

    class _Sim:
        def __init__(self):
            self.turns = 0
        def update_origin_query(self, q):
            pass
        async def achat(self, reply, evaluator_feedback=None, **kwargs):
            self.turns += 1
            if self.turns == 1:
                mid_run["leaked_mid_run"] = eval_log_path.exists() and bool(eval_log_path.read_text(encoding="utf-8").strip())
                return "keep going"
            return "【Task_Done】"

    fake_eval = _FakeEvalAgent()
    try:
        asyncio.run(execute_queries(
            queries=[QueryItem(agent_name="main", text="do task", session_name="main", use_simulator=True, evaluate=ev_cfg)],
            client=SimpleNamespace(gateway=None),
            get_agent_fn=lambda name, sess: fake_eval if name == "evaluator" else SimpleNamespace(_bg_pending_children=set()),
            execute_with_retry_fn=AsyncMock(return_value=(SimpleNamespace(content="answer", tool_calls=[]), False)),
            simulator_factory=lambda: _Sim(),
            max_turn=3,
            run_id="RUN_UP",
        ))
    finally:
        case_handler.flush()
        harness_logger.removeHandler(case_handler)
        case_handler.close()

    assert len(cleanup_called) == 2
    assert mid_run["leaked_mid_run"] is False
    flushed = [json.loads(ln) for ln in eval_log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(flushed) == 2
    assert flushed[0]["evaluation"]["rubric_checks"][0]["criterion"] == "SECRET_UPSTREAM_CRITERION"

    case_log_text = case_log_path.read_text(encoding="utf-8")
    assert "SECRET_UPSTREAM_CRITERION" not in case_log_text
    assert "SECRET_EV" not in case_log_text
    has_verdict, comp = extract_run_log_verdict(case_log_path)
    assert has_verdict is True and comp == 1.0
    has_use, use_comp, _ = extract_evaluator_use_verdict(eval_log_path)
    assert has_use is True and use_comp == 1.0


def test_p1_llm_proxy_redacts_evaluator_keeps_main(tmp_path, monkeypatch):
    proxy_dir = TASK_DIR / "llm_proxy_lite"
    if str(proxy_dir) not in sys.path:
        sys.path.insert(0, str(proxy_dir))
    spec = importlib.util.spec_from_file_location("_test_up_proxy_app", proxy_dir / "app.py")
    proxy_app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(proxy_app)

    traj_dir = tmp_path / "logs_proxy" / "traj"
    monkeypatch.setattr(proxy_app, "TRAJECTORY_DIR", traj_dir)
    monkeypatch.delenv("LLM_PROXY_EVAL_TRACE_MODE", raising=False)

    eval_body = {
        "model": "claude",
        "system": DEFAULT_EVAL_PROMPT,
        "messages": [{"role": "user", "content": "SECRET_RUBRIC_PROMPT rubric_checks task_declared_complete inclination"}],
    }
    eval_req = SimpleNamespace(
        method="POST",
        url=SimpleNamespace(path="/v1/messages", query=""),
        headers={},
        state=SimpleNamespace(started=datetime(2026, 12, 29, 12, 0, 0), request_id="r_eval", provider="ip_map1", body=eval_body),
    )
    proxy_app._append_index(eval_req, "anthropic", "claude", {"status_code": 200, "json": {"text": "SECRET_OUT"}}, tok_in=300, tok_out=50, success=True)

    main_body = {"model": "deepseek", "messages": [{"role": "user", "content": "NORMAL_USER_TASK"}]}
    main_req = SimpleNamespace(
        method="POST",
        url=SimpleNamespace(path="/v1/messages", query=""),
        headers={},
        state=SimpleNamespace(started=datetime(2026, 12, 29, 12, 0, 1), request_id="r_main", provider="ip_map1", body=main_body),
    )
    proxy_app._append_index(main_req, "anthropic", "deepseek", {"status_code": 200, "json": {"text": "NORMAL_REPLY"}}, tok_in=100, tok_out=40, success=True)

    data_text = list((traj_dir / "data").glob("*.jsonl"))[0].read_text(encoding="utf-8")
    assert "SECRET_RUBRIC_PROMPT" not in data_text
    assert "SECRET_OUT" not in data_text
    assert "[REDACTED_EVALUATOR_TRAFFIC]" in data_text
    assert "NORMAL_USER_TASK" in data_text
    idx_rows = [json.loads(ln) for ln in (traj_dir / "index.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert idx_rows[0]["evaluator_redacted"] is True and idx_rows[0]["tok_in"] == 300
    assert idx_rows[1].get("evaluator_redacted") is None and idx_rows[1]["tok_in"] == 100
