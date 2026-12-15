import os
import json
import re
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

from print_stats_summary import TRAJECTORY_DIR, statistic_tokens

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

# 全局默认：重试次数（不从环境变量读取）
MAX_RETRIES = 20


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
    # 只在启用时读取配置。首次采样不占重采次数，所有尝试仍受 MAX_RETRIES 限制。
    MAX_RESAMPLES = min(MAX_RETRIES - 1, max(0, int(os.getenv("REJECT_MAX_RESAMPLES", MAX_RESAMPLES))))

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


# 用原模型请求判断上游是否恢复，拒采重发不等待。
RETRYABLE_STATUS_CODES = {
    406,  # 无法提供客户端可接受的响应格式，项目沿用上游限流处理
    408,  # 请求超时
    429,  # 请求过多，触发限流
    500,  # 服务器内部错误
    502,  # 网关收到无效的上游响应
    503,  # 服务暂时不可用
    504,  # 网关等待上游响应超时
}
RETRY_WAIT_SECONDS = 10  # 仅在还有重试机会时等待，最后一次失败直接返回。


async def _wait_after_serper_error(body: dict) -> None:
    """只检查末尾这批工具结果，避免历史错误和模型重采重复触发等待。"""
    messages = body.get("messages") or body.get("input")
    if not isinstance(messages, list):
        return

    # Chat、Responses 和 Anthropic 分别用不同的字段关联调用与结果。
    results, calls = [], {}
    for msg in reversed(messages):
        if not isinstance(msg, dict):
            break
        # Claude Code 可能在工具结果后追加 system 消息（如剩余 token 数）。
        if msg.get("role") == "system":
            continue
        if msg.get("type") == "function_call" and results and msg.get("call_id"):
            calls[msg["call_id"]] = msg
        elif calls:
            break
        elif msg.get("role") == "tool" or msg.get("type") == "function_call_output":
            results.append(msg)
        elif msg.get("role") == "user" and isinstance(msg.get("content"), list) and not results:
            results = [b for b in msg["content"] if isinstance(b, dict) and b.get("type") == "tool_result"]
            if not results:
                return
        elif msg.get("role") == "assistant" and results:
            blocks = msg.get("tool_calls") or msg.get("content")
            if isinstance(blocks, list):
                calls = {b["id"]: b for b in blocks if isinstance(b, dict) and b.get("id")}
            break
        else:
            break

    for result in results:
        call_id = result.get("tool_call_id") or result.get("call_id") or result.get("tool_use_id")
        output = result.get("output", result.get("content", ""))
        if isinstance(output, list):
            output = "\n".join(str(b.get("text", "")) for b in output if isinstance(b, dict))
        if not isinstance(output, str):
            continue
        # bash 等通用工具需通过命令识别技能，不能只看退出码。
        call = calls.get(call_id, {})
        tool = call.get("function") or call
        name = tool.get("name") or result.get("name")
        args = tool.get("arguments") or tool.get("input")
        if name or args:
            if not re.search(r"serper", f"{name} {args}", re.I):
                continue
        elif not re.search(r"_serper_post|Serper HTTP", output, re.I):
            continue
        # 成功结果里的网页正文也可能提到限流或超时。
        if re.search(r'"(?:organic|results)"\s*:|No results found|'
                     r'HTTP\s*40[0134]\b|invalid or expired API key', output, re.I):
            continue
        if re.search(r"HTTP\s*(?:408|429|500|502|503|504)\b|rate[_ ]?limit(?:ed|[_ ]?exceeded|error)?\b|too many requests|"
                     r"timed out|TimeoutError|ETIMEDOUT|(?:API|gateway|request|read|connect|write|pool)[_ ]?timeout|service unavailable|bad gateway|"
                     r"internal server error|请求超时|限流|服务(?:暂时)?不可用|服务异常", output, re.I):
            logging.warning("Serper 限流、超时或服务异常，等待 30 秒后继续")
            await asyncio.sleep(30)
            return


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
                usage.update({k: v for k, v in obj["usage"].items() if isinstance(v, int)})
    tok_in = usage.get("input_tokens", usage.get("prompt_tokens"))
    if tok_in is not None:
        tok_in += (usage.get("cache_creation_input_tokens") or 0) + (usage.get("cache_read_input_tokens") or 0)
    return tok_in, usage.get("output_tokens", usage.get("completion_tokens"))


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
    if r.status_code != 200:
        return False
    # httpx 缓存已读的响应，放行后原来的 aiter_bytes() 仍可读取。规则拿到独立请求副本。
    raw = await r.aread()
    state = req.state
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
        if getattr(state, "reject_count", 0) >= MAX_RESAMPLES or attempts >= MAX_RETRIES:
            state.reject_fallback = True
            logging.info("请求 %s 已达重采或总尝试上限，返回本轮结果", state.request_id)
            return False

    # 被拦截的响应不会进入正式轨迹，需要在丢弃前提取上游用量。
    chunks = []
    events = _sse_data(raw) if req.state.body.get("stream") else [raw]
    for data in events:
        if data and data != "[DONE]":
            try:
                chunks.append(json.loads(data))
            except ValueError:
                continue
    tok_in, tok_out = _token_usage(chunks)
    # 按请求累计，避免并发会话之间串账。
    if tok_in is None or tok_out is None:
        state.usage_missing = getattr(state, "usage_missing", 0) + 1
    if rule_error is not None:
        state.failed_usage = (tok_in or 0, tok_out or 0)
        raise RejectionError("拒采脚本执行失败") from rule_error

    state.reject_count = getattr(state, "reject_count", 0) + 1
    state.reject_tok_in = getattr(state, "reject_tok_in", 0) + (tok_in or 0)
    state.reject_tok_out = getattr(state, "reject_tok_out", 0) + (tok_out or 0)
    logging.info("请求 %s 第 %d 次拒采", state.request_id, state.reject_count)
    return True


def _append_index(req: Request, protocol: str, model: str, response: dict,
                  tok_in: int = 0, tok_out: int = 0, success: bool = True,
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
        if (status or 0) < 400 and (error_message is None or cancelled):
            if stream_done:
                stream_status = "SUCCESS_CLIENT_CLOSED" if cancelled else "SUCCESS"
            else:
                stream_status = "STREAM_CANCELLED" if cancelled else "INCOMPLETE_STREAM"
        success = success and stream_status in ("SUCCESS", "SUCCESS_CLIENT_CLOSED")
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
        "status_code": status, "success": success,
        "file": f"data/{ts[:10]}.jsonl", "total_attempts": total_attempts,
    }
    if CHECK is not None:
        if getattr(state, "reject_fallback", False):
            index["reject_fallback"] = True
        if hasattr(state, "failed_usage"):
            index["tok_in"], index["tok_out"] = state.failed_usage
        if getattr(state, "reject_count", 0):
            usage = index
            if not success:
                # Hive 对失败记录只累计输入 Token。拒采候选已由上游正常生成，
                # 单独合记这批用量，保留原步骤的失败状态，不把被拒内容写进正式轨迹。
                usage = {
                    "record_type": "rejected_usage", "parent_id": state.request_id,
                    "id": state.request_id + "-usage", "ts": ts, "sandbox_id": SANDBOX_ID,
                    "session_id": SANDBOX_ID, "provider": state.provider, "model": model,
                    "success": True, "status_code": 200, "total_attempts": 0,
                    "tok_in": 0, "tok_out": 0,
                }
            usage.update(reject_count=state.reject_count, reject_tok_in=state.reject_tok_in,
                         reject_tok_out=state.reject_tok_out)
            usage["tok_in"] += state.reject_tok_in
            usage["tok_out"] += state.reject_tok_out
            if not success:
                _dump_json(TRAJECTORY_DIR / "index.jsonl", usage)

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
    elif stream_status == "SUCCESS_CLIENT_CLOSED":
        trace["exception"] = traceback.format_exception(error_message)
    index["offset"], index["length"] = _dump_json(TRAJECTORY_DIR / index["file"], trace)
    _dump_json(TRAJECTORY_DIR / "index.jsonl", index)


@app.post("/v1/messages")
async def anthropic_messages(req: Request):
    """anthropic透传"""
    body = await req.json()
    await _wait_after_serper_error(body)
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
        r = None
        last_exception = None
        success = False
        upstream_attempts = 0
        try:
            async with httpx.AsyncClient(
                    verify=verify,
                    timeout=httpx.Timeout(500.0),
                    trust_env=TRUST_ENV,
            ) as client:
                for attempt in range(MAX_RETRIES):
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
                        if r.status_code not in RETRYABLE_STATUS_CODES:
                            break  # 参数或凭证错误等直接返回上游响应。
                    except RejectionError as exc:
                        return exc.response(req, "anthropic", model, upstream_attempts)
                    except httpx.TransportError as e:
                        r = None  # 本次未拿到响应，避免误返回上一次的 HTTP 错误。
                        last_exception = e
                        logging.warning(f"Attempt {attempt} upstream error (anthropic non-stream): {e}")

                    if attempt < MAX_RETRIES - 1:
                        await asyncio.sleep(RETRY_WAIT_SECONDS)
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
                    content={"type": "error", "error": {"type": "max_retries_exceeded", "message": f"上游多次失败({MAX_RETRIES}次): {error_msg}"}},
                )

        tok_in, tok_out = 0, 0
        try:
            resp_json = r.json()
            usage = resp_json.get("usage", {})
            tok_in = (usage.get("input_tokens") or 0) + (usage.get("cache_creation_input_tokens") or 0) + (usage.get("cache_read_input_tokens") or 0)
            tok_out = usage.get("output_tokens") or 0
        except Exception:
            pass
        _append_index(req, "anthropic", model, _resp_to_obj(r), tok_in, tok_out, success=True, total_attempts=upstream_attempts)
        return Response(
            content=r.content,
            status_code=r.status_code,
            media_type=r.headers.get("content-type", "application/json"),
        )

    # ---- stream SSE (pure pass-through) ----
    async def anthropic_sse_passthrough() -> AsyncIterator[bytes]:
        up_chunks: List[Any] = []
        log_buf = bytearray()
        connection_established = False
        upstream_status = None
        log_error = None
        upstream_attempts = 0
        last_exception = None
        last_retry_status = None
        retry_headers = upstream_headers
        retry_token = x_auth_token

        try:
            async with httpx.AsyncClient(
                    verify=verify,
                    timeout=httpx.Timeout(500.0),
                    trust_env=TRUST_ENV,
            ) as client:
                for attempt in range(MAX_RETRIES):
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

                            # 暂时性错误只记入日志，避免客户端提前收到错误事件。
                            if r.status_code in RETRYABLE_STATUS_CODES:
                                err = await r.aread()
                                last_retry_err_text = err.decode("utf-8", errors="replace")
                                last_retry_status = r.status_code
                                log_error = last_retry_err_text
                                up_chunks.append({"type": "error_body", "body": last_retry_err_text})
                                logging.warning(f"Attempt {attempt} retryable HTTP error (anthropic stream): {r.status_code}")
                                if attempt < MAX_RETRIES - 1:
                                    await asyncio.sleep(RETRY_WAIT_SECONDS)
                                    retry_token = await get_x_auth_token(req)
                                    retry_headers = build_upstream_headers(retry_token, model, req)
                                continue

                            if r.status_code >= 400:
                                err = await r.aread()
                                err_text = err.decode("utf-8", errors="replace")
                                log_error = err_text
                                up_chunks.append({"type": "error_body", "body": err_text})
                                error_data = {"type": "error", "error": {"type": "api_error", "message": err_text}}
                                yield f"event: error\ndata: {json.dumps(error_data, ensure_ascii=False)}\n\n".encode("utf-8")
                                return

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
                                                        # 从这里开始向客户端发送内容，断流后重发会重复输出。
                                                        connection_established = committed = True
                                                        yield bytes(raw_buf)
                                                        raw_buf = bytearray()
                                                        break
                                                except json.JSONDecodeError:
                                                    pass

                            if not committed:
                                if attempt < MAX_RETRIES - 1:
                                    logging.warning(f"Attempt {attempt} no message_start in SSE (anthropic stream), retrying")
                                    connection_established = False
                                    up_chunks.clear()
                                    await asyncio.sleep(RETRY_WAIT_SECONDS)
                                    retry_token = await get_x_auth_token(req)
                                    retry_headers = build_upstream_headers(retry_token, model, req)
                                    continue
                                else:
                                    connection_established = True
                                    yield bytes(raw_buf)

                            return

                    except RejectionError as exc:
                        # 下游已收到 SSE 响应头，索引记为失败，并通过流内错误事件告知客户端。
                        upstream_status, log_error = 422, str(exc)
                        yield f"event: error\ndata: {json.dumps(exc.payload(), ensure_ascii=False)}\n\n".encode()
                        return
                    except httpx.TransportError as e:
                        log_error = e
                        if connection_established:
                            logging.warning(f"Stream interrupted (anthropic stream): {e}")
                            return
                        last_exception = e
                        logging.warning(f"Attempt {attempt} upstream error (anthropic stream): {e}")
                        if attempt < MAX_RETRIES - 1:
                            await asyncio.sleep(RETRY_WAIT_SECONDS)
                            retry_token = await get_x_auth_token(req)
                            retry_headers = build_upstream_headers(retry_token, model, req)

                # All retries exhausted
                error_msg = str(last_exception) if last_exception else (f"HTTP {last_retry_status}" if last_retry_status else "unknown")
                logging.error(f"All retries exhausted (anthropic stream): {error_msg}")
                err_event = {"type": "error", "error": {"type": "max_retries_exceeded", "message": f"上游多次失败({MAX_RETRIES}次): {error_msg}"}}
                yield f"event: error\ndata: {json.dumps(err_event, ensure_ascii=False)}\n\n".encode("utf-8")

        except Exception as e:
            logging.error(f"Failed to create httpx client (anthropic stream): {e}")
            last_exception = e
            log_error = e
            err_event = {"type": "error", "error": {"type": "connection_error", "message": str(e)}}
            yield f"event: error\ndata: {json.dumps(err_event, ensure_ascii=False)}\n\n".encode("utf-8")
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
            _tok_in, _tok_out = 0, 0
            for _c in up_chunks:
                if isinstance(_c, dict):
                    stream_done = stream_done or _c.get("type") == "message_stop"
                    _u = _c.get("message", {}).get("usage") or _c.get("usage") or {}
                    if _u:
                        _tok_in = ((_u.get("input_tokens") or 0) + (_u.get("cache_creation_input_tokens") or 0) + (_u.get("cache_read_input_tokens") or 0)) or _tok_in
                        _tok_out = _u.get("output_tokens") or _tok_out

            # 统一分类时保留关闭异常原文；成功与否由协议完成状态决定。
            _append_index(req, "anthropic", model, {
                "type": "anthropic_passthrough_sse_capture", "chunks": up_chunks,
                "headers": {"content-type": "text/event-stream"},
                "status_code": upstream_status,
            }, _tok_in, _tok_out, success=connection_established,
                total_attempts=upstream_attempts, error_message=log_error, stream_done=stream_done)

    return StreamingResponse(
        anthropic_sse_passthrough(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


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
    await _wait_after_serper_error(body)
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
        r = None
        last_exception = None
        success = False
        upstream_attempts = 0
        try:
            async with httpx.AsyncClient(
                    verify=verify,
                    timeout=httpx.Timeout(500.0),
                    trust_env=TRUST_ENV,
            ) as client:
                for attempt in range(MAX_RETRIES):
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
                        if r.status_code not in RETRYABLE_STATUS_CODES:
                            break  # 参数或凭证错误等直接返回上游响应。
                    except RejectionError as exc:
                        return exc.response(req, "openai", model, upstream_attempts)
                    except httpx.TransportError as e:
                        r = None  # 本次未拿到响应，避免误返回上一次的 HTTP 错误。
                        last_exception = e
                        logging.warning(f"Attempt {attempt} upstream error (openai non-stream): {e}")

                    if attempt < MAX_RETRIES - 1:
                        await asyncio.sleep(RETRY_WAIT_SECONDS)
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
                    content={"error": {"message": f"\u4e0a\u6e38\u591a\u6b21\u5931\u8d25({MAX_RETRIES}\u6b21): {error_msg}", "type": "max_retries_exceeded"}},
                )

        tok_in, tok_out = 0, 0
        try:
            resp_json = r.json()
            usage = resp_json.get("usage", {})
            tok_in = usage.get("input_tokens") or usage.get("prompt_tokens") or 0
            tok_out = usage.get("output_tokens") or usage.get("completion_tokens") or 0
        except Exception:
            pass
        _append_index(req, "openai", model, _resp_to_obj(r), tok_in, tok_out, success=r.status_code < 400, total_attempts=upstream_attempts)
        return Response(
            content=r.content,
            status_code=r.status_code,
            media_type=r.headers.get("content-type", "application/json"),
        )

    # Chat 的用量通常在最后一个独立事件中，Responses 和 Anthropic 不接受该参数。
    if CHECK is not None and not req.url.path.endswith("/responses"):
        body["stream_options"] = {"include_usage": True, **(body.get("stream_options") or {})}

    # ---- stream SSE (OpenAI SSE pass-through) ----
    async def sse_passthrough() -> AsyncIterator[bytes]:
        up_chunks: List[Any] = []
        log_buf = bytearray()
        is_responses = req.url.path.endswith("/responses")
        connection_established = False
        upstream_status = None
        log_error = None
        upstream_attempts = 0
        last_exception = None
        last_retry_status = None
        retry_headers = upstream_headers
        retry_token = x_auth_token

        try:
            async with httpx.AsyncClient(
                    verify=verify,
                    timeout=httpx.Timeout(500.0),
                    trust_env=TRUST_ENV,
            ) as client:
                for attempt in range(MAX_RETRIES):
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

                            # 暂时性错误只记入日志，避免客户端提前收到错误事件。
                            if r.status_code in RETRYABLE_STATUS_CODES:
                                err = await r.aread()
                                last_retry_err_text = err.decode("utf-8", errors="replace")
                                last_retry_status = r.status_code
                                log_error = last_retry_err_text
                                up_chunks.append({"type": "error_body", "body": last_retry_err_text})
                                logging.warning(f"Attempt {attempt} retryable HTTP error (openai stream): {r.status_code}")
                                if attempt < MAX_RETRIES - 1:
                                    await asyncio.sleep(RETRY_WAIT_SECONDS)
                                    retry_token = await get_x_auth_token(req)
                                    retry_headers = build_upstream_headers(retry_token, model, req)
                                continue

                            if r.status_code >= 400:
                                err = await r.aread()
                                err_text = err.decode("utf-8", errors="replace")
                                log_error = err_text
                                up_chunks.append({"type": "error_body", "body": err_text})
                                yield err_text.encode("utf-8")
                                return

                            async for raw in r.aiter_bytes():
                                log_buf.extend(raw)
                                # 首块发出前允许重试，发出后断流则停止，避免重复输出。
                                connection_established = True
                                yield raw

                            return

                    except RejectionError as exc:
                        # 下游已收到 SSE 响应头，索引记为失败，并通过流内错误事件告知客户端。
                        upstream_status, log_error = 422, str(exc)
                        event = "event: error\n" if is_responses else ""
                        yield f"{event}data: {json.dumps(exc.payload(), ensure_ascii=False)}\n\n".encode()
                        if not is_responses:
                            yield b"data: [DONE]\n\n"
                        return
                    except httpx.TransportError as e:
                        log_error = e
                        if connection_established:
                            logging.warning(f"Stream interrupted (openai stream): {e}")
                            return
                        last_exception = e
                        logging.warning(f"Attempt {attempt} upstream error (openai stream): {e}")
                        if attempt < MAX_RETRIES - 1:
                            await asyncio.sleep(RETRY_WAIT_SECONDS)
                            retry_token = await get_x_auth_token(req)
                            retry_headers = build_upstream_headers(retry_token, model, req)

                # All retries exhausted
                error_msg = str(last_exception) if last_exception else (f"HTTP {last_retry_status}" if last_retry_status else "unknown")
                logging.error(f"All retries exhausted (openai stream): {error_msg}")
                error_data = {"error": {"message": f"\u4e0a\u6e38\u591a\u6b21\u5931\u8d25({MAX_RETRIES}\u6b21): {error_msg}", "type": "max_retries_exceeded"}}
                yield f"data: {json.dumps(error_data, ensure_ascii=False)}\n\n".encode("utf-8")
                yield b"data: [DONE]\n\n"

        except Exception as e:
            logging.error(f"Failed to create httpx client (openai stream): {e}")
            last_exception = e
            log_error = e
            error_data = {"error": {"message": str(e), "type": "connection_error"}}
            yield f"data: {json.dumps(error_data, ensure_ascii=False)}\n\n".encode("utf-8")
            yield b"data: [DONE]\n\n"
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
            _tok_in, _tok_out = 0, 0
            for _c in up_chunks:
                if isinstance(_c, dict):
                    _u = _c.get("usage") or (_c.get("response") or {}).get("usage") or {}
                    if _u:
                        _tok_in = _tok_in or (_u.get("input_tokens") or _u.get("prompt_tokens") or 0)
                        _tok_out = _tok_out or (_u.get("output_tokens") or _u.get("completion_tokens") or 0)

            # 统一分类，正常收尾取消也保留原始诊断信息。
            _append_index(req, "openai", model, {
                "type": "openai_passthrough_sse_capture", "chunks": up_chunks,
                "headers": {"content-type": "text/event-stream"},
                "status_code": upstream_status,
            }, _tok_in, _tok_out, success=connection_established,
                total_attempts=upstream_attempts, error_message=log_error, stream_done=stream_done)

    return StreamingResponse(
        sse_passthrough(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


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
