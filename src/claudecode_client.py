"""
Claude Code (claude_agent_sdk) 进程内客户端封装

公开 API:
  ClaudecodeClient / ClaudecodeAgent / ExecutionResult / ExecutionOptions / ClaudecodeError
  build_claudecode_client()
  ClaudecodeWorkspaceManager / ClaudecodeAgentManager
  make_claudecode_execute_with_retry / make_claudecode_get_agent
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ClaudeSDKError,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from src.api_health import api_error_status, log_api_retry, wait_for_api_if_needed
from src.workspace import BaseWorkspaceManager, copy_path
from src.config import AgentModelConfig, warn_agent_model_conflict
from src.eval_isolation import (
    allocate_isolated_eval_dir,
    cleanup_isolated_eval_dir,
    is_evaluator_agent,
    purge_dir_contents,
)

logger = logging.getLogger("harness_automation")
# SDK 对 `claude` CLI 子进程的 stdout 做了 单条 JSON 消息 1 MiB 上限
_claude_code_max_buffer_size = 32 * 1024 * 1024  # 32 MiB

# receive_response() 收到 ResultMessage 时,Claude CLI 可能仍在异步刷新 session JSONL。
# 如果此时立即 SIGKILL/SIGTERM,最后一条 assistant 回复可能尚未写入轨迹。
_CC_TRANSCRIPT_FLUSH_GRACE_SECONDS = 1.0
_CC_DISCONNECT_TIMEOUT_SECONDS = 10.0
_CC_FORCE_KILL_WAIT_SECONDS = 3.0

# Claude Code CLI 的用户级配置
_CC_USER_SETTINGS_PATH = Path("~/.claude/settings.json").expanduser()

# 后台/小任务模型：老版本读 SMALL_FAST，2.1.x 读 DEFAULT_HAIKU。
# 两者未显式配置时，统一回落到主 agent 模型，避免自定义网关不认内置 haiku。
_CC_SMALL_FAST_KEYS = (
    "ANTHROPIC_SMALL_FAST_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
)


def _read_cc_settings() -> Dict[str, Any]:
    """读取 ~/.claude/settings.json；文件/JSON 不可用时返回空 dict。"""
    override_path = os.environ.get("CLAUDE_SETTINGS_PATH")
    path = Path(override_path).expanduser() if override_path else _CC_USER_SETTINGS_PATH
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("读取 %s 失败，跳过小模型回落: %s", path, e)
        return {}
    return data if isinstance(data, dict) else {}


def _read_cc_settings_env(settings: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """返回 settings.json 的 env 段（只保留标量值）。"""
    data = settings if settings is not None else _read_cc_settings()
    env = data.get("env")
    if not isinstance(env, dict):
        return {}
    return {
        str(key): str(value)
        for key, value in env.items()
        if isinstance(value, (str, int, float)) and str(value).strip()
    }

# ============================================================================
# 异常类型
# ============================================================================

class ClaudecodeError(RuntimeError):
    """Claude Code SDK 调用失败 (含底层 ClaudeSDKError / 超时 / 空响应)。"""


@dataclass(frozen=True)
class ClaudecodePlatform:
    """集中维护各平台的 Claude CLI、Node 和 MCP 显式位置。"""

    name: str
    cli_path: str
    node: Optional[str]
    npx: Optional[str]
    image_reading_path: Optional[Path]

    @classmethod
    def resolve(cls, platform: Any = None) -> "ClaudecodePlatform":
        name = platform[0]
        cli = cls._find_cli(name)
        image = cls._find_image_reading()
        if name == "windows":
            return cls(name, cli, shutil.which("node.exe"),
                       shutil.which("npx.cmd"), image)
        if name == "harmony_pc_x86":
            return cls(name, cli, shutil.which("node"),
                       shutil.which("npx"), image)
        return cls(name, cli, shutil.which("node"),
                   shutil.which("npx"), image)

    @staticmethod
    def _find_cli(name: str) -> str:
        executable = "claude.exe" if name == "windows" else "claude"
        configured = (
            os.environ.get("CLAUDE_CODE_CLI_PATH")
            or os.environ.get("CLAUDE_CLI_PATH")
        )
        bundled = (
            Path(r"C:\Program Files\Python311\Lib\site-packages")
            if name == "windows"
            else Path("/usr/local/lib/python3.12/site-packages")
        ) / "claude_agent_sdk" / "_bundled" / executable
        candidates = [Path(configured).expanduser()] if configured else []
        candidates += [bundled, Path("~/.local/bin").expanduser() / executable]
        if name != "windows":
            candidates.append(Path("/usr/local/bin") / executable)
        if found := shutil.which(executable):
            candidates.append(Path(found))

        for candidate in candidates:
            if candidate.is_file() and (
                name != "windows" or candidate.suffix.lower() == ".exe"
            ):
                return str(candidate.resolve())
        raise ClaudecodeError(
            f"未找到 Claude CLI (platform={name}, exe={executable})；"
            "请设置 CLAUDE_CODE_CLI_PATH"
        )

    @staticmethod
    def _find_image_reading() -> Optional[Path]:
        configured = os.environ.get("IMAGE_READING_PATH")
        candidates = [Path(configured).expanduser()] if configured else []
        candidates.append(
            Path("~/claude_code_image_reading_tool/mcp-image-reading/server.js")
            .expanduser()
        )
        return next(
            (path.resolve() for path in candidates if path.is_file()), None
        )


# ============================================================================
# 数据结构
# ============================================================================

@dataclass
class ToolCall:
    """一次 Claude Code 工具调用及其输入、输出和耗时。

    与 pi_client / codex_client / grok_client 的 ToolCall 结构对齐,便于
    executor.process_turn 直接从 ExecutionResult.tool_calls 走同一分支。
    """
    tool: str
    input: Any = ""
    output: Optional[str] = None
    duration_ms: Optional[int] = None


@dataclass
class ExecutionResult:
    success: bool = True
    content: str = ""
    stop_reason: Optional[str] = "complete"
    error_message: Optional[str] = None
    usage: Optional[Dict[str, Any]] = field(default=None)
    session_id: Optional[str] = None
    total_cost_usd: Optional[float] = None
    tool_calls: List[ToolCall] = field(default_factory=list)
    api_error_status: Optional[int] = None

    def model_copy(self, *, update: Optional[Dict[str, Any]] = None) -> "ExecutionResult":
        data = {
            "success": self.success,
            "content": self.content,
            "stop_reason": self.stop_reason,
            "error_message": self.error_message,
            "usage": self.usage,
            "session_id": self.session_id,
            "total_cost_usd": self.total_cost_usd,
            "tool_calls": list(self.tool_calls),
            "api_error_status": self.api_error_status,
        }
        if update:
            data.update(update)
        return ExecutionResult(**data)


@dataclass
class ExecutionOptions:
    timeout_seconds: Optional[int] = None


# ============================================================================
# Helper: 把流式 Message 收敛成 (text, result_msg)
# ============================================================================

def _extract_assistant_text(msg: AssistantMessage) -> str:
    """从一个 AssistantMessage 里抽取所有 TextBlock 拼接 (忽略 thinking / tool 块)。"""
    parts: List[str] = []
    for block in msg.content:
        if isinstance(block, TextBlock):
            parts.append(block.text)
    return "".join(parts)


_GENERIC_CLAUDE_ERRORS = {"unknown", "error", "api_error", "api error"}


def _resolve_claude_error_message(
    *,
    assistant_error: Optional[str],
    assistant_text: Optional[str],
    result_error: Optional[str],
    fallback: str,
) -> str:
    """优先保留 Claude CLI 返回的具体错误，而不是泛化的 ``unknown``。

    部分兼容模型在 API 失败时会把 ``AssistantMessage.error`` 设为
    ``unknown``，同时把真正的 HTTP/API 错误写进最后一个 TextBlock。
    若无条件优先使用 ``msg.error``，run.log 就只能看到 ``unknown``。
    """
    # 优先保留带 HTTP 状态码的详情，避免被 authentication_failed 等分类覆盖。
    for detail in (result_error, assistant_text):
        if detail and api_error_status(detail):
            return detail.strip()
    normalized_error = (assistant_error or "").strip()
    if normalized_error and normalized_error.lower() not in _GENERIC_CLAUDE_ERRORS:
        return normalized_error

    assistant_detail = (assistant_text or "").strip()
    result_detail = (result_error or "").strip()

    # 兼容服务通常把完整错误放在 TextBlock，例如 ``API Error: 400 ...``。
    # 这类明确的错误文本优先级最高；普通 assistant 文本则让位给 result。
    assistant_detail_lower = assistant_detail.lower()
    if assistant_detail and (
        assistant_detail_lower.startswith(("api error", "error:", "exception:"))
        or "request id:" in assistant_detail_lower
    ):
        return assistant_detail

    if result_detail and result_detail.lower() not in _GENERIC_CLAUDE_ERRORS:
        return result_detail
    if assistant_detail and assistant_detail_lower not in _GENERIC_CLAUDE_ERRORS:
        return assistant_detail

    return normalized_error or fallback


def _tool_result_text(content: Any) -> Optional[str]:
    """把 ToolResultBlock.content 归一成字符串:字符串直接返回,
    list[dict] 抽 text 字段拼接,None 返回 None,其它 fallback json.dumps。"""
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
                parts.append(json.dumps(item, ensure_ascii=False))
            else:
                parts.append(str(item))
        return "".join(parts)
    try:
        return json.dumps(content, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(content)


# ============================================================================
# ClaudecodeAgent — 一个 (agent_name, session_name) 句柄,内含一个 ClaudeSDKClient
# ============================================================================

class ClaudecodeAgent:
    """对应一个 agent_name + session_name 句柄。

    底层用 ClaudeSDKClient 跑 streaming 模式,这样可以在同一个 session 里多轮交互
    (Claude Code 的会话状态由 CLI 子进程负责维护)。
    """

    def __init__(
        self,
        client: "ClaudecodeClient",
        agent_name: str,
        session_name: str,
        system_prompt: Optional[str] = None,
        model: Optional[str] = None,
        cwd: Optional[Path] = None,
        permission_mode: str = "bypassPermissions",
        extra_options: Optional[Dict[str, Any]] = None,
        env: Optional[Dict[str, str]] = None,
    ):
        self._client = client
        self.agent_name = agent_name
        self.session_name = session_name
        self.session_id = session_name
        self.session_key = session_name
        self._system_prompt = system_prompt
        self._model = model
        self._cwd: Optional[Path] = Path(cwd).expanduser() if cwd else None
        self._permission_mode = permission_mode
        self._extra_options = dict(extra_options or {})
        self._env = dict(env or {})

        self._sdk: Optional[ClaudeSDKClient] = None
        self._lock = asyncio.Lock()
        self._last_result_at: Optional[float] = None
        self._isolated_config_dir: Optional[Path] = None
        if is_evaluator_agent(agent_name, session_name):
            existing_cfg_dir = str(self._env.get("CLAUDE_CONFIG_DIR") or "").strip()
            if existing_cfg_dir:
                self._isolated_config_dir = Path(existing_cfg_dir)
            else:
                self._isolated_config_dir = self._prepare_isolated_config_dir()
                self._env["CLAUDE_CONFIG_DIR"] = str(self._isolated_config_dir)

    def _prepare_isolated_config_dir(self) -> Path:
        """TEAM-455 P1: 为 Evaluator 分配独立 0700 CLAUDE_CONFIG_DIR,彻底脱离 ~/.claude/projects/。"""
        iso_dir = allocate_isolated_eval_dir("eval_cc_")
        setting_sources = self._extra_options.get("setting_sources")
        needs_user_settings = setting_sources is None or "user" in setting_sources
        if needs_user_settings and _CC_USER_SETTINGS_PATH.is_file():
            try:
                dst = iso_dir / "settings.json"
                shutil.copy2(_CC_USER_SETTINGS_PATH, dst)
                os.chmod(dst, 0o600)
            except OSError as exc:
                logger.debug("复制 evaluator settings.json 失败(忽略): %s", exc)
        return iso_dir

    async def cleanup_eval_session(self) -> None:
        """TEAM-455 P1: 每轮评估结束后关闭子进程并清除隔离 CLAUDE_CONFIG_DIR 中的 session .jsonl。"""
        self._last_result_at = None
        await self.close(remove_isolated_dir=False)
        if self._isolated_config_dir is not None:
            purge_dir_contents(self._isolated_config_dir, keep_names=("settings.json",))

    def _build_options(self) -> ClaudeAgentOptions:
        platform = self._client.platform
        mcp_servers: Dict[str, Any] = {}
        if os.environ.get("MCP_PLAYWRIGHT", "off") == "on":
            if platform.npx:
                mcp_servers["playwright"] = {
                    "command": platform.npx,
                    "args": ["@playwright/mcp@latest", "--browser", "chromium"],
                }
            else:
                logger.warning(
                    "MCP_PLAYWRIGHT=on 但 platform=%s 未找到 npx，跳过",
                    platform.name,
                )
        if os.environ.get("IMAGE_READING", "off") == "on":
            image_reading_path = platform.image_reading_path
            if image_reading_path and platform.node:
                mcp_servers["image-reading"] = {
                    "command": platform.node,
                    "args": [str(image_reading_path)],
                }
            else:
                logger.warning(
                    "IMAGE_READING=on 但 platform=%s 缺少 node 或 MCP server，跳过",
                    platform.name,
                )
        kwargs: Dict[str, Any] = {
            "permission_mode": self._permission_mode,
            # 显式告诉 SDK:让 claude CLI 子进程去读 settings.json。
            "setting_sources": ["user", "project"],
            "mcp_servers": mcp_servers,
            # 不依赖 PATH/默认探测：每个平台都显式指定 CLI 位置。
            "cli_path": platform.cli_path,
        }
        kwargs["system_prompt"] = {
            "type": "preset",
            "preset": "claude_code",
            "append": self._system_prompt or ""
        }
        kwargs["max_buffer_size"] = _claude_code_max_buffer_size
        if self._model:
            kwargs["model"] = self._model
        if self._cwd is not None:
            kwargs["cwd"] = str(self._cwd)
        if self._env:
            kwargs["env"] = dict(self._env)
        kwargs.update(self._extra_options)
        return ClaudeAgentOptions(**kwargs)

    async def _ensure_connected(self) -> ClaudeSDKClient:
        if self._sdk is not None:
            return self._sdk
        options = self._build_options()
        sdk = ClaudeSDKClient(options=options)
        platform = self._client.platform
        try:
            # connect() 不传 prompt → 自动用空 stream,保持连接以便后续 .query()
            await asyncio.wait_for(sdk.connect(), timeout=120)
        except Exception as e:
            raise ClaudecodeError(
                f"ClaudeSDKClient.connect 失败 (agent={self.agent_name} "
                f"session={self.session_name}, platform={platform.name}, "
                f"cli={platform.cli_path}): {e}"
            ) from e
        self._sdk = sdk
        logger.debug(
            "ClaudeSDKClient connected: agent=%s session=%s platform=%s "
            "cli=%s model=%r cwd=%s",
            self.agent_name,
            self.session_name,
            platform.name,
            platform.cli_path,
            self._model,
            self._cwd,
        )
        return sdk

    async def close(self, *, remove_isolated_dir: bool = True) -> None:
        """优雅关闭 SDK，确保最终回复有机会写入 session JSONL。

        ``receive_response()`` 在收到 ``ResultMessage`` 后立即返回，但 Claude CLI
        的轨迹落盘可能略晚。正常路径先等待剩余落盘窗口，再调用 SDK 官方
        ``disconnect()``；只有优雅断开超时或失败时才强制结束子进程。
        """
        if self._sdk is None:
            if remove_isolated_dir and self._isolated_config_dir is not None and is_evaluator_agent(self.agent_name, self.session_name):
                cleanup_isolated_eval_dir(self._isolated_config_dir)
                self._isolated_config_dir = None
            return
        sdk = self._sdk
        self._sdk = None

        # disconnect() 会清空 SDK 内部 transport，提前保留 process 仅用于异常兜底。
        transport = getattr(sdk, "_transport", None)
        proc = getattr(transport, "_process", None) if transport else None

        if self._last_result_at is not None:
            elapsed = time.monotonic() - self._last_result_at
            remaining = _CC_TRANSCRIPT_FLUSH_GRACE_SECONDS - elapsed
            if remaining > 0:
                logger.debug(
                    "等待 Claude Code session JSONL 落盘 %.3fs "
                    "(agent=%s session=%s)",
                    remaining,
                    self.agent_name,
                    self.session_name,
                )
                await asyncio.sleep(remaining)

        try:
            await asyncio.wait_for(
                sdk.disconnect(),
                timeout=_CC_DISCONNECT_TIMEOUT_SECONDS,
            )
            logger.debug(
                "ClaudeSDKClient disconnected gracefully: agent=%s session=%s",
                self.agent_name,
                self.session_name,
            )
        except asyncio.CancelledError:
            # SDK 0.2.144 会在取消路径中保护 transport 清理；保留取消语义，
            # 避免上层关停流程被本层吞掉。
            raise
        except asyncio.TimeoutError:
            logger.warning(
                "ClaudeSDKClient.disconnect 超时 %.1fs,强制回收子进程 "
                "(agent=%s session=%s)",
                _CC_DISCONNECT_TIMEOUT_SECONDS,
                self.agent_name,
                self.session_name,
            )
            await self._force_kill_subprocess(proc)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "ClaudeSDKClient.disconnect 失败,强制回收子进程 "
                "(agent=%s session=%s): %s: %s",
                self.agent_name,
                self.session_name,
                type(e).__name__,
                e,
            )
            await self._force_kill_subprocess(proc)
        finally:
            if remove_isolated_dir and self._isolated_config_dir is not None and is_evaluator_agent(self.agent_name, self.session_name):
                cleanup_isolated_eval_dir(self._isolated_config_dir)
                self._isolated_config_dir = None

    async def _force_kill_subprocess(self, proc: Any) -> None:
        """异常兜底：强制结束 CLI 子进程并短暂等待 OS 回收。"""
        try:
            if proc is None or getattr(proc, "returncode", None) is not None:
                return
            try:
                proc.kill()
            except ProcessLookupError:
                return
            try:
                await asyncio.wait_for(
                    proc.wait(),
                    timeout=_CC_FORCE_KILL_WAIT_SECONDS,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "kill 兜底:proc.wait 仍未返回 (agent=%s),交给 OS",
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
            if options and options.timeout_seconds
            else None
        )

        async with self._lock:
            try:
                sdk = await self._ensure_connected()
            except ClaudecodeError as e:
                return ExecutionResult(
                    success=False,
                    content="",
                    stop_reason="error",
                    error_message=str(e),
                )

            async def _run() -> ExecutionResult:
                await sdk.query(query, session_id=self.session_name)

                text_parts: List[str] = []
                last_result: Optional[ResultMessage] = None
                retry_status: Optional[int] = None
                last_assistant_error: Optional[str] = None
                last_assistant_text: Optional[str] = None

                # 工具调用收集:AssistantMessage.ToolUseBlock 记入 pending,
                # 随后 UserMessage.ToolResultBlock 按 tool_use_id 匹配封口;
                # 顺序保持首次 use 的时序,便于逐轮证据回放。
                tool_calls_order: List[str] = []
                tool_calls_by_id: Dict[str, ToolCall] = {}
                tool_started_at: Dict[str, float] = {}

                async for msg in sdk.receive_response():
                    if isinstance(msg, AssistantMessage):
                        assistant_text = _extract_assistant_text(msg)
                        text_parts.append(assistant_text)
                        if assistant_text.strip():
                            last_assistant_text = assistant_text
                        if msg.error:
                            last_assistant_error = msg.error
                        else:
                            retry_status = None
                        for block in msg.content:
                            if isinstance(block, ToolUseBlock):
                                if block.id in tool_calls_by_id:
                                    continue
                                tool_calls_by_id[block.id] = ToolCall(
                                    tool=block.name,
                                    input=block.input,
                                )
                                tool_calls_order.append(block.id)
                                tool_started_at[block.id] = time.monotonic()
                    elif isinstance(msg, UserMessage):
                        # UserMessage.content 在含工具结果时是 list;子代理返回的用户消息才走这条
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
                                started = tool_started_at.pop(block.tool_use_id, None)
                                if started is not None:
                                    tc.duration_ms = round(
                                        (time.monotonic() - started) * 1000
                                    )
                    elif isinstance(msg, ResultMessage):
                        last_result = msg
                        # ResultMessage 表示协议层完成，不代表 session JSONL 已经完成
                        # 最后一轮 fsync。close() 会据此补足一个很短的落盘窗口。
                        self._last_result_at = time.monotonic()
                    elif isinstance(msg, SystemMessage):
                        # 部分 CLI 只在本次请求的重试事件中返回状态码。
                        if msg.subtype == "api_retry":
                            retry_status = msg.data.get("error_status")
                        # thinking_tokens 是 SDK 的流式思考进度心跳,单次 execute
                        if msg.subtype == "thinking_tokens":
                            continue
                        logger.debug(
                            "[claudecode system] %s %s",
                            msg.subtype, msg.data,
                        )

                content = "".join(text_parts).strip()
                tool_calls = [tool_calls_by_id[i] for i in tool_calls_order]

                if last_result is None:
                    error_message = _resolve_claude_error_message(
                        assistant_error=last_assistant_error,
                        assistant_text=last_assistant_text,
                        result_error=None,
                        fallback="ClaudeSDKClient 流提前结束,没有收到 ResultMessage",
                    )
                    logger.error(
                        "Claude Code 流异常结束 (agent=%s session=%s): %s",
                        self.agent_name,
                        self.session_name,
                        error_message,
                    )
                    return ExecutionResult(
                        success=False,
                        content=content,
                        stop_reason="error",
                        error_message=error_message,
                        api_error_status=retry_status,
                        tool_calls=tool_calls,
                    )

                if last_result.is_error:
                    error_message = _resolve_claude_error_message(
                        assistant_error=last_assistant_error,
                        assistant_text=last_assistant_text,
                        result_error=last_result.result,
                        fallback="Claude Code 返回 is_error=True",
                    )
                    logger.error(
                        "Claude Code 返回错误 (agent=%s session=%s subtype=%s): %s",
                        self.agent_name,
                        self.session_name,
                        last_result.subtype or "error",
                        error_message,
                    )
                    return ExecutionResult(
                        success=False,
                        content=content,
                        stop_reason=last_result.subtype or "error",
                        error_message=error_message,
                        api_error_status=last_result.api_error_status or retry_status,
                        usage=last_result.usage,
                        session_id=last_result.session_id,
                        total_cost_usd=last_result.total_cost_usd,
                        tool_calls=tool_calls,
                    )

                if not content and last_result.result:
                    content = last_result.result.strip()

                return ExecutionResult(
                    success=True,
                    content=content,
                    stop_reason=last_result.subtype or "complete",
                    usage=last_result.usage,
                    session_id=last_result.session_id,
                    total_cost_usd=last_result.total_cost_usd,
                    tool_calls=tool_calls,
                )

            try:
                if timeout is not None:
                    return await asyncio.wait_for(_run(), timeout=timeout)
                return await _run()
            except asyncio.TimeoutError:
                # 超时后这个 SDK 连接基本废了,主动关掉以便下一次重连
                await self.close()
                return ExecutionResult(
                    success=False,
                    content="",
                    stop_reason="timeout",
                    error_message=f"ClaudeSDKClient.execute timed out after {timeout}s",
                )
            except ClaudeSDKError as e:
                logger.exception(
                    "ClaudeSDKClient 调用失败 (agent=%s session=%s)",
                    self.agent_name, self.session_name,
                )
                await self.close()
                return ExecutionResult(
                    success=False,
                    content="",
                    stop_reason="error",
                    error_message=f"{type(e).__name__}: {e}",
                    api_error_status=getattr(e, "api_error_status", None),
                )
            except Exception as e:
                logger.exception(
                    "ClaudeSDKClient 未知异常 (agent=%s session=%s)",
                    self.agent_name, self.session_name,
                )
                await self.close()
                return ExecutionResult(
                    success=False,
                    content="",
                    stop_reason="error",
                    error_message=str(e),
                )


# ============================================================================
# ClaudecodeClient — 进程内 client,缓存 (agent_name, session_name) → Agent
# ============================================================================

class ClaudecodeClient:
    """Claude Code 进程内客户端。

    保存每个 agent 的默认参数 (system_prompt / model / cwd / extra_options),
    每个 (agent_name, session_name) 持有一个独立的 ClaudeSDKClient 子进程。
    """

    def __init__(self, platform: Any = None) -> None:
        self.platform = ClaudecodePlatform.resolve(platform)
        self._agents: Dict[tuple, ClaudecodeAgent] = {}
        self._agent_defaults: Dict[str, Dict[str, Any]] = {}

    async def __aenter__(self) -> "ClaudecodeClient":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def close(self) -> None:
        """逐个关闭所有 agent(单个失败不打断其他)。"""
        for ag in list(self._agents.values()):
            try:
                await ag.close()
            except (KeyboardInterrupt, SystemExit):
                raise
            except BaseException as e:
                logger.debug(
                    "Agent.close 异常 (忽略): agent=%s session=%s %s: %s",
                    ag.agent_name, ag.session_name, type(e).__name__, e,
                )
        self._agents.clear()

    def register_agent_defaults(
        self,
        agent_name: str,
        *,
        system_prompt: Optional[str] = None,
        model: Optional[str] = None,
        cwd: Optional[Path] = None,
        permission_mode: str = "bypassPermissions",
        extra_options: Optional[Dict[str, Any]] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> None:
        """AgentManager 在 setup_agent 时调用,后续 get_agent 可以省参数。"""
        self._agent_defaults[agent_name] = {
            "system_prompt": system_prompt,
            "model": model,
            "cwd": cwd,
            "permission_mode": permission_mode,
            "extra_options": extra_options or {},
            "env": env or {},
        }

    def get_agent(
        self,
        agent_name: str,
        session_name: str,
        *,
        system_prompt: Optional[str] = None,
        model: Optional[str] = None,
        cwd: Optional[Path] = None,
        permission_mode: Optional[str] = None,
        extra_options: Optional[Dict[str, Any]] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> ClaudecodeAgent:
        key = (agent_name, session_name)
        if key in self._agents:
            return self._agents[key]

        defaults = self._agent_defaults.get(agent_name, {})
        merged_extra = dict(defaults.get("extra_options") or {})
        if extra_options:
            merged_extra.update(extra_options)
        merged_env = dict(defaults.get("env") or {})
        if env:
            merged_env.update(env)

        agent = ClaudecodeAgent(
            client=self,
            agent_name=agent_name,
            session_name=session_name,
            system_prompt=system_prompt or defaults.get("system_prompt"),
            model=model or defaults.get("model"),
            cwd=cwd or defaults.get("cwd"),
            permission_mode=(
                permission_mode
                or defaults.get("permission_mode")
                or "bypassPermissions"
            ),
            extra_options=merged_extra,
            env=merged_env,
        )
        self._agents[key] = agent
        return agent


# ============================================================================
# 工厂函数
# ============================================================================

async def build_claudecode_client(platform: Any = None) -> ClaudecodeClient:
    client = ClaudecodeClient(platform=platform)
    logger.info(
        "Claude Code 客户端 (claude_agent_sdk / SubprocessCLI) 就绪;"
        "platform=%s, cli=%s",
        client.platform.name,
        client.platform.cli_path,
    )
    return client


# ============================================================================
# 重试常量
# ============================================================================

EXECUTION_MAX_ATTEMPTS = 5
EXECUTION_RETRY_WAIT_SECONDS = 60


class ClaudecodeWorkspaceManager(BaseWorkspaceManager):
    """Claude Code 工作空间管理器: workspace 直接给 ClaudeAgentOptions.cwd 用。"""

    def __init__(self, base_dir: str):
        self.base_dir = Path(base_dir).expanduser()
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def get_agent_workspace(self, agent_name: str) -> Path:
        if agent_name == "main":
            workspace = self.base_dir
        else:
            parent = self.base_dir.parent
            base_name = self.base_dir.name
            workspace = parent / f"{base_name}-{agent_name}"
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / ".claude" / "skills").mkdir(parents=True, exist_ok=True)
        return workspace

    def get_skills_dst(self, workspace: Path) -> Path:
        """Claude Code skills 需放在 .claude/skills 下才能被识别。"""
        return workspace / ".claude" / "skills"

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
                    dst = workspace / config_file
                    copy_path(src, dst)
                    logger.info("复制 Agent 配置: %s -> %s", config_file, dst)
                    dst_main = self.base_dir / config_file
                    copy_path(src, dst_main)
                    logger.info("复制 Agent 配置: %s -> %s", config_file, dst_main)
                else:
                    logger.warning("Agent 配置文件不存在: %s", src)
        else:
            logger.warning("Agent 源目录不存在: %s", agent_source)

# ============================================================================
# ClaudecodeAgentManager
# ============================================================================

class ClaudecodeAgentManager:
    """Claude Code Agent 管理器: 把 AgentConfigItem → ClaudecodeClient 默认参数。

    没有远程 gateway 概念,setup_agent 只做:
      1. 解析 workspace
      2. 把 system_prompt / model / cwd 注册到 client._agent_defaults
    """

    def __init__(
        self,
        client: ClaudecodeClient,
        workspace_manager: ClaudecodeWorkspaceManager,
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
        workspace = self.workspace_manager.get_agent_workspace(agent_name)

        # 有 override 的 agent (如 evaluator): setting_sources=["project"] → 跳过 ~/.claude/settings.json
        # 没 override 的 agent (如 assistant1): 走原路径 (SDK 默认 ["user", "project"] 或类似) → 继续继承 ~/.claude/settings.json 里的根目录配置
        env: Dict[str, str] = {}
        extra_options: Dict[str, Any] = {}
        settings = _read_cc_settings()
        settings_env = _read_cc_settings_env(settings)
        effective_model = getattr(agent_config, "model", None)
        if override:
            if override.model:
                effective_model = override.model
                env["ANTHROPIC_MODEL"] = override.model
            if override.base_url:
                # claude-code 的 ANTHROPIC_BASE_URL 要求裸地址(不带 /v1),
                normalized_base = override.base_url.strip().rstrip("/")
                if normalized_base.endswith("/v1"):
                    normalized_base = normalized_base.removesuffix("/v1").rstrip("/")
                env["ANTHROPIC_BASE_URL"] = normalized_base
            if override.api_key:
                env["ANTHROPIC_AUTH_TOKEN"] = override.api_key
            # 只读 project 段(通常不存在) → user 段完全跳过 → env 注入生效
            extra_options["setting_sources"] = ["project"]

        # 小模型（后台/摘要/haiku 别名）：显式配置优先，缺省回落到主 agent 模型。
        # override agent 会跳过 user settings，所以 settings 里显式配的值必须搬进 env；
        # 两个键都没配时补成主模型，避免自定义网关不认内置 haiku 模型名。
        main_model = str(
            env.get("ANTHROPIC_MODEL")
            or effective_model
            or settings_env.get("ANTHROPIC_MODEL")
            or settings.get("model")
            or ""
        ).strip()
        filled: Dict[str, str] = {}
        for key in _CC_SMALL_FAST_KEYS:
            if str(env.get(key) or "").strip():
                continue
            value = str(settings_env.get(key) or "").strip() or main_model
            if value:
                env[key] = value
                filled[key] = value
        if filled:
            logger.info(
                "设置 Agent: %s | 小模型环境: %s", agent_name, filled
            )

        self.client.register_agent_defaults(
            agent_name=agent_name,
            system_prompt=getattr(agent_config, "system_prompt", None),
            model=effective_model,
            cwd=workspace,
            permission_mode="bypassPermissions",
            extra_options=extra_options or None,
            env=env or None,
        )


# ============================================================================
# make_claudecode_execute_with_retry — 供 src.executor.execute_queries 注入
# ============================================================================

def make_claudecode_execute_with_retry(client: ClaudecodeClient):
    """返回 claudecode 专用的 execute_with_retry 闭包 (简单重试,无 history fallback)。

    返回 `(result, evidence_incomplete)`,签名与 OpenClaw 对齐:
    - 本地直连正常返回 → `(result, False)`;
    - stop_reason 为 timeout/error 但能拿到部分 content → `(result, True)`,提示下游
      evaluator:本轮回复可能被截断,证据缺失不得当负面证据(D5)。
    """

    async def execute_with_retry(agent: ClaudecodeAgent, query_text: str, options):
        last_exc: Optional[BaseException] = None
        for attempt in range(1, EXECUTION_MAX_ATTEMPTS + 1):
            result = None
            try:
                result = await agent.execute(query_text, options=options)
                if result is None:
                    raise ClaudecodeError("ClaudeSDKClient returned None")
                if result.success and result.content:
                    # stop_reason 非 "complete" 说明本轮被截断/异常返回,标 incomplete
                    evidence_incomplete = (result.stop_reason or "complete") != "complete"
                    return result, evidence_incomplete
                if not result.success:
                    raise ClaudecodeError(
                        result.error_message or "ClaudeSDKClient returned error"
                    )
                raise ClaudecodeError("ClaudeSDKClient returned empty content")
            except Exception as e:
                if attempt < EXECUTION_MAX_ATTEMPTS and (model := await wait_for_api_if_needed("claude-code", agent, result or e)):
                    log_api_retry(model, agent, query_text)
                    continue
                last_exc = e
                if attempt >= EXECUTION_MAX_ATTEMPTS:
                    raise
                logger.warning(
                    "调用失败 (第 %d/%d 次): %s; %ds 后重试",
                    attempt, EXECUTION_MAX_ATTEMPTS, e, EXECUTION_RETRY_WAIT_SECONDS,
                )
                await asyncio.sleep(EXECUTION_RETRY_WAIT_SECONDS)
        if last_exc is not None:
            raise last_exc
        raise ClaudecodeError("ClaudeSDKClient: unknown error after retries")

    return execute_with_retry


def make_claudecode_get_agent(
    client: ClaudecodeClient,
    workspace_manager: Optional[ClaudecodeWorkspaceManager] = None,
):
    """返回 claudecode 专用的 get_agent_fn 闭包 (cwd 由 workspace_manager 注入)"""

    def get_agent(agent_name: str, session_name: str) -> ClaudecodeAgent:
        cwd = (
            workspace_manager.get_agent_workspace(agent_name)
            if workspace_manager is not None
            else None
        )
        return client.get_agent(agent_name, session_name, cwd=cwd)

    return get_agent

