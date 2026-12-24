# 模型 API 转发网关

网关转发模型请求，记录轨迹和 Token 用量。默认关闭拒采。

| 你要做什么 | 从哪里开始 |
| --- | --- |
| 在 Hive 跑任务 | 开启本地代理（`proxy_enable=true`）。Hive 自动配置和启动网关 |
| 检测并重采异常输出 | [编写拒采脚本](#编写拒采脚本) |
| 自己启动网关 | [本地启动](#本地启动) |
| 核对请求次数和 Token | [日志与统计](#日志与统计) |

## 编写拒采脚本

启用后，网关只对 HTTP 200 且无错误的完整回复调用一次 `check(request, response)`。检查只用本地规则。只有实际丢弃的候选对客户端不可见。次数用完时返回最后一轮，包括其中的工具调用。已完成的步骤不会重跑。

```text
默认允许重新采样 3 次，首次生成单独计算

第 1 步   未命中                       → 返回第 1 轮
第 2 步   命中 → 命中 → 命中 → 未命中  → 正常返回第 4 轮
第 3 步   命中 → 命中 → 命中 → 命中    → 耗尽放行第 4 轮
第 4 步   重采额度重新计算
```

### 1. 启用

把 [reject_rule_example.py](reject_rule_example.py) 复制为 `reject_rule.py`，保留辅助函数，按需替换 `check`。网关会执行脚本，脚本可读取完整对话，只使用可信代码。

**Hive 推荐配置**　将规则脚本和原有行为约束放在同一个 Agent 目录。以下是 OBS 桶内的示例结构。

```text
demo/v1/
├── agents/
│   ├── AGENTS.md           # 原有行为约束，可选
│   └── reject_rule.py      # 网关读取的规则
└── task_configs/
    └── task_01.json
```

| 新建任务实例 | 填写内容 |
| --- | --- |
| OBS配置 → Agent 目录 | `demo/v1/agents`，已有目录保持原值 |
| OBS配置 → 用户Config目录 | `demo/v1/task_configs` |
| 环境变量配置 → 自定义环境变量 | 变量名 `REJECT_RULE_PATH`，值 `agents/reject_rule.py` |
| 高级配置 → 启动本地代理 | 开启，选择支持 `REJECT_RULE_PATH` 的代码版本 |

Hive 下载整个 Agent 目录到沙箱的任务代码根目录。环境变量只填**下载后的相对文件路径**，省略 OBS 桶名和批次前缀。例如原目录是 `demo/v1/prompts`，就填 `prompts/reject_rule.py`。保留题目 JSON 的 `input_dir.agent_dir` 和 `agents[].config`，无需把 Python 脚本加入行为约束或技能列表。

通过 API 创建实例时，将以下字段合入请求体，保留已有的其他环境变量。

```json
{
  "proxy_enable": true,
  "agent_dir": "demo/v1/agents",
  "extra_envs": [
    {"name": "REJECT_RULE_PATH", "value": "agents/reject_rule.py"}
  ]
}
```

**加载顺序**　指定 `REJECT_RULE_PATH` 时只加载该文件。路径越界、文件缺失或缺少 `check` 函数时网关启动报错。未指定或留空时仅加载原有的 `llm_proxy_lite/reject_rule.py`，兼容随代码包下发和旧版 OBS 配置。该文件也不存在时关闭拒采，`agents/` 中的脚本不会自动执行。

### 2. 写判断条件

使用同步函数，返回 Python 布尔值。修改脚本后需启动新网关。

| 接口 | 含义 |
| --- | --- |
| `True` | 请求重采当前步骤。有剩余额度时丢弃本轮并再次请求，否则返回本轮 |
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

**示例 C　对指定工具请求重采（Anthropic Messages）**

以下示例按工具名称匹配。最后一轮仍可能执行该工具。需要禁止某项操作时，请使用工具权限控制。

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
| 重采上限 | 网关环境变量 `REJECT_MAX_RESAMPLES` 默认 3，可设 0～19。设为 0 时直接返回首次结果。首次请求、重采和网络重试合计最多 20 次 |
| 流式首包 | 开启规则后先收完整个候选，再把选中的 SSE 发给客户端。关闭时沿用原有转发方式 |
| 拒采耗尽 | 最后一轮仍命中规则且无法再试时，原样返回本轮并记录 `reject_fallback=true`。后续请求互不影响 |
| 错误处理 | 脚本抛出异常或返回非布尔值时，网关在交付正文或 SSE 首块前返回 HTTP 422。客户端识别到 `rejection_sampling_error` 后直接报错，跳过 API 恢复探测和重发 |
| Token | `logs_proxy/proxy_summary.txt` 的总量已包含拒采。模型未返回完整用量时，索引中的 `usage_missing` 记录缺失次数 |

假设每轮输入 100、输出 9，四轮都命中规则。前三轮丢弃，第四轮返回。下表节选自 `logs_proxy/proxy_summary.txt`，成功用量已经包含前三轮。

```text
+----------------------+-------------------------+
| 调用与用量           | 逐步拒采                |
+----------------------+-------------------------+
| 成功调用次数: 1      | 采样次数: 4             |
| 失败调用次数: 0      | 拒绝采样次数: 3         |
| 总输入 Tokens: 400   | 拒采率: 75.00%          |
| 总输出 Tokens: 36    | 耗尽放行次数: 1         |
| 总 Tokens: 436       | 拒采 Token 占比: 75.00% |
| 总缓存读取 Tokens: 0 |                         |
| 总缓存写入 Tokens: 0 |                         |
+----------------------+-------------------------+

+----------+-------------+-------------+-------------+
| 用量分类 | 输入 Tokens | 输出 Tokens | 合计 Tokens |
+----------+-------------+-------------+-------------+
| 成功     |         400 |          36 |         436 |
| 失败     |           0 |           0 |           0 |
| 其中拒采 |         300 |          27 |         327 |
| 非拒采   |         100 |           9 |         109 |
+----------+-------------+-------------+-------------+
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
- **网络重试**　普通请求遇到非 200 或连接异常时重试。流式请求遇到 406、429 或建连失败时重试，间隔 0.5 秒。网络故障最多尝试 3 次（含首次），丢弃候选不占用网络重试次数。客户端的非流式健康探测（`X-OpenClaw-Health-Probe: 1`）只转发一次，跳过拒采。

## 日志与统计

```text
logs_proxy/
├── proxy_summary.txt        # Hive 任务结束时生成
└── traj/
    ├── index.jsonl          # 请求索引与用量
    └── data/2026111314.jsonl  # 每小时一个文件，按请求到达时间命名
```

| 字段 | 用途 |
| --- | --- |
| `id`、`session_id`、`provider` | 定位单次请求、沙箱和供应商 |
| `file`、`offset`、`length` | 从 `traj/` 下的文件按字节位置读取对应正文，长度包含换行符 |
| `req`、`res` | 请求与响应，流式响应含已读取的事件。只保留交付的候选正文。分享前请对请求头和正文脱敏 |
| `total_attempts`、`reject_count` | 实际请求模型的次数和丢弃候选的次数。未丢弃时省略 `reject_count` |
| `reject_fallback` | 仅在耗尽放行时记录。最后一轮计入正常返回，Token 只统计一次 |
| `tok_in`、`tok_out` | 已计入拒采用量。拒采明细为 `reject_tok_in`、`reject_tok_out` |
| `tok_cache_read`、`tok_cache_write` | 缓存读取和写入用量，包含已丢弃候选的缓存用量 |

每个请求只写一条索引。丢弃候选后若请求最终失败，拒采用量并入该失败记录。Hive 对失败请求只汇总输入 Token，完整输出用量可查看网关索引或统计摘要。

在网关启动目录运行统计脚本，可按模型、日期和成败筛选。脚本兼容旧版索引。

```bash
python llm_proxy_lite/print_stats_summary.py --status 全部
```
