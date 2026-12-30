# Workspace 文件边界（Landlock）

目标是让 harness 进程（及其全部子进程）**只能读写 agent workspace**，其余路径
（评测答案、openclaw-task 源码、其他任务数据、`/mnt` 等）读写一律拒绝。

背景与各 harness 配置能力见 `hive_debugs/harness_permission.md`。
结论是大多数 harness 的配置文件给不了「读」边界，因此在进程层统一加一道
Linux Landlock 边界。

## 原理

`src/workspace_guard.py` 在 harness CLI 启动前对它施加 Landlock 规则，再 `exec`
真正的 harness。Landlock：

- 内核级、不可撤销（`PR_SET_NO_NEW_PRIVS` + `restrict_self`）；
- 随 `fork`/`exec` 继承，harness 内部再 spawn 的 bash/node/python 一样受限；
- 不需要 root，不需要容器/namespace。

已验证：内核 6.8 / Landlock ABI 4；workspace 内读写正常，workspace 外
`/root`、`/tmp`（严格模式）读取均返回 `PermissionError`，孙进程同样被拒。

## 策略

| 类别 | 权限 |
|---|---|
| workspace（含 session 子目录） | 读写 |
| harness 自身 home（`~/.claude`、`~/.codex`、`~/.pi/agent`、`~/.dsh`、`~/.config/opencode` 等） | 读写（会话/日志/缓存） |
| 系统目录（`/usr`、`/bin`、`/lib*`、`/etc`、`/opt`、`/proc`、`/sys`、`/dev`） | 只读 + 可执行 |
| `/tmp` | 默认读写（平衡模式） |
| 其他一切（包括 `openclaw-task/`、答案目录、其他任务） | 拒绝 |

默认是「平衡模式」：保留 `/tmp` 与 harness 状态目录，避免 node/npm、CLI
会话落盘把任务跑挂。

### 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `HARNESS_WORKSPACE_GUARD` | 开 | `0/false/off` 关闭边界 |
| `HARNESS_WORKSPACE_GUARD_STRICT` | 关 | `1` 严格模式：不再默认放行 `/tmp`（显式 `rw` 仍生效） |
| `HARNESS_WORKSPACE_GUARD_REQUIRED` | 关 | `1` 时内核不支持 Landlock 直接拒绝启动 harness |
| `HARNESS_WORKSPACE_GUARD_RO` | 空 | 额外只读根，`os.pathsep` 分隔 |
| `HARNESS_WORKSPACE_GUARD_RW` | 空 | 额外可写根，`os.pathsep` 分隔 |
| `HARNESS_WORKSPACE_GUARD_TARGET` | 自动 | harness 源码根（受保护区），tar 部署后建议显式设置 |

## 排障：边界"看起来没生效"

2026-12-29 的 `2612292058-admin2612292054-fd29` 实例就是典型：5 个任务全部
读到 `openclaw-task/llm_proxy_lite/app.py`，没有任何 `Permission denied`。
根因有两条，都已在代码里修掉：

1. **`shutil.which("codex")` 返回 None，shim 静默不创建**。SDK 用的是
   `codex_cli_bin` 里钉死的二进制，不在 PATH 上。现在改用
   `_resolve_codex_binary()`（`codex_cli_bin` → `openai_codex` →
   `shutil.which`），并在失败时打 `ERROR`。
2. **`protected_roots()` 依赖 `__file__`**，tar 部署后 Python 运行时目录
   落在受保护区内被误判，且失败路径静默。现在 target 显式传递。

现场核验方式（任务结束后）：

```bash
cat ~/.codex/workspace/.sessions/<session>/.workspace_guard_status.json
# applied=true 才算生效；不存在 → shim 根本没跑起来
```

日志里应同时出现 `workspace 边界已挂载: <real> -> <shim>` 与
`workspace 边界已启用(landlock vN)`。

## 各 harness 接入点

| Harness | 接入方式 | 边界根 |
|---|---|---|
| Claude Code | `ClaudeAgentOptions.cli_path` 指向 shim | agent workspace；`~/.claude` 读写，workspace 根只读 |
| Codex | `CodexConfig.codex_bin` 指向 shim | `~/.codex`（共享 app-server，含全部 agent workspace/config） |
| DSH | `launch_args_override` 首项换成 shim | session workspace；`~/.dsh` 读写 |
| Pi | 命令行包 `workspace_guard.py` | agent workspace；`~/.pi/agent` 读写，`~/.pi/workspace` 只读 |
| OpenCode | 命令行包 `workspace_guard.py` | agent workspace；`HOME`(=workspace 父级) 读写 |
| TaiChu | 命令行包 `workspace_guard.py` | agent workspace；agent 实例目录 + evidence 读写，其余实例只读 |
| CodeBuddy | `CodeBuddyAgentOptions.codebuddy_code_path` 指向 shim | agent workspace；`~/.codebuddy` 读写 |
| JiuwenSwarm | 走服务端配置（`permissions.external_directory`），本层不包装 | — |

OpenClaw / Hermes / Grok / Jiuwen Claw 未接入（按需求排除）。

## 和 harness 权限（bypass）的关系

两者是不同层：

- `permission_mode=bypassPermissions` / `--always-approve` 只决定 **工具调用是否需要审批**；
- Landlock 决定 **进程能不能碰某个文件**。

因此可以做到「工具自动执行，但文件读写限定在 workspace」：agent 的 Read/Write/
Bash 照常被自动批准并真正运行，只是访问 workspace 外的路径时内核返回 `EACCES`，
模型会看到工具报错。**不需要降级 bypass，也不会产生审批等待。**

## 额外加固

- **受保护路径过滤**：`protected_roots()` 把 harness 源码根（`openclaw-task/`）、
  其父目录（任务级 `config/`、`logs/`、`standard_output/`）、启动 cwd 与
  `~/workspace` 列为受保护。可写根只要与它们有任何重叠就丢弃；只读根只在
  「会成为受保护区祖先」时丢弃（二进制的所在目录在受保护区内则保留 + 告警，
  否则运行时直接崩）。
- **target 不再依赖 `__file__`**：tar 部署后本模块可能不在边界内，因此
  shim 显式传 `--target <repo>`，也可用 `HARNESS_WORKSPACE_GUARD_TARGET` 指定。
- **/dev 白名单**：只放行 `null/zero/full/random/urandom/tty/ptmx/pts/shm`；
  `/dev/mem`、`/dev/kmem`、`/dev/port` 等一律拒绝。
- **/proc 穿越**：实测 `/proc/<pid>/root/...`、`/proc/<pid>/environ` 会被 Landlock
  拒绝（目标不在放行根内），`/proc/self` 正常可用。
- **状态落盘**：边界生效后会在 workspace 写 `.workspace_guard_status.json`
  （`applied`、`landlock_abi`、`rw`/`ro`、kernel、pid），任务结束后可直接核验。
- **启动自检**：`harness_automation.main()` 与 Codex 客户端启动时调用
  `log_status()`，内核不支持会打 `ERROR` 而不是静默放行。

## 已知取舍

0. **原子写**：`~/.claude.json` 这类状态文件是单文件放行，若 CLI 采用
   「同目录临时文件 + rename」的原子写，临时文件会被拒；实测原地写正常。
   遇到落盘失败时，把该文件所在目录（而不是文件）加进 `rw`，或把状态目录
   重定向进 workspace。
1. **平衡模式不是严格的「只有 workspace」**：`/tmp` 与 harness home 仍可写；
   要严格边界用 `HARNESS_WORKSPACE_GUARD_STRICT=1`，并确认 harness 不依赖 `/tmp`。
2. **包安装会失败**：`pip install`/`npm -g` 写到 site-packages/全局目录会被拒；
   agent 需改成装到 workspace（如 `pip install --target`）。
3. **Codex 是共享 app-server**：只能整棵 `~/.codex` 作为边界，做不到 per-agent；
   per-thread 写限制仍由 Codex 自己的 `workspace_write` 负责。
4. **CodeBuddy**：已改用 SDK 的 `codebuddy_code_path` 直接包住其内置
   `codebuddy-headless`，不再依赖 PATH 拦截。
5. **Windows/macOS**：Landlock 不可用，边界自动关闭（保持原行为）。
6. **JiuwenSwarm**：服务端进程，未接本层；用配置层 `permissions` 限制。
