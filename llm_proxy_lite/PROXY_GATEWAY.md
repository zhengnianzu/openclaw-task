# 模型 API 转发网关

网关转发模型请求，记录轨迹和 Token 用量。默认关闭拒采。

| 你要做什么 | 从哪里开始 |
| --- | --- |
| 在 Hive 跑任务 | 开启本地代理（`proxy_enable=true`）。Hive 自动配置和启动网关 |
| 检测并重采异常输出 | [编写拒采脚本](#编写拒采脚本) |
| 自己启动网关 | [本地启动](#本地启动) |
| 核对请求次数和 Token | [日志与统计](#日志与统计) |

## 编写拒采脚本

启用后，每次模型返回 HTTP 200，网关对完整回复调用一次 `check(request, response)`。检查只用本地规则。被拒的正文和工具调用不会交给客户端，已完成的步骤不会重跑。

```text
默认允许重新采样 3 次，首次生成单独计算

第 1 步   放行                         → 执行工具一次
第 2 步   拒绝 → 拒绝 → 拒绝 → 放行    → 继续第 3 步
第 3 步   拒绝 → 拒绝 → 拒绝 → 拒绝    → 记录用量，终止当前沙箱任务
```

### 1. 启用

把 [reject_rule_example.py](reject_rule_example.py) 复制为同目录下的 `reject_rule.py`。保留辅助函数，选择下方一个示例替换 `check`。脚本可读取完整对话，只使用可信代码。

| 使用方式 | 操作 |
| --- | --- |
| 随代码下发 | 将 `llm_proxy_lite/reject_rule.py` 打进任务代码包。使用该版本的所有代理任务都会启用规则 |
| 仅为本批任务启用 | 将脚本单独上传到 OBS，按下例设置 Hive 创建参数。题目 JSON 中的 `input_dir.agent_dir` 保持原值 |
| 关闭拒采 | 确保代码包和 OBS 下发目录都不含 `reject_rule.py`。可以保留示例文件 |

例如脚本的桶内路径为 `demo/v1/llm_proxy_lite/reject_rule.py`，创建实例时填写目录路径。若 `agent_dir` 已用于其他材料，优先随代码下发，避免覆盖原配置。

```json
{
  "proxy_enable": true,
  "agent_dir": "demo/v1/llm_proxy_lite"
}
```

### 2. 写判断条件

使用同步函数，返回 Python 布尔值。修改脚本后需启动新网关。

| 接口 | 含义 |
| --- | --- |
| `True` | 丢弃候选，使用相同请求重采当前步骤。次数耗尽时终止任务 |
| `False` | 放行候选。只有工具调用时正文可能为空 |
| `request` | 发给模型的请求体副本。Messages 和 Chat 的历史在 `messages`，Responses 通常用 `input` |
| `response` | 完整响应字节。非流式为 JSON，流式为 SSE |
| `response_text(request, response)` | 拼接本次候选的正文，跳过历史消息、思考和工具参数 |
| `response_events(request, response)` | 逐个读取 JSON 对象。模板按每行 `data:` 一个 JSON 对象解析 SSE |

**示例 A　拦截循环重复和未替换的占位符**

```python
def check(request: dict, response: bytes) -> bool:
    text = response_text(request, response)
    # “春风吹过山谷”连续三遍放行，四遍拒绝。只检查末尾 6～128 个字符的重复单元。
    return has_repeated_suffix(text, times=4) or "{{待填写}}" in text
```

**示例 B　拦截清单外的订单号**

```python
import re

def check(request: dict, response: bytes) -> bool:
    # 本任务的已知订单清单。ORD-102 放行，ORD-999 拒绝。
    valid = {"ORD-101", "ORD-102"}
    text = response_text(request, response)
    return any(code not in valid for code in re.findall(r"ORD-[0-9]+", text))
```

**示例 C　拦截指定工具（Anthropic Messages）**

以下示例按工具名称匹配。请根据任务实际使用的工具清单调整。

```python
def check(request: dict, response: bytes) -> bool:
    for event in response_events(request, response):
        # 非流式从 content 取工具块，流式从开始事件取。
        blocks = event.get("content") or []
        if event.get("type") == "content_block_start":
            blocks = [event["content_block"]]
        for block in blocks:
            if block.get("type") == "tool_use" and block.get("name", "").lower() in {"write", "edit"}:
                return True
    return False
```

### 3. 离线自测

进入 `llm_proxy_lite` 目录，在 Python 中运行。下面的样本匹配默认规则和示例 A。

```python
import json
from reject_rule import check

phrase = "春风吹过山谷"

# 普通响应里有三遍正文，预期放行。
plain = json.dumps({"content": [{"type": "text", "text": phrase * 3}]}).encode()
assert check({"stream": False}, plain) is False

# 四个 SSE 片段拼成四遍正文，预期拒绝。
event = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": phrase}}
chunk = b"data: " + json.dumps(event).encode() + b"\n\n"
assert check({"stream": True}, chunk * 4) is True
print("自测通过")
```

### 4. 配置与排查

| 关注点 | 行为 |
| --- | --- |
| 重复阈值 | `times=4` 表示正文末尾连续重复四遍时拒绝，与重采次数无关 |
| 重采上限 | 网关环境变量 `REJECT_MAX_RESAMPLES` 默认 3，可设 0～19。设为 0 时首次拒绝就终止。首次请求、重采和网络重试合计最多 20 次 |
| 流式首包 | 开启规则后先收完整个候选，再把通过的 SSE 发给客户端。关闭时沿用原有转发方式 |
| 拒采耗尽 | 任一步耗尽，当前沙箱任务失败，后续请求被拦截。同一 Hive 实例的其他沙箱继续运行 |
| 错误处理 | 普通请求返回 422，已开始的 SSE 返回流内错误。脚本异常或未返回布尔值时报告“拒采脚本执行失败”，不触发耗尽标志 |
| Token | `logs_proxy/proxy_summary.txt` 的总量已包含拒采。模型未返回完整用量时，索引中的 `usage_missing` 记录缺失次数 |

```text
# 假设每次输入 100、输出 9，四次全部拒绝
成功调用次数: 0
失败调用次数: 1
总 Tokens: 436
拒绝采样次数: 4 (100.00%)
拒采总 Tokens: 436
```

## 本地启动

编辑 [proxy_config.json](proxy_config.json)，将 `target_ip` 替换为模型服务的基础地址。每个服务使用独立的监听端口。示例中的 `demo` 会写入日志的 `provider` 字段。

```json
{
  "demo": {
    "local_ip": "127.0.0.1:5001",
    "target_ip": "https://model.example.com"
  }
}
```

安装项目依赖后，在项目根目录运行以下命令。客户端改用本地地址，按协议保留请求路径，例如 `http://127.0.0.1:5001/v1/messages` 会转发到 `https://model.example.com/v1/messages`。

```bash
python llm_proxy_lite/app.py --config llm_proxy_lite/proxy_config.json
```

启用拒采后，同一网关进程的所有端口共享终止状态。独立任务请分别启动网关。拒采耗尽后，重启网关再跑新任务。

## 转发与协议

下表描述关闭拒采时的流式转发行为。开启后，三种协议都要先收齐本次回复再检查。

| 接口 | 处理方式 |
| --- | --- |
| `POST /v1/messages` | Anthropic Messages。默认缓冲到 `message_start`，未收到起始事件可重试 |
| `POST /v1/chat/completions`、`POST /chat/completions` | Chat Completions。流式逐块转发，按 `data:` 行解析用量 |
| `POST /v1/responses` | Responses。透传 `response.*` 事件，读取 `response.usage` |
| `GET /hi`、`GET /statistic` | 本地健康检查和用量统计 |

- **路由**　转发时保留请求路径和查询参数。若客户端已发送 `/v1/messages`，基础地址末尾无需再加 `/v1`。
- **鉴权**　优先使用 `UPSTREAM_API_KEY`，否则读取客户端凭据。
- **会话**　同一沙箱共用 `--sandbox-id`，省略时启动生成。网关将其写入 `metadata.session_id` 和请求头 `session-id`、`x-session-id`、`X-Sandbox-Id`。客户端原标识不同时存入 `metadata.client_session_id`，已有值保留。
- **网络重试**　普通请求遇到非 200 或连接异常时重试。流式请求遇到 406、429 或建连失败时重试，间隔 0.5 秒。

## 日志与统计

```text
logs_proxy/
├── rejection_exhausted      # 仅拒采耗尽后生成，通知任务执行器退出
├── proxy_summary.txt        # Hive 任务结束时生成
└── traj/
    ├── index.jsonl          # 请求索引与用量
    └── data/2026111314.jsonl  # 每小时一个文件，按请求到达时间命名
```

| 字段 | 用途 |
| --- | --- |
| `id`、`session_id`、`provider` | 定位单次请求、沙箱和供应商 |
| `file`、`offset`、`length` | 从 `traj/` 下的文件按字节位置读取对应正文，长度包含换行符 |
| `req`、`res` | 请求与响应，流式响应含已读取的事件。拒绝的候选正文不入轨迹。分享前请对请求头和正文脱敏 |
| `total_attempts`、`reject_count` | 实际请求模型的次数和被拒绝的次数。未发生拒采时省略 `reject_count` |
| `tok_in`、`tok_out` | 已计入拒采用量。拒采明细为 `reject_tok_in`、`reject_tok_out` |

失败步骤含拒采时，索引会单独写入一行 `record_type=rejected_usage`，通过 `parent_id` 关联失败步骤。**统计调用次数时跳过该行，统计 Token 时保留。** Hive 的成功调用数可能因此多一条，任务仍为失败。

在网关启动目录运行统计脚本，可按模型、日期和成败筛选。脚本兼容旧版索引。

```bash
python llm_proxy_lite/print_stats_summary.py --status 全部
```
