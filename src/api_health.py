"""各客户端共用的模型 API 故障识别及恢复等待。"""

import asyncio
import logging
import re
import time

import httpx

from extract_harness_main_model.extract_harness_main_model import ModelConnection, load_config, load_model

logger = logging.getLogger("harness_automation")
POLL_INTERVAL_SECONDS = 60
PROBE_TIMEOUT_SECONDS = 20
LOG_STEP_SECONDS = 5 * 60
MAX_LOG_INTERVAL_SECONDS = 30 * 60


def api_error_status(error, status_code: int | None = None) -> int | None:
    """优先使用 SDK 状态码。仅在缺失时从 API 错误文本中提取，忽略本地进程退出码。"""
    if not isinstance(error, str):
        status_code = (getattr(error, "api_error_status", None) or getattr(error, "status_code", None)
                       or getattr(getattr(error, "response", None), "status_code", None))
        error = str(error) if isinstance(error, Exception) else error.error_message or error.content or ""
    if status_code is None:
        match = re.search(
            r"""(?:^|^Agent '[^']+':\s*|\b(?:HTTP|status(?:[ _]?code)?|API error|error code|LLM request failed)["']?[\s:=]+)["']?([4-9]\d\d)\b""",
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

    started_at = last_log = time.monotonic()
    log_interval = LOG_STEP_SECONDS
    polls = 0
    async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_SECONDS, trust_env=False) as client:
        while True:
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
            polls += 1
            try:
                response = await asyncio.wait_for(
                    client.post(f"{base}/v1/{path}", headers=headers, json=body),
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


async def wait_for_api_if_needed(harness, agent, error, load_settings=load_config) -> str | None:
    """仅在 API 故障时等待。恢复后返回模型名，其他错误交给客户端原来的重试逻辑。"""
    status = api_error_status(error)
    if status:
        reason = f"HTTP {status}"
    # OpenClaw SDK 有时只抛出这句错误，未透传上游 HTTP 状态码。
    elif harness == "openclaw" and getattr(error, "status_code", None) is None and re.fullmatch(
        r"(?:Agent '[^']+':\s*)?LLM request failed\.?", str(error).strip(), re.I
    ):
        reason = "LLM request failed"
    else:
        return None
    name = getattr(agent, "agent_id", None) or agent.agent_name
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
    logger.info("[Q] %s", query_text)
