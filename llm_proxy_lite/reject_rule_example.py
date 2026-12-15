"""复制本文件为 reject_rule.py，通常只需要修改下面的 check 函数。
Hive 中可与 AGENTS.md 一起放在 agents/ 下，配置 REJECT_RULE_PATH=agents/reject_rule.py。
未设置该变量时，网关只加载 llm_proxy_lite/reject_rule.py。
用法、示例和自测见同目录 PROXY_GATEWAY.md 的「编写拒采脚本」。
"""

import json


def check(request: dict, response: bytes) -> bool:
    """True 请求重采，False 放行。次数耗尽时网关返回最后一轮。"""
    # 只取当前回复正文。纯工具调用可能没有正文。
    text = response_text(request, response)
    # 默认拒绝末尾连续重复四遍的文字，也可以在这里组合其他规则。
    # 例如 return has_repeated_suffix(text, times=4) or "{{待填写}}" in text
    return has_repeated_suffix(text, times=4)


# 参数示例（虚构数据，省略可选字段）。request 是发给模型的请求体副本，不含 HTTP 头。
# response 是完整的 bytes。下面用 Anthropic Messages 演示非流式响应解码后的字典。
# request = {
#     "model": "demo-model", "stream": False, "max_tokens": 512,
#     "metadata": {"session_id": "sandbox-demo"},
#     "system": "按订单号查询物流。",
#     "messages": [{"role": "user", "content": "帮我查 ORD-102 的物流。"}],
#     "tools": [{"name": "lookup_order", "input_schema": {
#         "type": "object", "properties": {"order_id": {"type": "string"}},
#         "required": ["order_id"]}}],
# }
# response_dict = {
#     "id": "msg_demo", "type": "message", "role": "assistant", "model": "demo-model",
#     "content": [
#         {"type": "text", "text": "我来查询。"},
#         {"type": "tool_use", "id": "tool_demo", "name": "lookup_order",
#          "input": {"order_id": "ORD-102"}},
#     ],
#     "stop_reason": "tool_use", "usage": {"input_tokens": 82, "output_tokens": 24},
# }
# response = json.dumps(response_dict).encode("utf-8")
# 实际写规则时用 json.loads(response) 取回字典。messages 是历史，tools 是可用工具。
# 本轮调用在 content 中按 type == "tool_use" 找，不能假定工具块一定排在第二个。
#
# 流式响应包含多个 SSE 事件。下面只展示一个正文片段，不能对整段流调用 json.loads。
# stream_request = {**request, "stream": True}
# event = {"type": "content_block_delta", "index": 0,
#          "delta": {"type": "text_delta", "text": "我来查询。"}}
# stream_response = b"data: " + json.dumps(event).encode("utf-8") + b"\n\n"
# 按顺序遍历 response_events(stream_request, stream_response)，每项是一个事件字典。
#
# 其他协议的非流式请求与解码结果示例（同样用 json.dumps(...).encode() 构造响应字节）。
# chat_request = {"model": "demo-model", "stream": False, "messages": request["messages"]}
# chat_reply = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "已发货。"},
#                            "finish_reason": "stop"}],
#               "usage": {"prompt_tokens": 20, "completion_tokens": 4}}
# responses_request = {"model": "demo-model", "stream": False, "input": "查询 ORD-102"}
# responses_reply = {"output": [{"type": "message", "role": "assistant",
#                                "content": [{"type": "output_text", "text": "已发货。"}]}],
#                    "usage": {"input_tokens": 20, "output_tokens": 4}}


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
