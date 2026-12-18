"""各客户端共用的模型 API 故障识别及恢复等待。"""

import asyncio
import logging
import os
import re
import time
from contextvars import ContextVar

import httpx

from src.extract_harness_main_model import ModelConnection, load_config, load_model

logger = logging.getLogger("harness_automation")
# 限制客户端整轮执行次数（含首次），服务未恢复时的轮询不占用次数。
MAX_EXECUTION_ATTEMPTS = 5
POLL_INTERVAL_SECONDS = 60
PROBE_TIMEOUT_SECONDS = 20
# 等待进度日志从每 5 分钟一次逐步延长到每 30 分钟一次，探测间隔保持不变。
LOG_STEP_SECONDS = 5 * 60
MAX_LOG_INTERVAL_SECONDS = 30 * 60
# 按任务保存当前 Harness 和各 Agent 的模型配置，避免并发任务探测到其他任务的服务。
api_wait_context: ContextVar[tuple[str, dict]] = ContextVar("api_wait_context", default=("", {}))


def api_wait_enabled() -> bool:
    # 客户端通过环境变量 API_WAIT_ENABLED 控制等待，默认开启，设为 false 即可关闭等待。
    enabled = os.getenv("API_WAIT_ENABLED", "true").strip().lower()
    harness, _ = api_wait_context.get()
    return "jiuwen" not in harness and enabled not in ("0", "false", "no", "off")


def api_error_status(error, status_code: int | None = None) -> int | None:
    """优先使用 SDK 状态码。仅在缺失时从 API 错误文本中提取，忽略本地进程退出码。"""
    if not isinstance(error, str):
        status_code = (getattr(error, "api_error_status", None) or getattr(error, "status_code", None)
                       or getattr(getattr(error, "response", None), "status_code", None))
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


async def wait_for_api(config: ModelConnection, *, endpoint: str | None = None, **http_options) -> None:
    """用原模型定时发独立短请求，直到服务恢复或任务取消。"""
    base = config.base_url.rstrip("/").removesuffix("/v1")
    api = (config.api or "openai-completions").lower().replace("_", "-")
    body = {
        "model": config.model, "max_tokens": 16,
        "messages": [{"role": "user", "content": "Reply OK"}],
    }
    # 由这里控制轮询间隔，沙箱网关每次探测只转发一次。
    headers = {"X-OpenClaw-Health-Probe": "1"}
    if api in ("anthropic", "anthropic-messages", "messages", "@ai-sdk/anthropic"):
        path, field = "messages", "content"
        headers["anthropic-version"] = "2023-06-01"
        if config.api_key and not config.bearer:
            headers["x-api-key"] = config.api_key
    elif api in ("openai-responses", "codex-responses", "responses"):
        path, field = "responses", "output"
        body = {"model": config.model, "input": "Reply OK", "max_output_tokens": 16}
    elif api in ("openai", "openai-completions", "chat-completions", "@ai-sdk/openai-compatible"):
        path, field = "chat/completions", "choices"
    else:
        raise ValueError(f"不支持的模型 API 协议: {api}")
    if config.api_key and "x-api-key" not in headers:
        headers["Authorization"] = f"Bearer {config.api_key}"

    # 模拟器直接使用 OpenAI 客户端的实际请求地址，兼容自定义路径和代理。
    url = endpoint or f"{base}/v1/{path}"
    http_options.setdefault("trust_env", False)
    started_at = last_log = time.monotonic()
    log_interval = LOG_STEP_SECONDS
    polls = 0
    async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_SECONDS, **http_options) as client:
        while True:
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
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
                            config.model, polls, now - started_at, status)
                return
            # 仅拉长进度日志间隔，探测始终每分钟一次。
            if now - last_log >= log_interval:
                logger.info("模型 API 仍未恢复，模型=%s，轮询 %d 次，等待 %.1f 秒，最近一次=%s",
                            config.model, polls, now - started_at, status)
                last_log = now
                log_interval = min(log_interval + LOG_STEP_SECONDS, MAX_LOG_INTERVAL_SECONDS)


def raise_for_rejection_error(error):
    """本地规则错误无法通过探测模型恢复，直接终止本轮，避免客户端重复执行。"""
    detail = str(getattr(error, "error_message", None) or getattr(error, "content", None) or error)
    if "rejection_sampling_error" in detail or "拒采脚本执行失败" in detail:
        if isinstance(error, Exception):
            raise error
        raise RuntimeError(detail)


async def wait_for_api_if_needed(harness, agent, error, load_settings=load_config) -> str | None:
    """仅在 API 故障时等待。恢复后返回模型名，其他错误交给客户端原来的重试逻辑。"""
    raise_for_rejection_error(error)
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
    # 评估器可单独指定服务。只探测主模型会在评估服务仍不可用时提前重试。
    _, overrides = api_wait_context.get()
    override = overrides.get(name)
    if override and override.base_url and override.model and override.api_key:
        # Claude Code 和 Codex 的请求协议由客户端固定。
        api = {"claude-code": "anthropic-messages", "codex": "responses"}.get(harness, override.api)
        config = ModelConnection(override.base_url, override.api_key, override.model, api, bearer=harness == "claude-code")
    elif harness == "taichu":
        # TaiChu 沙箱的 HOME 可能是 /tmp，沿用 CLI 实际使用的配置文件。
        path = agent.client._agent_configs.get(name) or agent.client.paths.config_file
        config = load_model(harness, name, lambda _: load_settings(path))
    else:
        config = load_model(harness, name, load_settings)
    if config is None:
        return None
    logger.warning("模型 API 调用失败，开始轮询恢复，模型=%s，错误=%s", config.model, reason)
    await wait_for_api(config)
    return config.model


def log_api_retry(model, agent, query_text):
    """客户端确认需要重发后再打印原请求。"""
    name = getattr(agent, "agent_id", None) or agent.agent_name
    logger.info("重新发起原任务请求，模型=%s，agent=%s，session=%s", model, name, agent.session_name)
    # 评估提示词含参考答案和评分标准，不写入主任务日志。
    if not (agent.session_name or "").startswith("eval_"):
        logger.info("[Q] %s", query_text)


async def execute_with_api_recovery(harness, agent, query_text, options):
    """适用于没有整轮重试循环的客户端，包括 Codex、DSH、Grok、OpenClaw TUI、Pi 和 TaiChu。

    评估器也用此入口。仅在模型 API 恢复后重发，普通失败直接返回或抛出。
    """
    # 服务恢复后重新提交本轮输入，已执行过的工具可能再次执行。
    for attempt in range(1, MAX_EXECUTION_ATTEMPTS + 1):
        try:
            result = await agent.execute(query_text, options=options)
        except Exception as exc:
            if attempt == MAX_EXECUTION_ATTEMPTS or not (model := await wait_for_api_if_needed(harness, agent, exc)):
                raise
        else:
            # 有些客户端把 API 错误写在返回结果里，调用本身不会抛异常。
            if result.success or attempt == MAX_EXECUTION_ATTEMPTS:
                return result
            model = await wait_for_api_if_needed(harness, agent, result)
            if not model:
                return result
        log_api_retry(model, agent, query_text)
