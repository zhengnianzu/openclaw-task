# 导出 Roller 格式的任务轨迹

任务结束后，沙箱会自动把模型的对话、工具调用和执行结果整理成 Roller 格式。打开 Hive 的「沙箱交付物」，进入 `logs/roller/` 就能查看结果。原有的会话文件和日志照常保留，无需单独运行转换脚本。

## 先看哪个文件？

想看模型怎么一步步完成任务，先打开 **`trace_ACTF.json`**。要核对某次工具调用的原始记录，查 **`trace.jsonl`**。准备训练数据时，直接读取 **`sft.jsonl`**。

| 文件 | 核心关注点 | 主要用途 |
|---|---|---|
| `trace.jsonl` | 发生了什么 | 追溯、调试 |
| `trace_ACTF.json` | 怎么完成的 | 可视化、轨迹分析 |
| `trace_SFT.json` | 模型应该怎么回答 | 单样本训练与检查 |
| `sft.jsonl` | 有哪些可用训练样本 | 批量训练 |
| `info.json` | 这份样本的基本信息 | 样本管理 |
| `traj_stats_result.json` | 任务执行质量如何 | Hive 质量统计 |

## 不同格式保留了哪些信息？

✅ 保留　🟡 部分保留或取决于框架　❌ 不保留

| 信息类型 | `trace.jsonl` | `trace_ACTF.json` | `trace_SFT.json` | `sft.jsonl` |
|---|:---:|:---:|:---:|:---:|
| 系统提示词 | 🟡 | ✅ | ✅ | ✅ |
| 用户输入 | ✅ | ✅ | ✅ | ✅ |
| 模型回答 | ✅ | ✅ | ✅ | ✅ |
| 模型思考过程 | 🟡 | 🟡 | 🟡 | 🟡 |
| 工具定义 | 🟡 | 🟡 | ✅ | ✅ |
| 工具调用参数 | ✅ | ✅ | ✅ | ✅ |
| 工具返回内容 | ✅ | ✅ | ✅ | ✅ |
| 工具执行错误标记 | 🟡 | 🟡 | ❌ | ❌ |
| 每一步开始、结束时间 | 🟡 | 🟡 | ❌ | ❌ |
| 每一步 Token 消耗 | 🟡 | 🟡 | ❌ | ❌ |
| 缓存读写用量 | 🟡 | 🟡 | ❌ | ❌ |
| 模型停止原因 | 🟡 | 🟡 | ❌ | ❌ |
| 每次模型请求的完整上下文 | 🟡 | ❌ | ❌ | ❌ |
| 原始请求和响应结构 | 🟡 | ❌ | ❌ | ❌ |
| 重试、压缩等框架事件 | 🟡 | 🟡 | ❌ | ❌ |
| 框架特有的运行数据 | ✅ | 🟡 | ❌ | ❌ |

上表以源数据中有相应记录、对应文件成功生成为前提。部分框架的系统提示词和工具定义来自代理请求，因此在 `trace.jsonl` 中找不到的内容，也可能出现在 ACTF 和 SFT 中。

用浏览器打开本地的[离线查看器](viewer.html)，选择 `logs/roller/` 文件夹。将鼠标移到文件标签上，就能看到第一张表中的关注点和用途。`info.json` 和 `traj_stats_result.json` 在右侧「执行详情 → 概览」中，分别对应「Roller 运行信息」和「Hive 轨迹统计」。

## 从任务轨迹到训练样本

ACTF 记录任务的执行过程，SFT 是用于监督微调的对话样本。如果会话中断或发生过上下文压缩，仍然可以查看已记录的步骤，但这段对话可能不会进入训练集。

```mermaid
flowchart TB
    A["任务结束<br/>读取主会话"] --> B["整理对话和工具调用"]
    P["运行日志、数据库<br/>和模型请求记录"] -.->|按需补充| B
    B --> R["trace.jsonl<br/>逐条查看事件"]
    B --> T["trace_ACTF.json<br/>逐步查看任务过程"]
    T -->|通过校验| S["trace_SFT.json<br/>一个会话一份样本"]
    T -->|跳过训练样本| K["保留轨迹<br/>在日志中说明原因"]
    S -->|每份样本写一行| J["sft.jsonl<br/>汇总本次任务的样本"]
    K -.->|不写入这段对话| J
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class A,P source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class B step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class R,T,S,J file
    classDef note fill:#f1f5f9,stroke:#94a3b8,color:#334155
    class K note
```

`trace.jsonl` 每行记录一条事件，`sft.jsonl` 每行保存一份完整的训练样本。如果只有一个会话通过校验，`sft.jsonl` 就只有一行，内容与该会话的 `trace_SFT.json` 相同。如果有 ACTF 但没有会话通过校验，`sft.jsonl` 就是空的。

单会话任务的文件直接放在 `logs/roller/`。多会话任务把各自的轨迹、训练样本和 `info.json` 放在 `logs/roller/samples/<模型>/<会话>/`，整个任务共用一份 `sft.jsonl` 和一份 `traj_stats_result.json`。

## 从一次 Hermes 任务看四个文件的关系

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
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class M,N source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class A,B,C step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class RA,RB,RC file
```

A、B、C 代表三个不同的调用 ID。两次搜索用的都是 `search_files`，即使 B 先返回，脚本也能根据 ID 找到对应的搜索请求。

| 文件 | 在哪里能看到第 4 步 | 这次任务的总数 |
|---|---|---|
| `trace.jsonl` | 1 次请求、1 次响应、1 条模型消息和 3 条工具结果 | **46 条事件**，包括 11 次请求、11 次响应和 24 条消息 |
| `trace_ACTF.json` | 3 次调用和 3 个结果都在 `step_id` 为 `4` 的步骤里 | **11 步**，按模型回复划分 |
| `trace_SFT.json` | 1 条 `assistant` 消息后面紧跟 3 条 `tool` 消息 | **25 条消息**，包括 1 条系统提示词和 24 条对话消息 |
| `sft.jsonl` | 第 4 步和其他步骤一起保存在同一行 | **1 条样本**，包含整个会话 |

<details>
<summary>展开查看如何用调用 ID 核对两次搜索的结果</summary>

| 核对项 | ACTF 中的字段 | SFT 中的字段 |
|---|---|---|
| 搜索 A | `steps[3].assistant_content.tool_calls[0].id` | `messages[8].tool_calls[0].id` |
| 搜索结果 A | `steps[3].observation[0].toolCallId` | `messages[9].tool_call_id` |
| 搜索结果 B | `steps[3].observation[1].toolCallId` | `messages[10].tool_call_id` |

数组从 0 开始计数，所以第 4 步对应 `steps[3]`。表中的位置只适用于这个例子，核对其他任务时请按调用 ID 查找。

</details>

## 8 种 Harness 分别怎么转换

[任务统计脚本](../scripts/task_status.py#L465) 通过 [harness_adapter.py](../scripts/harness_adapter.py) 找到主会话，再交给[转换脚本](export_roller.py#L532)。下面每张图都用**蓝色**表示数据来源，**黄色**表示处理过程，**绿色**表示输出文件，**灰色**表示跳过或停止的情况。

下表每行取自一个实际任务。点击框架名称，可以直接查看它的转换图。

| Harness | 关键处理 | 事件数 | ACTF 步数 | 训练样本数 |
|---|---|---:|---:|---:|
| [OpenClaw](#openclaw) | 用回复 ID 找到模型收到的工具列表 | 12 | 4 | 1 |
| [OpenClaw TUI](#openclaw-tui) | 从会话文件或 SQLite 读取记录 | 12 | 3 | 1 |
| [Hermes](#hermes) | 按消息顺序补充时间、请求和用量 | 46 | 11 | 1 |
| [Claude Code](#claude-code) | 保留子任务记录，单独整理主会话 | 22 | 4 | 1 |
| [Codex](#codex) | 按模型请求分轮，核对每轮的工具定义 | 51 | 9 | 1 |
| [Pi](#pi) | 沿当前分支还原对话 | 13 | 5 | 0 |
| [DSH](#dsh) | 用完整回复的 ID 找回本轮请求 | 195 | 6 | 1 |
| [TaiChu](#taichu) | 从同一份文件中筛选对话和工具事件 | 103 | 5 | 1 |

图中的代理记录来自 `logs_proxy/traj/data/*.jsonl`。下面的图主要展示轨迹的生成过程，训练样本的导出步骤见[总览图](#从任务轨迹到训练样本)。

### OpenClaw

这次任务中，模型只调用了 `exec`，但它当时可以使用 32 个工具。会话文件记录了它**用了什么**，发给模型的请求还记录了它**可以用什么**。

```mermaid
flowchart LR
    M["会话文件<br/>对话、调用和用量"] -->|原样复制| R["trace.jsonl"]
    M -->|回复 ID| J["找到这次回复<br/>对应的模型请求"]
    P["代理记录<br/>请求中的工具列表"] --> J
    M -->|对话和用量| A["trace_ACTF.json<br/>每一步的调用和结果"]
    J -->|工具定义| A
    E["运行事件<br/>系统提示词"] --> A
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class M,P,E source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class J step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class R,A file
```

[转换脚本](export_roller.py#L74) 优先从同名的 `*.trajectory.jsonl` 读取系统提示词，缺少时再查匹配到的请求。工具定义优先取自请求，找不到时再查运行事件。

### OpenClaw TUI

TUI 可以把多个会话存在同一个数据库里。转换时，脚本会先把它们分开，避免把不同任务的消息串到一起。

```mermaid
flowchart LR
    J["会话 JSONL"] -->|优先读取| C["直接按 OpenClaw 规则转换"] --> R["当前会话的轨迹"]
    DB[("SQLite<br/>多个会话")] -->|没有 JSONL 时| S["按会话 ID 拆分<br/>排序并解压事件"]
    S --> A["会话甲的轨迹<br/>trace.jsonl 和 ACTF"]
    S --> B["会话乙的轨迹<br/>trace.jsonl 和 ACTF"]
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class J,DB source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class S,C step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class R,A,B file
```

[拆分会话](export_roller.py#L484)时，脚本按 `session_id` 从 `openclaw-agent.sqlite` 中取出同一会话的消息和运行记录，再按 `seq` 排序。上表的样本直接读取了 JSONL，图中另一路展示数据库的处理方式。

### Hermes

Hermes 的消息、时间和模型请求分别保存在三个地方。脚本先按会话文件排好消息，再逐条查找对应的时间和请求。

```mermaid
flowchart LR
    M["session_*.json<br/>消息和调用顺序"] --> X["按消息顺序<br/>还原每一轮对话"]
    D[("state.db<br/>消息时间")] -->|核对同一条消息| X
    P["代理记录<br/>请求、响应和用量"] -->|按 ID 或正文匹配| X
    X --> R["trace.jsonl<br/>请求、响应和消息"]
    X --> A["trace_ACTF.json<br/>回复、工具结果和用量"]
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class M,D,P source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class X step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class R,A file
```

有工具调用时，脚本会[按调用 ID 匹配](export_roller.py#L138)代理记录。只有文字回复时，还要核对正文和系统提示词。如果有多条记录符合条件，脚本会跳过这次匹配。[转换时](export_roller.py#L210)还会检查 `logs/agent.log`，会话发生过上下文压缩时跳过普通 SFT。

### Claude Code

要查看子任务具体做了什么，打开 `trace.jsonl`。只想看主任务怎样一步步完成，打开 `trace_ACTF.json`。

```mermaid
flowchart LR
    M["主会话"] --> F["按事件 ID 去重<br/>按时间排序"]
    S["子任务记录<br/>subagents/"] --> F
    F --> R["trace.jsonl<br/>保留主会话和子任务"]
    M --> T["只整理主会话<br/>合并同一回复的片段"]
    P["代理记录"] -->|按主会话消息 ID 匹配| T
    T --> A["trace_ACTF.json<br/>主会话的执行步骤"]
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class M,S,P source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class F,T step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class R,A file
```

[转换脚本](export_roller.py#L441) 用主会话的消息 ID 匹配代理请求。如果没有匹配的代理记录，脚本会读取会话文件中保存的请求信息。

### Codex

模型的一次回复可能分成思考、文字和工具调用等多条记录。工具执行完时，模型的这一轮请求可能早已结束。

```mermaid
flowchart LR
    M["rollout-*.jsonl<br/>会话事件"] -->|原样复制| R["trace.jsonl"]
    M --> T["按 token_count 分轮<br/>按调用 ID 找回结果"]
    M -->|会话 ID| K["核对每轮请求<br/>收到的工具定义"]
    P["代理记录<br/>Responses 请求"] --> K
    T --> A["trace_ACTF.json<br/>步骤和工具快照"]
    K --> A
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class M,P source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class T,K step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class R,A file
```

[转换脚本](export_roller.py#L460) 用会话 ID 匹配请求的 `prompt_cache_key`。即使某轮没有调用工具，也要核对该轮的工具列表。缺少代理记录时，脚本只采用会话中明确保存的工具定义。

### Pi

从较早的消息重新开始对话时，Pi 会保留旧的对话分支。生成 ACTF 时，脚本只沿[当前分支](pi.py#L55)回溯。

```mermaid
flowchart LR
    S["会话文件<br/>包含全部分支"] -->|原样复制| R["trace.jsonl<br/>保留所有分支"]
    S --> B["从最后一个节点<br/>沿 parentId 回溯"]
    B --> A["trace_ACTF.json<br/>只包含当前分支"]
    B --> V["逐次核对调用<br/>失败时注明原因"]
    C["*.calls.jsonl<br/>模型调用记录"] --> V
    V --> A
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class S,C source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class B,V step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class R,A file
```

Pi 的训练数据需要[逐次核对模型调用](pi.py#L631)。当前脚本只做校验，不导出分段训练数据。缺少 `*.calls.jsonl` 时，具体原因会写入 ACTF 的 `sft_unavailable_reason`。

因此，单个 Pi 会话转换成功后，通常会看到下面三个文件。

```text
logs/roller/
├── trace.jsonl        完整会话
├── trace_ACTF.json    当前分支
└── sft.jsonl          空文件，没有普通 SFT 样本
```

### DSH

DeepSeek 先写入回复片段，最后才在完整回复中给出 ID。[转换脚本](export_roller.py#L297) 用这个 ID 找回原请求，再把请求放回第一段回复之前。

```mermaid
flowchart TB
    F["压缩的会话文件"] --> I["解压并读到完整回复<br/>取出 responseId"]
    I --> M{"能匹配到<br/>唯一的原请求吗？"}
    P["代理记录"] --> M
    M -->|能| R["trace.jsonl<br/>请求 → 片段 → 完整回复"]
    M -->|能| A["trace_ACTF.json<br/>按完整回复划分步骤"]
    M -->|不能| K["停止转换该会话"]
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class F,P source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class I,M step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class R,A file
    classDef note fill:#f1f5f9,stroke:#94a3b8,color:#334155
    class K note
```

上表的 DSH 样本有 195 条事件，其中包括 188 条通知、6 条请求和 1 条元数据。模型实际回复了 6 次，所以 ACTF 里只有 6 步。匹配时还会核对模型名称和请求中的消息。

### TaiChu

TaiChu 在一份文件中保存了模型输入、回复和工具结果，不需要再查代理记录。

```mermaid
flowchart LR
    S["会话文件<br/>或备用事件记录"] -->|原样复制| R["trace.jsonl<br/>保留全部事件"]
    S --> C["首次模型输入<br/>取提示词和工具定义"]
    S --> T["用户消息、模型回复<br/>和工具结果按顺序配对"]
    S --> K["检查点和重复引用<br/>不单独计为步骤"]
    C --> A["trace_ACTF.json<br/>实际对话和工具调用"]
    T --> A
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class S source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class C,T step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class R,A file
    classDef note fill:#f1f5f9,stroke:#94a3b8,color:#334155
    class K note
```

[TaiChu 适配器](../scripts/harness_adapter.py#L1681) 优先读取 `session-transcripts/` 下的会话文件，找不到时再读取 `taichu-session-ledger.jsonl`。上表的样本有 103 条事件，其中只有 5 条 `model_output`，因此[转换脚本](export_roller.py#L372)生成了 5 步。

## 找不到结果文件时怎么排查

| 看到的情况 | 建议检查 |
|---|---|
| 没有 `logs/roller/` | 打开 `logs/traj_stats_result.json`，检查 `harness` 和 `agents[].trajectory`。如果没有找到主会话，脚本会跳过转换 |
| 只有 `trace.jsonl` | 在任务日志中搜索 `[roller]` 和 `转换失败`，查看哪条记录无法解析或缺少哪些数据 |
| 有 ACTF，没有 `trace_SFT.json` | 在日志中搜索 `跳过 SFT`。常见原因包括上下文压缩、会话中断、工具调用缺少结果。Pi 的处理方式见[上文](#pi) |
| `sft.jsonl` 是空文件 | 至少一个会话生成了 ACTF，但没有会话通过普通 SFT 的导出校验 |

核对用量时也要留意，部分转换器在原始记录缺少用量时会按 Roller 的规则写入 `0`。仅凭这个值无法确定模型实际消耗了多少 token。

## 代码与来源

[run_stats()](../scripts/task_status.py#L500) 先保存统计结果，再调用 [export_roller()](export_roller.py#L532)。除 Pi 外，其余 7 种 Harness 共用 [ACTF 步骤和轨迹的生成逻辑](openclaw.py#L327)。[sft.py](sft.py#L222) 负责检查对话、工具调用和图片，并生成普通训练样本。

转换逻辑参考并改编自 [Valen-Team/Roller](https://github.com/Valen-Team/Roller) 0.8.0，沙箱无需安装 `roller-agent`。
