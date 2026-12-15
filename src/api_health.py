"""各客户端共用的模型 API 故障识别及恢复等待。"""

import asyncio
import logging
import re
import time

import httpx

from src.config import AgentModelConfig

logger = logging.getLogger("harness_automation")
API_WAIT_SECONDS = 6 * 3600
POLL_INTERVAL_SECONDS = 60
PROBE_TIMEOUT_SECONDS = 20


def _is_service_status(code: int) -> bool:
    # 请求格式、请求体过大和参数校验失败无法靠等待恢复。
    return 400 <= code < 600 and code not in (400, 413, 422)


def is_api_error(error: str, *, status_code: int | None = None, error_type: str | None = None) -> bool:
    """优先看 HTTP 状态码，再看 SDK 错误类型，缺少有效分类时才匹配文本。"""
    if status_code is not None:
        return _is_service_status(status_code)
    if error_type in ("authentication_failed", "billing_error", "rate_limit", "server_error"):
        return True
    if error_type == "invalid_request":
        return False

    # 兼容服务有时用 invalid_request_error 包装余额不足等服务问题。
    if re.search(
        r"\b(?:authentication_failed|billing_error|insufficient_quota|invalid[ _]api[ _]key|credit balance|"
        r"rate[ _]limit(?:_error)?|model_not_found|(?:authentication|permission|server|overloaded)_error|"
        r"APIConnectionError|APITimeoutError|RateLimitError|ReadTimeout|ConnectTimeout)\b"
        r"|connection (?:error|refused|reset)|request timed out|unable to connect to (?:the )?(?:api|anthropic)"
        r"|上游多次失败|余额不足|额度不足",
        error, re.I,
    ):
        return True
    if re.search(r"invalid_request|context_length_exceeded|prompt is too long|request (?:entity )?too large", error, re.I):
        return False
    match = re.search(r"\b(?:api[ _]error|http(?: error)?|status code)[:\s]+([45]\d\d)\b", error, re.I)
    if match:
        return _is_service_status(int(match[1]))
    return bool(re.search(r"\bapi[ _]error\b", error, re.I))


def _has_model_output(data, field: str) -> bool:
    """兼容网关可能用 HTTP 200 返回失败状态或空占位块。"""
    if not isinstance(data, dict) or data.get("error") or data.get("status") in ("failed", "cancelled"):
        return False
    items = data.get(field)
    return isinstance(items, list) and any(
        isinstance(item, dict) and item and item.get("type") != "error" and not item.get("error")
        for item in items
    )


async def wait_for_api(config: AgentModelConfig, *, deadline: float, bearer: bool = False) -> bool:
    """用原模型发独立短请求，所有轮询共享本轮的 monotonic 截止时间。"""
    if not config.base_url or not config.model:
        raise ValueError("探测模型 API 需要 base_url 和 model")
    base = config.base_url.rstrip("/").removesuffix("/v1")
    api = (config.api or "openai-completions").lower()
    body = {
        "model": config.model, "max_tokens": 16,
        "messages": [{"role": "user", "content": "Reply OK"}],
    }
    # 由这里控制轮询间隔，沙箱网关每次探测只转发一次。
    headers = {"X-OpenClaw-Health-Probe": "1"}
    if api in ("anthropic", "anthropic-messages"):
        path, field = "messages", "content"
        headers["anthropic-version"] = "2023-06-01"
        if config.api_key and not bearer:
            headers["x-api-key"] = config.api_key
    elif api == "openai-responses":
        path, field = "responses", "output"
        body = {"model": config.model, "input": "Reply OK", "max_output_tokens": 16}
    elif api in ("openai", "openai-completions"):
        path, field = "chat/completions", "choices"
    else:
        raise ValueError(f"不支持的模型 API 协议: {api}")
    if config.api_key and "x-api-key" not in headers:
        headers["Authorization"] = f"Bearer {config.api_key}"

    logger.warning("模型 API 调用失败，开始轮询恢复，模型=%s", config.model)
    started_at = time.monotonic()
    polls = 0
    async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_SECONDS, trust_env=False) as client:
        while (remaining := deadline - time.monotonic()) > 0:
            await asyncio.sleep(min(POLL_INTERVAL_SECONDS, remaining))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            polls += 1
            try:
                response = await asyncio.wait_for(
                    client.post(f"{base}/v1/{path}", headers=headers, json=body),
                    timeout=min(PROBE_TIMEOUT_SECONDS, remaining),
                )
                data = response.json() if response.is_success else None
            except (httpx.RequestError, asyncio.TimeoutError, ValueError):
                continue
            if _has_model_output(data, field) and time.monotonic() < deadline:
                logger.info(
                    "模型 API 恢复，模型=%s，轮询 %d 次，等待 %.1f 秒，HTTP %d",
                    config.model, polls, time.monotonic() - started_at, response.status_code,
                )
                return True
    logger.warning(
        "模型 API 等待超时，模型=%s，轮询 %d 次，等待 %.1f 秒",
        config.model, polls, time.monotonic() - started_at,
    )
    return False
