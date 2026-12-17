"""Hive 下发的模型配置。路径相对于沙箱用户目录，按当前 agent 选择服务。"""

import json
import logging
import tomllib
from pathlib import Path
from typing import NamedTuple

import yaml


class ModelConnection(NamedTuple):
    base_url: str
    api_key: str | None
    model: str
    api: str | None
    bearer: bool = False


def load_config(path: Path) -> dict:
    text = path.read_text(encoding="utf-8-sig")
    loaders = {".json": json.loads, ".yaml": yaml.safe_load, ".yml": yaml.safe_load, ".toml": tomllib.loads}
    return loaders[path.suffix.lower()](text)


def openclaw(data, agent, ref=None):
    agents = data.get("agents") or {}
    # 10.6 按名称存储，6.6 用列表。未单独配置模型时继承默认模型。
    if isinstance(agents.get("entries"), dict):
        entry = agents["entries"].get(agent)
    else:
        entry = next((a for a in agents.get("list") or [] if isinstance(a, dict) and a.get("id") == agent), None)
    ref = ref or (entry or {}).get("model") or agents.get("defaults", {}).get("model")
    if isinstance(ref, dict):
        ref = ref.get("primary")
    providers = data["models"]["providers"]
    if ref:
        provider, model = ref.split("/", 1)
    elif entry:
        provider = next(iter(providers))
        model = providers[provider]["models"][0]["id"]
    else:
        raise ValueError("找不到当前 agent 的模型")
    service = providers[provider]
    # 模型只能覆盖协议，凭据与地址取自同一 provider。
    selected = next((m for m in service.get("models") or [] if m.get("id") == model), {})
    return ModelConnection(service["baseUrl"], service.get("apiKey"), model, selected.get("api") or service.get("api"))


def hermes(data, agent):
    # Hermes 允许只在 provider 中配置默认模型，按客户端的优先级逐项取值。
    model = data["model"]
    service = (data.get("providers") or {}).get(model.get("provider") or "custom", {})
    return ModelConnection(model.get("base_url") or service.get("api") or service.get("base_url"),
                           model.get("api_key") or service.get("api_key"),
                           model.get("model") or model.get("default") or service.get("default_model"),
                           service.get("transport"))


def claude_code(data, agent):
    env = data["env"]
    token = env.get("ANTHROPIC_AUTH_TOKEN")
    return ModelConnection(env["ANTHROPIC_BASE_URL"], token or env.get("ANTHROPIC_API_KEY"),
                           env["ANTHROPIC_MODEL"], "anthropic-messages", bearer=bool(token))


def openjiuwen(data, agent):
    cfg = (data.get("agents") or {}).get(agent) or data["default"]
    return ModelConnection(cfg["base_url"], cfg.get("api_key"), cfg["model"], cfg.get("provider"))


def opencode(data, agent, ref=None):
    # --model 只指定模型名时沿用 agent 的 provider，完整引用则连同服务一起切换。
    if ref and "/" in ref:
        provider, model = ref.split("/", 1)
    else:
        provider, model = data["agent"][agent]["model"].split("/", 1)
        model = ref or model
    service = data["provider"][provider]
    options = service["options"]
    return ModelConnection(options["baseURL"], options.get("apiKey"), model, service.get("npm"))


def codex(data, agent, provider=None, model=None):
    service = data["model_providers"][provider or data.get("model_provider") or "custom"]
    return ModelConnection(service["base_url"], service.get("experimental_bearer_token"),
                           model or data["model"], service.get("wire_api"))


def pi(data, agent, provider=None, model=None):
    service = data["providers"][provider or "custom"]
    return ModelConnection(service["baseUrl"], service.get("apiKey"), model or service["models"][0]["id"], service.get("api"))


def grok(data, agent, provider=None, model=None):
    name = model or (data.get("models") or {}).get("default") or "default-model"
    # --model 既可能是配置名，也可能是实际模型 ID。
    models = data["model"]
    cfg = models.get(name) or next(item for item in models.values() if item.get("model") == name)
    return ModelConnection(cfg["base_url"], cfg.get("api_key"), cfg["model"], cfg.get("api_backend"))


def dsh(data, agent, provider=None, model=None):
    default = data["agent-default-model"]
    service = data["llm-pi-ai"]["providers"][provider or default.get("provider") or "custom"]
    key = (data.get("credentials") or {}).get(service.get("apiKeyEnv"))
    model = model or default.get("model") or service["models"][0]["id"]
    return ModelConnection(service["baseURL"], key, model, service.get("api"))


def jiuwenswarm(data, agent):
    model = ((data.get("agents") or {}).get(agent) or {}).get("model")
    if not model:
        model = next(m for m in data["models"]["defaults"] if m.get("is_default"))
    cfg = model["model_client_config"]
    return ModelConnection(cfg["api_base"], cfg.get("api_key"), cfg["model_name"], cfg.get("client_provider"))


def taichu(data, agent):
    name = data.get("default_provider") or "default"
    service = next(p for p in data["providers"] if p.get("name") == name)
    models = service.get("models") or []
    model = data.get("default_model") or models[0]["id"]
    selected = next((m for m in models if m.get("id") == model), models[0] if models else {})
    return ModelConnection(service["base_url"], service.get("api_key"), model, selected.get("wire_protocol") or "chat-completions")


PARSERS = {
    "openclaw": (".openclaw/openclaw.json", openclaw),
    "hermes": (".hermes/config.yaml", hermes),
    "claude-code": (".claude/settings.json", claude_code),
    "openjiuwen": (".openjiuwen/openjiuwen.json", openjiuwen),
    "opencode": (".config/opencode/opencode.json", opencode),
    "codex": (".codex/config.toml", codex),
    "pi": (".pi/agent/models.json", pi),
    "grok": (".grok/config.toml", grok),
    "dsh": (".dsh/settings.yaml", dsh),
    "jiuwenswarm": (".jiuwenswarm/config/config.yaml", jiuwenswarm),
    "taichu": ("taichu/configs/.taichu.json", taichu),
}
PARSERS["openclaw-tui"] = PARSERS["openclaw"]
PARSERS["jiuwenswarm-dev"] = PARSERS["jiuwenswarm-xiaoyi"] = PARSERS["jiuwenswarm"]


def load_model(harness: str, agent: str, read=load_config, *, runtime=None) -> ModelConnection | None:
    """只读当前框架的配置。无法确定连接时保留客户端原有错误处理。"""
    try:
        path, parse = PARSERS[harness]
        path = Path.home() / path
        client = getattr(runtime, "_client", None)
        # 同一沙箱的不同 agent 可能使用独立配置。读错配置会让其他服务的成功响应触发重试。
        if harness == "taichu" and hasattr(runtime, "client"):
            path = runtime.client._agent_configs.get(agent) or runtime.client.paths.config_file
        elif harness == "hermes" and getattr(runtime, "hermes_home", None):
            profile = runtime.hermes_home / "config.yaml"
            if profile.is_file():
                path = profile
        elif harness in ("codex", "grok", "dsh"):
            # 这三个客户端启动时可指定各自的配置目录，文件名保持不变。
            path = getattr(client, harness + "_home", path.parent) / path.name

        data = read(path)
        defaults = getattr(runtime, "_defaults", None)
        override = getattr(runtime, "_model_override", None)
        # CLI 可覆盖默认模型，探测时仍按实际选择的 provider 读取地址与密钥。
        if harness in ("codex", "pi", "dsh", "grok") and defaults:
            config = parse(data, agent, defaults.model_provider, defaults.model)
        elif harness == "openclaw-tui" and client:
            config = parse(data, agent, client._models.get(agent))
        elif harness == "opencode" and override:
            config = parse(data, agent, override.resolved_model)
        else:
            config = parse(data, agent)
        if harness == "hermes" and override:
            # 与 Hermes 启动参数一致，只覆盖显式传入的字段，保留 profile 中的其他设置。
            config = ModelConnection(override.base_url or config.base_url, override.api_key or config.api_key,
                                     override.model or config.model, override.api or config.api)
        if not config.base_url or not config.model:
            raise ValueError("缺少模型服务地址或模型名")
        return config
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, StopIteration, yaml.YAMLError):
        logging.getLogger("harness_automation").warning("无法读取 %s 的模型服务配置，按原逻辑处理", harness)
        return None
