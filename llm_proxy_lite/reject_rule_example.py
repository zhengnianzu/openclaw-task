"""复制本文件为 reject_rule.py，通常只需要修改下面的 check 函数。
用法、示例和自测见同目录 PROXY_GATEWAY.md 的「编写拒采脚本」。
"""

import json


def check(request: dict, response: bytes) -> bool:
    """True 拒绝，False 放行。重采和终止由网关处理。"""
    # 只取当前回复正文。纯工具调用可能没有正文。
    text = response_text(request, response)
    # 默认拒绝末尾连续重复四遍的文字，也可以在这里组合其他规则。
    # 例如 return has_repeated_suffix(text, times=4) or "{{待填写}}" in text
    return has_repeated_suffix(text, times=4)


def has_repeated_suffix(text: str, times: int = 4) -> bool:
    """检查末尾是否连续重复同一段 6～128 个字符的文字，times 至少为 2。"""
    if times < 2:
        raise ValueError("重复次数至少为 2")
    text = text.rstrip()
    max_length = min(128, len(text) // times)
    return any(text.endswith(text[-n:] * times) for n in range(6, max_length + 1))


def response_events(request: dict, response: bytes):
    """按顺序读取响应对象。可用来检查工具调用等非正文内容。"""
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
        if isinstance(event, dict):
            yield event


def response_text(request: dict, response: bytes) -> str:
    """拼接当前候选的正文，不包含请求历史、思考和工具参数。"""
    parts = []
    for event in response_events(request, response):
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

    return "".join(part for part in parts if isinstance(part, str))
