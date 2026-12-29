import os
import json
import httpx
import asyncio
import logging
import sys
import traceback
import socket
from contextlib import ExitStack
from pathlib import Path
from runpy import run_path
from uuid import uuid4
from urllib.parse import urlsplit

from datetime import datetime
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from typing import Any, Dict, List, Optional, AsyncIterator
from fastapi.responses import JSONResponse, StreamingResponse, Response

from print_stats_summary import TRAJECTORY_DIR, cache_tokens_from_usage, statistic_tokens

# 控制台和重定向输出统一使用 UTF-8，兼容 Linux 和 Windows。
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")

load_dotenv(override=True)

# 同一网关中的所有任务共用，启动时可通过 --sandbox-id 指定。
SANDBOX_ID = uuid4().hex

# 全局默认：是否屏蔽 Task 工具里的 "- Explore:" 行
BAN_EXPLORE = os.getenv("BAN_EXPLORE", "false").lower() == "true"
BAN_STREAM = os.getenv("BAN_STREAM", "false").lower() == "true"
EXPOSE_THINKING = os.getenv("EXPOSE_THINKING", "true").lower() == "true"
TRUST_ENV = os.getenv("TRUST_ENV", "true").lower() == "true"

# 网络故障最多尝试 3 次（含首次），健康探测只转发一次。启用拒采后总请求数仍有上限。
MAX_RETRIES = 3
MAX_TOTAL_ATTEMPTS = 20


def _load_reject_rule():
    """优先加载指定规则，默认规则不存在时关闭拒采。"""
    configured = os.getenv("REJECT_RULE_PATH", "").strip()
    # Hive 下发的路径相对任务代码根目录，默认规则与 app.py 同目录。
    root = Path(__file__).resolve().parent.parent
    path = root / configured if configured else Path(__file__).with_name("reject_rule.py")
    if Path(configured).anchor or path.suffix != ".py" or not path.resolve().is_relative_to(root):
        raise ValueError("REJECT_RULE_PATH 必须是任务代码目录内的 .py 相对路径")
    if not path.is_file():
        if not configured:
            return None
        raise FileNotFoundError(f"REJECT_RULE_PATH 指定的文件不存在：{configured}")

    check = run_path(str(path)).get("check")
    if not callable(check):
        raise ValueError(f"拒采脚本缺少 check 函数：{path}")
    return check


CHECK = _load_reject_rule()
MAX_RESAMPLES = 3
if CHECK is not None:
    # 首次采样不占重采次数，所有尝试仍受总次数限制。
    MAX_RESAMPLES = min(MAX_TOTAL_ATTEMPTS - 1, max(0, int(os.getenv("REJECT_MAX_RESAMPLES", MAX_RESAMPLES))))

app = FastAPI(title="Anthropic+OpenAI Proxy (FastAPI)")


async def get_x_auth_token(request) -> str:
    for key in ('authorization', 'x-api-key'):
        ack = request.headers.get(key, '').strip()
        scheme, _, token = ack.partition(' ')
        if scheme.lower() == 'bearer':
            ack = token.strip()
        elif key != 'x-api-key':
            continue
        if ack:
            return ack
    return ''


def _resolve_model_name(raw_model: Any) -> str:
    """
    统一处理 model 名：
    - "byenv" 或空值 -> 从环境变量 MODEL_ID 读取
    - 其他值 -> 原样返回
    """
    if raw_model == "byenv" or not raw_model:
        return os.environ.get("MODEL_ID") or "unknown"
    return raw_model


def _strip_task_explore_line(
        tools: Optional[List[Dict[str, Any]]],
        ban_explore: Optional[bool] = None,
) -> Optional[List[Dict[str, Any]]]:
    """
    根据 ban_explore 决定是否从 Task 工具描述中移除 "- Explore:" 行。
    - ban_explore 为 None 时，采用全局 BAN_EXPLORE 开关。
    """

    def _remove_explore_from_desc(desc: Any) -> Optional[str]:
        if not isinstance(desc, str):
            return None
        lines = desc.splitlines()
        filtered_lines = []
        changed = False
        for line in lines:
            if line.lstrip().startswith("- Explore:") or line.lstrip().startswith("- **Explore**:"):
                changed = True
                continue
            filtered_lines.append(line)
        return "\n".join(filtered_lines) if changed else None

    if ban_explore is None:
        ban_explore = BAN_EXPLORE

    if not ban_explore or not tools:
        return tools

    cleaned: List[Any] = []
    for t in tools:
        if not isinstance(t, dict):
            cleaned.append(t)
            continue
        # Anthropic tools: {name, description, input_schema}
        if t.get("name") == "Task":
            new_desc = _remove_explore_from_desc(t.get("description"))
            if new_desc is not None:
                cleaned.append({**t, "description": new_desc})
            else:
                cleaned.append(t)
            continue

        # OpenAI tools: {type:"function", function:{name, description, parameters}}
        if t.get("type") == "function":
            func = t.get("function")
            if isinstance(func, dict) and func.get("name") == "Task":
                new_desc = _remove_explore_from_desc(func.get("description"))
                if new_desc is not None:
                    cleaned.append({**t, "function": {**func, "description": new_desc}})
                else:
                    cleaned.append(t)
                continue

        cleaned.append(t)

    return cleaned


def _apply_session_tag(body: dict) -> str:
    """给本次请求打沙箱级统一 session 标识，返回该标识。

    这是**沙箱内部网关**：整个沙箱（一个网关进程 = 一个沙箱）的所有请求都要带
    同一个唯一 session id，且启动后固定不变（由 --sandbox-id 决定，缺省随机一次）。

    语义是**覆盖**：客户端自己带的 metadata.session_id 会被替换成本沙箱的值，
    因此分析侧会把该沙箱的全部请求归到同一条会话。被覆盖掉的原值不丢——
    改名存到 metadata.client_session_id，保留客户端原始的会话标识供事后追溯。

    写进 body.metadata 而不是只写 header：下游（new-api）只把 body 的 metadata
    落到日志里，只打 header 不保证可见。
    """
    meta = body.get("metadata")
    if not isinstance(meta, dict):
        meta = {}
        body["metadata"] = meta
    origin = meta.get("session_id")
    if isinstance(origin, str) and origin.strip() and origin != SANDBOX_ID:
        # setdefault：客户端若已显式给了 client_session_id，不覆盖它
        meta.setdefault("client_session_id", origin.strip())
    meta["session_id"] = SANDBOX_ID
    return SANDBOX_ID


def build_upstream_headers(x_auth_token: str, model_id: str, req: Request) -> Dict[str, str]:
    """
    你网关/后端需要的 headers 全放这。
    如果你还需要额外的（比如 X-ID / X-APPKEY），也在这里加。
    """
    ack = os.getenv('UPSTREAM_API_KEY') or x_auth_token
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {ack}",
        "x-api-key": ack,
        "Model-Id": os.environ.get("MODEL_ID") or model_id,
        "X-Sandbox-Id": SANDBOX_ID,
        # 沙箱级会话标识：固定注入（不再透传客户端的值），与 body.metadata.session_id
        # 保持一致，便于下游从任意一路读取。早先这里只透传客户端已有值、缺了不补，
        # 导致大量请求没有会话标识 —— 见 _apply_session_tag。
        "session-id": SANDBOX_ID,
        "x-session-id": SANDBOX_ID,
    }


def _ssl_verify() -> bool:
    return os.getenv("SSL_VERIFY", "true").lower() != "false"


def _non_stream_limits(req: Request) -> tuple[int, float]:
    """返回上游尝试次数和超时秒数。健康探测由客户端定时发起，网关不再重试。"""
    if req.headers.get("X-OpenClaw-Health-Probe") == "1":
        return 1, 20.0
    return MAX_RETRIES, 500.0


def _attempts(req: Request, max_attempts: int = MAX_RETRIES):
    """每丢弃一个候选，补一次采样机会，不消耗网络重试次数。"""
    for attempt in range(MAX_TOTAL_ATTEMPTS):
        limit = min(MAX_TOTAL_ATTEMPTS, max_attempts + getattr(req.state, "reject_count", 0))
        if attempt >= limit:
            break
        yield attempt, attempt + 1 < limit


async def _stream_response(stream) -> Response:
    # StreamingResponse 会先发 HTTP 200。先取首块，才能把上游错误按原状态码返回。
    first = await anext(stream, b"")
    if isinstance(first, Response):
        await anext(stream, None)  # 让上游连接和统计逻辑正常收尾
        return first

    async def chunks():
        try:
            yield first
            async for chunk in stream:
                yield chunk
        finally:
            await stream.aclose()

    return StreamingResponse(chunks(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# -----------------------------
# Rate limit helpers
# -----------------------------
# 所有需要视为「限流且可重试」的上游状态码，统一维护在这里，便于后续扩展（如再加入 503 等）
RATE_LIMIT_STATUS_CODES = {406, 429}


def is_rate_limit_status(status_code: int) -> bool:
    """
    判断上游响应码是否属于「限流/可重试」错误。
    所有调用处统一依赖本函数，而不是直接写死 (406, 429)。
    """
    return status_code in RATE_LIMIT_STATUS_CODES


# -----------------------------
# Endpoints
# -----------------------------
@app.get("/hi")
async def health():
    return {"LLM_PROXY": "hello !!!"}


# ---------- Anthropic Messages ----------
def _dump_json(path: str, obj):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
    with open(path, "ab") as f:
        offset = f.tell()
        f.write(line)
    return offset, len(line)


def _resp_to_obj(r):  # httpx.Response -> dict
    base = {"status_code": r.status_code, "headers": dict(r.headers)}
    try:
        base["json"] = r.json()
    except Exception:
        base["text"] = r.text
    return base


def _sse_data(raw):
    """按完整 SSE 事件合并多行 data，忽略心跳和末尾半条事件。"""
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    for event in text.split("\n\n")[:-1]:
        yield "\n".join(line[5:].removeprefix(" ") for line in event.split("\n")
                        if line == "data" or line.startswith("data:"))


def _token_usage(chunks):
    """读取 JSON 或 SSE 中的累计用量，不能把流中的多个快照相加。"""
    usage = {}
    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        # Anthropic 的起始事件携带输入用量，后续事件更新输出；Responses 嵌套在 response。
        for obj in (chunk, chunk.get("message"), chunk.get("response")):
            if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
                usage.update({k: v for k, v in obj["usage"].items() if isinstance(v, (int, dict))})
    tok_in = usage.get("input_tokens", usage.get("prompt_tokens"))
    if tok_in is not None:
        tok_in += (usage.get("cache_creation_input_tokens") or 0) + (usage.get("cache_read_input_tokens") or 0)
    return tok_in, usage.get("output_tokens", usage.get("completion_tokens")), *cache_tokens_from_usage(usage)


class RejectionError(Exception):
    """规则脚本出错时报告本步失败，避免被当作网络异常重试。"""

    def payload(self):
        return {"type": "error", "error": {"type": "rejection_sampling_error", "message": str(self)}}

    def response(self, req, protocol, model, attempts):
        _append_index(req, protocol, model, {"status_code": 422, "json": self.payload()},
                      success=False, total_attempts=attempts, error_message=self)
        return JSONResponse(self.payload(), status_code=422)


async def _reject(req: Request, r: httpx.Response, attempts: int) -> bool:
    """在响应对下游可见之前检查候选。返回 True 时沿用原请求重试当前步骤。"""
    if r.status_code != 200 or req.headers.get("X-OpenClaw-Health-Probe") == "1":
        return False
    # httpx 缓存已读的响应，放行后原来的 aiter_bytes() 仍可读取。规则拿到独立请求副本。
    raw = await r.aread()
    state = req.state
    # 上游错误或未完成的流走原转发路径，不能被拒采规则覆盖。
    stream = state.body.get("stream")
    end = {"/v1/messages": "message_stop", "/v1/responses": "response.completed"}.get(req.url.path, "[DONE]")
    done = not stream
    chunks = []
    for data in _sse_data(raw) if stream else (raw,):
        if not data:
            continue
        if data == "[DONE]":
            done = done or end == "[DONE]"
            continue
        try:
            chunk = json.loads(data)
        except ValueError:
            return False
        if (not isinstance(chunk, dict) or chunk.get("error")
                or chunk.get("type") in ("error", "response.failed", "response.incomplete")
                or chunk.get("status") in ("failed", "incomplete", "cancelled")):
            return False
        done = done or chunk.get("type") == end
        chunks.append(chunk)
    if not done or not chunks:
        return False

    rule_error = None
    try:
        rejected = await asyncio.to_thread(CHECK, json.loads(r.request.content), raw)
        if not isinstance(rejected, bool):
            raise TypeError("check 必须返回 bool")
    except Exception as exc:
        logging.exception("拒采脚本执行失败")
        rule_error = exc  # 此次响应也已消耗 Token，记账后再报告错误。
    else:
        if not rejected:
            return False
        # 重采次数或总尝试次数用完时，直接交付本轮，后续步骤独立计数。
        # 最后一轮由正常响应路径记账，不能再把它的 Token 计入拒采。
        if getattr(state, "reject_count", 0) >= MAX_RESAMPLES or attempts >= MAX_TOTAL_ATTEMPTS:
            state.reject_fallback = True
            logging.info("请求 %s 已达重采或总尝试上限，返回本轮结果", state.request_id)
            return False

    tok_in, tok_out, cache_read, cache_write = _token_usage(chunks)
    # 按请求累计，避免并发会话之间串账。
    if tok_in is None or tok_out is None:
        state.usage_missing = getattr(state, "usage_missing", 0) + 1
    if rule_error is not None:
        state.failed_usage = dict(tok_in=tok_in or 0, tok_out=tok_out or 0,
                                  tok_cache_read=cache_read, tok_cache_write=cache_write)
        raise RejectionError("拒采脚本执行失败") from rule_error

    state.reject_count = getattr(state, "reject_count", 0) + 1
    state.reject_tok_in = getattr(state, "reject_tok_in", 0) + (tok_in or 0)
    state.reject_tok_out = getattr(state, "reject_tok_out", 0) + (tok_out or 0)
    state.reject_cache_read = getattr(state, "reject_cache_read", 0) + cache_read
    state.reject_cache_write = getattr(state, "reject_cache_write", 0) + cache_write
    logging.info("请求 %s 第 %d 次拒采", state.request_id, state.reject_count)
    return True


def _append_index(req: Request, protocol: str, model: str, response: dict,
                  tok_in: int = 0, tok_out: int = 0, tok_cache_read: int = 0, tok_cache_write: int = 0, success: bool = True,
                  total_attempts: int = 1, error_message: Any = None,
                  stream_done: Optional[bool] = None):
    """将本次请求、响应写入小时 JSONL，并追加字节位置索引。"""
    state = req.state
    ts = state.started.strftime("%Y%m%d%H%M%S%f")[:-3]
    status = response.get("status_code")
    # 只对流式请求按结束标记和关闭异常分类，明确的 HTTP/SSE 错误仍优先判失败。
    stream_status = None
    if stream_done is not None:
        cancelled = isinstance(error_message, (asyncio.CancelledError, GeneratorExit))
        # 已收到完整结束标记，上游随后异常关闭 HTTP 连接，仍计为成功。
        if (stream_done and status == 200 and isinstance(error_message, httpx.RemoteProtocolError)
                and "incomplete chunked read" in str(error_message)):
            stream_status = "SUCCESS_UPSTREAM_CLOSED"
        elif (status or 0) < 400 and (error_message is None or cancelled):
            if stream_done:
                stream_status = "SUCCESS_CLIENT_CLOSED" if cancelled else "SUCCESS"
            else:
                stream_status = "STREAM_CANCELLED" if cancelled else "INCOMPLETE_STREAM"
        success = success and stream_status in ("SUCCESS", "SUCCESS_CLIENT_CLOSED", "SUCCESS_UPSTREAM_CLOSED")
    trace = {
        "ts": ts, "id": state.request_id,
        "sandbox_id": SANDBOX_ID,
        "session_id": SANDBOX_ID,
        "provider": state.provider, "protocol": protocol,
        "method": req.method, "path": req.url.path + ("?" + req.url.query if req.url.query else ""),
        "headers": dict(req.headers), "req": state.body, "res": response,
    }
    index = {
        "ts": ts, "id": state.request_id,
        "sandbox_id": SANDBOX_ID,
        "session_id": SANDBOX_ID,
        "provider": state.provider, "model": model, "tok_in": tok_in, "tok_out": tok_out,
        "tok_cache_read": tok_cache_read, "tok_cache_write": tok_cache_write,
        "status_code": status, "success": success,
        "file": f"data/{ts[:10]}.jsonl", "total_attempts": total_attempts,
    }
    if CHECK is not None:
        if getattr(state, "reject_fallback", False):
            index["reject_fallback"] = True
        if hasattr(state, "failed_usage"):
            index.update(state.failed_usage)
        if getattr(state, "reject_count", 0):
            # 一个请求只写一条索引。失败时也保留已丢弃候选的用量，避免虚增成功次数。
            index.update(reject_count=state.reject_count, reject_tok_in=state.reject_tok_in,
                         reject_tok_out=state.reject_tok_out)
            index["tok_in"] += state.reject_tok_in
            index["tok_out"] += state.reject_tok_out
            index["tok_cache_read"] += state.reject_cache_read
            index["tok_cache_write"] += state.reject_cache_write

        # 原逻辑将缺失的用量记为 0。只有出现零值时才需要检查上游是否真的报了 0。
        missing = getattr(state, "usage_missing", 0)
        if status == 200 and (not tok_in or not tok_out):
            chunks = response.get("chunks", [response.get("json")])
            if None in _token_usage(chunks):
                missing += 1
        if missing:
            index["usage_missing"] = missing
    if stream_status:
        index["stream_status"] = stream_status
    if not success:
        index["error_message"] = str(error_message) if error_message is not None else stream_status
        trace["error_message"] = index["error_message"]
        if isinstance(error_message, BaseException):
            index["error_type"] = type(error_message).__name__
            trace["exception"] = traceback.format_exception(error_message)
    index["offset"], index["length"] = _dump_json(TRAJECTORY_DIR / index["file"], trace)
    _dump_json(TRAJECTORY_DIR / "index.jsonl", index)


@app.post("/v1/messages")
async def anthropic_messages(req: Request):
    """anthropic透传"""
    body = await req.json()
    # 沙箱级会话标识：整条链路（body.metadata + 上游请求头）统一用同一个 id
    _apply_session_tag(body)
    stream = bool(body.get("stream", False))
    body_model = body.get("model")
    ban_explore = BAN_EXPLORE

    model_from_body: Optional[str] = body_model if isinstance(body_model, str) else None
    suffix = "--ban_explore"
    if model_from_body and model_from_body.endswith(suffix):
        # 任何带 "--ban_explore" 后缀的模型名，都强制开启屏蔽 Explore
        ban_explore = True
        base_model = model_from_body[: -len(suffix)]
        model = _resolve_model_name(base_model or "byenv")
    else:
        model = _resolve_model_name(body_model)
    req.state.request_id = uuid4().hex
    req.state.started = datetime.now()
    req.state.body = dict(body)
    host, port = req.scope["server"][:2]
    listeners = req.app.state.listeners
    req.state.provider, target = listeners.get((host, port)) or listeners[("0.0.0.0", port)]
    upstream_url = target + req.url.path + ("?" + req.url.query if req.url.query else "")
    verify = _ssl_verify()

    x_auth_token = await get_x_auth_token(req)
    upstream_headers = build_upstream_headers(x_auth_token, model, req)
    body["model"] = upstream_headers['Model-Id']

    # 根据当前请求是否开启 ban_explore 来处理 Task 工具描述
    tools = _strip_task_explore_line(body.get("tools"), ban_explore=ban_explore)
    if tools is not None:
        body["tools"] = tools
    elif "tools" in body:
        body.pop("tools", None)

    # ---- non-stream ----
    if not stream:
        max_attempts, timeout = _non_stream_limits(req)
        r = None
        last_exception = None
        success = False
        upstream_attempts = 0
        try:
            async with httpx.AsyncClient(
                    verify=verify,
                    timeout=httpx.Timeout(timeout),
                    trust_env=TRUST_ENV,
            ) as client:
                for attempt, can_retry in _attempts(req, max_attempts):
                    upstream_attempts += 1
                    try:
                        r = await client.post(upstream_url, headers=upstream_headers, json=body)
                        last_exception = None
                        if r.status_code == 200:
                            if CHECK is not None and await _reject(req, r, upstream_attempts):
                                # 清空已拒绝的 200 响应，避免后续请求失败时被兜底分支返回。
                                r = None
                                continue
                            success = True
                            break
                        logging.warning(f"Attempt {attempt} non-200 (anthropic non-stream): {r.status_code} {r.text[:200]}")
                    except RejectionError as exc:
                        return exc.response(req, "anthropic", model, upstream_attempts)
                    except Exception as e:
                        last_exception = e
                        logging.warning(f"Attempt {attempt} upstream error (anthropic non-stream): {e}")

                    if can_retry:
                        await asyncio.sleep(0.5)
                        x_auth_token = await get_x_auth_token(req)
                        upstream_headers = build_upstream_headers(x_auth_token, model, req)
        except Exception as e:
            last_exception = e
            logging.error(f"Failed to create httpx client (anthropic non-stream): {e}")

        if not success:
            if r is not None:
                _append_index(req, "anthropic", model, _resp_to_obj(r), 0, 0, success=False, total_attempts=upstream_attempts, error_message=last_exception if last_exception is not None else r.text)
                return Response(
                    content=r.content,
                    status_code=r.status_code,
                    media_type=r.headers.get("content-type", "application/json"),
                )
            else:
                error_msg = str(last_exception) if last_exception else "unknown"
                _append_index(req, "anthropic", model, {"error": "max_retries_exceeded", "detail": error_msg}, 0, 0, success=False, total_attempts=upstream_attempts, error_message=last_exception)
                return JSONResponse(
                    status_code=502,
                    content={"type": "error", "error": {"type": "max_retries_exceeded", "message": f"上游多次失败({max_attempts}次): {error_msg}"}},
                )

        tok_in, tok_out = 0, 0
        usage = {}
        try:
            resp_json = r.json()
            usage = resp_json.get("usage") or {}
            tok_in = (usage.get("input_tokens") or 0) + (usage.get("cache_creation_input_tokens") or 0) + (usage.get("cache_read_input_tokens") or 0)
            tok_out = usage.get("output_tokens") or 0
        except Exception:
            pass
        _append_index(req, "anthropic", model, _resp_to_obj(r), tok_in, tok_out,
                      usage.get("cache_read_input_tokens") or 0, usage.get("cache_creation_input_tokens") or 0,
                      success=True, total_attempts=upstream_attempts)
        return Response(
            content=r.content,
            status_code=r.status_code,
            media_type=r.headers.get("content-type", "application/json"),
        )

    # ---- stream SSE (pure pass-through) ----
    async def anthropic_sse_passthrough() -> AsyncIterator[bytes | Response]:
        up_chunks: List[Any] = []
        log_buf = bytearray()
        connection_established = False
        upstream_status = None
        log_error = None
        upstream_attempts = 0
        last_exception = None
        retry_headers = upstream_headers
        retry_token = x_auth_token

        try:
            async with httpx.AsyncClient(
                    verify=verify,
                    timeout=httpx.Timeout(500.0),
                    trust_env=TRUST_ENV,
            ) as client:
                for attempt, can_retry in _attempts(req):
                    upstream_attempts += 1
                    upstream_status = None
                    log_error = None
                    log_buf = bytearray()
                    try:
                        async with client.stream("POST", upstream_url, headers=retry_headers, json=body) as r:
                            # 写入流事件或向客户端发送首块之前决定是否重采。
                            if CHECK is not None and await _reject(req, r, upstream_attempts):
                                continue
                            upstream_status = r.status_code
                            up_chunks.append({
                                "type": "anthropic_passthrough_sse_meta",
                                "status_code": r.status_code,
                                "headers": dict(r.headers),
                            })

                            if r.status_code >= 400:
                                err = await r.aread()
                                log_error = err.decode("utf-8", errors="replace")
                                up_chunks.append({"type": "error_body", "body": log_error})
                                if is_rate_limit_status(r.status_code) and can_retry:
                                    logging.warning(f"Attempt {attempt} rate limit (anthropic stream): {r.status_code}")
                                    await asyncio.sleep(0.5)
                                    retry_token = await get_x_auth_token(req)
                                    retry_headers = build_upstream_headers(retry_token, model, req)
                                    continue
                                yield Response(err, status_code=r.status_code, media_type=r.headers.get("content-type"))
                                return

                            connection_established = True
                            raw_buf = bytearray()
                            committed = False
                            line_buf = ""

                            async for raw in r.aiter_bytes():
                                log_buf.extend(raw)
                                if committed:
                                    yield raw
                                else:
                                    raw_buf.extend(raw)
                                    line_buf += raw.decode("utf-8", errors="replace")
                                    while "\n" in line_buf:
                                        line, line_buf = line_buf.split("\n", 1)
                                        if line.startswith("data:"):
                                            data_part = line[5:].strip()
                                            if data_part and data_part != "[DONE]":
                                                try:
                                                    if json.loads(data_part).get("type") == "message_start":
                                                        committed = True
                                                        yield bytes(raw_buf)
                                                        raw_buf = bytearray()
                                                        break
                                                except json.JSONDecodeError:
                                                    pass

                            if not committed:
                                if can_retry:
                                    logging.warning(f"Attempt {attempt} no message_start in SSE (anthropic stream), retrying")
                                    connection_established = False
                                    up_chunks.clear()
                                    await asyncio.sleep(0.5)
                                    retry_token = await get_x_auth_token(req)
                                    retry_headers = build_upstream_headers(retry_token, model, req)
                                    continue
                                else:
                                    connection_established = True
                                    yield bytes(raw_buf)

                            return

                    except RejectionError as exc:
                        # 规则在首块发出前执行，沿用网关的 HTTP 错误返回路径。
                        upstream_status, log_error = 422, str(exc)
                        yield JSONResponse(exc.payload(), status_code=422)
                        return
                    except Exception as e:
                        log_error = e
                        if connection_established:
                            logging.warning(f"Stream interrupted (anthropic stream): {e}")
                            return
                        last_exception = e
                        logging.warning(f"Attempt {attempt} upstream error (anthropic stream): {e}")
                        if can_retry:
                            await asyncio.sleep(0.5)
                            retry_token = await get_x_auth_token(req)
                            retry_headers = build_upstream_headers(retry_token, model, req)

                logging.error(f"All retries exhausted (anthropic stream): {last_exception}")
                yield JSONResponse({"error": {"type": "max_retries_exceeded", "message": str(last_exception)}}, status_code=502)

        except Exception as e:
            logging.error(f"Failed to create httpx client (anthropic stream): {e}")
            log_error = e
            yield JSONResponse({"error": {"type": "connection_error", "message": str(e)}}, status_code=502)
        finally:
            log_error = sys.exc_info()[1] or log_error

            for data_part in _sse_data(log_buf):
                if data_part and data_part != "[DONE]":
                    try:
                        chunk = json.loads(data_part)
                        up_chunks.append(chunk)
                        if isinstance(chunk, dict) and chunk.get("type") == "error":
                            log_error = data_part
                    except json.JSONDecodeError:
                        log_error = data_part

            # 同次遍历读取上游 usage 和 Anthropic 的 message_stop，不估算 Token。
            stream_done = False
            _tok_in, _tok_out, _cache_read, _cache_write = 0, 0, 0, 0
            for _c in up_chunks:
                if isinstance(_c, dict):
                    stream_done = stream_done or _c.get("type") == "message_stop"
                    _u = _c.get("message", {}).get("usage") or _c.get("usage") or {}
                    if _u:
                        _tok_in = ((_u.get("input_tokens") or 0) + (_u.get("cache_creation_input_tokens") or 0) + (_u.get("cache_read_input_tokens") or 0)) or _tok_in
                        _tok_out = _u.get("output_tokens") or _tok_out
                        _cache_read = _u.get("cache_read_input_tokens") or _cache_read
                        _cache_write = _u.get("cache_creation_input_tokens") or _cache_write

            # 按协议结束标记区分正常关闭和中途取消，仅失败时记录异常。
            _append_index(req, "anthropic", model, {
                "type": "anthropic_passthrough_sse_capture", "chunks": up_chunks,
                "headers": {"content-type": "text/event-stream"},
                "status_code": upstream_status,
            }, _tok_in, _tok_out, _cache_read, _cache_write, success=connection_established,
                total_attempts=upstream_attempts, error_message=log_error, stream_done=stream_done)

    return await _stream_response(anthropic_sse_passthrough())


# ---------- OpenAI Chat Completions ----------
@app.post("/v1/responses")
@app.post("/v1/chat/completions")
@app.post("/chat/completions")
async def openai_chat_completions(req: Request):
    """
    OpenAI-compatible endpoint:
      - non-stream: upstream JSON pass-through
      - stream: upstream OpenAI SSE pass-through
    """
    body = await req.json()
    # 沙箱级会话标识：整条链路（body.metadata + 上游请求头）统一用同一个 id
    _apply_session_tag(body)
    stream = bool(body.get("stream", False))
    body_model = body.get("model")
    ban_explore = BAN_EXPLORE

    model_from_body: Optional[str] = body_model if isinstance(body_model, str) else None
    suffix = "--ban_explore"
    if model_from_body and model_from_body.endswith(suffix):
        # 任何带 "--ban_explore" 后缀的模型名，都强制开启屏蔽 Explore
        ban_explore = True
        base_model = model_from_body[: -len(suffix)]
        model = _resolve_model_name(base_model or "byenv")
    else:
        model = _resolve_model_name(body_model)

    req.state.request_id = uuid4().hex
    req.state.started = datetime.now()
    req.state.body = dict(body)
    host, port = req.scope["server"][:2]
    listeners = req.app.state.listeners
    req.state.provider, target = listeners.get((host, port)) or listeners[("0.0.0.0", port)]
    upstream_url = target + req.url.path + ("?" + req.url.query if req.url.query else "")
    verify = _ssl_verify()

    x_auth_token = await get_x_auth_token(req)
    upstream_headers = build_upstream_headers(x_auth_token, model, req)
    body["model"] = upstream_headers['Model-Id']
    # 根据当前请求是否开启 ban_explore 来处理 Task 工具描述
    tools = _strip_task_explore_line(body.get("tools"), ban_explore=ban_explore)
    if tools is not None:
        body["tools"] = tools
    elif "tools" in body:
        body.pop("tools", None)

    # ---- non-stream ----
    if not stream:
        max_attempts, timeout = _non_stream_limits(req)
        r = None
        last_exception = None
        success = False
        upstream_attempts = 0
        try:
            async with httpx.AsyncClient(
                    verify=verify,
                    timeout=httpx.Timeout(timeout),
                    trust_env=TRUST_ENV,
            ) as client:
                for attempt, can_retry in _attempts(req, max_attempts):
                    upstream_attempts += 1
                    try:
                        r = await client.post(upstream_url, headers=upstream_headers, json=body)
                        last_exception = None
                        if r.status_code == 200:
                            if CHECK is not None and await _reject(req, r, upstream_attempts):
                                # 清空已拒绝的 200 响应，避免后续请求失败时被兜底分支返回。
                                r = None
                                continue
                            success = True
                            break
                        logging.warning(f"Attempt {attempt} non-200 (openai non-stream): {r.status_code} {r.text[:200]}")
                    except RejectionError as exc:
                        return exc.response(req, "openai", model, upstream_attempts)
                    except Exception as e:
                        last_exception = e
                        logging.warning(f"Attempt {attempt} upstream error (openai non-stream): {e}")

                    if can_retry:
                        await asyncio.sleep(0.5)
                        x_auth_token = await get_x_auth_token(req)
                        upstream_headers = build_upstream_headers(x_auth_token, model, req)
        except Exception as e:
            last_exception = e
            logging.error(f"Failed to create httpx client (openai non-stream): {e}")

        if not success:
            if r is not None:
                _append_index(req, "openai", model, _resp_to_obj(r), 0, 0, success=False, total_attempts=upstream_attempts, error_message=last_exception if last_exception is not None else r.text)
                return Response(
                    content=r.content,
                    status_code=r.status_code,
                    media_type=r.headers.get("content-type", "application/json"),
                )
            else:
                error_msg = str(last_exception) if last_exception else "unknown"
                _append_index(req, "openai", model, {"error": "max_retries_exceeded", "detail": error_msg}, 0, 0, success=False, total_attempts=upstream_attempts, error_message=last_exception)
                return JSONResponse(
                    status_code=502,
                    content={"error": {"message": f"\u4e0a\u6e38\u591a\u6b21\u5931\u8d25({max_attempts}\u6b21): {error_msg}", "type": "max_retries_exceeded"}},
                )

        tok_in, tok_out = 0, 0
        usage = {}
        try:
            resp_json = r.json()
            usage = resp_json.get("usage") or {}
            tok_in = usage.get("input_tokens") or usage.get("prompt_tokens") or 0
            tok_out = usage.get("output_tokens") or usage.get("completion_tokens") or 0
        except Exception:
            pass
        details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}
        _append_index(req, "openai", model, _resp_to_obj(r), tok_in, tok_out,
                      usage.get("cache_read_input_tokens") or details.get("cached_tokens") or 0,
                      usage.get("cache_creation_input_tokens") or 0,
                      success=r.status_code < 400, total_attempts=upstream_attempts)
        return Response(
            content=r.content,
            status_code=r.status_code,
            media_type=r.headers.get("content-type", "application/json"),
        )

    # Chat 的用量通常在最后一个独立事件中，Responses 和 Anthropic 不接受该参数。
    if CHECK is not None and not req.url.path.endswith("/responses"):
        body["stream_options"] = {"include_usage": True, **(body.get("stream_options") or {})}

    # ---- stream SSE (OpenAI SSE pass-through) ----
    async def sse_passthrough() -> AsyncIterator[bytes | Response]:
        up_chunks: List[Any] = []
        log_buf = bytearray()
        is_responses = req.url.path.endswith("/responses")
        connection_established = False
        upstream_status = None
        log_error = None
        upstream_attempts = 0
        last_exception = None
        retry_headers = upstream_headers
        retry_token = x_auth_token

        try:
            async with httpx.AsyncClient(
                    verify=verify,
                    timeout=httpx.Timeout(500.0),
                    trust_env=TRUST_ENV,
            ) as client:
                for attempt, can_retry in _attempts(req):
                    upstream_attempts += 1
                    upstream_status = None
                    log_error = None
                    log_buf = bytearray()
                    try:
                        async with client.stream("POST", upstream_url, headers=retry_headers, json=body) as r:
                            # 写入流事件或向客户端发送首块之前决定是否重采。
                            if CHECK is not None and await _reject(req, r, upstream_attempts):
                                continue
                            upstream_status = r.status_code
                            up_chunks.append({
                                "type": "openai_passthrough_sse_meta",
                                "status_code": r.status_code,
                                "headers": dict(r.headers),
                            })

                            if r.status_code >= 400:
                                err = await r.aread()
                                log_error = err.decode("utf-8", errors="replace")
                                up_chunks.append({"type": "error_body", "body": log_error})
                                if is_rate_limit_status(r.status_code) and can_retry:
                                    logging.warning(f"Attempt {attempt} rate limit (openai stream): {r.status_code}")
                                    await asyncio.sleep(0.5)
                                    retry_token = await get_x_auth_token(req)
                                    retry_headers = build_upstream_headers(retry_token, model, req)
                                    continue
                                yield Response(err, status_code=r.status_code, media_type=r.headers.get("content-type"))
                                return

                            connection_established = True
                            async for raw in r.aiter_bytes():
                                log_buf.extend(raw)
                                yield raw

                            return

                    except RejectionError as exc:
                        # 规则在首块发出前执行，沿用网关的 HTTP 错误返回路径。
                        upstream_status, log_error = 422, str(exc)
                        yield JSONResponse(exc.payload(), status_code=422)
                        return
                    except Exception as e:
                        log_error = e
                        if connection_established:
                            logging.warning(f"Stream interrupted (openai stream): {e}")
                            return
                        last_exception = e
                        logging.warning(f"Attempt {attempt} upstream error (openai stream): {e}")
                        if can_retry:
                            await asyncio.sleep(0.5)
                            retry_token = await get_x_auth_token(req)
                            retry_headers = build_upstream_headers(retry_token, model, req)

                # All retries exhausted
                logging.error(f"All retries exhausted (openai stream): {last_exception}")
                yield JSONResponse({"error": {"type": "max_retries_exceeded", "message": str(last_exception)}}, status_code=502)

        except Exception as e:
            logging.error(f"Failed to create httpx client (openai stream): {e}")
            log_error = e
            yield JSONResponse({"error": {"type": "connection_error", "message": str(e)}}, status_code=502)
        finally:
            log_error = sys.exc_info()[1] or log_error

            stream_done = False
            for data_part in _sse_data(log_buf):
                if data_part == "[DONE]":
                    if not is_responses:
                        stream_done = True
                elif data_part:
                    try:
                        chunk = json.loads(data_part)
                        up_chunks.append(chunk)
                        if isinstance(chunk, dict):
                            if is_responses and chunk.get("type") == "response.completed":
                                stream_done = True
                            if chunk.get("error") or chunk.get("type") in ("error", "response.failed", "response.incomplete"):
                                log_error = data_part
                    except json.JSONDecodeError:
                        log_error = data_part

            # 只读取上游已返回的 usage；客户端关闭时也保留已收到的 Token 用量。
            _tok_in, _tok_out, _cache_read, _cache_write = 0, 0, 0, 0
            for _c in up_chunks:
                if isinstance(_c, dict):
                    _u = _c.get("usage") or (_c.get("response") or {}).get("usage") or {}
                    if _u:
                        _tok_in = _tok_in or (_u.get("input_tokens") or _u.get("prompt_tokens") or 0)
                        _tok_out = _tok_out or (_u.get("output_tokens") or _u.get("completion_tokens") or 0)
                        details = _u.get("input_tokens_details") or _u.get("prompt_tokens_details") or {}
                        _cache_read = _u.get("cache_read_input_tokens") or details.get("cached_tokens") or 0
                        _cache_write = _u.get("cache_creation_input_tokens") or 0

            # 按协议结束标记区分正常关闭和中途取消，仅失败时记录异常。
            _append_index(req, "openai", model, {
                "type": "openai_passthrough_sse_capture", "chunks": up_chunks,
                "headers": {"content-type": "text/event-stream"},
                "status_code": upstream_status,
            }, _tok_in, _tok_out, _cache_read, _cache_write, success=connection_established,
                total_attempts=upstream_attempts, error_message=log_error, stream_done=stream_done)

    return await _stream_response(sse_passthrough())


# ===============================================
# 以下为新增的统计功能

@app.get("/statistic")
def statistic_tokens_web(model: str = '', date_start: str = '', date_end: str = '', status: str = '全部'):
    res = statistic_tokens(model=model, date_start=date_start, date_end=date_end, status=status)
    return JSONResponse(res)


def load_config(path: Path) -> list[tuple[str, str, int, str]]:
    """读取端口映射并检查上游基础地址。"""
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(config, dict) or not config:
        raise ValueError("配置须包含至少一个供应商")
    providers = []
    addresses = set()
    for name, entry in config.items():
        try:
            local_ip = entry["local_ip"]
            local = urlsplit("//" + local_ip)
            host, port = local.hostname, local.port
            target = entry["target_ip"]
            if (not isinstance(target, str) or not host or not port or ":" in host
                    or local.username is not None or local.path or local.query or local.fragment):
                raise ValueError
            target = target.rstrip("/")
            upstream = urlsplit(target)
            if (upstream.scheme not in ("http", "https") or not upstream.hostname or upstream.port == 0
                    or upstream.username is not None or upstream.query or upstream.fragment):
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"供应商 {name!r} 的 local_ip 或 target_ip 格式无效") from exc
        if (host, port) in addresses:
            raise ValueError(f"供应商 {name!r} 的监听地址重复：{local_ip}")
        addresses.add((host, port))
        providers.append((name, host, port, target))
    return providers


def main() -> None:
    """读取配置，绑定全部端口后启动同一个 Lite 路由应用。"""
    import argparse
    import uvicorn

    global BAN_EXPLORE, SANDBOX_ID
    parser = argparse.ArgumentParser(description="启动模型 API 转发网关")
    parser.add_argument("--config", type=Path, required=True, help="proxy_config.json 路径")
    parser.add_argument("--ban_explore", action="store_true", help="去掉 Task 工具描述中的 Explore 行")
    parser.add_argument("--sandbox-id", default=SANDBOX_ID, help="沙箱 ID，未指定时自动生成，同一网关共用")
    args = parser.parse_args()
    SANDBOX_ID = args.sandbox_id
    if args.ban_explore:
        BAN_EXPLORE = True
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        providers = load_config(args.config)
        with ExitStack() as stack:
            sockets = []
            listeners = {}
            for name, host, port, target in providers:
                try:
                    family, _, _, _, address = socket.getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_STREAM)[0]
                    listener = stack.enter_context(socket.socket(family, socket.SOCK_STREAM))
                    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    else:
                        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    listener.bind(address)
                except OSError as exc:
                    raise OSError(f"供应商 {name!r} 无法监听 {host}:{port}：{exc}") from exc
                sockets.append(listener)
                listeners[listener.getsockname()[:2]] = (name, target)
                logging.info("%s 监听 %s:%s，转发至 %s", name, host, port, target)
            app.state.listeners = listeners
            uvicorn.Server(uvicorn.Config(app, proxy_headers=False)).run(sockets=sockets)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"网关启动失败：{exc}\n")


if __name__ == "__main__":
    main()
