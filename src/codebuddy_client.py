"""
CodeBuddy（codebuddy-agent-sdk）进程内客户端封装

与 ``claudecode_client`` 同构：每个 ``(agent_name, session_name)`` 持有一个
``CodeBuddySDKClient`` 长连接，多轮对话在同一个连接内完成；连接被关闭
（超时/异常）后，用上一轮拿到的原生 session_id 走 ``resume`` 续接。

公开 API:
  CodebuddyClient / CodebuddyAgent / ExecutionResult / ExecutionOptions /
  CodebuddyHarnessError
  build_codebuddy_client()
  CodebuddyWorkspaceManager / CodebuddyAgentManager
  make_codebuddy_execute_with_retry / make_codebuddy_get_agent

设计细节见 docs/CODEBUDDY_INTEGRATION.md。
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from codebuddy_agent_sdk import (
    AppendSystemPrompt,
    AssistantMessage,
    CodeBuddyAgentOptions,
    CodeBuddySDKClient,
    CodeBuddySDKError,
    ErrorMessage,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    __version__ as _sdk_version,
)

from src.api_health import (
    api_error_status,
    execute_with_api_recovery,
)
from src.config import AgentModelConfig, warn_agent_model_conflict
from src.workspace import BaseWorkspaceManager, copy_path
from src.workspace_guard import enabled as workspace_guard_enabled
from src.workspace_guard import make_shim as make_workspace_shim

logger = logging.getLogger("harness_automation")

EXECUTION_MAX_ATTEMPTS = 5
EXECUTION_RETRY_WAIT_SECONDS = 60
_ERROR_TEXT_LIMIT = 4000

# ResultMessage 到达时 SDK 可能仍在异步刷 session JSONL，断开前补一个落盘窗口。
_CB_TRANSCRIPT_FLUSH_GRACE_SECONDS = 1.0
_CB_DISCONNECT_TIMEOUT_SECONDS = 10.0
_CB_FORCE_KILL_WAIT_SECONDS = 3.0
_CB_CONNECT_TIMEOUT_SECONDS = 120.0


def _resolve_codebuddy_cli() -> Optional[str]:
    """解析 CodeBuddy SDK 实际会用的 CLI（默认是包内 codebuddy-headless）。"""
    env_path = os.environ.get("CODEBUDDY_CODE_PATH")
    if env_path and Path(env_path).exists():
        return env_path
    try:
        from codebuddy_agent_sdk._binary import try_cli_path

        found = try_cli_path()
        if found:
            return str(found)
    except Exception:
        pass
    return shutil.which("codebuddy-headless") or shutil.which("codebuddy")


class CodebuddyHarnessError(RuntimeError):
    """CodeBuddy SDK 调用失败（含 SDK 不可用 / 超时 / 返回结果不可用）。"""


# ============================================================================
# 数据结构
# ============================================================================

@dataclass
class ToolCall:
    """一次 CodeBuddy 工具调用及其输入、输出和耗时。"""

    tool: str
    input: Any = ""
    output: Optional[str] = None
    duration_ms: Optional[int] = None


@dataclass
class ExecutionResult:
    """对齐统一执行器所需字段的 CodeBuddy 单轮执行结果。"""

    success: bool = True
    content: str = ""
    stop_reason: Optional[str] = "complete"
    error_message: Optional[str] = None
    usage: Optional[Dict[str, Any]] = field(default=None)
    session_id: Optional[str] = None
    model_provider: Optional[str] = None
    total_cost_usd: Optional[float] = None
    tool_calls: List[ToolCall] = field(default_factory=list)
    api_error_status: Optional[int] = None

    def model_copy(
        self, *, update: Optional[Dict[str, Any]] = None
    ) -> "ExecutionResult":
        data = {
            "success": self.success,
            "content": self.content,
            "stop_reason": self.stop_reason,
            "error_message": self.error_message,
            "usage": self.usage,
            "session_id": self.session_id,
            "model_provider": self.model_provider,
            "total_cost_usd": self.total_cost_usd,
            "tool_calls": list(self.tool_calls),
            "api_error_status": self.api_error_status,
        }
        if update:
            data.update(update)
        return ExecutionResult(**data)


@dataclass
class ExecutionOptions:
    """统一执行器传入 CodebuddyAgent 的单轮执行选项。"""

    timeout_seconds: Optional[int] = None


@dataclass
class _AgentDefaults:
    """Agent 注册时确定的默认模型、system prompt、workspace 与环境变量。"""

    system_prompt: Optional[str]
    model: Optional[str]
    model_provider: Optional[str]
    cwd: Path
    env: Dict[str, str]


# ============================================================================
# 文本 / 错误归一
# ============================================================================

def _redact_error_text(text: str) -> str:
    """遮蔽常见凭证形式，仅保留有限诊断文本。"""
    redacted = re.sub(
        r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+",
        "Bearer <redacted>",
        text,
    )
    redacted = re.sub(
        r"(?i)\b(api[_-]?key|authorization|auth[_-]?token|bearer)"
        r"(\s*[:=]\s*)([^\s,;]+)",
        r"\1\2<redacted>",
        redacted,
    )
    redacted = re.sub(r"\bsk-[A-Za-z0-9_-]{8,}\b", "<redacted>", redacted)
    return redacted[:_ERROR_TEXT_LIMIT]


def _tool_result_text(content: Any) -> Optional[str]:
    """把 ToolResultBlock.content 归一成字符串。"""
    if content is None:
        return None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
                    continue
                parts.append(str(item))
            else:
                parts.append(str(item))
        return "".join(parts)
    return str(content)


_GENERIC_CODEBUDDY_ERRORS = {"unknown", "error", "api_error", "api error"}


def _resolve_codebuddy_error_message(
    *,
    assistant_error: Optional[str],
    assistant_text: Optional[str],
    result_error: Optional[str],
    fallback: str,
) -> str:
    """优先保留具体错误，而不是泛化的 ``unknown``。"""
    # 带 HTTP 状态码的详情优先级最高。
    for detail in (result_error, assistant_text):
        if detail and api_error_status(detail):
            return _redact_error_text(detail.strip())

    normalized_error = (assistant_error or "").strip()
    if normalized_error and normalized_error.lower() not in _GENERIC_CODEBUDDY_ERRORS:
        return _redact_error_text(normalized_error)

    assistant_detail = (assistant_text or "").strip()
    result_detail = (result_error or "").strip()
    assistant_lower = assistant_detail.lower()
    if assistant_detail and (
        assistant_lower.startswith(("api error", "error:", "exception:"))
        or "request id:" in assistant_lower
    ):
        return _redact_error_text(assistant_detail)
    if result_detail and result_detail.lower() not in _GENERIC_CODEBUDDY_ERRORS:
        return _redact_error_text(result_detail)
    if assistant_detail and assistant_lower not in _GENERIC_CODEBUDDY_ERRORS:
        return _redact_error_text(assistant_detail)
    return _redact_error_text(normalized_error or fallback)


def _usage_to_dict(usage: Any) -> Optional[Dict[str, Any]]:
    if usage is None:
        return None
    if isinstance(usage, dict):
        return dict(usage)
    if dataclasses.is_dataclass(usage):
        return dataclasses.asdict(usage)
    return None


def _result_error_text(result: ResultMessage) -> Optional[str]:
    """ResultMessage 里的具体错误：errors 列表优先，其次 result 文本。"""
    if result.errors:
        details = [str(e).strip() for e in result.errors if str(e).strip()]
        if details:
            return "\n".join(details)
    if isinstance(result.result, str) and result.result.strip():
        return result.result.strip()
    return None


# ============================================================================
# CodebuddyAgent — 一个 (agent_name, session_name) 句柄
# ============================================================================

class CodebuddyAgent:
    """对应一个 agent_name + session_name 句柄。

    底层 ``CodeBuddySDKClient`` 以 streaming 模式长连接，同一个 session 内多轮
    交互由 CodeBuddySDKClient 维护会话状态；每个 session 使用独立 cwd。
    """

    def __init__(
        self,
        client: "CodebuddyClient",
        agent_name: str,
        session_name: str,
        defaults: _AgentDefaults,
    ):
        self._client = client
        self.agent_name = agent_name
        self.session_name = session_name
        self.session_key = session_name
        self._defaults = defaults

        self._sdk: Optional[CodeBuddySDKClient] = None
        self._lock = asyncio.Lock()
        self._session_id: Optional[str] = None
        self._last_result_at: Optional[float] = None

    @property
    def session_id(self) -> Optional[str]:
        """返回 CodeBuddy 会话的原生 session ID。"""
        return self._session_id

    def _ensure_session_cwd(self) -> Path:
        """每个 session 独立 cwd，首次从 Agent 模板 workspace 复制。"""
        session_cwd = self._defaults.cwd / ".sessions" / self.session_name
        if not session_cwd.exists():
            session_cwd.mkdir(parents=True)
            for source in self._defaults.cwd.iterdir():
                if source.name == ".sessions":
                    continue
                copy_path(source, session_cwd / source.name)
        return session_cwd

    def _build_env(self) -> Dict[str, str]:
        env = dict(self._defaults.env)
        env.setdefault("DISABLE_AUTOUPDATER", "1")
        env.setdefault("CODEBUDDY_CODE_DISABLE_BACKGROUND_TASKS", "1")
        # 自定义模型 id 与内置模型同名时（如 kimi-k3），CLI 会优先用内置模型并走
        # 官方账号鉴权，models.json 里的 url/apiKey 被忽略。默认禁用内置模型解析；
        # 已显式 export 的值优先，便于按需恢复内置模型。
        env.setdefault("CODEBUDDY_DISABLE_BUILTIN_MODELS","1")
        if self._client.is_sandbox:
            env.setdefault("CODEBUDDY_IS_SANDBOX", "1")
        return env

    def _build_options(self) -> CodeBuddyAgentOptions:
        kwargs: Dict[str, Any] = {
            "permission_mode": "bypassPermissions",
            # SDK 默认不读任何文件系统配置；显式加载 user/project，
            # 让镜像里的 ~/.codebuddy 登录态/默认模型生效。
            "setting_sources": ["user", "project"],
            "cwd": str(self._ensure_session_cwd()),
            "env": self._build_env(),
        }
        # workspace 边界：包住 SDK 实际使用的 CLI（默认是包内 codebuddy-headless）。
        if workspace_guard_enabled():
            real = _resolve_codebuddy_cli()
            if real:
                try:
                    kwargs["codebuddy_code_path"] = make_workspace_shim(
                        real,
                        self._ensure_session_cwd(),
                        rw_roots=[Path("~/.codebuddy").expanduser()],
                    )
                except Exception as exc:
                    logger.warning("CodeBuddy workspace 边界 shim 创建失败: %s", exc)
        if self._defaults.model:
            kwargs["model"] = self._defaults.model
        if self._defaults.system_prompt:
            kwargs["system_prompt"] = AppendSystemPrompt(
                append=self._defaults.system_prompt
            )
        if self._session_id:
            # 连接被超时/异常回收后，用原生 session_id 续接历史。
            kwargs["resume"] = self._session_id
        return CodeBuddyAgentOptions(**kwargs)

    async def _ensure_connected(self) -> CodeBuddySDKClient:
        if self._sdk is not None:
            return self._sdk

        options = self._build_options()
        sdk = CodeBuddySDKClient(options=options)
        try:
            # connect(prompt=None) 不立即 initialize，首次 query() 时再握手。
            # 注意：不能用 asyncio.wait_for（会新建 task，SDK 内部的 anyio
            # task group 之后无法在调用 task 里退出），也不能用 anyio 的
            # fail_after（connect 返回时 SDK task group 仍开着，LIFO 被破坏）。
            # asyncio.timeout 在原 task 内定时取消，不参与 anyio scope 栈。
            async with asyncio.timeout(_CB_CONNECT_TIMEOUT_SECONDS):
                await sdk.connect()
        except TimeoutError as e:
            try:
                await sdk.disconnect()
            except Exception:  # noqa: BLE001
                pass
            raise CodebuddyHarnessError(
                "CodeBuddySDKClient.connect 超时 "
                f"(agent={self.agent_name} session={self.session_name})"
            ) from e
        except Exception as e:
            try:
                await sdk.disconnect()
            except Exception:  # noqa: BLE001
                pass
            raise CodebuddyHarnessError(
                "CodeBuddySDKClient.connect 失败 "
                f"(agent={self.agent_name} session={self.session_name}): "
                f"{type(e).__name__}: {e}"
            ) from e

        self._sdk = sdk
        logger.debug(
            "CodeBuddySDKClient connected: agent=%s session=%s "
            "model=%r cwd=%s resume=%s",
            self.agent_name,
            self.session_name,
            self._defaults.model,
            options.cwd,
            options.resume,
        )
        return sdk

    async def close(self) -> None:
        """优雅关闭 SDK，确保最终回复有机会写入 session JSONL。"""
        if self._sdk is None:
            return
        sdk = self._sdk
        self._sdk = None

        transport = getattr(sdk, "_transport", None)
        proc = getattr(transport, "_process", None) if transport else None

        if self._last_result_at is not None:
            elapsed = time.monotonic() - self._last_result_at
            remaining = _CB_TRANSCRIPT_FLUSH_GRACE_SECONDS - elapsed
            if remaining > 0:
                logger.debug(
                    "等待 CodeBuddy session JSONL 落盘 %.3fs (agent=%s session=%s)",
                    remaining,
                    self.agent_name,
                    self.session_name,
                )
                await asyncio.sleep(remaining)

        try:
            # disconnect() 内部会退出 connect() 时建立的 anyio cancel scope，
            # 不能把它包在 wait_for（新 task）或 anyio.fail_after（会把本层
            # cancel scope 压到栈顶）里；asyncio.timeout 不参与 anyio scope 栈。
            async with asyncio.timeout(_CB_DISCONNECT_TIMEOUT_SECONDS):
                await sdk.disconnect()
            logger.debug(
                "CodeBuddySDKClient disconnected gracefully: agent=%s session=%s",
                self.agent_name,
                self.session_name,
            )
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            logger.warning(
                "CodeBuddySDKClient.disconnect 超时 %.1fs，强制回收子进程 "
                "(agent=%s session=%s)",
                _CB_DISCONNECT_TIMEOUT_SECONDS,
                self.agent_name,
                self.session_name,
            )
            await self._force_kill_process(proc)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "CodeBuddySDKClient.disconnect 失败，强制回收子进程 "
                "(agent=%s session=%s): %s: %s",
                self.agent_name,
                self.session_name,
                type(e).__name__,
                e,
            )
            await self._force_kill_process(proc)

    async def _force_kill_process(self, proc: Any) -> None:
        """异常兜底：强制结束 SDK 子进程并短暂等待 OS 回收。"""
        if proc is None:
            return
        try:
            try:
                proc.kill()
            except ProcessLookupError:
                return
            try:
                await asyncio.wait_for(
                    proc.wait(), timeout=_CB_FORCE_KILL_WAIT_SECONDS
                )
            except (asyncio.TimeoutError, TimeoutError):
                logger.warning(
                    "kill 兜底：proc.wait 仍未返回 (agent=%s)，交给 OS",
                    self.agent_name,
                )
        except BaseException as e:  # noqa: BLE001
            logger.debug("kill 异常 (忽略): %s: %s", type(e).__name__, e)

    async def execute(
        self,
        query: str,
        options: Optional[ExecutionOptions] = None,
    ) -> ExecutionResult:
        timeout = (
            float(options.timeout_seconds)
            if options and getattr(options, "timeout_seconds", None)
            else None
        )

        async with self._lock:
            try:
                sdk = await self._ensure_connected()
            except CodebuddyHarnessError as e:
                return ExecutionResult(
                    success=False,
                    content="",
                    stop_reason="error",
                    error_message=str(e),
                    session_id=self._session_id,
                    model_provider=self._defaults.model_provider,
                )

            async def _run() -> ExecutionResult:
                await sdk.query(query)

                text_parts: List[str] = []
                last_result: Optional[ResultMessage] = None
                last_assistant_error: Optional[str] = None
                last_assistant_text: Optional[str] = None
                retry_status: Optional[int] = None
                stream_error: Optional[str] = None

                tool_calls_order: List[str] = []
                tool_calls_by_id: Dict[str, ToolCall] = {}
                tool_started_at: Dict[str, float] = {}

                async for msg in sdk.receive_messages():
                    if isinstance(msg, AssistantMessage):
                        assistant_text = "".join(
                            block.text
                            for block in msg.content
                            if isinstance(block, TextBlock)
                        )
                        if assistant_text:
                            text_parts.append(assistant_text)
                            if assistant_text.strip():
                                last_assistant_text = assistant_text
                        if msg.error:
                            last_assistant_error = msg.error
                        else:
                            retry_status = None
                        for block in msg.content:
                            if not isinstance(block, ToolUseBlock):
                                continue
                            if block.id in tool_calls_by_id:
                                continue
                            tool_calls_by_id[block.id] = ToolCall(
                                tool=block.name,
                                input=block.input,
                            )
                            tool_calls_order.append(block.id)
                            tool_started_at[block.id] = time.monotonic()
                    elif isinstance(msg, UserMessage):
                        if isinstance(msg.content, list):
                            for block in msg.content:
                                if not isinstance(block, ToolResultBlock):
                                    continue
                                tc = tool_calls_by_id.get(block.tool_use_id)
                                if tc is None:
                                    continue
                                tc.output = _tool_result_text(block.content)
                                if block.is_error:
                                    tc.output = f"[error] {tc.output or ''}"
                                started = tool_started_at.pop(
                                    block.tool_use_id, None
                                )
                                if started is not None:
                                    tc.duration_ms = round(
                                        (time.monotonic() - started) * 1000
                                    )
                    elif isinstance(msg, ResultMessage):
                        last_result = msg
                        self._last_result_at = time.monotonic()
                        break
                    elif isinstance(msg, ErrorMessage):
                        stream_error = msg.error
                        if msg.session_id:
                            self._session_id = msg.session_id
                        break
                    elif isinstance(msg, SystemMessage):
                        data = msg.data if isinstance(msg.data, dict) else {}
                        status = (
                            data.get("error_status")
                            or data.get("status_code")
                            or data.get("status")
                        )
                        if isinstance(status, int):
                            retry_status = status
                        if msg.subtype not in ("thinking_tokens",):
                            logger.debug(
                                "[codebuddy system] %s %s", msg.subtype, data
                            )

                content = "".join(text_parts).strip()
                tool_calls = [tool_calls_by_id[i] for i in tool_calls_order]

                if last_result is None:
                    error_message = _resolve_codebuddy_error_message(
                        assistant_error=last_assistant_error,
                        assistant_text=last_assistant_text,
                        result_error=stream_error,
                        fallback=(
                            "CodeBuddy 流提前结束，没有收到 ResultMessage"
                        ),
                    )
                    logger.error(
                        "CodeBuddy 流异常结束 (agent=%s session=%s): %s",
                        self.agent_name,
                        self.session_name,
                        error_message,
                    )
                    return ExecutionResult(
                        success=False,
                        content=content,
                        stop_reason="error",
                        error_message=error_message,
                        api_error_status=(
                            api_error_status(stream_error)
                            if stream_error
                            else retry_status
                        ),
                        session_id=self._session_id,
                        model_provider=self._defaults.model_provider,
                        tool_calls=tool_calls,
                    )

                self._session_id = last_result.session_id or self._session_id
                usage = _usage_to_dict(last_result.usage)
                subtype = (last_result.subtype or "").strip()

                if last_result.is_error:
                    raw_result_error = _result_error_text(last_result)
                    error_message = _resolve_codebuddy_error_message(
                        assistant_error=last_assistant_error,
                        assistant_text=last_assistant_text,
                        result_error=raw_result_error,
                        fallback=(
                            f"CodeBuddy 结束: {subtype or 'error'}"
                        ),
                    )
                    logger.error(
                        "CodeBuddy 返回错误 (agent=%s session=%s subtype=%s): %s",
                        self.agent_name,
                        self.session_name,
                        subtype or "error",
                        error_message,
                    )
                    return ExecutionResult(
                        success=False,
                        content=content,
                        stop_reason=subtype or "error",
                        error_message=error_message,
                        api_error_status=(
                            api_error_status(raw_result_error)
                            if raw_result_error
                            else retry_status
                        ),
                        usage=usage,
                        session_id=self._session_id,
                        model_provider=self._defaults.model_provider,
                        total_cost_usd=last_result.total_cost_usd,
                        tool_calls=tool_calls,
                    )

                if not content and isinstance(last_result.result, str):
                    content = last_result.result.strip()

                stop_reason = (
                    "complete" if subtype in ("", "success") else subtype
                )
                return ExecutionResult(
                    success=True,
                    content=content,
                    stop_reason=stop_reason,
                    usage=usage,
                    session_id=self._session_id,
                    model_provider=self._defaults.model_provider,
                    total_cost_usd=last_result.total_cost_usd,
                    tool_calls=tool_calls,
                )

            try:
                if timeout is not None:
                    # 见 connect()/disconnect()：用 asyncio.timeout 而不是
                    # anyio.fail_after，避免干扰 SDK 的 cancel scope 栈。
                    async with asyncio.timeout(timeout):
                        return await _run()
                return await _run()
            except TimeoutError:
                # 超时后这个连接基本废了，主动关掉以便下一次重连/续接。
                await self.close()
                return ExecutionResult(
                    success=False,
                    content="",
                    stop_reason="timeout",
                    error_message=(
                        f"CodeBuddySDKClient.execute timed out after {timeout}s"
                    ),
                    session_id=self._session_id,
                    model_provider=self._defaults.model_provider,
                )
            except CodeBuddySDKError as e:
                logger.exception(
                    "CodeBuddySDKClient 调用失败 (agent=%s session=%s)",
                    self.agent_name,
                    self.session_name,
                )
                await self.close()
                return ExecutionResult(
                    success=False,
                    content="",
                    stop_reason=getattr(e, "subtype", None) or "error",
                    error_message=_redact_error_text(
                        f"{type(e).__name__}: {e}"
                    ),
                    api_error_status=api_error_status(e),
                    session_id=self._session_id,
                    model_provider=self._defaults.model_provider,
                )
            except Exception as e:  # noqa: BLE001
                logger.exception(
                    "CodeBuddySDKClient 未知异常 (agent=%s session=%s)",
                    self.agent_name,
                    self.session_name,
                )
                await self.close()
                return ExecutionResult(
                    success=False,
                    content="",
                    stop_reason="error",
                    error_message=_redact_error_text(
                        f"{type(e).__name__}: {e}"
                    ),
                    session_id=self._session_id,
                    model_provider=self._defaults.model_provider,
                )


# ============================================================================
# CodebuddyClient — 进程内 client，缓存 (agent_name, session_name) → Agent
# ============================================================================

class CodebuddyClient:
    """CodeBuddy 进程内客户端。

    保存每个 agent 的默认参数 (system_prompt / model / cwd / env)，
    每个 (agent_name, session_name) 持有一个独立的 CodeBuddySDKClient 子进程。
    """

    def __init__(self, is_sandbox: bool = True):
        self.is_sandbox = is_sandbox
        self._agents: Dict[tuple, CodebuddyAgent] = {}
        self._agent_defaults: Dict[str, _AgentDefaults] = {}
        self.workspace_manager: Optional[CodebuddyWorkspaceManager] = None

    async def __aenter__(self) -> "CodebuddyClient":
        logger.info(
            "CodeBuddy client 就绪 (codebuddy-agent-sdk %s)", _sdk_version
        )
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def close(self) -> None:
        """按连接顺序的逆序关闭所有 agent（单个失败不打断其他）。

        不能并发：SDK 的 anyio task group 必须在创建它的同一个 task 里退出，
        ``asyncio.gather`` 会把每个 close() 放进独立 task。
        也不能按创建/连接的正序关闭：后连接的 agent 的 cancel scope 压在先连接者
        之上，先关先连接的 agent 会触发 “exit a cancel scope that isn't the
        current task's current cancel scope”，所以必须 LIFO。
        """
        for ag in reversed(list(self._agents.values())):
            try:
                await ag.close()
            except (KeyboardInterrupt, SystemExit):
                raise
            except BaseException as e:  # noqa: BLE001
                logger.debug(
                    "Agent.close 异常 (忽略): agent=%s session=%s %s: %s",
                    ag.agent_name,
                    ag.session_name,
                    type(e).__name__,
                    e,
                )
        self._agents.clear()

    def register_agent_defaults(
        self,
        agent_name: str,
        *,
        system_prompt: Optional[str],
        model: Optional[str],
        model_provider: Optional[str],
        cwd: Path,
        env: Optional[Dict[str, str]] = None,
    ) -> None:
        self._agent_defaults[agent_name] = _AgentDefaults(
            system_prompt=system_prompt,
            model=model,
            model_provider=model_provider,
            cwd=Path(cwd).expanduser(),
            env=env or {},
        )

    def get_agent(self, agent_name: str, session_name: str) -> CodebuddyAgent:
        key = (agent_name, session_name)
        if key not in self._agents:
            defaults = self._agent_defaults.get(agent_name)
            if defaults is None:
                raise CodebuddyHarnessError(
                    f"CodeBuddy agent 尚未注册: {agent_name}"
                )
            self._agents[key] = CodebuddyAgent(
                self, agent_name, session_name, defaults
            )
        return self._agents[key]


async def build_codebuddy_client(
    is_sandbox: bool = True,
) -> CodebuddyClient:
    """构造 CodeBuddy SDK 客户端。"""
    return CodebuddyClient(is_sandbox=is_sandbox)


# ============================================================================
# Workspace / Agent 管理
# ============================================================================

class CodebuddyWorkspaceManager(BaseWorkspaceManager):
    """每个 Agent 独立 workspace；skills 放到 CodeBuddy 原生 .codebuddy/skills。"""

    def __init__(self, base_dir: str):
        self.base_dir = Path(base_dir).expanduser()
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.skills_subdir = Path(".codebuddy") / "skills"

    def get_agent_workspace(self, agent_name: str) -> Path:
        if agent_name == "main":
            workspace = self.base_dir
        else:
            parent = self.base_dir.parent
            base_name = self.base_dir.name
            workspace = parent / f"{base_name}-{agent_name}"
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / self.skills_subdir).mkdir(parents=True, exist_ok=True)
        return workspace

    def get_skills_dst(self, workspace: Path) -> Path:
        return workspace / self.skills_subdir

    def _copy_agent_configs(
        self,
        workspace: Path,
        config_files: List[str],
        agent_dir: str,
    ) -> None:
        source_dir = Path(agent_dir).expanduser()
        if not source_dir.is_dir():
            logger.warning("Agent 源目录不存在: %s", source_dir)
            return
        for config_file in config_files:
            source = source_dir / config_file
            if not source.exists():
                logger.warning("Agent 配置文件不存在: %s", source)
                continue
            target = workspace / config_file
            target.parent.mkdir(parents=True, exist_ok=True)
            copy_path(source, target)
            logger.info("复制 Agent 配置: %s -> %s", config_file, target)


class CodebuddyAgentManager:
    """把 AgentConfigItem 与模型 override 注册为 CodeBuddy 启动默认参数。"""

    def __init__(
        self,
        client: CodebuddyClient,
        workspace_manager: CodebuddyWorkspaceManager,
        agent_overrides: Optional[Dict[str, AgentModelConfig]] = None,
    ):
        self.client = client
        self.workspace_manager = workspace_manager
        self.agent_overrides = agent_overrides or {}
        self.client.workspace_manager = workspace_manager

    async def setup_agent(self, agent_config) -> None:
        agent_name = agent_config.name
        override = self.agent_overrides.get(agent_name)
        if override:
            warn_agent_model_conflict(agent_name, agent_config.model, override)

        model = override.model if override and override.model else agent_config.model
        model_provider = override.provider if override else None
        env: Dict[str, str] = {}
        if override:
            if override.model:
                env["CODEBUDDY_MODEL"] = override.model
            if override.base_url:
                env["CODEBUDDY_BASE_URL"] = override.base_url
            if override.api_key:
                env["CODEBUDDY_API_KEY"] = override.api_key

        workspace = self.workspace_manager.get_agent_workspace(agent_name)
        self.client.register_agent_defaults(
            agent_name,
            system_prompt=agent_config.system_prompt,
            model=model,
            model_provider=model_provider,
            cwd=workspace,
            env=env,
        )
        logger.info(
            "设置 CodeBuddy Agent: %s | provider=%s model=%s workspace=%s",
            agent_name, model_provider, model, workspace,
        )


# ============================================================================
# 工厂函数 — 供 src.executor.execute_queries 注入
# ============================================================================

def make_codebuddy_get_agent(client: CodebuddyClient):
    """创建符合统一执行器签名的 CodeBuddy Agent 获取回调。"""

    def get_agent(agent_name: str, session_name: str) -> CodebuddyAgent:
        return client.get_agent(agent_name, session_name)

    return get_agent


def make_codebuddy_execute_with_retry(_client: CodebuddyClient):
    """创建 CodeBuddy execute_with_retry 回调。

    返回 `(result, evidence_incomplete)`：stop_reason 非 complete 说明本轮
    被截断/异常返回，提示下游 evaluator 证据缺失不得当负面证据（D5）。
    """

    async def execute_with_retry(agent: CodebuddyAgent, query_text: str, options):
        result = await execute_with_api_recovery(
            "codebuddy", agent, query_text, options
        )
        if result.success and result.content:
            incomplete = (result.stop_reason or "complete") != "complete"
            return result, incomplete
        raise CodebuddyHarnessError(
            result.error_message or "CodeBuddy 返回空结果"
        )

    return execute_with_retry
