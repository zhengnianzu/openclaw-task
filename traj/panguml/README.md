# 导出 PanguML 格式的任务轨迹

任务结束后，打开 Hive 的「沙箱交付物」，进入 **`logs/panguml/`** 就能查看 PanguML 2.1.0 格式的结果。原始会话和 [Roller 产物](../README.md) 仍保存在原来的位置，不需要再运行一次任务。

**一行 JSONL 对应一个上下文窗口。** 模型在一个窗口里可以回答多轮、调用多个工具。如果对话中途压缩了历史，模型接下来看到的内容就变了，同一场对话也就可能分成好几行。

## 先看哪个文件？

先打开 **`filter_stats.json`**，看 `summary.tracks` 里哪一类有数据。想看评分，打开这一类对应的 **`_with_eval.jsonl`**。想按时间顺序还原整场对话，再按 `session_id` 分组、按 `context_window` 排序。

| 分类 | 转换文件 | 带评价的副本 | 里面有什么 |
|---|---|---|---|
| `main` | `converted.jsonl` | `converted_with_eval.jsonl` | 一个窗口就能装下的普通会话 |
| `fold` | `converted_fold.jsonl` | `converted_fold_with_eval.jsonl` | 同一会话拆成的多个窗口，保留各自的上下文 |
| `l1` | `converted_l1.jsonl` | `converted_l1_with_eval.jsonl` | 窗口里已有实质性回答，最后一条助手消息还在调用工具，或没有实质正文 |
| `truncated` | `converted_truncated.jsonl` | — | 需要单独检查的记录，例如工具结果被截断、没有完整回答，或 OpenClaw 写入了网关报错 |

四个分类文件中，没有记录的文件会留空。前三类有数据时才会生成评价副本。**统计样本数时，原文件和评价副本只算一份。**

## 不同文件保留了哪些信息？

四个分类文件使用相同的字段，区别在于收录了哪些对话窗口。下表用上一张表的分类名代表对应的原文件，`*_with_eval.jsonl` 代表前三类的评价副本。

✅ 保留　🟡 取决于框架、当前窗口或评审记录　❌ 不保留

| 信息类型 | `main` | `fold` | `l1` | `truncated` | `*_with_eval.jsonl` | `filter_stats.json` |
|---|:---:|:---:|:---:|:---:|:---:|:---:|
| 会话 ID、模型名和记录 UUID | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ |
| 当前窗口编号和窗口总数 | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ |
| 当前窗口的用户输入和助手消息 | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ |
| 模型实际收到的系统提示词和工具定义 | 🟡 | 🟡 | 🟡 | 🟡 | 🟡 | ❌ |
| 模型思考过程 | 🟡 | 🟡 | 🟡 | 🟡 | 🟡 | ❌ |
| 工具调用 ID 和参数 | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ |
| 同一窗口内对应的工具结果 | 🟡 | 🟡 | 🟡 | 🟡 | 🟡 | ❌ |
| 压缩摘要、历史消息和训练权重 | 🟡 | 🟡 | 🟡 | 🟡 | 🟡 | ❌ |
| 记录等级 `eval_result.level` | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ |
| Hive 完成度、评分依据和违规项 | ❌ | ❌ | ❌ | ❌ | 🟡 | ❌ |
| 各分类的记录数、过滤统计和转换错误 | ❌ | ❌ | ❌ | ❌ | ❌ | ✅ |
| 每步耗时、Token 用量和原始请求响应 | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ |

✅ 表示源窗口中有这类信息时会保留。例如，`truncated` 仍会保存已发出的工具调用，但结果可能还没返回。要核对 **Hive 实际评分**，请看评价副本中的 `eval_info[0].completion`，仅凭 `level` 无法判断任务是否经过评审。

## 用一场真实会话看懂分段和评分

Claude Code 任务 **#4199** 一共生成了 5 个窗口。打开 `converted.jsonl` 会发现它是空的，因为 5 个窗口分别写进了另外两个文件。

```mermaid
flowchart LR
    A["#4199 · Claude Code<br/>同一场对话，5 个窗口"] --> B["converted_fold.jsonl<br/>窗口 1、5"]
    A --> C["converted_l1.jsonl<br/>窗口 2、3、4"]
    B --> D["fold 评价副本<br/>2 条，等级均为 L3"]
    C --> E["l1 评价副本<br/>3 条，等级均为 L3"]
    F["主智能体最后一次有效评价<br/>完成度 1.0"] -.-> D
    F -.-> E
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class A,F source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class B,C step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class D,E file
```

这次任务的完成度是 `1.0`，所以 5 条评价记录的等级都是 `L3`。**文件名里的 `l1` 描述窗口如何结束，记录里的 `level` 描述评价等级。** 两者可以同时出现。

再看 Hermes 任务 **#4208**。它有 71 个窗口，其中 67 次工具调用恰好发生在窗口末尾，结果都能在下一个窗口找到。遇到这种情况，可以拿上一窗口的 `tool_calls[].id` 去匹配下一窗口的 `tool_call_id`。

```mermaid
flowchart LR
    A["上一窗口末尾<br/>助手发起调用"] --> B["下一窗口的历史消息<br/>保留调用，权重为 0"]
    B -->|同一个调用 ID| C["工具返回结果"]
    C --> D["助手根据结果<br/>继续回答"]
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class A source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class B step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class C,D file
```

模型需要看到上文才能理解工具结果。已经在前一个窗口出现过的助手回复，在新窗口里可以继续作为上下文，`weight: 0` 表示训练时不再把这条回复当成要学习的答案。

## 一条记录里有哪些信息？

每行有四个顶层字段。`messages` 保存对话，`tools` 列出模型可以使用的工具，`meta_info` 说明这段对话来自哪里，`version` 标明格式版本。

| 想核对什么 | 在哪里看 |
|---|---|
| 哪个任务、哪个会话、哪个模型 | `meta_info` 下的 `task_id`、`session_id`、`teacher` |
| 这是第几个窗口 | `meta_info.context_window` 从 1 开始，`context_windows` 是该会话的窗口总数 |
| 两个文件中的记录是否对应 | `meta_info.unique_info.uuid`，回填评分前后保持一致 |
| 系统提示词、用户输入和模型回答 | `messages[]` 中的 `system`、`user`、`assistant` 消息 |
| 模型的思考过程 | 助手消息中的 `reasoning_content`，取决于源记录是否提供 |
| 模型可以用哪些工具 | `tools[]` 下的 `name`、`description`、`input_schema` |
| 模型实际调用了什么、结果如何 | 助手消息的 `tool_calls[]` 和对应的 `role: "tool"` 消息 |
| 完成度和评审依据 | `meta_info.unique_info.eval_info[0]` 中的 `completion`、`rubric_checks`、`violations` 等字段 |
| 评价等级 | `meta_info.unique_info.eval_result.level` |

要查每步耗时、Token 用量或某次请求的原始内容，可以回到 [Roller 轨迹](../README.md) 和代理日志。PanguML 主要保存训练时要用的对话和工具信息。

### 评分从哪里来？

脚本读取 `logs/evaluator_use.log`，用评审里的原始问题匹配会话中的用户输入，取同一次运行、同一个问题最后一次有效的主智能体评分。同一个问题匹配到多个会话，或一个会话匹配到多次运行、多个问题时，保留轨迹，评分留空。

| 读到的完成度 | 评价副本中的 `level` |
|---|---|
| `1.0` | `L3` |
| 大于等于 `0.5` 且小于 `1.0` | `L2` |
| 小于 `0.5` | `L1.5` |

评价写入 `eval_info[0]`，完整的 `evaluation` 放在 `eval_result.eval_rubrics_list` 的最后一项。同一会话的各个窗口共用这次评价。例如 #4208 的 71 条评价记录都是 `0.93`、`L2`，只代表一次任务评价。

**没有有效评价时，评价副本和原文件内容相同。** 此时看到的 `L0` 或 `L1` 来自转换器对工具调用次数和结尾回复的判断。要确认 Hive 有没有实际打分，请查看 `eval_info[0].completion`。

## 8 种 Harness 分别怎么转换？

Claude Code 直接读取原始主会话。其他 7 种 Harness 先从 `logs/roller/` 下的 `info.json` 找到各自的会话文件，优先使用现有的普通或分段 SFT。两者都没有时，再从 ACTF 里读取已记录的消息、调用和结果。

```mermaid
flowchart TB
    C["Claude Code<br/>原始主会话"] --> D["按压缩事件划分窗口"]
    R["其他 7 种框架<br/>Roller 的 info.json"] --> S["读取普通或分段 SFT"]
    R -->|没有 SFT| A["读取 ACTF 中的对话和工具结果"]
    D --> M["整理消息和工具，按窗口分类"]
    S --> M
    A --> M
    M --> Q["main、fold、l1<br/>检查工具名称和参数"]
    M --> T["truncated<br/>单独保留"]
    Q -->|通过| F["分类文件"]
    Q -->|命中规则| X["rules/ 下的对应文件"]
    F --> E["评价副本"]
    L["evaluator_use.log"] -.->|有有效评价时回填| E
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class C,R,L source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class D,S,A,M,Q step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class F,E file
    classDef note fill:#f1f5f9,stroke:#94a3b8,color:#334155
    class T,X note
```

下表来自 151 上 11 份真实任务产物的离线回放，合计 **85 条记录**。点击框架名称可以查看具体的转换过程。图中蓝色表示数据来源，黄色表示处理步骤，绿色表示输出，灰色表示单独保留供排查的记录。

| Harness | 任务编号 | 关键处理 | 回放结果 |
|---|---|---|---|
| [OpenClaw](#openclaw) | #4177、#4207 | 识别网关写入的报错 | 1 条 main、1 条 truncated |
| [OpenClaw TUI](#openclaw-tui) | #4178 | 分开处理每个会话 | 1 条 main |
| [Hermes](#hermes) | #4185、#4208 | 保留历史摘要和每个窗口的训练起点 | 1 条 main、71 条 fold |
| [Claude Code](#claude-code) | #4180、#4199 | 由原版脚本按压缩事件切分 | 1 条 main、2 条 fold、3 条 l1 |
| [Codex](#codex) | #4181 | 统一工具名和参数格式 | 1 条 main |
| [Pi](#pi) | #4182 | 从当前分支找回请求中的工具和提示词 | 1 条 main |
| [DSH](#dsh) | #4183 | 根据完整回复找到对应的请求 | 1 条 main |
| [TaiChu](#taichu) | #4184 | 从事件中提取对话和工具结果 | 1 条 main |

### OpenClaw

#4177 可以直接用普通 SFT。#4207 的最后一条“回复”是网关写入的上下文过长提示。脚本在原始会话中识别出 `gateway-injected`，给这条消息标记 `weight: 0`，并把这段会话单独放进 `truncated`。

OpenClaw 和 OpenClaw TUI 的本地提示词可能经过脱敏，还带有缓存分隔符。普通会话按主会话的响应 ID 取首个匹配请求的系统提示词和工具定义，找不到时留空。分段 SFT 已包含各窗口实际发送的内容。导出前请注意，真实请求可能包含主机名和工作路径。

```mermaid
flowchart LR
    A["#4177 · 普通 SFT"] --> B["保留对话和工具"] --> C["main"]
    D["#4207 · ACTF 和原始会话"] --> E["识别网关注入的提示"] --> F["truncated"]
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class A,D source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class B,E step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class C file
    classDef note fill:#f1f5f9,stroke:#94a3b8,color:#334155
    class F note
```

### OpenClaw TUI

TUI 可以使用 JSONL，也可以把多个会话保存在同一个 SQLite 数据库里。Roller 先按会话拆开，PanguML 再逐份读取 `info.json`。即使多个会话最后写进同一个分类文件，也能用 `session_id` 区分。

```mermaid
flowchart LR
    A["会话 JSONL"] --> C["逐个读取会话"]
    B[("SQLite")] -->|按会话 ID 拆分| C
    C --> D["各自的 info.json<br/>和对话记录"]
    D --> E["每条记录保留<br/>自己的 session_id"]
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class A,B source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class C,D step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class E file
```

### Hermes

同一任务里的模型请求可能用到不同的工具，或带上不同的历史消息。脚本为每个窗口单独保留系统提示词和工具列表。#4208 的 71 个窗口里，有 26 个从压缩摘要或历史说明开始。

```mermaid
flowchart LR
    A["一个窗口里的消息"] --> B["训练起点之前<br/>保留历史，屏蔽旧回答"]
    A --> C["从训练起点开始<br/>保留本轮新回答"]
    B --> D["一条 PanguML 记录"]
    C --> D
    E["本窗口的提示词和工具"] --> D
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class A,E source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class B,C step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class D file
```

如果 Hermes 把摘要放在第一条历史助手消息里，脚本会把识别到的摘要移到窗口开头，作为 `user` 上下文。原消息里一起保存的工具调用或思考内容仍留在助手消息中。`target_start_index` 之前的助手消息标记为 `weight: 0`。

### Claude Code

[原版转换脚本](convert_task_outputs_to_panguml.py) 读取主会话中的 `compact_boundary` 事件。每遇到一次压缩，就保存此前的窗口，再从摘要和保留的历史消息开始下一段。

```mermaid
flowchart LR
    A["主会话 JSONL"] --> B["找到压缩边界"]
    B --> C["压缩前的对话"]
    B --> D["摘要、保留的历史<br/>和后续对话"]
    C --> E["前一个窗口"]
    D --> F["下一个窗口"]
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class A source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class B,C,D step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class E,F file
```

在 Hive 中，Claude Code 用主会话的响应 ID 匹配网关日志，每个窗口取首个匹配请求的系统提示词和工具定义。匹配不到时对应字段留空，不套用示例模板。其他 7 种框架从各自的请求或轨迹中读取这些信息。

### Codex

Codex 的 Responses 接口可以把多个工具放进同一个命名空间。脚本会同时调整工具定义和调用中的名字，例如把 `multi_agent_v1` 下的 `spawn_agent` 写成 `multi_agent_v1.spawn_agent`，这样查找调用结果时仍能对上。

```mermaid
flowchart LR
    A["工具定义<br/>名称和参数"] --> B["展开命名空间"] --> E["tools 中的完整工具名"]
    C["工具调用<br/>名称和输入"] --> D["按同样的规则改名"] --> F["tool_calls 中的完整工具名"]
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class A,C source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class B,D step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class E,F file
```

像 `web_search` 这样的内置工具，如果原始请求只提供工具类型，脚本使用该类型作为名称，`input_schema` 留为空对象，不推测参数。

### Pi

#4182 的 `roller/sft.jsonl` 是空的。它缺少 Roller 逐次校验所需的 `*.calls.jsonl`，但 ACTF 已经保留了当前分支的对话。脚本又通过回复 ID 在代理请求里找到了系统提示词和 11 个工具定义，最终得到 1 条 PanguML 记录。

```mermaid
flowchart LR
    A["ACTF<br/>当前分支的对话"] --> D["合并对话、提示词和工具"]
    B["当前分支的回复 ID"] --> C["查找匹配的代理请求"]
    C --> D
    D --> E["#4182<br/>1 条 main 记录"]
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class A,B source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class C,D step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class E file
```

如果当前分支发生过压缩，脚本会先尝试用真实请求还原各个窗口。无法还原时，日志会说明原因，脚本继续使用 ACTF 中已有的会话内容。

### DSH

DSH 把一次回复分成很多小段，直到完整回复落盘时才给出 `responseId`。Roller 用这个 ID 找到对应请求，PanguML 再读取整理好的对话，避免把每个流式片段都算成一轮回复。

```mermaid
flowchart LR
    A["完整回复"] -->|responseId| C["匹配本轮请求"]
    B["代理请求记录"] --> C
    C --> D["还原本轮输入和回复"]
    D --> E["保留完整的对话轮次"]
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class A,B source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class C,D step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class E file
```

### TaiChu

TaiChu 的模型输入、回复和工具结果都能从会话事件里找到。Roller 从首次 `model_input` 读取提示词和工具定义，按顺序整理用户消息、`model_output` 和 `tool_result`。PanguML 沿用这些内容，不把检查点或重复引用算成新的对话。

```mermaid
flowchart LR
    A["会话事件"] --> B["首次模型输入"] --> D["系统提示词和工具定义"]
    A --> C["用户消息、模型回复<br/>和工具结果"] --> E["按顺序写入 messages"]
    classDef source fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class A source
    classDef step fill:#fef3c7,stroke:#d97706,color:#78350f
    class B,C step
    classDef file fill:#dcfce7,stroke:#16a34a,color:#14532d
    class D,E file
```

## 找不到结果时怎么排查？

| 看到的情况 | 建议检查 |
|---|---|
| 没有 `logs/panguml/` | Claude Code 看 `logs/traj_stats_result.json` 的 `agents[].trajectory`，其他框架看 `logs/roller/` 下是否生成了 `info.json`。再到任务日志搜索 `[panguml]` |
| `converted.jsonl` 为空 | 先看 `filter_stats.json` 的 `summary.tracks`，确认记录是否分到了 `fold`、`l1` 或 `truncated` |
| 有些窗口编号不连续 | 查看 `errors` 和 `rule_outputs`。Claude Code 标记的接口错误和客户端合成消息不计入模型回复。没有助手回复的窗口会跳过，其余窗口保留原编号。正文中提到 `API Error` 不影响导出 |
| 有记录被过滤 | 查看 `rules/<规则名>/converted.jsonl`。`rule1_tool_name` 表示调用名不在已提供的工具列表中，`rule2_tool_args` 表示 Read、Write 或 Edit 的路径参数包含 Windows 盘符路径 |
| 有 `_with_eval.jsonl`，却找不到分数 | 检查 `logs/evaluator_use.log` 中是否有有效的主智能体评价，以及 `evaluation.completion` 是否有数值 |

## 代码与来源

[任务统计入口](../../scripts/task_status.py#L500) 先生成 [Roller 产物](../export_roller.py#L730)，再调用 [PanguML 适配脚本](../export_panguml.py#L148)。适配脚本负责读取各框架的数据、[整理窗口](../export_panguml.py#L65)和[读取评价](../export_panguml.py#L131)。[窗口分类](convert_task_outputs_to_panguml.py#L922)、[记录生成](convert_task_outputs_to_panguml.py#L1277)和[工具检查](convert_task_outputs_to_panguml.py#L207)直接复用 PanguML 2.1.0 转换器。

`owner`、`query_source`、`category` 沿用原脚本默认值 `00809874`、`synthesized`、`agent`。`branch` 默认为 `1`，`is_skill` 默认为 `true`。这些字段是导出约定，不能据此判断实际提交人、对话分支数量或任务是否调用了技能。
