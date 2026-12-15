# Harness 沙箱配置路径与主 Agent 模型配置解析

> 依据：`/root/zengxiang/openclaw-hive/prepare_config.py`、
> `platform/settings/harness_config.json` 和现有 harness 配置模板。
> 整理日期：2026-12-15。本文只描述配置结构与读取方式，不包含真实 API key。
>
> 可直接使用的解析脚本：[`extract_harness_main_model.py`](./extract_harness_main_model.py)。
> 测试：[`test_extract_harness_main_model.py`](./test_extract_harness_main_model.py)，
> 14 个 harness/配置变体的模拟数据测试已通过。

## 1. 路径约定

- 表中 Linux 路径使用默认 `home=/home/ma-user`；Windows 使用
  `home=C:\Users\win11admin`。自定义 home 时，替换对应前缀。
- Windows 路径由 `prepare_config.adapt_layout_for_windows()` 从 `_FRAMEWORK_LAYOUTS`
  派生，不能只把配置文件名拼接成任意 Windows 目录。
- “本地模板文件名”是实例侧/上传前的配置名，不等于沙箱内路径；TaiChu 另有每 agent
  配置文件。

| harness | 本地模板文件名 | Linux 沙箱配置路径 | Windows 沙箱配置路径 |
|---|---|---|---|
| `openclaw` | `openclaw.json` | `/home/ma-user/.openclaw/openclaw.json` | `C:\Users\win11admin\.openclaw\openclaw.json` |
| `openclaw-tui` | `openclaw_tui.json`（10.6 可用 `openclaw_tui10-6.json`） | `/home/ma-user/.openclaw/openclaw.json` | `C:\Users\win11admin\.openclaw\openclaw.json` |
| `hermes` | `hermes_config.yaml` | `/home/ma-user/.hermes/config.yaml` | `C:\Users\win11admin\.hermes\config.yaml` |
| `claude-code` | `cc_settings.json` | `/home/ma-user/.claude/settings.json` | `C:\Users\win11admin\.claude\settings.json` |
| `openjiuwen` | `openjiuwen.json` | `/home/ma-user/.openjiuwen/openjiuwen.json` | `C:\Users\win11admin\.openjiuwen\openjiuwen.json` |
| `opencode` | `opencode.json` | `/home/ma-user/.config/opencode/opencode.json` | `C:\Users\win11admin\.config\opencode\opencode.json` |
| `codex` | `config.toml` | `/home/ma-user/.codex/config.toml` | `C:\Users\win11admin\.codex\config.toml` |
| `pi` | `models.json` | `/home/ma-user/.pi/agent/models.json` | `C:\Users\win11admin\.pi\agent\models.json` |
| `grok` | `grok_config.toml` | `/home/ma-user/.grok/config.toml` | `C:\Users\win11admin\.grok\config.toml` |
| `dsh` | `dsh_settings.yaml` | `/home/ma-user/.dsh/settings.yaml` | `C:\Users\win11admin\.dsh\settings.yaml` |
| `jiuwenswarm`（旧标识） | `jw_config.yaml` | `/home/ma-user/.jiuwenswarm/config/config.yaml` | `C:\Users\win11admin\.jiuwenswarm\config\config.yaml` |
| `jiuwenswarm-dev` | `jw_dev_config.yaml` | `/home/ma-user/.jiuwenswarm/config/config.yaml` | `C:\Users\win11admin\.jiuwenswarm\config\config.yaml` |
| `jiuwenswarm-xiaoyi` | `jw_xiaoyi_config.yaml` | `/home/ma-user/.jiuwenswarm/config/config.yaml` | `C:\Users\win11admin\.jiuwenswarm\config\config.yaml` |
| `taichu` | `.taichu.json` | `/home/ma-user/taichu/configs/.taichu.json` | `C:\Users\win11admin\taichu\configs\.taichu.json` |

路径定义入口：`prepare_config.py:24-182`；Windows 转换：`prepare_config.py:191-211`。

## 2. 主 Agent 配置解析矩阵

下表的 `api-type` 保留 harness 实际配置中的协议字段/值；不同 harness 不一定统一使用
`openai-completions` 或 `anthropic-messages` 这两个名字。脚本额外将其常见别名归一到
这两个标准值；无法归一时保留原值。

| harness | 主 Agent / provider 选择 | base_url | api-key | model | api-type / 协议 |
|---|---|---|---|---|---|
| `openclaw` / `openclaw-tui` | 6.6 读 `agents.list[id=main]`；10.6 读 `agents.entries.main`；取其 `model.primary=provider/model` | `models.providers.<provider>.baseUrl` | 同 provider 的 `apiKey` | `model.primary` 斜杠后的部分 | provider 的 `api`，例如 `anthropic-messages`、`openai-completions` |
| `hermes` | `model.provider`，常见 `custom` | `providers.<provider>.api` | 同 provider 的 `api_key` | `model.default` | provider 的 `transport`，例如 `chat_completions`、`anthropic_messages` |
| `claude-code` | 固定 `env` | `env.ANTHROPIC_BASE_URL` | `env.ANTHROPIC_AUTH_TOKEN` | `env.ANTHROPIC_MODEL` | 固定 Anthropic Messages；协议没有单独可选字段 |
| `openjiuwen` | `agents.main` 优先，缺失回退 `default` | `base_url` | `api_key` | `model` | `provider`，例如 `Anthropic`；运行时 `simulator_config[main]` 优先于文件 |
| `opencode` | `agent.main.model=provider/model` | `provider.<provider>.options.baseURL` | 同 provider `options.apiKey` | 斜杠后的模型 ID | provider `npm`：`@ai-sdk/anthropic` / `@ai-sdk/openai-compatible` |
| `codex` | 顶层 `model_provider`，常见 `custom` | `model_providers.<provider>.base_url` | 同 provider `experimental_bearer_token` | 顶层 `model` | 同 provider `wire_api`，通常固定 `responses` |
| `pi` | Hive 主 Agent 写入约定为 `providers.custom`，模型取 `models[0]` | `providers.custom.baseUrl` | `providers.custom.apiKey` | `providers.custom.models[0].id` | 同 provider `api`；Anthropic 裸 URL，OpenAI 带 `/v1` |
| `grok` | `models.default` 指向 `[model.<活动配置名>]`，不要写死 `default-model` | `model.<活动配置名>.base_url` | 同 section `api_key` | 同 section `model` | `api_backend`：`messages` / `chat_completions` |
| `dsh` | `agent-default-model.provider`，常见 `custom` | `llm-pi-ai.providers.<provider>.baseURL` | `credentials[<provider>.apiKeyEnv]` | `agent-default-model.model`，缺失可用 provider `models[0].id` | provider `api`；Anthropic 裸 URL，OpenAI 带 `/v1` |
| `jiuwenswarm` 系列 | 优先 `agents.main.model`；没有该模型才回退 `models.defaults[is_default=true]` | `model_client_config.api_base` | 同对象 `api_key` | 同对象 `model_name` | `client_provider`：`Anthropic` / `OpenAI` |
| `taichu` | `default_provider` 指向 `providers[]` 的条目 | provider `base_url` | provider `api_key` | `default_model`，对应 provider `models[].id` | `models[].wire_protocol`，Hive 固定 `chat-completions` |

### TaiChu 的 per-agent 配置

`prepare_config._prepare_taichu()` 会在 `.taichu.json` 同目录生成：

```text
.taichu.<agent-name>.json
```

主 Agent 常见文件名是 `.taichu.main.json`，但实际 persona 默认为 `sys_celia_main`；
`openclaw-task` 会依次按 agent 名、persona 名查找。解析某个具体 persona 时，优先读取
其专属文件，而不是把主 `.taichu.json` 当成所有 agent 的真实配置。

每份文件均通过自己的 `default_provider` / `default_model` 定位 provider/model；
`api_key` 不进入本文档。

## 3. 可直接运行的解析脚本

脚本路径：

```text
/root/zengxiang/openclaw-hive/doc/extract_harness_main_model.py
```

特性：

- 支持 JSON、YAML、TOML；YAML 需要当前 Python 环境已有 `PyYAML`。
- 只读配置，不改写文件，不调用模型服务。
- 默认把 `api_key` 输出为 `<redacted>`，不显示任何前缀或后缀。
- 输出 `harness`、`agent`、`provider`、`base_url`、`api_key`、`model`、`api_type`、
  `transport` 和必要的解析说明。
- `--harness all` 尝试全部格式，用于识别未知配置；不匹配的格式进入 `failures`。
- `--show-key` 会显示原始密钥，仅限明确需要时使用，输出不得粘贴到工单、日志或文档。

示例：

```bash
python3 -I /root/zengxiang/openclaw-hive/doc/extract_harness_main_model.py \
  --harness openclaw /home/ma-user/.openclaw/openclaw.json

python3 -I /root/zengxiang/openclaw-hive/doc/extract_harness_main_model.py \
  --harness hermes /home/ma-user/.hermes/config.yaml

python3 -I /root/zengxiang/openclaw-hive/doc/extract_harness_main_model.py \
  --harness taichu /home/ma-user/taichu/configs/.taichu.main.json

# Windows 路径可作为 PowerShell 参数传入；Linux 主机上也以同样字符串传参。
python3 -I /root/zengxiang/openclaw-hive/doc/extract_harness_main_model.py \
  --harness openclaw-tui 'C:\Users\win11admin\.openclaw\openclaw.json'

# 无法确定 harness 时尝试所有已知格式。
python3 -I /root/zengxiang/openclaw-hive/doc/extract_harness_main_model.py \
  --harness all /path/to/config.json
```

输出示例（模拟值）：

```json
{
  "results": [
    {
      "harness": "openclaw",
      "agent": "main",
      "provider": "local",
      "base_url": "http://model.example/v1",
      "api_key": "<redacted>",
      "model": "example-model",
      "api_type": "openai-completions",
      "transport": "openai-completions",
      "notes": ["agents.list"]
    }
  ],
  "failures": []
}
```

运行模拟测试：

```bash
python3 -I /root/zengxiang/openclaw-hive/doc/test_extract_harness_main_model.py
```

## 4. 使用边界

1. 本脚本是配置取证/核对工具，不是运行时客户端；实际模型选择还受
   `user_proxy_model.json`、per-agent 配置和运行时覆盖影响。
2. `prepare_config._usable_agents()` 会跳过 `user_simulator`，它不参与主 Agent 配置注入；
   本脚本默认解析 `main`。
3. 主 Agent 参数在实例创建阶段还由 `platform/api/routers/instances.py` 注入；
   evaluator/其他 agent 由 `prepare_config.prepare_local_agent_config()` 处理。
4. Base URL 规范化因 harness 和协议而异，不能全局机械添加 `/v1`。详见
   [`baseurl_normalization.md`](./baseurl_normalization.md)。
5. `openjiuwen` 的配置注释明确指出优先级为
   `simulator_config[agent] > agents.<name> > default`；脚本只解析后两层。
6. Pi 的 `providers.custom` 是 Hive 的主 Agent 写入约定，不是任意 Pi 配置都存在的
   通用选择器；多 provider 场景需要结合实际 agent 绑定信息。
7. `openclaw` 的 provider `api` 是主要协议来源；部分 harness 的运行时可能还有模型级
   覆盖，不能只根据 `model` 名称猜协议。
8. 本文件、测试及默认脚本输出均不得包含真实密钥。不要把 `--show-key` 的结果落盘。
