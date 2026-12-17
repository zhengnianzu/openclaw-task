"""各客户端共用的模型 API 故障识别及恢复等待。"""

import asyncio
import logging
import os
import re
import time
from contextlib import contextmanager, suppress
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from src.extract_harness_main_model import ModelConnection, load_model

logger = logging.getLogger("harness_automation")
MAX_EXECUTION_ATTEMPTS = 5
POLL_INTERVAL_SECONDS = 60
PROBE_TIMEOUT_SECONDS = 20
LOG_STEP_SECONDS = 5 * 60
MAX_LOG_INTERVAL_SECONDS = 30 * 60
PROXY_WAIT_DISABLED = Path(__file__).resolve().parents[1] / "logs" / ".disable_api_wait"


def api_wait_enabled() -> bool:
    return os.getenv("API_WAIT_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")


def _wait_file(turn_id: str) -> Path:
    # 网关和客户端是独立进程。只用本轮 ID 的摘要命名，不记录请求内容。
    return PROXY_WAIT_DISABLED.with_name(".api_wait_" + sha256(turn_id.encode()).hexdigest())


def _wait_state(path: Path, now: float) -> tuple[float, int]:
    """每轮只保留累计等待秒数、更新时间和并发等待数。"""
    if not path.exists():
        return 0.0, 0
    total, updated, count = path.read_text(encoding="ascii").split()
    active = int(count)
    # 网关每次探测都刷新状态，异常退出后最多抵扣一个轮询周期及探测超时。
    elapsed = min(max(0, now - float(updated)), POLL_INTERVAL_SECONDS + PROBE_TIMEOUT_SECONDS)
    return float(total) + (elapsed if active else 0), active


@contextmanager
def record_api_wait(turn_id: str | None):
    if not turn_id:
        yield
        return
    path = _wait_file(turn_id)

    def update(delta):
        try:
            now = time.monotonic()
            total, active = _wait_state(path, now)
            if not active and delta < 0:  # 客户端已清理本轮状态
                return
            path.parent.mkdir(exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(f"{total} {now} {active + delta}", encoding="ascii")
            tmp.replace(path)
        except (OSError, ValueError) as exc:
            logger.warning("无法更新 API 等待时间: %s", exc)

    update(1)
    try:
        yield
    finally:
        update(-1)


async def wait_with_api_pause(task: asyncio.Task, timeout: float | None, turn_id: str):
    """原期限到达后再扣除网关等待，超时或取消时保留任务让客户端先中断 SDK。"""
    path = _wait_file(turn_id)
    start = time.monotonic()
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if done:
            return task.result()
        while timeout is not None and api_wait_enabled():
            now = time.monotonic()
            try:
                paused, _ = _wait_state(path, now)
            except (OSError, ValueError) as exc:
                raise asyncio.TimeoutError from exc
            remaining = timeout - (now - start - paused)
            if remaining <= 0:
                break
            if task.done():
                return task.result()
            await asyncio.wait({task}, timeout=max(0.1, remaining))
        raise asyncio.TimeoutError
    finally:
        with suppress(OSError):
            path.unlink(missing_ok=True)


def api_error_status(error) -> int | None:
    """优先使用 SDK 状态码。仅在缺失时从 API 错误文本中提取，忽略本地进程退出码。"""
    status_code = (getattr(error, "api_error_status", None) or getattr(error, "status_code", None)
                   or getattr(getattr(error, "response", None), "status_code", None))
    if not isinstance(error, str):
        error = str(error) if isinstance(error, Exception) else str(error.error_message or error.content or "")
    if isinstance(status_code, str) and status_code.isdigit():
        status_code = int(status_code)
    if not isinstance(status_code, int):
        match = re.search(
            # Grok 的 “(401) from URL” 和 DSH 的 JSON message 共用下方的状态码捕获组。
            r'(?:\((?=\d{3}\)\s+from\s+https?://)|^\{\s*"message"\s*:\s*"(?=\d{3}\s+\{)|'
            r"^|^Agent '[^']+':\s*|\b(?:HTTP(?:/\d(?:\.\d)?)?|status(?:[ _]?code)?|"
            r"""API ?error|error code|LLM request failed)["']?[\s:=]+)["']?([4-9]\d\d)\b""",
            error, re.I,
        )
        status_code = int(match[1]) if match else 0
    return status_code if status_code > 400 else None


def _has_model_output(data, field: str) -> bool:
    """探测要求模型回复文本，空白、仅推理块和错误占位都不能算恢复。"""
    if not isinstance(data, dict) or data.get("error") or data.get("status") in ("failed", "cancelled"):
        return False
    items = data.get(field)
    if not isinstance(items, list):
        return False
    for item in items:
        if not isinstance(item, dict) or item.get("error") or item.get("type") in ("error", "reasoning"):
            continue
        # Chat Completions 使用 message.content，Responses 使用 output[].content[].text。
        message = item.get("message") or item
        if not isinstance(message, dict):
            continue
        text = message.get("content", message.get("text"))
        if isinstance(text, str) and text.strip():
            return True
        if isinstance(text, list) and _has_model_output(message, "content"):
            return True
    return False


async def wait_for_api(config: ModelConnection) -> None:
    """用原模型定时发独立短请求，直到服务恢复或任务取消。"""
    base = config.base_url.rstrip("/").removesuffix("/v1")
    api = (config.api or "openai-completions").lower().replace("_", "-")
    # 由这里控制轮询间隔，沙箱网关每次探测只转发一次。
    headers = {"X-OpenClaw-Health-Probe": "1"}
    if api in ("anthropic", "anthropic-messages", "messages", "@ai-sdk/anthropic"):
        path = "messages"
        headers["anthropic-version"] = "2023-06-01"
        if config.api_key and not config.bearer:
            headers["x-api-key"] = config.api_key
    elif api in ("openai-responses", "codex-responses", "responses"):
        path = "responses"
    elif api in ("openai", "openai-completions", "chat-completions", "@ai-sdk/openai-compatible"):
        path = "chat/completions"
    else:
        raise ValueError(f"不支持的模型 API 协议: {api}")
    if config.api_key and "x-api-key" not in headers:
        headers["Authorization"] = f"Bearer {config.api_key}"
    await poll_api(f"{base}/v1/{path}", headers, config.model)


async def poll_api(url, headers, model, *, is_disconnected=None, verify=True, trust_env=False, turn_id=None) -> bool:
    """客户端和网关共用短请求探测。网关直连原上游，避免探测再次触发等待。"""
    path = urlsplit(url).path
    if path.endswith("/responses"):
        field = "output"
        body = {"model": model, "input": "Reply OK", "max_output_tokens": 16}
    else:
        field = "content" if path.endswith("/messages") else "choices"
        body = {"model": model, "max_tokens": 16, "messages": [{"role": "user", "content": "Reply OK"}]}

    started_at = last_log = time.monotonic()
    log_interval = LOG_STEP_SECONDS
    polls = 0
    async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_SECONDS, verify=verify, trust_env=trust_env) as client:
        while True:
            with record_api_wait(turn_id):
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
                if is_disconnected and await is_disconnected():
                    return False
                polls += 1
                try:
                    response = await asyncio.wait_for(
                        client.post(url, headers=headers, json=body),
                        timeout=PROBE_TIMEOUT_SECONDS,
                    )
                    status = f"HTTP {response.status_code}"
                    data = response.json() if response.is_success else None
                except (httpx.RequestError, asyncio.TimeoutError, ValueError) as exc:
                    status, data = type(exc).__name__, None
            now = time.monotonic()
            if _has_model_output(data, field):
                logger.info("模型 API 恢复，模型=%s，轮询 %d 次，等待 %.1f 秒，%s",
                            model, polls, now - started_at, status)
                return True
            # 仅拉长进度日志间隔，探测始终每分钟一次。
            if now - last_log >= log_interval:
                logger.info("模型 API 仍未恢复，模型=%s，轮询 %d 次，等待 %.1f 秒，最近一次=%s",
                            model, polls, now - started_at, status)
                last_log = now
                log_interval = min(log_interval + LOG_STEP_SECONDS, MAX_LOG_INTERVAL_SECONDS)


async def wait_for_api_if_needed(harness, agent, error) -> str | None:
    """仅在 API 故障时等待。恢复后返回模型名，其他错误交给客户端原来的重试逻辑。"""
    # 关闭时不读配置、不发探测请求，沿用各客户端原有的失败处理。
    if not api_wait_enabled():
        return None
    status = api_error_status(error)
    if status:
        reason = f"HTTP {status}"
    # OpenClaw SDK 有时只抛出这句错误，未透传上游 HTTP 状态码。
    elif harness in ("openclaw", "openclaw-tui") and getattr(error, "status_code", None) is None and re.fullmatch(
        r"(?:Agent '[^']+':\s*)?LLM request failed\.?", str(error).strip(), re.I
    ):
        reason = "LLM request failed"
    else:
        return None
    name = getattr(agent, "agent_id", None) or agent.agent_name
    config = load_model(harness, name, runtime=agent)
    if config is None:
        return None
    logger.warning("模型 API 调用失败，开始轮询恢复，模型=%s，错误=%s", config.model, reason)
    await wait_for_api(config)
    return config.model


def log_api_retry(model, agent, query_text):
    """客户端确认需要重发后再打印原请求。"""
    name = getattr(agent, "agent_id", None) or agent.agent_name
    logger.info("重新发起原任务请求，模型=%s，agent=%s，session=%s", model, name, agent.session_name)
    logger.info("[Q] %s", query_text)


async def execute_with_api_recovery(harness, agent, query_text, options):
    """没有重试循环的客户端只在模型 API 恢复后重发，普通失败直接返回或抛出。"""
    for attempt in range(1, MAX_EXECUTION_ATTEMPTS + 1):
        try:
            result = await agent.execute(query_text, options=options)
        except Exception as exc:
            if not getattr(exc, "retry_safe", True):
                raise
            if attempt == MAX_EXECUTION_ATTEMPTS or not (model := await wait_for_api_if_needed(harness, agent, exc)):
                raise
        else:
            # 只有确认本轮没有工具调用时才重发。None 表示工具记录不可用。
            if result.success or result.tool_calls != [] or attempt == MAX_EXECUTION_ATTEMPTS:
                return result
            model = await wait_for_api_if_needed(harness, agent, result)
            if not model:
                return result
        log_api_retry(model, agent, query_text)
