"""
Hermes Agent 进程内客户端封装 (Python 库模式)

直接 import hermes-agent 的 AIAgent 类,在同一个 Python 进程里跑 agent。

公开 API:
  HermesClient / HermesAgent / ExecutionResult / ExecutionOptions / HermesError
  build_hermes_client()
  HermesWorkspaceManager / HermesAgentManager / hermes_execute_queries()
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import random
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from run_agent import AIAgent as _AIAgent  # noqa: F401

from src.workspace import BaseWorkspaceManager, copy_path
from src.api_health import log_api_retry, wait_for_api_if_needed
from src.config import AgentModelConfig, warn_agent_model_conflict

logger = logging.getLogger("harness_automation")


# ---------------------------------------------------------------------------
# AIAgent 延迟加载
# ---------------------------------------------------------------------------

_HERMES_AGENT_ROOT_ENV = "HERMES_AGENT_ROOT"
_HERMES_AGENT_ROOT_DEFAULT = Path("~/.hermes/hermes-agent").expanduser()
_AIAgent_cls = None  # type: ignore[assignment]

# simulator_config 的标准协议值 -> hermes 内部 transport 名
_HERMES_API_MODE = {
    "anthropic-messages": "anthropic_messages",
    "openai-completions": "chat_completions",
    "openai-responses": "codex_responses",
}


def _hermes_agent_root() -> str:
    return os.environ.get(_HERMES_AGENT_ROOT_ENV, _HERMES_AGENT_ROOT_DEFAULT)


def _import_AIAgent():
    global _AIAgent_cls
    if _AIAgent_cls is not None:
        return _AIAgent_cls

    hermes_path = _hermes_agent_root()
    if hermes_path not in sys.path:
        sys.path.insert(0, hermes_path)

    saved_utils = {}
    for key in list(sys.modules):
        if key == "utils" or key.startswith("utils."):
            saved_utils[key] = sys.modules.pop(key)

    try:
        run_agent_mod = importlib.import_module("run_agent")
    except Exception as e:
        sys.modules.update(saved_utils)
        raise HermesError(
            f"无法 import hermes-agent.run_agent (检查 {hermes_path} 是否存在,"
            f"以及 pip 依赖是否齐全): {e}"
        ) from e

    _AIAgent_cls = getattr(run_agent_mod, "AIAgent")
    logger.debug("AIAgent imported from %s", hermes_path)
    return _AIAgent_cls


# ---------------------------------------------------------------------------
# hermes profile API 延迟加载
# ---------------------------------------------------------------------------

_hermes_profiles_mod = None  # type: ignore[assignment]


def _import_hermes_profiles():
    global _hermes_profiles_mod
    if _hermes_profiles_mod is not None:
        return _hermes_profiles_mod
    hermes_path = os.environ.get("HERMES_AGENT_ROOT", _HERMES_AGENT_ROOT_DEFAULT)
    if hermes_path not in sys.path:
        sys.path.insert(0, hermes_path)

    saved_utils = {}
    for key in list(sys.modules):
        if key == "utils" or key.startswith("utils."):
            saved_utils[key] = sys.modules.pop(key)

    try:
        mod = importlib.import_module("hermes_cli.profiles")
    except Exception as e:
        sys.modules.update(saved_utils)
        raise RuntimeError(
            f"无法 import hermes_cli.profiles (检查 {hermes_path}): {e}"
        ) from e
    _hermes_profiles_mod = mod
    return mod


# ============================================================================
# 异常类型
# ============================================================================

class HermesError(RuntimeError):
    """Hermes agent 调用失败。"""


HermesGatewayError = HermesError


# ============================================================================
# config.yaml 读取
# ============================================================================

def _hermes_home_path() -> Path:
    home = os.environ.get("HERMES_HOME")
    return Path(home).expanduser() if home else Path.home() / ".hermes"


def _global_hermes_home() -> Path:
    return Path.home() / ".hermes"


def _load_aiagent_kwargs_from_config(
    config_path: Optional[Path] = None,
) -> Dict[str, Any]:
    cfg_path = config_path or (_global_hermes_home() / "config.yaml")
    if not cfg_path.is_file():
        logger.warning(
            "config.yaml 不存在: %s — AIAgent 将以全空参数初始化, "
            "请求大概率会 503", cfg_path,
        )
        return {}

    try:
        import yaml
    except ImportError as e:
        raise HermesError(
            "需要 PyYAML 才能读 ~/.hermes/config.yaml: pip install pyyaml"
        ) from e

    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except Exception as e:
        raise HermesError(f"读 config.yaml 失败 ({cfg_path}): {e}") from e

    model_section = data.get("model") or {}
    if not isinstance(model_section, dict):
        return {}

    model_name = (
        model_section.get("model")
        or model_section.get("default")
        or ""
    )
    provider = model_section.get("provider") or None
    base_url = model_section.get("base_url") or None
    api_key = model_section.get("api_key") or None

    # 新版 provider 结构(平台 hermes_config.yaml 模板): model.provider 只存名字,
    # base_url/api_key/transport/default_model 在顶层 providers.<name> 条目里。
    # 旧读取只认 model 段内联或 custom_providers: 段, 新模板下全落空,
    # AIAgent 查不到 provider 即报 "No LLM provider configured"。
    transport = None
    if isinstance(provider, str) and provider:
        provs = data.get("providers") or {}
        pv = provs.get(provider) if isinstance(provs, dict) else None
        if isinstance(pv, dict):
            base_url = base_url or pv.get("api") or pv.get("base_url")
            api_key = api_key or pv.get("api_key")
            if not model_name:
                model_name = pv.get("default_model") or ""
            transport = pv.get("transport") or None

    if isinstance(provider, str) and provider.startswith("custom:"):
        pname = provider.split(":", 1)[1].strip()
        cps = data.get("custom_providers") or {}
        cp = cps.get(pname) if isinstance(cps, dict) else None
        if isinstance(cp, dict):
            base_url = base_url or cp.get("base_url")
            api_key = api_key or cp.get("api_key")
            if not model_name:
                ms = cp.get("models")
                if isinstance(ms, list) and ms:
                    model_name = ms[0]

    out: Dict[str, Any] = {}
    if model_name:
        out["model"] = model_name
    if provider:
        out["provider"] = provider
    if base_url:
        out["base_url"] = base_url
    if api_key:
        out["api_key"] = api_key
    # transport 值(anthropic_messages/chat_completions/codex_responses)就是
    # AIAgent api_mode 的合法值 —— 主 agent 的协议由此声明, 与 evaluator 的
    # _HERMES_API_MODE 映射殊途同归。
    if transport:
        out["api_mode"] = transport
    return out


# ============================================================================
# 数据结构
# ============================================================================

@dataclass
class ExecutionResult:
    success: bool = True
    content: str = ""
    stop_reason: Optional[str] = "complete"
    error_message: Optional[str] = None
    usage: Optional[Dict[str, Any]] = field(default=None)
    # 本次 run_conversation 返回的原生 Hermes/OpenAI 消息列表(含 assistant.tool_calls
    # 与 role=="tool" 结果)。Hermes 无 gateway,轨迹的工具证据只能从这里取——供
    # trajectory.extract_tool_calls_openai 解析。self._history 只存纯文本 user/assistant
    # 对(无 tool_calls),故整份解析天然只命中"本轮"工具调用,历史轮不贡献。
    messages: Optional[List[Dict[str, Any]]] = field(default=None)

    def model_copy(self, *, update: Optional[Dict[str, Any]] = None) -> "ExecutionResult":
        data = {
            "success": self.success,
            "content": self.content,
            "stop_reason": self.stop_reason,
            "error_message": self.error_message,
            "usage": self.usage,
            "messages": self.messages,
        }
        if update:
            data.update(update)
        return ExecutionResult(**data)


@dataclass
class ExecutionOptions:
    timeout_seconds: Optional[int] = None


# ============================================================================
# HermesAgent
# ============================================================================

class HermesAgent:
    """对应一个 (agent_name, session_name) 句柄,内含独立 AIAgent 实例。"""

    def __init__(
        self,
        client: "HermesClient",
        agent_name: str,
        session_name: str,
        system_prompt: Optional[str] = None,
        hermes_home: Optional[Path] = None,
        model_override: Optional[AgentModelConfig] = None,
    ):
        self._client = client
        self.agent_name = agent_name
        self.session_name = session_name
        self.session_id = session_name
        self.session_key = session_name
        self._system_prompt = system_prompt
        self.hermes_home: Optional[Path] = Path(hermes_home).expanduser() if hermes_home else None
        self._model_override = model_override
        self._agent: Optional[Any] = None
        self._history: List[Dict[str, Any]] = []

    def _enter_hermes_home(self):
        if self.hermes_home is None:
            return None
        token = None
        try:
            sys.path.insert(0, _hermes_agent_root())
            from hermes_constants import set_hermes_home_override  # type: ignore
            token = set_hermes_home_override(self.hermes_home)
        except Exception as e:
            logger.debug("set_hermes_home_override 不可用 (忽略): %s", e)
        prev_env = os.environ.get("HERMES_HOME")
        os.environ["HERMES_HOME"] = str(self.hermes_home)
        return (token, prev_env)

    def _exit_hermes_home(self, handle) -> None:
        if handle is None:
            return
        token, prev_env = handle
        if token is not None:
            try:
                from hermes_constants import reset_hermes_home_override  # type: ignore
                reset_hermes_home_override(token)
            except Exception as e:
                logger.debug("reset_hermes_home_override 失败 (忽略): %s", e)
        if prev_env is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = prev_env

    def _enter_workspace_cwd(self) -> Optional[tuple]:
        """把进程 cwd 切到 hermes_home/workspace，并设写入围栏。"""
        if self.hermes_home is None:
            return None
        workspace = self.hermes_home / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        prev_cwd = os.getcwd()
        os.chdir(workspace)
        prev_fence = os.environ.get("HERMES_WRITE_SAFE_ROOT")
        os.environ["HERMES_WRITE_SAFE_ROOT"] = str(workspace)
        logger.debug(
            "cwd -> workspace: %s (agent=%s prev=%s, write_fence=on)",
            workspace, self.agent_name, prev_cwd,
        )
        return (prev_cwd, prev_fence)

    def _restore_cwd(self, handle: Optional[tuple]) -> None:
        if handle is None:
            return
        prev_cwd, prev_fence = handle
        if prev_fence is None:
            os.environ.pop("HERMES_WRITE_SAFE_ROOT", None)
        else:
            os.environ["HERMES_WRITE_SAFE_ROOT"] = prev_fence
        try:
            os.chdir(prev_cwd)
        except Exception as e:
            logger.warning("恢复 cwd 失败 (忽略): %s", e)

    def _log_tool_progress(self, event, name, *args, **details):
        if event == "tool.started":
            logger.info("工具开始 tool=%s%s", name,
                        f" 调用={args[0]}" if args and args[0] else "")  # 展示 SDK 提供的调用预览；没有预览时省略。
        elif event == "tool.completed":
            failed = details.get("is_error", False)
            reason = details.get("result") if failed else None  # 失败返回原样保留，不压缩空白或截断内容。
            logger.log(logging.WARNING if failed else logging.INFO,
                       "工具%s tool=%s 耗时=%.2f秒%s", "失败" if failed else "完成", name,
                       details.get("duration") or 0, f"\n工具返回:\n{reason}" if reason is not None else "")  # 失败详情另起一行，成功只打印摘要。

    def _ensure_agent(self):
        if self._agent is not None:
            return self._agent
        AIAgent = _import_AIAgent()
        # profile 的 config.yaml 优先(~/.hermes/profiles/<name>/config.yaml);
        # 缺失/没配 hermes_home 则退回全局 ~/.hermes/config.yaml。
        cfg_path: Optional[Path] = None
        if self.hermes_home is not None:
            candidate = self.hermes_home / "config.yaml"
            if candidate.is_file():
                cfg_path = candidate
        ctor_kwargs = _load_aiagent_kwargs_from_config(cfg_path)

        # simulator_config 命中时,以其中的 model_cfg 为准 (逐字段覆盖,不整份替换)。
        # 关键:pop 掉从 yaml 读来的 provider,避免 AIAgent 用 provider 表里的
        # base_url/api_key 反向覆盖 override。
        ov = self._model_override
        if ov is not None:
            if ov.model:
                ctor_kwargs["model"] = ov.model
            if ov.base_url:
                ctor_kwargs["base_url"] = ov.base_url
            if ov.api_key:
                ctor_kwargs["api_key"] = ov.api_key
            # 协议(transport): 与主 agent 同一套映射
            # 否则 SDK 落默认协议, openai 端点会被当 anthropic 调用。
            api_mode = _HERMES_API_MODE.get(str(ov.api or "").strip().lower())
            if api_mode:
                ctor_kwargs["api_mode"] = api_mode
            ctor_kwargs.pop("provider", None)
            logger.info(
                "agent=%s 应用 simulator_config 覆盖: model=%r base_url=%r api_mode=%r",
                self.agent_name, ov.model, ov.base_url, api_mode,
            )

        # Base URL 规范化(收口点): hermes 两种协议(anthropic_messages /
        # chat_completions)的 providers.<name>.api 都要求带 /v1 后缀。
        raw_base = ctor_kwargs.get("base_url")
        if raw_base:
            normalized = str(raw_base).strip().rstrip("/")
            if not normalized.endswith("/v1"):
                normalized += "/v1"
            if normalized != raw_base:
                logger.info(
                    "agent=%s base_url 规范化: %r -> %r",
                    self.agent_name, raw_base, normalized,
                )
                ctor_kwargs["base_url"] = normalized

        # 显式绑定 SessionDB 到 profile 目录
        if self.hermes_home is not None:
            try:
                sys.path.insert(0, _hermes_agent_root())
                from hermes_state import SessionDB
                ctor_kwargs["session_db"] = SessionDB(
                    db_path=self.hermes_home / "state.db",
                )
            except Exception as e:
                logger.warning(
                    "SessionDB 构造失败 (agent=%s, state.db 不落盘): %s",
                    self.agent_name, e,
                )

        ctor_kwargs.update(
            quiet_mode=True, verbose_logging=False,
            tool_progress_callback=self._log_tool_progress,
            status_callback=lambda kind, message: logger.log(
                logging.WARNING if kind in ("warn", "warning", "error") else logging.INFO,
                "%s", " ".join(str(message).split())[:240],
            ),
        )
        try:
            self._agent = AIAgent(**ctor_kwargs)
            self._agent.suppress_status_output = True
            self._agent._skill_nudge_interval = 0  # 关闭自动技能复盘，避免主任务结束后继续发起后台请求。
            self._agent._memory_nudge_interval = 0  # 关闭自动记忆复盘；任务主动调用记忆工具不受影响。
        except Exception as e:
            raise HermesError(
                f"AIAgent 初始化失败 (检查 ~/.hermes/config.yaml 的 model 段): {e}"
            ) from e

        # per-session JSON snapshot
        try:
            self._agent._session_json_enabled = True
        except Exception as e:
            logger.debug("启用 session snapshot 失败 (忽略): %s", e)

        logger.debug(
            "AIAgent created for agent=%s session=%s hermes_home=%s "
            "(model=%r provider=%r base_url=%r)",
            self.agent_name, self.session_name, self.hermes_home,
            ctor_kwargs.get("model"), ctor_kwargs.get("provider"),
            ctor_kwargs.get("base_url"),
        )
        return self._agent

    async def execute(
        self,
        query: str,
        options: Optional[ExecutionOptions] = None,
    ) -> ExecutionResult:
        handle = self._enter_hermes_home()
        # cwd 切到 workspace: 保证 run_conversation 期间以相对路径生成的
        # 交付件都落在该 agent 的 workspace 下(与 HERMES_HOME 进出配对)。
        prev_cwd = self._enter_workspace_cwd()
        try:
            agent = self._ensure_agent()

            def _call() -> Dict[str, Any]:
                return agent.run_conversation(
                    user_message=query,
                    system_message=self._system_prompt,
                    conversation_history=self._history,
                )

            timeout = (
                float(options.timeout_seconds)
                if options and options.timeout_seconds
                else None
            )
            started = time.monotonic()
            logger.info("开始执行 timeout=%s秒", timeout or "未设置")

            try:
                if timeout is not None:
                    result_dict = await asyncio.wait_for(
                        asyncio.to_thread(_call), timeout=timeout
                    )
                else:
                    result_dict = await asyncio.to_thread(_call)
            except asyncio.TimeoutError:
                logger.error("执行超时 timeout=%s秒", timeout)
                return ExecutionResult(
                    success=False,
                    content="",
                    stop_reason="timeout",
                    error_message=f"AIAgent run timed out after {timeout}s",
                )
            except Exception as e:
                logger.exception("执行失败: %s", e)
                return ExecutionResult(
                    success=False,
                    content="",
                    stop_reason="error",
                    error_message=str(e),
                )

            if not isinstance(result_dict, dict):
                logger.error("执行失败: AIAgent 返回类型为 %s", type(result_dict).__name__)
                return ExecutionResult(
                    success=False,
                    content="",
                    stop_reason="error",
                    error_message=f"AIAgent returned non-dict: {type(result_dict).__name__}",
                )

            final_text = result_dict.get("final_response", "") or ""
            error = result_dict.get("error")
            failed = bool(result_dict.get("failed") or result_dict.get("interrupted")
                          or (error and not result_dict.get("partial")))
            stop_reason = result_dict.get("stop_reason") or "complete"
            if failed:
                error = str(error or final_text or "Hermes 执行失败")
                stop_reason = "error" if stop_reason == "complete" else stop_reason
            elif result_dict.get("partial") or result_dict.get("completed") is False:
                stop_reason = "partial" if stop_reason == "complete" else stop_reason

            if final_text and not failed:
                self._history.append({"role": "user", "content": query})
                self._history.append({"role": "assistant", "content": final_text})

            logger.info("执行结束 stop_reason=%s 耗时=%.2f秒",
                        stop_reason, time.monotonic() - started)
            if not failed and stop_reason == "complete" and final_text and isinstance(result_dict.get("api_calls"), int):
                logger.info("🎉 Conversation completed after %d OpenAI-compatible API call(s)",
                            result_dict["api_calls"])
            if error:
                logger.log(logging.ERROR if failed else logging.WARNING,
                           "执行%s: %s", "失败" if failed else "未完整结束", error)
            return ExecutionResult(
                success=not failed,
                content=final_text,
                stop_reason=stop_reason,
                error_message=str(error) if error else None,
                usage=result_dict.get("usage"),
                messages=result_dict.get("messages") or [],
            )
        finally:
            self._restore_cwd(prev_cwd)
            self._exit_hermes_home(handle)


# ============================================================================
# HermesClient
# ============================================================================

class HermesClient:
    """进程内 Hermes 客户端。"""

    def __init__(self):
        self._agents: Dict[tuple, HermesAgent] = {}
        self._logged_query = None

    def _filter_duplicate_query(self, record):
        if record.levelno == logging.INFO and record.msg == "[Q] %s":
            self._logged_query = record.args[0]
        return not (record.levelno == logging.DEBUG and record.msg == "[Q%d] %s"
                    and record.args[0] == 1 and record.args[1] == self._logged_query)

    async def __aenter__(self) -> "HermesClient":
        logger.addFilter(self._filter_duplicate_query)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def close(self) -> None:
        logger.removeFilter(self._filter_duplicate_query)
        for ag in self._agents.values():
            if ag._agent is not None:
                try:
                    await asyncio.to_thread(ag._agent.close)
                except Exception as e:
                    logger.debug("AIAgent.close 异常 (忽略): %s", e)
        self._agents.clear()

    def get_agent(
        self,
        agent_name: str,
        session_name: str,
        *,
        system_prompt: Optional[str] = None,
        hermes_home: Optional[Path] = None,
        model_override: Optional[AgentModelConfig] = None,
    ) -> HermesAgent:
        key = (agent_name, session_name)
        if key not in self._agents:
            self._agents[key] = HermesAgent(
                client=self,
                agent_name=agent_name,
                session_name=session_name,
                system_prompt=system_prompt,
                hermes_home=hermes_home,
                model_override=model_override,
            )
        return self._agents[key]


# ============================================================================
# 工厂函数
# ============================================================================

async def build_hermes_client() -> HermesClient:
    os.environ["HERMES_FILE_MUTATION_VERIFIER"] = "false"
    client = HermesClient()
    logger.info(
        "Hermes 客户端 (进程内 AIAgent 模式) 就绪;模型与 provider 由 "
        "~/.hermes/config.yaml 决定。"
    )
    return client


# ============================================================================
# 通用重试
# ============================================================================

_BACKOFF_INITIAL = 1.0
_BACKOFF_MAX = 30.0
_BACKOFF_JITTER = 0.5

EXECUTION_MAX_ATTEMPTS = 5
EXECUTION_RETRY_WAIT_SECONDS = 60


async def with_backoff_retry(
    coro_fn,
    *args,
    max_attempts: int = 5,
    initial_delay: float = _BACKOFF_INITIAL,
    max_delay: float = _BACKOFF_MAX,
    exceptions: tuple = (HermesError, asyncio.TimeoutError),
    **kwargs,
):
    delay = initial_delay
    last_exc: Optional[BaseException] = None
    for attempt in range(1, max_attempts + 1):
        try:
            return await coro_fn(*args, **kwargs)
        except exceptions as e:
            last_exc = e
            if attempt >= max_attempts:
                raise
            jitter = random.uniform(-_BACKOFF_JITTER * delay, _BACKOFF_JITTER * delay)
            wait = min(delay + jitter, max_delay)
            logger.warning(
                "调用失败 (第 %d/%d 次): %s; %.1fs 后重试",
                attempt, max_attempts, e, wait,
            )
            await asyncio.sleep(wait)
            delay = min(delay * 2, max_delay)
    if last_exc is not None:
        raise last_exc


# ============================================================================
# HermesWorkspaceManager
# ============================================================================

_PERSONA_DST: Dict[str, Path] = {
    "SOUL.md":   Path("SOUL.md"),
    "USER.md":   Path("memories/USER.md"),
    "MEMORY.md": Path("memories/MEMORY.md"),
}


class HermesWorkspaceManager(BaseWorkspaceManager):
    """Hermes 工作空间管理器: 走 hermes profile API,路径为 ~/.hermes/profiles/<name>"""

    def __init__(self, base_dir: Optional[str] = None):
        self.base_dir = Path(base_dir).expanduser()
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._ensured: set = set()

    def get_agent_workspace(self, agent_name: str) -> Path:
        profiles = _import_hermes_profiles()
        canon = profiles.normalize_profile_name(agent_name)
        if canon == "default":
            canon = "agent-default"
            logger.warning(
                "agent_name 'default' 是 hermes 保留名, 自动改用 profile 'agent-default'",
            )

        workspace: Path = profiles.get_profile_dir(canon)
        if canon in self._ensured and workspace.is_dir():
            return workspace

        if not workspace.is_dir():
            try:
                workspace = profiles.create_profile(
                    name=canon,
                    no_alias=True,
                    no_skills=True,
                )
                logger.info(
                    "创建 hermes profile: %s -> %s",
                    canon, workspace,
                )
            except FileExistsError:
                workspace = profiles.get_profile_dir(canon)
            except Exception as e:
                raise RuntimeError(f"创建 hermes profile '{canon}' 失败: {e}") from e

        (workspace / "memories").mkdir(exist_ok=True)
        (workspace / "skills").mkdir(exist_ok=True)
        self._ensured.add(canon)
        return workspace

    def _copy_agent_configs(
        self,
        workspace: Path,
        config_files: List[str],
        agent_dir: str,
    ) -> None:
        agent_source = Path(agent_dir).expanduser()
        if agent_source.exists():
            for config_file in config_files:
                src = agent_source / config_file
                if src.exists():
                    dst = workspace / _PERSONA_DST.get(config_file, Path(config_file))
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    copy_path(src, dst)
                    logger.info("复制 Agent 配置: %s -> %s", config_file, dst)
                else:
                    logger.warning("Agent 配置文件不存在: %s", src)
        else:
            logger.warning("Agent 源目录不存在: %s", agent_source)


# ============================================================================
# HermesAgentManager
# ============================================================================

class HermesAgentManager:
    """Hermes Agent 管理器 — 仅验证 profile 存在"""

    def __init__(
        self,
        client: HermesClient,
        workspace_manager: HermesWorkspaceManager,
        agent_overrides: Optional[Dict[str, AgentModelConfig]] = None,
    ):
        self.client = client
        self.workspace_manager = workspace_manager
        self.agent_overrides: Dict[str, AgentModelConfig] = agent_overrides or {}

    async def setup_agent(self, agent_config) -> None:
        agent_name = agent_config.name
        override = self.agent_overrides.get(agent_name)
        if override:
            warn_agent_model_conflict(agent_name, agent_config.model, override)
        if agent_config.model:
            logger.info("设置 Agent: %s | model=%s", agent_name, agent_config.model)
        else:
            logger.info("设置 Agent: %s", agent_name)
        self.workspace_manager.get_agent_workspace(agent_name)


# ============================================================================
# make_hermes_execute_with_retry — 供 src.executor.execute_queries 注入
# ============================================================================

def make_hermes_execute_with_retry(client: HermesClient):
    """返回 hermes 专用的 execute_with_retry 闭包 (简单重试,无 history fallback)。

    返回 `(result, evidence_incomplete)`,签名与 OpenClaw 对齐:
    - 本地直连正常返回 → `(result, False)`;
    - stop_reason 为 timeout/error 但能拿到部分 content → `(result, True)`,提示下游
      evaluator:本轮回复可能被截断,证据缺失不得当负面证据(D5)。
    """

    async def execute_with_retry(agent, query_text: str, options):
        last_exc: Optional[BaseException] = None
        for attempt in range(1, EXECUTION_MAX_ATTEMPTS + 1):
            try:
                result = await agent.execute(query_text, options=options)
                if result is None:
                    raise HermesError("AIAgent returned None")
                if result.success and result.content:
                    # stop_reason 非 "complete" 说明本轮被截断/异常返回,标 incomplete
                    evidence_incomplete = (result.stop_reason or "complete") != "complete"
                    return result, evidence_incomplete
                if not result.success:
                    raise HermesError(result.error_message or "AIAgent returned error")
                raise HermesError("AIAgent returned empty content")
            except (HermesError, asyncio.TimeoutError) as e:
                last_exc = e
                if attempt >= EXECUTION_MAX_ATTEMPTS:
                    raise
                if model := await wait_for_api_if_needed("hermes", agent, e):
                    log_api_retry(model, agent, query_text)
                    continue
                logger.warning(
                    "调用失败 (第 %d/%d 次): %s; %ds 后重试",
                    attempt, EXECUTION_MAX_ATTEMPTS, e, EXECUTION_RETRY_WAIT_SECONDS,
                )
                await asyncio.sleep(EXECUTION_RETRY_WAIT_SECONDS)
        if last_exc is not None:
            raise last_exc
        raise HermesError("AIAgent: unknown error after retries")

    return execute_with_retry


def make_hermes_get_agent(
    client: HermesClient,
    workspace_manager: Optional[HermesWorkspaceManager] = None,
    agent_overrides: Optional[Dict[str, AgentModelConfig]] = None,
):
    """返回 hermes 专用的 get_agent_fn 闭包 (含 hermes_home + model_override 注入)"""
    overrides = agent_overrides or {}

    def get_agent(agent_name: str, session_name: str):
        hermes_home = (
            workspace_manager.get_agent_workspace(agent_name)
            if workspace_manager is not None else None
        )
        return client.get_agent(
            agent_name, session_name,
            hermes_home=hermes_home,
            model_override=overrides.get(agent_name),
        )
    return get_agent
