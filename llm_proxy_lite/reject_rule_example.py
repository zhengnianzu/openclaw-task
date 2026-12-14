"""随任务代码下发可信的 reject_rule.py（可将本示例改名），在网关启动时加载。

check 收到请求体副本和原始响应字节，返回 True 拒绝、False 放行。仅做本地判断。
启用后 SSE 会缓存到整步结束，REJECT_MAX_RESAMPLES 默认允许额外请求 3 次。
"""

import json


def check(request: dict, response: bytes) -> bool:
    """示例规则：回复末尾同一段文字连续出现四次。"""
    parts = []
    # 普通响应只解析一次，流式响应从 data 行中提取文本片段。
    messages = response.splitlines() if request.get("stream") else [response]
    for data in messages:
        if request.get("stream"):
            if not data.startswith(b"data:"):
                continue
            data = data[5:].strip()
            if not data or data == b"[DONE]":
                continue
        try:
            event = json.loads(data)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue

        # Chat Completions 的完整回复在 message 中，流式增量在 delta 中。
        for choice in event.get("choices") or []:
            parts.append((choice.get("delta") or choice.get("message") or {}).get("content") or "")

        # Responses 的完成事件也包含完整文本。流式只拼增量，避免重复计入。
        if event.get("type") == "response.output_text.delta":
            parts.append(event.get("delta"))
        for item in event.get("output") or []:
            parts.extend(block.get("text") for block in item.get("content") or [])

        # Anthropic 的工具参数和思考片段不参与正文重复判断。
        if event.get("type") == "content_block_delta":
            parts.append(event["delta"].get("text"))
        parts.extend(block.get("text") for block in event.get("content") or [])

    text = "".join(part for part in parts if isinstance(part, str)).rstrip()
    # 限制重复单元长度，减少短标点和格式字符造成的误判。
    max_length = min(128, len(text) // 4)
    return any(text.endswith(text[-n:] * 4) for n in range(6, max_length + 1))
