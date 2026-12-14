# AI AGENT 自动化任务系统

本项目是配置驱动的 AI Agent 自动化任务系统，入口统一为
`python harness_automation.py --config <config>`，通过 `harness_type` 切换后端。

一个强大的、配置驱动的自动化系统，用于编排和执行 AI Agent 任务。支持多 Agent 协作、工作空间管理、结果传递等功能。目前支持框架如下：
- OpenClaw
- OpenClaw Local（本地 CLI）
- Hermes
- Claude-Code
- JiuwenClaw
- OpenCode
- Codex
- Pi
- DeepSeek Harness (DSH)
- JiuwenSwarm（TUI 协议）


## 模型 API 转发网关

网关转发模型请求，记录轨迹和 Token 用量。按需[启用逐步拒采](llm_proxy_lite/PROXY_GATEWAY.md#编写拒采脚本)，在执行工具或返回回复前检查模型输出。[网关配置与使用说明](llm_proxy_lite/PROXY_GATEWAY.md)

## 镜像管理
1. openclaw-tui: 
镜像版本：swr.cn-east-4.myhuaweicloud.com/rl_team/openclaw:26.6.6
通过 npm 安装时：
```bash
npm install openclaw@2026.6.6
openclaw --version
openclaw onboard
```
镜像版本v2:
swr.cn-east-4.myhuaweicloud.com/rl_team/openclaw:26.8.2


两者的差异不止 --message-file 一处。我实际用两个版本各跑了一轮 agent，逐项做了比对。

  结论：真正影响代码的只有 1 处，其余是外围变化

  会影响我们代码的

  1. transcript 存储介质变了（已兼容 ✅）

  ┌──────┬─────────────────────────────────────────────────────────────────────────────┐
  │ 版本 │                                  会话历史                                   │
  ├──────┼─────────────────────────────────────────────────────────────────────────────┤
  │ 6.6  │ ~/.openclaw/agents/main/sessions/<sid>.jsonl                                │
  ├──────┼─────────────────────────────────────────────────────────────────────────────┤
  │ 8.2  │ ~/.openclaw/agents/main/agent/openclaw-agent.sqlite 的 transcript_events 表 │
  └──────┴─────────────────────────────────────────────────────────────────────────────┘

  这是最容易踩的一个坑，因为工具调用证据（_extract_new_tool_calls）依赖它。好消息是 _history() 里已经写好了双路径：先试 SQLite，失败就回落到 JSONL。我实测两个版本都返回 rows=2，且样本字段完全一致。这块不用改。

  2. 配置 schema 严格度不同（未处理 ⚠️ ）

  同一份 openclaw_linux.json：

  - 6.6：只报 2 条，而且措辞是「Legacy config keys detected … Run openclaw doctor --fix」，属于警告
  - 8.2：报 6 条，措辞是「OpenClaw config is invalid」，属于硬校验失败

  8.2 新增拒绝的键：meta.lastTouchedAt、browser.profiles.*.color、browser.remoteCdpTimeoutMs / remoteCdpHandshakeTimeoutMs / color、gateway.tailscale.resetOnExit。

  两个版本都因为这份配置跑不了 agents list，但 6.6 对旧键更宽容。这才是切到 26.8.2 时真正会受阻的地方，比 --message-file 严重得多。

  不影响我们代码的

  3. JSON 结果结构（一致 ✅）

  两个版本跑同一句「回复一个字：好」：

  TOP:     ['meta', 'payloads']                     ← 完全相同
  meta:    13 个键，完全相同
  payloads[0]: ['mediaUrl', 'text']                 ← 完全相同
  stopReason: 'stop'                                ← 相同

  agentMeta 里 8.2 多出 assistantTurns、codeModeEngaged、contextTokensSource、costUsd、credentialSource、terminalReceipt，都是新增字段，_parse_result 只读 error/aborted/isError/stopReason/sessionId，全部还在。

  4. agents list --json 输出（一致 ✅）

  两个版本都是 id / workspace / agentDir / bindings / isDefault，一个字不差。

  5. CLI 表面的其它变化（不影响我们）

  - 新增 agent exec 子命令、--thinking ultra
  - 顶层新增 attach/audit/automations/browser/connect/database/exec-approvals，删掉 commitments/crestodian/health
  - config 加了 patch/schema 子命令
  - channel 列表增删了几个（buzz/raft/a2a/reef/qqbot）

  这些都绕开了我们用的 agent --local 路径。

  6. Node 版本要求

  6.6 要 >=22.19.0，8.2 要 >=24.22.1 <25 || >=26.12.1。容器里原来是 24.14.1，卡在中间——既不满足 24.22.1，也不满足 26.12.1。这就是你昨天让我装 node 26 的原因。

  一个待确认的风险

  8.2 的 --local 描述从「requires model provider API keys in your shell」改成了「using configured provider credentials or local CLI logins」。凭据解析路径可能变了，agentMeta.credentialSource
  这个新字段也在暗示这点。我这次实测能正常出结果（provider 配置从 openclaw.json 读到），但如果你们生产环境靠环境变量传 key，值得在切版本前单独验一次。

  建议的下一步

  --message-file 那块代码已经改好并验证了。剩下要让 26.8.2 真跑起来，还差：配置迁移（手工删旧键 vs openclaw doctor --fix）+ 容器里升 openclaw 本体。这两件需要你定方向，要我继续吗？


2. jiuwenswarm：
镜像版本：swr.cn-east-4.myhuaweicloud.com/rl_team/jiuwenswarm:dev-stable-2026.10.22
完整源码安装：
```
python -m pip install "jiuwenswarm @ git+https://gitcode.com/openJiuwen/jiuwenswarm.git@9f21b447874e83f3aff1646b5f9ae70213d33125"

jiuwenswarm==0.2.3（gitcode 源码直装）
jiuwenswarm-init
```

```
requirements.txt

# openclaw harness
openclaw-sdk==2.1.0
aiohttp

# hermes harness
pydantic==2.13.4
certifi==2026.5.20
openai>=1.0
httpx>=0.27
pyyaml
hermes-agent==0.18.2

# claude-code harness
claude-agent-sdk==0.2.144

# codex
openai-codex==0.147.0

# deepseek harness
deepseek-harness-sdk==0.1.1rc1

zstandard
```

## OpenClaw 
> 基于 openclaw-sdk 的配置驱动任务编排框架
| `openclaw_automation.py` | OpenClaw 网关 | WebSocket → `openclaw-sdk` | 已有 OpenClaw 实例 (`ws://127.0.0.1:18789`) | `.openclaw/openclaw.json`全局兜底配置
详见 `src/openclaw_client.py`。

## OpenClaw Local

通过官方 OpenClaw CLI 的 `agent --local --json` 模式执行任务，使用 `--harness openclaw-local` 选择。
模型、凭据和工作区写入 `~/.openclaw/openclaw.json`；从 `PATH` 自动定位官方安装，也可通过 `OPENCLAW_DIR` 指定目录。
复用公共任务编排、技能装配、模拟用户、评估器和轨迹统计。
部署、配置和运行方式见 [OpenClaw Local 集成说明](docs/OPENCLAW_LOCAL_INTEGRATION.md)。

## Hermes
> from run_agent import AIAgent
| `hermes_automation.py`   | 进程内 AIAgent | 直接 `from run_agent import AIAgent` | 想跑 hermes-agent、无网关、最少依赖 | `.hermes/config.yaml`全局兜底配置
详见 `src/hermes_client.py`。

## Claude-Code
> 基于 `claude_agent_sdk` 的进程内 harness — 直接复用官方 `ClaudeSDKClient` / `ClaudeAgentOptions` / `query()`等。
| `from claude_agent_sdk import ClaudeSDKClient` | 需要 `claude` CLI 已安装 (`claude --version`) | `.claude/settings.json`全局兜底配置
详见 `src/claudecode_client.py`。

## OpenJiuwen
> `from openjiuwen.core` | openjiuwen 要显式在白名单里选 provider client（Anthropic / OpenAI / DeepSeek...），不在白名单的字符串兜底成 OpenAI。anthropic-messages 必须写 provider: "Anthropic"| `不支持TOOLS.md, 装配 rails/tools工具说明动态生成` | `~/.openjiuwen/openjiuwen.json `全局兜底
详见 `src/openjiuwen_client.py`。

## JiuwenSwarm（TUI 协议）

通过官方 CLI 同款 `/tui` WebSocket 协议接入，使用 `--harness jiuwenswarm` 选择。
复用公共任务编排、工作区、模拟用户和评估器，无需新增项目依赖。
先在 JiuwenSwarm 原生配置中设置自己的服务地址、密钥和模型，再通过 `agents[].model` 为不同任务选择模型别名或 ID；网关地址与执行模式通过环境变量设置。
部署、手动测试及适用限制见 [JiuwenSwarm 集成说明](docs/JIUWENSWARM_INTEGRATION.md)。

## OpenCode
> 基于本地 OpenCode CLI 的轻量 harness，通过 `opencode run --format json` 执行任务并复用真实 session。
| `opencode run --format json --dir <workspace>` | 需要 `opencode` CLI 已安装并已在 OpenCode 自身配置中设置可用服务 |
详见 `src/opencode_client.py` 和 `configs/config_opencode.json`。模型、provider、endpoint 与凭证默认由 OpenCode 自身配置读取。

## Codex
> 基于官方 `openai-codex` Python SDK。一个 run 维护一个 `AsyncCodex`
> app-server，每个 `(agent_name, session_name)` 维护一个真实 thread；每个 Agent
> 使用独立模板目录，thread 在该目录下按 session 隔离 `cwd`，项目级技能放在 `.agents/skills`。

Codex 直接读取部署前准备好的 `~/.codex/config.toml`。Agent 可通过
`agents[].model` 的 `provider/model` 写法选择服务；详见[Codex SDK 集成说明](docs/CODEX_SDK_INTEGRATION_ASSESSMENT.md)。

## Pi
> 基于 Pi CLI 官方 RPC 模式。每个 `(agent_name, session_name)` 维护一个
> `pi --mode rpc --no-session` 子进程，通过 stdin/stdout JSONL 通信；每个 Agent
> 使用独立模板目录，并在其下按 session 隔离实际 `cwd`。

Pi CLI 和 `~/.pi/agent/models.json`、`settings.json` 由部署环境预先准备。
Agent 可通过 `agents[].model` 的 `provider/model` 写法选择服务；服务地址和明文密钥写在 `models.json`。详见
[Pi RPC 集成说明](docs/PI_RPC_INTEGRATION_ASSESSMENT.md)。

## Grok Build
> 基于官方 Grok Build CLI 的 headless JSON 模式。每个
> `(agent_name, session_name)` 维护一个原生 `sessionId`，后续轮次通过
> `--resume` 续接；模板下按 session 隔离实际 `cwd`，skills 使用
> `.agents/skills`。

Grok 读取部署前准备好的 `$GROK_HOME/config.toml` 和认证信息。`agents[].model`
填写 Grok 模型 alias；harness 不写 endpoint 或密钥。执行目录默认为
`~/.grok-harness/workspace`，与 `$GROK_HOME` 分离。详见
[Grok Build 集成说明](docs/GROK_BUILD_INTEGRATION.md)。


## DeepSeek Harness
> 基于官方 `deepseek-harness-sdk` 和配套 JSON-RPC stdio runtime。每个
> `(agent_name, session_name)` 维护一个长驻 runtime，复用多轮上下文；实际 cwd、
> session 日志和 `.agents/skills` 相互隔离。

DeepSeek 可从 `~/.dsh/settings.yaml` 和 `~/.dsh/.credentials.yaml`读取多 provider、多模型和明文密钥，
Agent 通过simulator_config读取同名 Agent 配置，再从默认配置中 `agents[].model` 的 `provider/model` 选择服务；未提供该文件时回退到
`DEEPSEEK_API_KEY`/`DEEPSEEK_BASE_URL`。官方 runtime 当前只支持 Linux x64/arm64
与 macOS arm64。详见[DeepSeek Harness 集成说明](docs/DEEPSEEK_HARNESS_INTEGRATION.md)。


## 特性

- ✅ **配置驱动** - 通过 JSON/YAML 配置定义所有任务
- ✅ **多 Agent 协作** - 支持多个 Agent 顺序或并行工作
- ✅ **工作空间管理** - 自动管理文件和配置
- ✅ **结果传递** - 后续任务可以引用前面任务的结果
- ✅ **技能管理** - 自动安装和配置 Agent 技能
- ✅ **执行报告** - 自动生成详细的执行报告
- ✅ **类型安全** - 使用 Pydantic 进行配置验证


## 快速开始

### 1. 安装依赖

```bash
# 一份 requirements.txt 涵盖多个后端
pip install -r requirements.txt 
# OpenClaw 2026.6.6 (openclaw-sdk==2.1.0)  
# Hermes Agent v0.18.2 (hermes-agent==0.18.2) 
# Claude Code 2.1.22 (claude-agent-sdk==0.2.144)
# openjiuwen 0.1.0 (openjiuwen==0.1.16)

npm install -g @openai/codex # codex-cli 0.147.0 (SDK: openai-codex==0.147.0)
npm i -g opencode-ai # 1.18.18
npm install -g --ignore-scripts @earendil-works/pi-coding-agent # pi 0.84.3
npm install -g @xai-official/grok # grok build 1.0.5
npx @deepseek-ai/dsh # dsh 0.1.1-rc.2 (deepseek-harness-sdk==0.1.1rc1)
jiuwenswarm-init # jiuwenswarm 初始化
```

### 2. 确保 OpenClaw 运行

```bash
# 检查 OpenClaw 状态
curl http://127.0.0.1:18789/health
```

#### 超时与并发（网关侧配置，长任务/长推理必读）

| 配置键 | 含义 | 建议值 |
| --- | --- | --- |
| `models.providers.<id>.timeoutSeconds` | **LLM 请求超时**——"多久没返回会 `LLM request timed out`"。挂在 provider 上，不是 `agents.defaults.llm`（该键会被网关拒：`Unrecognized key: "llm"`） | `600`（长推理可再调大） |
| `agents.defaults.timeoutSeconds` | agent 单轮总超时（与 harness 下发的 timeoutMs 对齐） | `7200` |
| `agents.defaults.subagents.runTimeoutSeconds` | 子 agent 运行超时 | `7200` |
| `agents.defaults.maxConcurrent` | 同时运行的**顶层 agent** 数；调小可降低 `session file changed ... embedded prompt lock` 会话锁冲突。|
| `agents.defaults.subagents.maxConcurrent` | 一个 agent 能并发拉起的**子 agent** 数；做 PPT 等靠子 agent 并发的任务用的是这个，**保持高值** | `8` |


### 3. 创建配置文件

创建 `config.json`:

```json
{
  "agents": [
    {
      "name": "assistant",
      "system_prompt": "You are a helpful AI assistant."
    }
  ],
  "queries": [
    {
      "agent_name": "assistant",
      "text": "Hello! Please introduce yourself."
    }
  ]
}
```

### 4. 运行

```bash
# 同一份 config.json,多harness兼容
python python harness_automation.py --config configs/config_simple.json --harness openclaw/hermes/claude-code/openjiuwen/opencode...
```

## 文档

| 文档 | 说明 |
|---|---|
| [OPENCLAW_LOCAL_INTEGRATION.md](docs/OPENCLAW_LOCAL_INTEGRATION.md) | OpenClaw Local 部署、配置与运行验收 |
| [OPENCODE_INTEGRATION.md](OPENCODE_INTEGRATION.md) | OpenCode 接入方式、opencode.json、workspace、skill、session |
| [TASK_STATUS_STATS.md](TASK_STATUS_STATS.md) | 任务轨迹统计 |
| [CONFIG_STRUCTURE.md](CONFIG_STRUCTURE.md) | 配置结构说明 |
| [QUICKSTART.md](QUICKSTART.md) | 快速开始 |
| [DESIGN.md](DESIGN.md) | 架构与设计 |
| [DIRECTORY_STRUCTURE.md](DIRECTORY_STRUCTURE.md) | 目录结构 |
| [PROJECT_SUMMARY.md](PROJECT_SUMMARY.md) | 项目总结 |
| [CHANGELOG.md](CHANGELOG.md) | 变更记录 |

## 项目文件

| 文件 | 说明 |
|------|------|
| `harness_automation.py` | 主程序 - 核心自动化引擎 |
| `configs/` | 示例集合 |
| `test/` | 测试实例集合 |
| `DESIGN.md` | 设计文档 - 完整的技术文档 |
| `QUICKSTART.md` | 快速开始 - 入门指南 |
| `README.md` | 本文件 - 项目概述 |

### 基础配置示例

| 文件 | 说明 |
|------|------|
| `example_config.json` | 完整示例 - 研究+写作流水线 |
| `config_simple.json` | 简单示例 - 基础问答 |
| `config_user.json` | 调用user_simulator模型 |
| `config_simple_eval.json` | 新增evaluator-agent |

### Hermes 端文件 (一体化新增)

| 文件 | 说明 |
|------|------|
| `hermes_automation.py` | 进程内 AIAgent 前端，与 `openclaw_automation.py` 等价 |
| `hermes_utils/hermes_client.py` | `HermesClient` / `HermesAgent` 库封装 (lazy import `run_agent.AIAgent`) |
| `hermes_utils/__init__.py` | 独立包,跟 `utils/` 并列;避免跟 hermes-agent 顶层 `utils.py` 重名 |
| `docs/README_HERMES.md` | Hermes 后端的详细说明、配置示例、跨框架兼容字段 |
| `test/smoke_test.py` | Hermes 离线冒烟（imports / 配置校验 / 变量替换） |
| `test/test_hermes_client.py` | Hermes 端到端: 真实拉起 AIAgent 跑一条 query |

## 测试矩阵（n Harness × 3 配置）

系统支持 n 种 harness 后端和 3 种配置模式的自由组合，共 3n 种场景。核心配置文件为：

| 配置文件 | 模式 | `use_simulator` | `evaluate` |
|----------|------|:-:|:-:|
| `config_simple.json` | 单轮测试 | `false` | 无 |
| `config_user.json` | + User Simulator | `true` | 无 |
| `config_simple_eval.json` | + Evaluator | `true` | 有 |

### n × 3 矩阵

| | `config_simple.json` | `config_user.json` | `config_simple_eval.json` |
|---|---|---|---|
| **OpenClaw** | 单轮问答 | 多轮 + simulator | 多轮 + simulator + evaluator |
| **Hermes** | 单轮问答 | 多轮 + simulator | 多轮 + simulator + evaluator |
| **ClaudeCode** | 单轮问答 | 多轮 + simulator | 多轮 + simulator + evaluator |
| **OpenJiuwen** | 单轮问答 | 多轮 + simulator | 多轮 + simulator + evaluator |
| **OpenCode** | 单轮问答 | 多轮 + simulator | 多轮 + simulator + evaluator |

### 运行方式

```bash
python python harness_automation.py --config configs/config_simple.json --harness openclaw/hermes/claude-code/openjiuwen/opencode...
```

### 三种配置模式

| 模式 | 说明 |
|------|------|
| **单轮测试** | 单轮问答，无 simulator 无 evaluator |
| **+ User Simulator** | 多轮对话，simulator 扮演用户并仲裁 Task_Done/Failed |
| **+ Evaluator** | 多轮对话 + 第三方 evaluator 逐轮评估，反馈回流 simulator |

### 模型配置差异

| Harness | 模型路由 | 模型串格式 | `provider` 字段 |
|---|---|---|---|
| **OpenClaw** | 网关 `agents_update` | `provider/model`（如 `api-proxy-deepseek/deepseek-v4-flash`） | 必填 |
| **Hermes** | `AIAgent` 构造参数 | 裸模型名（如 `deepseek-v4-flash`） | 不需要 |
| **ClaudeCode** | 环境变量 `ANTHROPIC_MODEL` | 裸模型名 | 不需要 |
| **OpenJiuwen** | `simulator_config[agent]`，其次 `~/.openjiuwen/openjiuwen.json` 的 `agents.<name>` 和 `default` | 裸模型名 | 可省略（默认 OpenAI）；原生 provider 需使用白名单名称 |
| **OpenCode** | OpenCode 自身配置；可选 CLI `--model` 覆盖 | `provider/model` | 覆盖时必填 |

`user_proxy_model.json` 统一调配各 agent 的模型。OpenClaw 场景需要配 `provider` 字段拼接 `provider/model`，其他 harness 忽略该字段：

```json
{
  "evaluator": {
    "model": "deepseek-v4-flash",
    "provider": "api-proxy-deepseek",
    "base_url": "http://...",
    "api_key": "sk-..."
  }
}
```

## 使用示例

### 基础使用

```python
import asyncio
from openclaw_automation import main

# 从配置文件运行
asyncio.run(main(config_file="config.json"))
```

### 编程方式

```python
from openclaw_automation import OpenClawAutomation, AutomationConfig, AgentConfigItem, QueryItem

config = AutomationConfig(
    agents=[
        AgentConfigItem(
            name="writer",
            system_prompt="You are a professional writer."
        )
    ],
    queries=[
        QueryItem(
            agent_name="writer",
            text="Write a short story about AI"
        )
    ]
)

automation = OpenClawAutomation(config)
results = await automation.run()
```

### 多 Agent 协作

```json
{
  "agents": [
    {"name": "researcher", "system_prompt": "You research topics."},
    {"name": "writer", "system_prompt": "You write articles."},
    {"name": "editor", "system_prompt": "You edit content."}
  ],
  "queries": [
    {"agent_name": "researcher", "text": "Research: AI trends"},
    {"agent_name": "writer", "text": "Write article: {result_researcher}"},
    {"agent_name": "editor", "text": "Edit: {result_writer}"}
  ]
}
```

## 运行示例

```bash
# 查看所有示例
python examples.py

# 运行特定示例
python examples.py 1   # 简单使用
python examples.py 4   # 内容创作流水线
python examples.py 9   # 并行执行
```

## 运行测试

```bash
# 运行所有测试
python test_automation.py

# 运行特定测试
python test_automation.py "配置模型"
python test_automation.py "工作空间"
```

## 配置结构

### 完整配置示例

```json
{
  "system": {
    "platform": ["windows", "linux"],
    "python": "3.11",
    "tools": []
  },
  "input_dir": {
    "skill_dir": {
      "skill_name": "/path/to/skill"
    },
    "user_dir": "/path/to/user/configs"
  },
  "agents": [
    {
      "name": "agent_name",
      "config": ["USER.md", "SOUL.md"],
      "skills": ["skill_name"],
      "system_prompt": "System prompt text",
      "model": "claude-3-5-sonnet"
    }
  ],
  "queries": [
    {
      "agent_name": "agent_name",
      "text": "Query text with {result_other_agent} variables",
      "session_name": "main",
      "timeout": 300
    }
  ],
  "gateway_ws_url": "ws://127.0.0.1:18789/gateway",
  "api_key": null,
  "workspace_base": "./workspaces"
}
```

### 最小配置

```json
{
  "agents": [
    {"name": "bot", "system_prompt": "You are helpful."}
  ],
  "queries": [
    {"agent_name": "bot", "text": "Hello"}
  ]
}
```

### 多轮任务示例

在现有任务配置的 `queries[]` 中，为需要用户模拟器追问的题目添加 `multi_turn`。
下面是配置片段，合并到现有任务即可；原有 `agents`、依赖材料和 `evaluate` 配置不变。

```json
{
  "simulator_config": "configs/user_proxy_model.json",
  "user_max_turn": 5,
  "queries": [
    {
      "agent_name": "main",
      "session_name": "task_001",
      "text": "先汇总工作区里的销售表，告诉我各区域的销售额。",
      "use_simulator": true,
      "multi_turn": {
        "full_goal": "完成区域销售汇总和异常分析，生成可复核的 Excel 报告。",
        "guide": [
          "看到区域汇总后，再要求分析异常数据并说明依据。",
          "如果发现月份缺失，要求标明缺口，不要自行补齐。",
          "分析完成后，再要求生成包含汇总和必要明细的 Excel。"
        ]
      }
    }
  ]
}
```

- `text` 是主 Agent 的首轮消息，应足以开工，不用把后续要求全部提前写出来。
- `full_goal` 是完整目标；`guide` 写后续需求、触发条件或修订意图。两者只提供给用户模拟器。模拟器根据 Agent 的实际回复，在同一个会话里自然追问，不逐条照念，也不补造材料或事实。
- **顶层 `user_max_turn` 控制轮次上限**，默认 `5`，显式多轮任务至少设为 `2`。上限包含首轮，任务完成可提前结束。需要三次独立追问时，应至少留四轮；预算耗尽不等于任务完成。
- 使用 `multi_turn` 时不要关闭 `use_simulator`，并确保平台提供的 `simulator_config` 包含可用的 `user_simulator` 模型配置。
- 不带 `multi_turn`（或为 `null`）的任务沿用原行为和顶层 `user_max_turn`，不需要迁移。

## 核心组件

### ConfigLoader

加载和验证配置文件

```python
config = ConfigLoader.load_from_file("config.json")
config = ConfigLoader.load_from_dict({...})
```

### WorkspaceManager

管理 Agent 工作空间

```python
workspace_mgr = WorkspaceManager("./workspaces")
workspace = workspace_mgr.get_agent_workspace("agent_name")
```

### AgentManager

创建和管理 Agents

```python
agent_mgr = AgentManager(client, workspace_mgr)
await agent_mgr.setup_agent(agent_config)
agent = agent_mgr.get_agent("agent_name")
```

### QueryOrchestrator

编排查询执行

```python
orchestrator = QueryOrchestrator(agent_mgr)
results = await orchestrator.execute_queries(queries)
orchestrator.generate_report("report.txt")
```

### OpenClawAutomation

主控制器

```python
automation = OpenClawAutomation(config)
results = await automation.run()
```

### Evaluator(第三方裁判)

为某个 query 配置独立 evaluator，逐评审点基于**可核验证据**(tool_calls + 磁盘真相文件)评估
agent 表现，并把反馈喂回 user_simulator（simulator 仍拍板）。

#### 架构概览

```
execute_queries() 每轮循环
  |
  +-- agent.execute(query) --> agent_reply
  |
  +-- process_turn()
  |     +-- evaluator.evaluate_turn() --> EvaluationResult
  |           +-- Scorer.score(rubric_checks) --> completion (确定性算出，非模型自报)
  |           +-- format_feedback(result) --> evaluator_feedback (文本)
  |
  +-- simulator.chat(agent_reply, evaluator_feedback) --> 下一轮 user_query 或 Task_Done/Failed
```

**User Simulator** 和 **Evaluator** 的关键区别：

| | User Simulator | Evaluator |
|---|---|---|
| API 通道 | 自建 OpenAI client，独立于 harness | 走 harness 的 agent 通道（openclaw/hermes/claudecode） |
| 配置位置 | `simulator_config` JSON 的 `user_simulator` 段 | `agents[]` 声明 + `queries[].evaluate` 块 |
| 角色 | 最终仲裁者（拍板 Task_Done/Failed） | 顾问（软反馈，无硬否决权） |

#### 配置方式

在 query 上加 `evaluate` 块，并在顶层 `agents` 声明裁判 agent：

```json
{
  "agents": [
    { "name": "main" },
    { "name": "evaluator", "model": "deepseek-v4-flash" }
  ],
  "queries": [{
    "agent_name": "main",
    "text": "...",
    "evaluate": {
      "agent_name": "evaluator",
      "eval_step": 1,
      "to_simulator": true,
      "rubrics": ["准则1", "准则2"]
    }
  }]
}
```

#### evaluate 块字段

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `agent_name` | str | `"evaluator"` | 评估器 agent 名称（须在 agents 列表中声明，且不等于执行 agent） |
| `session_name` | str? | null | 评估器会话名；null 则复用 query 的 session_name |
| `eval_step` | int | `1` | 每 N 轮评估一次；同时也是投喂窗口大小 |
| `to_simulator` | bool | `false` | 是否将评估反馈回流给 simulator |
| `isolate_eval_files` | bool | `true` | 执行期间是否从磁盘隔离 oracle/rubrics 文件（防 agent 读到答案） |

#### Rubric 配置：两种方式

**方式一：内联字符串 `rubrics`**（简单场景，不依赖外部文件）

```json
"evaluate": {
  "agent_name": "evaluator",
  "rubrics": [
    "[gate] 回答包含核心概念",
    "[final] 给出了代码实现",
    "[per_turn] 回答语种与用户 query 一致"
  ]
}
```

内联 rubrics 会自动归一化：id 补为 R1/R2/...，evaluator 设为 `llm_judge`，所有条目按 `when=final` 处理（文本中的 `[gate]` 等标记仅作语义提示，不自动解析）。Scorer 将所有非 gate rubric 归入单桶等权。

**方式二：外部引用 `rubrics_ref` + `scoring_ref`**（精细控制，需要 `user_dir`）

```json
"input_dir": {
  "user_dir": { "path": "configs" }
},
"queries": [{
  "evaluate": {
    "agent_name": "evaluator",
    "rubrics_ref": "eval_rubrics.json#/rubrics",
    "scoring_ref": "eval_rubrics.json#/scoring",
    "oracle_ref": "oracle.json"
  }
}]
```

引用的 rubrics 文件示例（如 `eval_rubrics.json`）：

```json
{
  "rubrics": [
    {
      "id": "G1",
      "when": "gate",
      "evaluator": "llm_judge",
      "text": "回答包含核心概念"
    },
    {
      "id": "C1",
      "when": "final",
      "evaluator": "oracle_cmp",
      "text": "数值结果与标准答案一致",
      "formula": "|agent_value - oracle_value| <= 0.01",
      "gt_ref": "derived.mean_wage"
    },
    {
      "id": "PT1",
      "when": "per_turn",
      "evaluator": "llm_judge",
      "text": "回答语种与用户 query 一致"
    }
  ],
  "scoring": {
    "gate_zero": true,
    "weights": {
      "correctness": 0.7,
      "presentation": 0.3
    },
    "bucket_map": {
      "correctness": ["C1"],
      "presentation": ["PT1"]
    }
  }
}
```

**两种方式互斥**：`structured_rubrics`（来自 `rubrics_ref`）优先；为空才回退到内联 `rubrics`。

#### Rubric 字段说明

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | str | 唯一标识，如 G1、C1、PT1 |
| `when` | `gate` / `final` / `per_turn` | 评分角色（见下方说明） |
| `evaluator` | str | 判定方式：`llm_judge`（LLM 判断）/ `oracle_cmp`（与标准答案比对）/ `program`（公式判定） |
| `text` | str | 自然语言描述 |
| `formula` | str? | 半形式化判据（伪代码 DSL，供 evaluator 参考） |
| `gt_ref` | str? | oracle 中对应 ground-truth 字段的引用路径 |

#### `when` 的三种类型

| `when` | 含义 | 评分行为 |
|--------|------|---------|
| `gate` | 门禁 / 一票否决 | 任何一条 gate 判 0 -> **整体 completion 直接归零** |
| `final` | 最终加权项 | 归入对应 bucket，按桶内通过比例 x 权重计算得分 |
| `per_turn` | 每轮加权项 | 评分逻辑与 final 一致，语义上提示 evaluator 每轮都检查 |

#### Scoring 评分机制

评分公式：

```
completion = (所有gate的乘积) x SUM[ bucket权重 x (桶内通过数 / 桶内总数) ]
```

示例（3 gate + 4 桶）：

```
G1=1, G2=1, G3=0  -->  completion = 0（gate 一票否决）

G1=1, G2=1, G3=1 的情况下：
  correctness(w=0.6): C1=1, C2=1, C3=0  --> 0.6 x 2/3 = 0.4
  provenance(w=0.2):  P1=1              --> 0.2 x 1/1 = 0.2
  process(w=0.2):     PT1=1, PT2=0      --> 0.2 x 1/2 = 0.1
  --> completion = 0.4 + 0.2 + 0.1 = 0.7
```

空桶（`rubric_ids` 为空）不参与归一化。

#### oracle_ref（可选）

指向 ground-truth JSON 文件（相对于 `user_dir.path`），内容会注入 evaluator prompt 供 `oracle_cmp` 类 rubric 比对：

```json
{
  "derived": {
    "mean_wage": 8060.0,
    "r_edu_wage": 0.9483,
    "edu_wage_significant_at_05": true
  }
}
```

#### 配置示例

| 配置文件 | 场景 | rubric 方式 |
|----------|------|------------|
| `configs/config_simple_eval.json` | 快排算法题，快速验证 | `rubrics_ref` 引用 `simple_eval_rubrics.json` |
| `configs/config_evaluator.json` | 经济中心问答，内联 rubrics | 内联 `rubrics` 字符串 |
| `configs/config_eval.json` | 科研数据分析，完整评估 | `rubrics_ref` + `scoring_ref` + `oracle_ref` |

#### 测试

```bash
# Scorer 纯逻辑测试（不调 API）
python test/test_evaluator.py --mode scorer

# 端到端测试（调 evaluator 模型 API）
python test/test_evaluator_e2e.py --mock-reply good
python test/test_evaluator_e2e.py --mock-reply bad
```

#### 日志

每次评估落盘到 `logs/evaluator_use.log`（JSON lines），包含：
- rubric 逐条 0/1 结果、evidence 引证
- Scorer 算出的 completion / gate_status / bucket_scores
- 投喂窗口范围（window_turns）、prompt 字符数
- 轨迹落盘到 `logs/trajectories/{run_id}/{session_name}.json`

#### 设计要点

- **持久 agent + 每轮 reset 会话**：同一 query 各轮复用同一 evaluator agent，但每次评估前 reset 清空会话防判词自我锚定
- **有界压缩投喂**：每次只投 `origin_query + rubrics + 最近 eval_step 轮 + 产物指针`，不投全量历史
- **completion 由 Scorer 算出**（确定性聚合），不信任模型自报的 completion 值
- **文件隔离**：执行前删除 oracle/rubrics（防 agent 作弊），执行后还原

## 变量替换

在查询文本中使用 `{result_<agent_name>}` 引用之前的结果：

```json
{
  "queries": [
    {"agent_name": "agent1", "text": "Do task 1"},
    {"agent_name": "agent2", "text": "Continue from: {result_agent1}"},
    {"agent_name": "agent3", "text": "Combine: {result_agent1} and {result_agent2}"}
  ]
}
```

## 适用场景

### 内容创作

研究 → 写作 → 编辑 → SEO 优化

### 代码审查

代码分析 → 测试生成 → 文档编写

### 数据分析

数据收集 → 分析 → 报告生成

### 翻译本地化

翻译 → 审校 → 文化适配

### 自动化工作流

任意多步骤的 AI 任务编排

## 系统架构

```
┌─────────────────────────────────────────┐
│          配置文件 (JSON/YAML)            │
└────────────────┬────────────────────────┘
                 │
                 ▼
┌─────────────────────────────────────────┐
│         ConfigLoader (配置加载)          │
└────────────────┬────────────────────────┘
                 │
                 ▼
┌─────────────────────────────────────────┐
│    OpenClawAutomation (主控制器)        │
└────────────────┬────────────────────────┘
                 │
        ┌────────┼────────┐
        │        │        │
        ▼        ▼        ▼
  ┌─────────┬─────────┬─────────┐
  │Workspace│ Agent   │ Query   │
  │ Manager │ Manager │Orchestr.│
  └─────────┴─────────┴─────────┘
        │        │        │
        └────────┼────────┘
                 │
                 ▼
┌─────────────────────────────────────────┐
│      openclaw-sdk (OpenClawClient)      │
└────────────────┬────────────────────────┘
                 │
                 ▼
┌─────────────────────────────────────────┐
│          OpenClaw Instance              │
└─────────────────────────────────────────┘
```

## 最佳实践

### 1. 配置管理

- ✅ 使用版本控制管理配置
- ✅ 敏感信息使用环境变量
- ✅ 为不同环境创建不同配置

### 2. Agent 设计

- ✅ 职责单一明确
- ✅ 使用描述性名称
- ✅ 提供清晰的系统提示词

### 3. 查询编排

- ✅ 拆分复杂任务
- ✅ 合理使用结果传递
- ✅ 设置适当超时

### 4. 工作空间

- ✅ 保持整洁
- ✅ 有意义的文件名
- ✅ 定期清理

### 5. 错误处理

- ✅ 捕获和记录异常
- ✅ 提供明确错误信息
- ✅ 实现优雅降级

## 故障排查

### 连接失败

```bash
# 检查 OpenClaw
curl http://127.0.0.1:18789/health

# 检查配置
cat config.json | grep gateway_ws_url
```

### Agent 创建失败

确保 Agent 名称唯一，或先删除已存在的 Agent。

### 技能安装失败

手动安装技能或检查 SDK 版本。

### 执行超时

增加 `timeout` 配置值。

## 环境要求

- Python 3.11+
- openclaw-sdk
- pydantic >= 2.0
- 运行中的 OpenClaw 实例

## 可选依赖

```bash
pip install pyyaml  # YAML 配置支持
```

## 开发

### 启用调试日志

```python
import logging
logging.basicConfig(level=logging.DEBUG)
```

### 运行测试

```bash
python test_automation.py
```

### 贡献

欢迎提交 Issue 和 Pull Request！

## 性能优化

### 1. 并行执行

对独立任务使用并行执行：

```python
results = await asyncio.gather(*tasks)
```

### 2. 使用缓存

```python
from openclaw_sdk.cache import InMemoryCache
cache = InMemoryCache(ttl=3600)
```

### 3. 优化工作空间

只复制必要的文件和技能。

## 扩展开发

### 自定义组件

可以继承和扩展核心组件：

```python
class CustomWorkspaceManager(WorkspaceManager):
    def setup_agent_files(self, ...):
        # 自定义逻辑
        super().setup_agent_files(...)
```

### 添加钩子

在关键点添加自定义逻辑：

```python
class CustomOrchestrator(QueryOrchestrator):
    async def execute_queries(self, queries):
        # 执行前钩子
        await self.before_execution()

        results = await super().execute_queries(queries)

        # 执行后钩子
        await self.after_execution(results)

        return results
```

## 版本历史

- **v1.0.0** (2026-03-05)
  - 初始版本
  - 基础配置加载
  - 多 Agent 支持
  - 查询编排
  - 工作空间管理
  - 结果传递
  - 执行报告

## 许可证

MIT License

## 致谢

基于 [openclaw-sdk](https://github.com/masteryodaa/openclaw-sdk) 构建。

## 链接

- OpenClaw: https://github.com/openclaw
- openclaw-sdk: https://github.com/masteryodaa/openclaw-sdk
- 文档: 查看 `DESIGN.md` 和 `QUICKSTART.md`

## 支持

如有问题，请：

1. 查看 `DESIGN.md` 中的故障排查部分
2. 运行 `python test_automation.py` 检查环境
3. 查看示例代码 `examples.py`
4. 提交 Issue

---

**祝您使用愉快！** 🚀
