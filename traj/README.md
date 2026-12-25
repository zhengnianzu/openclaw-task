# 在 Hive 中查看 Roller 轨迹

任务结束时，沙箱自动转换轨迹，原有日志和会话文件照常保留。在 Hive 的「沙箱交付物」下载 `logs/`，就能同时查看 `roller/` 和 [`panguml/`](panguml/README.md)。点击下载只会取回已有文件。

## 用查看器读一遍任务

1. 解压交付物，用浏览器打开本地的 [viewer.html](viewer.html)，点 **打开文件夹**，选 `logs/`。只看 Roller 也可直接选 `roller/`。查看器在本机读取，不上传文件。
2. 在左侧选任务和会话，中间点 **ACTF** 看完整步骤。鼠标停在文件标签或分段上可看说明。点 **只看含图记录** 查图片，输入工具调用 ID 可定位调用和返回。
3. 点上排 **R** 看 Roller 分段，下排 **P** 看 PanguML 窗口。点 **ACTF 全程** 回到主线。两排能对齐时，选中一段会同时标出另一排对应的范围。

| 想确认什么 | 在右侧「执行详情」里看 |
|---|---|
| 哪一轮有评分？ | **概览** → 展开任务评审，查完成度和判据。`ok` 只表示轨迹导入成功 |
| 为什么从这里切开？ | **分段差异** → 选择相邻两段，比较工具参数、历史正文或压缩前后的记录 |
| 子助手真的执行了吗？ | **子助手树** → 查委派、回传和子会话，点事件跳到原文 |
| 数据有没有缺失？ | **完整性检查** → 核对工具 ID、训练目标数、截断步骤、窗口编号和评分。若有评审问题匹配不到已导入的 ACTF，先确认是否选全了会话 |

同时查看多个任务时，给每份交付物保留独立的父目录，例如 `4254/logs/` 和 `4256/logs/`，再导入它们的上级目录。这样即使任务名相同也能分开。

**第一次看长任务，可以从 #4279 开始。** 选中任务目录，一起导入 `roller/` 和 `panguml/`。左侧同一任务下有两条主会话，每条都有两种格式。先按会话对照，再点分段看细节。

```text
#4279 Hermes
├─ 研究任务  10 轮 → 682 步 → Roller 198 段 ↔ PanguML 198 窗 → 第 10 轮评分 1
│  └─ 4 个子助手，在「子助手树」中查看
└─ 独立复核   1 轮 →  69 步 → Roller  21 段 ↔ PanguML  21 窗 → 第  1 轮评分 1
```

## 先看哪个文件？

单会话的文件直接放在 `logs/roller/`。多会话按 `samples/<模型>/<会话>/` 分开，根目录保存汇总文件、任务统计和非空评审日志的副本。

| 文件 | 核心关注点 | 主要用途 |
|---|---|---|
| `trace.jsonl` | 发生了什么 | 追溯、调试 |
| `trace_ACTF.json` | 怎么完成的 | 可视化、轨迹分析 |
| `trace_SFT.json` | 模型实际给出的回答 | 单样本训练与检查 |
| `sft.jsonl` | 有哪些可用训练样本 | 批量训练 |
| `sft_segments.jsonl` | 哪些是历史，哪些是新回复 | 按窗口训练，避免重复学习旧回复 |
| `sft_segments_index.jsonl` | 每段来自哪条主会话 | 定位分段文件及窗口序号 |
| `subagents.jsonl` | 子助手在做什么 | 有独立记录时按父子会话 ID 追溯 |
| `evaluator_use.log` | 哪一轮得了多少分 | 核对评审依据和失败原因 |
| `info.json` | 这份样本的基本信息 | 样本管理 |
| `traj_stats_result.json` | 任务执行质量如何 | Hive 质量统计 |

## 不同格式保留了哪些信息？

✅ 保留　🟡 部分保留或取决于框架　❌ 不保留

| 信息类型 | `trace.jsonl` | `trace_ACTF.json` | `trace_SFT.json` | `sft.jsonl` | `sft_segments.jsonl` |
|---|:---:|:---:|:---:|:---:|:---:|
| 系统提示词 | 🟡 | ✅ | ✅ | ✅ | 🟡 |
| 用户输入 | ✅ | ✅ | ✅ | ✅ | ✅ |
| 模型回答 | ✅ | ✅ | ✅ | ✅ | ✅ |
| 模型思考过程 | 🟡 | 🟡 | 🟡 | 🟡 | 🟡 |
| 工具定义 | 🟡 | 🟡 | ✅ | ✅ | 🟡 |
| 工具调用参数 | ✅ | ✅ | ✅ | ✅ | ✅ |
| 工具返回内容 | ✅ | ✅ | ✅ | ✅ | 🟡 |
| 工具执行错误标记 | 🟡 | 🟡 | ❌ | ❌ | ❌ |
| 每一步开始、结束时间 | 🟡 | 🟡 | ❌ | ❌ | ❌ |
| 每一步 Token 消耗 | 🟡 | 🟡 | ❌ | ❌ | ❌ |
| 缓存读写用量 | 🟡 | 🟡 | ❌ | ❌ | ❌ |
| 模型停止原因 | 🟡 | 🟡 | ❌ | ❌ | ❌ |
| 每次模型请求的完整上下文 | 🟡 | ❌ | ❌ | ❌ | 🟡 |
| 原始请求和响应结构 | 🟡 | ❌ | ❌ | ❌ | ❌ |
| 重试、压缩等框架事件 | 🟡 | 🟡 | ❌ | ❌ | ❌ |
| 框架特有的运行数据 | ✅ | 🟡 | ❌ | ❌ | ❌ |

✅ 以源数据中存在该信息且文件已生成为前提。分段文件保留窗口起点的历史和后续新消息。原始请求体仍需查 `logs_proxy/traj/data/`。

## 为什么有 14 步、6 段，却只有 4 个窗口？

**一步是主助手的一次回复。** 一次回复可以同时调用多个工具。**一段是可连续用于训练的一组回复。** 当模型下一次看到的历史发生变化，就可能另起一段。

以 Claude Code 任务 **#4229** 为例，沿同一列向下看，就能找到这一步属于哪一段。

```text
ACTF      01  02  03  04  05  06  07  08  09  10  11  12  13  14
Roller    R1  R2  R2  R2  R2  R2  R2  R2  R3  R4  R4  R5  R5  R6
PanguML   P1  P1  P1  P1  P1  P1  P1  P1  P2  P3  P3  P4  P4  P4
```

- **第 9、10、12 步**之前各发生一次原生压缩。Claude Code 的 PanguML 按这 3 个边界切出 4 个窗口。
- **第 2、14 步**的请求还改写了历史工具调用。Roller 另切两次，所以 P1 对应 R1、R2，P4 对应 R5、R6。

### Roller 怎么决定是否另起一段？

```mermaid
flowchart TD
    A["核对下一次请求和实际回复"] --> B{"能与主会话逐步对上<br/>且回复正常结束？"}
    B -->|否| X["保留可用轨迹<br/>这条会话不导出 SFT"]
    B -->|是| C{"匹配到原生压缩边界？"}
    C -->|是| D["另起一段<br/>使用压缩后的实际输入"]
    C -->|否| E{"工具定义和已有历史一致<br/>且没有额外的助手回复？"}
    E -->|是| F["接到当前段末尾"]
    E -->|否| G["另起一段<br/>记录第一处变化"]
    classDef split fill:#fff2cf,stroke:#bd7b18,color:#6b4009
    class D,G split
    style F fill:#dcfce7,stroke:#16a34a,color:#14532d
    style X fill:#fee2e2,stroke:#ef4444,color:#7f1d1d
```

上图适用于能逐次核对请求的会话。**短对话也会分段。** TaiChu #4254 全程只有 8 步，第 6 次请求把两条超过 1.8 万字符的工具结果各缩短到 5,180 个字符。模型看到的内容变了，即使没有原生压缩事件，也要另起一段。

**历史可以重复，训练目标只数一次。** R2 里能看到第 1 步，但新增回复只有第 2～8 步。`target_start_index` 是第一条新助手消息在 `messages` 中的下标，从 0 开始。核对时，只统计从这里往后的 `assistant` 消息。

| 会话结果 | 到哪里看 |
|---|---|
| 普通样本 | `trace_SFT.json`，汇总到 `sft.jsonl`，一行一份 |
| 分段样本 | `sft_segments/` 下每段一份，汇总到 `sft_segments.jsonl`。只有分段时 `sft.jsonl` 为空 |
| 未通过校验 | 查 `info.json` 中的 `runtime.trajectory_conversion.error`。中途出现 `length`、`max_tokens`、`error` 或 `aborted` 的步骤，后续重试成功也不导出整条会话的 SFT |

## 主会话和子助手怎么区分？

同一问题的多轮追问通常属于一条主会话。独立问题可以各有一份 ACTF。子助手有自己的上下文，主会话只记录它实际发出的委派和收到的结果。

```mermaid
flowchart LR
    M["主助手发起委派"] --> A["主会话 ACTF<br/>工具调用与返回"]
    M -.-> S["子助手独立执行"]
    S -->|Codex、OpenClaw 文件、Hermes| F["subagents.jsonl"]
    S -->|Claude Code、TaiChu| T["trace.jsonl 内的子助手事件"]
    A --> V["查看器 · 子助手树"]
    F --> V
    T --> V
```

只有找到能核实父子关系的记录才写 `subagents.jsonl`。它是 Hive 的补充文件，子助手内部回复不计入主会话的 SFT。树上显示「已接收」时，仍需查看是否有完成或回传证据。

## 本地网关的辅助作用

各个 Harness 自己决定何时压缩上下文、何时调用子助手（Subagent）。本地网关 `llm_proxy_lite` 把经过它的模型请求和响应记在 `logs_proxy/traj/data/`，供转换时核对。

| 场景 | 网关记录能帮忙核对什么 | 还要看什么 |
|---|---|---|
| 上下文压缩 | 对比相邻请求，查看模型收到的历史消息、摘要和工具定义有哪些变化 | 历史变短也可能是工具结果被截短。确认原生压缩要看框架的压缩事件 |
| 子助手 | 用响应 ID 匹配主会话的请求。Codex 可用 `thread-id` 区分主线程和子线程 | 谁委派了谁、是否完成和回传，要查原生会话和运行日志 |

## 8 种 Harness 分别怎么转换？

### OpenClaw

主会话的 `responseId` 用来找真实请求。只有 `sessions_spawn` 返回的 `childSessionKey` 与运行日志的 `sessionKey`、子文件的会话 ID 都能核对时，才提取子助手事件。#4269 有两个子助手，各 8 条事件。

```mermaid
flowchart LR
    A["会话消息"] -->|回复 ID| B["匹配请求和工具定义"] --> C["主会话 ACTF"]
    D["运行日志中的系统提示词"] --> C
    E["委派返回的会话键"] --> F["匹配子会话文件"] --> G["子助手事件"]
```

### OpenClaw TUI

使用 SQLite 时，按 `session_id` 拆开，按 `seq` 排序，合并明文和 Zstd 事件。数据库里的多个会话各自转换。

```mermaid
flowchart LR
    A["会话 JSONL"] --> C["按 OpenClaw 规则转换"]
    B[("openclaw-agent.sqlite")] --> D["拆分会话并解压事件"] --> C
    C --> E["每个会话一份 ACTF"]
```

### Hermes

压缩后，快照里的第一条提问可能已经是第 9 轮。多问题任务优先从 `state.db` 按会话 ID 找回首问，再匹配评审。系统提示词变过时，还能用请求中属于本会话的工具调用 ID 核对回复。纯压缩摘要不计为新回复。

#4279 有一次工具返回写入了数据库，换轮后没有再发给模型。ACTF 保留这次返回，分段 SFT 只保留模型实际看到的内容。

```mermaid
flowchart LR
    A["会话 JSON"] --> B["核对对话顺序和请求"] --> C["主会话 ACTF"]
    D[("state.db")] --> B
    D -->|source 为 subagent| E["按 parent_session_id 取子消息"] --> F["子助手事件"]
    G["代理记录"] --> B
```

### Claude Code

主助手一次回复可能拆成多条记录。按消息 ID 合并后才算一步。`compact_boundary` 标记原生压缩，重放时发生的工具参数变化也可能让 Roller 另起一段。

例如 #4281 有 478 步，Roller 分成 82 段，PanguML 分成 29 窗。Claude Code 落盘时可能省略 Bash 切换到当前目录的命令，或把 Write 中的 Unicode 转义转成字符。只有能与网关响应逐项核对时，才还原模型发出的参数。原始事件保持不变。

```mermaid
flowchart LR
    A["主会话"] --> B["只合并主线回复"] --> C["ACTF 与训练样本"]
    D["代理请求"] -->|消息 ID| B
    A --> E["trace.jsonl"]
    F["subagents/ 中的子会话"] --> E
```

### Codex

#4268 的统计文件指向子线程。转换时沿 `parent_thread_id` 找到 11 步的主会话，另存子线程的 26 条事件。父子线程可以共用 `prompt_cache_key`，请求优先按 `thread-id` 匹配。只有缺少该请求头时才回退到缓存键。

```mermaid
flowchart LR
    A["选中的 rollout"] --> B{"有父线程？"}
    B -->|有| C["沿父 ID 找回主线程"] --> D["按线程匹配 Responses 请求"]
    B -->|无| D
    D --> E["主会话步骤和工具快照"]
    C --> F["另存子线程事件"]
```

### Pi

从当前叶节点沿 `parentId` 回溯，其他分支仍在原始轨迹中。当前 Roller 导出器不写 Pi 的普通或分段 SFT。缺少 `*.calls.jsonl` 时可查 ACTF 的 `sft_unavailable_reason`。

```mermaid
flowchart LR
    A["会话分支"] --> B["完整事件保存在 trace.jsonl"]
    A --> C["沿当前分支回溯"] --> D["当前分支 ACTF"]
```

### DSH

`.zstd` 是磁盘文件的压缩格式。判断上下文是否压缩要看 `compaction/` 事件。#4272 记录的是 `CONTEXT_WINDOW_EXCEEDED`，可查原始事件；该次没有可用的 ACTF。

```mermaid
flowchart LR
    A["解压 session.jsonl.zstd"] --> B["完整回复给出 responseId"]
    B --> C["找到唯一对应的请求"] --> D["合并流式片段，生成 ACTF"]
    E["网关记录"] --> C
```

### TaiChu

按 `attempt_id` 核对请求和回复。已配对且内容为空的 `error` 尝试只保留在事件里，后续成功重试仍可参与训练。检查点和重复引用不另算步骤。

```mermaid
flowchart LR
    A["会话账本"] --> B["配对 model_input 和 model_output"]
    B --> C["有效回复和工具结果"] --> D["ACTF 与训练窗口"]
    A --> E["trace.jsonl 保留重试及子助手事件"]
```

<details>
<summary>实例 · Hermes 的一次回复调用了 3 个工具，为什么 ACTF 只记 1 步？</summary>

这次任务的第 4 步，模型同时发起两次搜索和一条终端命令。三个结果都返回后，模型才继续回答。

```mermaid
flowchart LR
    M["第 4 步<br/>模型发起调用"]
    M --> A["文件搜索 · A<br/>search_files"] --> RA["搜索结果 A"]
    M --> B["文件搜索 · B<br/>search_files"] --> RB["搜索结果 B"]
    M --> C["执行命令 · C<br/>terminal"] --> RC["命令输出 C"]
    RA --> N["第 5 步<br/>模型继续回答"]
    RB --> N
    RC --> N
```

A、B、C 代表三个不同的调用 ID。两次搜索用的都是 `search_files`，即使 B 先返回，脚本也能根据 ID 找到对应的搜索请求。

| 文件 | 在哪里能看到第 4 步 | 这次任务的总数 |
|---|---|---|
| `trace.jsonl` | 1 次请求、1 次响应、1 条模型消息和 3 条工具结果 | **46 条事件**，包括 11 次请求、11 次响应和 24 条消息 |
| `trace_ACTF.json` | 3 次调用和 3 个结果都在 `step_id` 为 `4` 的步骤里 | **11 步**，按模型回复划分 |
| `trace_SFT.json` | 1 条 `assistant` 消息后面紧跟 3 条 `tool` 消息 | **25 条消息**，包括 1 条系统提示词和 24 条对话消息 |
| `sft.jsonl` | 第 4 步和其他步骤一起保存在同一行 | **1 条样本**，包含整个会话 |

| 核对项 | ACTF 中的字段 | SFT 中的字段 |
|---|---|---|
| 搜索 A | `steps[3].assistant_content.tool_calls[0].id` | `messages[8].tool_calls[0].id` |
| 搜索结果 A | `steps[3].observation[0].toolCallId` | `messages[9].tool_call_id` |
| 搜索结果 B | `steps[3].observation[1].toolCallId` | `messages[10].tool_call_id` |

数组从 0 开始计数，所以第 4 步对应 `steps[3]`。表中的位置只适用于这个例子，核对其他任务时请按调用 ID 查找。

</details>

## 找不到结果时怎么查？

| 现象 | 从这里查 |
|---|---|
| 没有 `roller/` 或只有原始事件 | 查看 `logs/traj_stats_result.json` 的 `agents[].trajectory` 以及任务日志中 `[roller]` 的失败原因。Codex 还会沿父 ID 核对主会话 |
| ACTF 有记录，训练样本集为空 | 先看「分段 SFT」，再查「完整性检查」。例如 #4269 第 20 步触及输出上限，39 步 ACTF 仍可查看 |
| 有交付物却看不到评分 | 检查 `evaluator_use.log` 是否有能归到当前会话的有效 `evaluation.completion`。#4228 评审失败，没有有效分数。#4284 的评分是 0 |
| 最后一步看起来正常，任务却中止了 | 打开「完整性检查」看原始轨迹结束原因。OpenClaw #4284 的末次错误没有回复正文。DSH #4280 达到输出上限（`max-tokens`），只留下原始事件 |
| 只有委派调用，没有内部步骤 | 先找 `subagents.jsonl` 或 `trace.jsonl` 中的子助手事件。缺失时只能核实主会话留下的委派记录 |

[任务统计入口](../scripts/task_status.py) 调用 [Roller 导出器](export_roller.py) 和 [SFT 校验与分段逻辑](sft.py)，再导出 [PanguML](panguml/README.md)。转换逻辑参考并改编自 [Valen-Team/Roller](https://github.com/Valen-Team/Roller) 0.8.0，沙箱无需安装 `roller-agent`。
