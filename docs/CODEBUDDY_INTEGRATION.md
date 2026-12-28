# CodeBuddy（CodeBuddy Code）接入设计

本文描述如何在 `openclaw-task` 中接入 CodeBuddy。实现目标是让 CodeBuddy 像 Pi、Grok、Claude Code 一样，被统一执行器 `src.executor.execute_queries` 调度，并同时支持 Linux / Harmony（POSIX）和 Windows。

客户端基于官方 Python SDK `codebuddy-agent-sdk`，与 `src/claudecode_client.py` 同构：每个 `(agent_name, session_name)` 持有一个长连接的 `CodeBuddySDKClient`，多轮对话在同一连接内完成，连接被回收后用原生 `session_id` 走 `resume` 续接。

## 1. 安装

官方文档：

- Quickstart: <https://www.workbuddy.ai/docs/workbuddy/Quickstart>
- Python SDK: <https://www.workbuddy.ai/docs/zh/cli/sdk-python>

```bash
pip install codebuddy-agent-sdk==0.3.321
```

已写入 `requirements.txt`。SDK 按平台发布 wheel，运行所需的二进制由 wheel 自带。

验证：

```bash
python -c "import codebuddy_agent_sdk as s; print(s.__version__)"
```

## 2. 登录与配置

非交互/自动化场景使用部署阶段已登录的 `~/.codebuddy`，或显式提供：

```bash
export CODEBUDDY_API_KEY=...
export CODEBUDDY_BASE_URL=...   # 可选，企业网关
```

用户级配置目录：

- Linux / Harmony：`~/.codebuddy`
- Windows：`%USERPROFILE%\.codebuddy`
- 可用 `CODEBUDDY_CONFIG_DIR` 覆盖

SDK 默认不加载文件系统配置。本项目显式设置 `setting_sources=["user", "project"]`，
让镜像里的登录态 / 默认模型继续生效。

工作区级配置（由本项目的 workspace 管理器创建）：

```text
<workspace>/.codebuddy/
└── skills/          # 任务技能
<workspace>/CODEBUDDY.md  # 可选项目记忆/规则
```

## 3. 启动方式

每个 `(agent_name, session_name)` 创建一个 `CodeBuddySDKClient`：

- `connect(prompt=None)` 建立长连接（首次 `query()` 时才做 initialize 握手）
- 同一 session 的多轮请求复用该连接，由 SDK 维护会话状态
- `permission_mode="bypassPermissions"` 全自动执行
- `cwd` 指向 session 独立目录

### 3.1 多轮会话

首轮 `ResultMessage.session_id` 即原生 session ID，保存在 `CodebuddyAgent.session_id`。

连接因超时/异常被 `close()` 回收后，下一次 `execute()` 重建连接时通过
`CodeBuddyAgentOptions.resume=<session_id>` 续接已持久化的会话（session JSONL 按
`<HOME>/.codebuddy/projects/<cwd>/<session_id>.jsonl` 落盘）。

### 3.2 Windows 与 Linux 的差异

没有客户端分支：SDK 的平台 wheel 自带运行所需二进制，
`CodeBuddySDKClient` 负责子进程启动与清理（`anyio.open_process`）。

### 3.3 禁用内置模型解析

自定义模型 id 与内置模型同名（如 `kimi-k3`）时，CLI 会优先用内置模型并走官方账号
鉴权，`models.json` 里的 url/apiKey 被忽略。客户端默认给子进程设置
`CODEBUDDY_DISABLE_BUILTIN_MODELS=1`（等价于手工 export）；已显式 export 的值优先。

## 4. 核心执行步骤

`src/codebuddy_client.py` 的执行流程：

1. 为每个 `(agent_name, session_name)` 创建独立 session cwd：
   `<agent workspace>/.sessions/<session_name>`，首次从模板 workspace 复制文件与
   `.codebuddy/skills`。
2. 构造 `CodeBuddyAgentOptions`：
   - `permission_mode="bypassPermissions"`
   - `setting_sources=["user", "project"]`
   - `cwd=<session cwd>`
   - `model`（agent 配置 / override）
   - `system_prompt=AppendSystemPrompt(append=...)`
   - `env`（模型覆盖、沙箱开关、禁用自动更新）
   - `resume=<session_id>`（仅重连时）
3. `sdk.connect()` 建立长连接；`sdk.query(prompt)` 发送本轮输入。
4. `sdk.receive_messages()` 消费消息并映射为统一结构：
   - `AssistantMessage`：拼接 `TextBlock`、记录 `ToolUseBlock`
   - `UserMessage`：按 `tool_use_id` 用 `ToolResultBlock` 回填工具输出
   - `SystemMessage`：`api_retry` 等状态码用于错误分类
   - `ResultMessage`：最终答案、`is_error`、`subtype`、usage、cost、session id
   - `ErrorMessage`：流级错误
5. 将最终答案与工具调用映射为统一 `ExecutionResult`。
6. 超时/取消/异常时 `close()` 回收子进程，返回 `success=False`。
7. 通过 `execute_with_api_recovery` 接入统一 API 恢复与重试。

### 4.1 超时与 anyio scope 约束

SDK 内部用 anyio task group 管理子进程，`connect()` 返回后这些 cancel scope
仍然开着，因此：

- 不能用 `asyncio.wait_for`（会把 `connect()` 放进新 task，之后 disconnect 报
  “exit cancel scope in a different task”）
- 不能在 `connect()` 外面套 `anyio.fail_after`（LIFO 被破坏）
- 统一使用 Python 3.11+ 的 `asyncio.timeout`：在原 task 内定时取消，不参与
  anyio 的 cancel scope 栈
- `CodebuddyClient.close()` 顺序关闭各 agent，不能用 `asyncio.gather`（每个
  `close()` 会落到不同 task）

### 4.2 统一结果字段

| SDK Message | ExecutionResult |
|---|---|
| `ResultMessage.result` / Assistant `TextBlock` | `content` |
| `ResultMessage.is_error` / `subtype` | `success` / `stop_reason` |
| `ResultMessage.session_id` | `session_id` |
| `ResultMessage.usage` | `usage`（dataclass → dict） |
| `ResultMessage.total_cost_usd` | `total_cost_usd` |
| assistant `tool_use` + user `tool_result` | `tool_calls` |

`stop_reason` 映射：`subtype in ("", "success")` → `complete`，其他 subtype 原样保留；
执行器会把非 `complete` 视为证据可能不完整。

## 5. 环境变量

客户端仅在 SDK 子进程环境中设置以下变量，不修改全局环境：

| 变量 | 值 | 原因 |
|---|---|---|
| `CODEBUDDY_IS_SANDBOX` | `1` | 隔离沙箱内全自动执行，避免高风险确认 |
| `DISABLE_AUTOUPDATER` | `1` | 禁止自更新（SDK 默认也会设置） |
| `CODEBUDDY_CODE_DISABLE_BACKGROUND_TASKS` | `1` | 客户端的执行循环按轮消费消息，禁用后台任务 |
| `CODEBUDDY_MODEL` | agent override | 评测模型覆盖 |
| `CODEBUDDY_BASE_URL` | agent override | 企业网关/代理 |
| `CODEBUDDY_API_KEY` | agent override | 模型 API key |

部署阶段已登录的 `~/.codebuddy` 继续用于认证与默认模型。
如果要接自己的模型 ID / 网关，需要 models.json：
```json
  {
    "models": [
      {
        "id": "qwen3.5-397b",
        "name": "Qwen3.5 397B",
        "url": "http://your-gateway:8080/v1",
        "apiKey": "sk-xxx"
      }
    ],
    "availableModels": ["qwen3.5-397b"]
  }
```
- 全局：~/.codebuddy/models.json

## 6. 安全边界

- `CODEBUDDY_IS_SANDBOX=1` 只允许在隔离、无生产凭据的任务沙箱内使用。
- 不在宿主机或可访问生产环境的工作区启用。
- 如果部署环境不允许全量放行，可通过 `CodebuddyClient(is_sandbox=False)` 关闭该变量，
  但仍保留 `permission_mode="bypassPermissions"`（评测沙箱需要无人值守）。

## 7. 接入点

- `src/codebuddy_client.py`：SDK 连接管理、消息映射、workspace / agent 管理。
- `harness_automation.py`：
  - `_setup_workspaces()` 增加 `workbuddy` 的 `CodebuddyWorkspaceManager`
  - `run()` 增加 `workbuddy` 分发
  - `_run_codebuddy()` 与 Pi/Grok 相同的统一执行流程
- `src/executor.py::_make_options()` 增加 `src.codebuddy_client` 的 options 映射。
- `requirements.txt`：新增 `codebuddy-agent-sdk==0.3.321`。

## 8. 验证计划

1. `py_compile` 检查所有改动。
2. 导入 SDK：`build_codebuddy_client()` 正常返回，`__aenter__` 打印 SDK 版本。
3. 错误路径：不可达 `CODEBUDDY_BASE_URL` 时返回 `success=False`、`api_error_status=502`、
   原始错误文本完整保留。
4. 多轮与续接：同一 session 连续两次 `execute()` 复用连接；`close()` 后再次执行
   走 `resume` 并保持同一 `session_id`。
5. 超时：不可达端点 + `timeout_seconds` 返回 `stop_reason="timeout"`，进程干净退出。
6. 真实成功路径需在已登录 CodeBuddy 的 Linux/Windows 沙箱中验证。
