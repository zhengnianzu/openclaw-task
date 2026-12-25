# 在 Hive 中查看 PanguML 轨迹

沙箱在任务结束时把 PanguML 2.1.0 文件写入 `logs/panguml/`，与 [`logs/roller/`](../README.md) 并列。**一行 JSONL 对应一个上下文窗口。** 一个窗口可以含有多轮对话和多次工具调用。

## 用查看器查窗口和评分

1. 在「沙箱交付物」下载并解压 `logs/`，用本地浏览器打开 [viewer.html](../viewer.html)，点 **打开文件夹**。只看窗口可选 `panguml/`，要比较分段、查看子助手和逐轮评分就选 `logs/`。
2. 在左侧选 PanguML，先保留 **全部分类**，再按窗口编号翻页。切换 **原版 / 评价版** 看同一个窗口，鼠标停在标签上可查看文件用途。
3. 在 **概览** 展开任务评审，核对完成度和依据。点 **完整性检查** 查看缺失的窗口、原版与评价版配对情况。要追查为什么分段，点 **分段差异**，需同时导入对应的 Roller 文件。

## 先看哪个文件？

`filter_stats.json` 的 `summary.tracks` 记录各类窗口数。同一会话可能分散在多个文件里。按 `session_id` 分组、按 `context_window` 排序即可核对原顺序。

| 分类 | 转换文件 | 带评价的副本 | 里面有什么 |
|---|---|---|---|
| `main` | `converted.jsonl` | `converted_with_eval.jsonl` | 一个窗口就能装下的普通会话 |
| `fold` | `converted_fold.jsonl` | `converted_fold_with_eval.jsonl` | 同一会话拆成的多个窗口，保留各自的上下文 |
| `l1` | `converted_l1.jsonl` | `converted_l1_with_eval.jsonl` | 窗口里已有实质性回答，最后一条助手消息还在调用工具，或没有实质正文 |
| `truncated` | `converted_truncated.jsonl` | — | 需要单独检查的记录，例如回复异常中止、工具结果被截断，或网关写入了报错 |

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

## 窗口怎么切，怎么分类？

```mermaid
flowchart TD
    CC["Claude Code 主会话"] -->|按原生压缩切窗| W["拿到各窗口的上下文"]
    R["其余 7 种框架"] -->|已有普通或分段 SFT| W
    R -->|没有 SFT| A{"能从现有轨迹还原吗？"}
    A -->|能| W
    A -->|不能| X["记录转换错误"]
    W --> C{"检查回复、工具结果和窗口结尾"}
    C -->|异常或截断| T["truncated<br/>留作核查"]
    C -->|有实质回答但末条未完| L["l1"]
    C -->|普通单窗| M["main"]
    C -->|多窗| F["fold"]
    L --> V["检查工具名称及参数"]
    M --> V
    F --> V
    V -->|通过| O["分类文件及评价副本"]
    V -->|命中规则| B["rules/"]
    style W fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    style O fill:#dcfce7,stroke:#16a34a,color:#14532d
    style T fill:#fff2cf,stroke:#bd7b18,color:#78350f
```

**先切窗，再分类。** Claude Code #4229 的 14 步里有 3 次原生压缩，PanguML 分成 4 窗。Roller 还检测到两次历史工具调用变化，因此有 6 段。下图按新增回复对齐，旧消息可以在多个窗口出现。

```text
PanguML   ┌───── P1 ─────┐  ┌─ P2 ─┐  ┌── P3 ──┐  ┌───── P4 ─────┐
Roller    │ R1  │   R2   │  │  R3  │  │   R4   │  │   R5   │ R6  │
ACTF      │  1  │  2–8   │  │  9   │  │ 10–11  │  │ 12–13  │ 14  │
          └─────┴────────┘  └──────┘  └────────┘  └────────┴─────┘
```

- **工具结果跨窗**。#4208 的 Hermes 会话中，上一窗末尾的 67 次调用都能在下一窗找到返回。用 `tool_calls[].id` 匹配 `tool_call_id`。`weight: 0` 表示该助手消息只供模型阅读，训练时跳过。
- **窗口分散在不同文件**。Claude Code #4199 的第 1、5 窗写入 `fold`，第 2～4 窗写入 `l1`。只打开 `converted.jsonl` 会看到空文件。
- **异常回复**。`length`、`max_tokens`、`error`、`aborted` 对应的异常内容可能被后续成功回复掩盖。Claude Code 根据原始消息 ID 标记受影响的窗口。其他框架回退到 ACTF 时，异常内容所在的整个回退窗口归入 `truncated`。例如 #4221 的一条三窗会话保留了 2 个 `fold` 和 1 个 `truncated`。

### 为什么有的命令只出现一次？

看 #4229 时，先分清两个问题。**在哪里切窗**，取决于 Claude Code 的原生压缩标记。**窗口里保存哪条命令**，还要看它是本次要学习的回答，还是带给模型看的历史。

第 1 步，模型发出的 Bash 命令带有 `cd`。Claude Code 写入会话、再发给模型时，省略了切换到当前目录的部分。下面只展示命令开头。

```text
Roller 分成两段
├─ R1  第 1 步的回答    cd /home/ma-user/.claude/workspace && ls -la
└─ R2  第 2 步的历史    ls -la

PanguML 留在一窗
└─ P1  第 1 步的回答    cd /home/ma-user/.claude/workspace && ls -la
       后面直接接工具结果和下一步回答，不重复写这条命令
```

直接用 PanguML 转换脚本读取会话，会得到短命令。本项目的 [适配脚本](../export_panguml.py) 还会用通过分段校验的 Roller 轨迹核对模型原文，把带 `cd` 的命令写回**训练目标**。因此 P1 保留了模型的答案，但仅凭 P1 无法还原第 2 步看到的短命令。要核对这处差异，可以在查看器里对比 R1 和 R2。

**如果中间刚好发生了压缩，就能看到两个版本。** 同一任务的第 9 步调用了检查脚本，第 10 步前发生了压缩。

| 在查看器里选 | 同一次调用保存的命令 | 用途 |
|---|---|---|
| P2，`converted_fold.jsonl` 第 1 行 | `cd /home/ma-user/.claude/workspace && python3 check.py` | 第 9 步的训练目标 |
| P3，`converted_fold.jsonl` 第 2 行 | `python3 check.py` | 第 10 步看到的历史，`weight: 0`，不重复训练 |

P1 在 `converted_l1.jsonl` 第 1 行。切换「原版 / 评价版」时，上面的命令保持一致。两版都经过本项目的转换，评价版只额外提供可用的评审信息。

这个例子适用于 Claude Code。其他七种框架已有 Roller 分段时，PanguML 直接复用这些分段。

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

要查每步耗时和 Token 用量，看 [Roller 轨迹](../README.md)。要核对压缩前后的请求内容、区分主助手和子助手的请求，见[本地网关的辅助作用](../README.md#本地网关的辅助作用)。

### 评分从哪里来？

脚本读取 `logs/evaluator_use.log`，用评审里的原始问题匹配会话中的用户输入，取同一次运行、同一个问题最后一次有效的主智能体评分。同一个问题匹配到多个会话，或一个会话匹配到多次运行、多个问题时，保留轨迹，评分留空。

| 读到的完成度 | 评价副本中的 `level` |
|---|---|
| `1.0` | `L3` |
| 大于等于 `0.5` 且小于 `1.0` | `L2` |
| 小于 `0.5` | `L1.5` |

评价副本把完成度写入 `meta_info.unique_info.eval_info[0].completion`。同一会话的各个窗口共用这次评价。例如 #4208 的 71 条评价记录都是 `0.93`、`L2`，只代表一次任务评价。

**`l1` 是窗口分类，可以同时拥有 `L3` 评价等级。** 没有有效评价时，评价副本和原文件内容相同。此时看到的 `L0` 或 `L1` 来自转换器对工具调用次数和结尾回复的判断。

**截断窗口没有独立评价。** 只导入 `panguml/` 时，看不到这类窗口的分数。一起导入 `roller/` 后，如果能唯一对应到有评分的会话，查看器会标明 Hive 评分来源。例如 #4269 显示 0.5，#4284 显示 0。分数只供查看，不写回截断文件。

## 8 种 Harness 分别怎么转换？

除 Claude Code 直接读主会话外，其余框架从 `roller/` 的 `info.json` 定位数据。已有分段就复用；只有普通 SFT 时按一窗处理。ACTF 回退只能保留已有消息，不能恢复缺失的历史上下文。

### OpenClaw

原始事件中由网关注入的提示会标记为 `weight: 0`。#4269 的第 20 步触及长度上限，PanguML 只保留截断记录，任务本身仍有 0.5 分。

```mermaid
flowchart LR
    A["主会话回复 ID"] --> B["查实际请求的提示词和工具"]
    B --> C["核对 SFT 或 ACTF"]
    C -->|异常或网关注入| D["truncated"]
    C -->|正常| E["按窗口分类"]
```

### OpenClaw TUI

多会话可以写入同一个分类文件。要同时核对会话 ID 和窗口序号。

```mermaid
flowchart LR
    A["会话 JSONL 或 SQLite"] --> B["Roller 按会话拆分"]
    B --> C["会话甲的窗口"]
    B --> D["会话乙的窗口"]
```

### Hermes

窗口开头的历史助手消息若以 `[CONTEXT COMPACTION` 或 `[PRIOR CONTEXT` 开头，摘要会移到用户上下文，原消息里的工具调用和思考继续保留。

#4279 的研究任务和独立复核分别有 198 窗和 21 窗，各用自己的评审结果。按 `session_id` 区分两条会话，窗口编号各自从 1 开始。

```mermaid
flowchart LR
    A["每段的实际输入"] --> B["历史助手消息<br/>weight 为 0"]
    A --> C["训练起点后的新回复"]
    B --> D["本窗口的 messages 和 tools"]
    C --> D
```

### Claude Code

直接读主会话，按响应 ID 为每个窗口查第一条匹配请求的提示词和工具。匹配不到就留空。独立子助手事件在 Roller 中查看。

同一会话已有通过校验的 Roller 分段时，用 ACTF 核对当前窗口新增的 Bash 和 Write 调用。只同步调用 ID 唯一、窗口和工具名都能对上的参数。历史消息保留原来的内容和权重。

```mermaid
flowchart LR
    A["主会话 JSONL"] --> B["compact_boundary"]
    B --> C["压缩前的对话"] --> D["上一窗"]
    B --> E["摘要、保留的历史和新对话"] --> F["下一窗"]
```

### Codex

先沿父线程定位主会话。工具定义和调用同步展开命名空间，例如 `multi_agent_v1.spawn_agent`。如果压缩窗口无法还原或 SFT 校验失败，检查 `filter_stats.json` 的错误明细。

```mermaid
flowchart LR
    A["主线程 Responses 请求"] --> B["核对工具定义与调用"]
    B --> C["统一完整工具名"]
    C --> D["主会话窗口"]
```

### Pi

缺少 `*.calls.jsonl` 时，仍可能从当前分支导出 PanguML。压缩过的分支先尝试用实际请求还原窗口，失败时只使用已有的 ACTF 消息。

```mermaid
flowchart LR
    A["当前分支 ACTF"] --> C["整理会话"]
    B["回复 ID"] -->|匹配系统提示词与工具| C
    C --> D["PanguML 窗口"]
```

### DSH

完整回复给出 ID 后，才能把流式片段和请求配对。只有上下文溢出事件、缺少有效回复时，无法据此生成训练窗口。

```mermaid
flowchart LR
    A["完整回复 responseId"] --> B["匹配实际请求"]
    B --> C["Roller 主会话"] --> D["按回复整理消息"]
```

### TaiChu

请求与输出必须能按 `attempt_id` 配对。空错误重试不占用回复位置。#3971 重新转换后，13 步对应 3 个窗口。

```mermaid
flowchart LR
    A["输入和输出账本"] --> B["核对 attempt_id"]
    B --> C["跳过已配对的空错误尝试"]
    C --> D["按实际历史变化分段"]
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

[任务统计入口](../../scripts/task_status.py) 依次调用 [Roller 导出器](../export_roller.py) 和 [PanguML 适配脚本](../export_panguml.py)。适配脚本匹配真实请求与评价，复用 [PanguML 2.1.0 转换器](convert_task_outputs_to_panguml.py) 生成记录、分类和检查工具。

`owner`、`query_source`、`category` 沿用原脚本默认值 `00809874`、`synthesized`、`agent`。`branch` 默认为 `1`，`is_skill` 默认为 `true`。这些字段是导出约定，不能据此判断实际提交人、对话分支数量或任务是否调用了技能。
