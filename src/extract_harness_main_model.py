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


def openclaw(data, agent):
    agents = data.get("agents") or {}
    # 10.6 按名称存储，6.6 用列表。未单独配置模型时继承默认模型。
    if isinstance(agents.get("entries"), dict):
        entry = agents["entries"].get(agent)
    else:
        entry = next((a for a in agents.get("list") or [] if isinstance(a, dict) and a.get("id") == agent), None)
    ref = (entry or {}).get("model") or agents.get("defaults", {}).get("model")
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
    model = data["model"]
    service = data["providers"][model.get("provider") or "custom"]
    return ModelConnection(service["api"], service.get("api_key"), model["default"], service.get("transport"))


def claude_code(data, agent):
    env = data["env"]
    token = env.get("ANTHROPIC_AUTH_TOKEN")
    return ModelConnection(env["ANTHROPIC_BASE_URL"], token or env.get("ANTHROPIC_API_KEY"),
                           env["ANTHROPIC_MODEL"], "anthropic-messages", bearer=bool(token))


def openjiuwen(data, agent):
    cfg = (data.get("agents") or {}).get(agent) or data["default"]
    return ModelConnection(cfg["base_url"], cfg.get("api_key"), cfg["model"], cfg.get("provider"))


def opencode(data, agent):
    provider, model = data["agent"][agent]["model"].split("/", 1)
    service = data["provider"][provider]
    options = service["options"]
    return ModelConnection(options["baseURL"], options.get("apiKey"), model, service.get("npm"))


def codex(data, agent):
    service = data["model_providers"][data.get("model_provider") or "custom"]
    return ModelConnection(service["base_url"], service.get("experimental_bearer_token"), data["model"], service.get("wire_api"))


def pi(data, agent):
    service = data["providers"]["custom"]
    return ModelConnection(service["baseUrl"], service.get("apiKey"), service["models"][0]["id"], service.get("api"))


def grok(data, agent):
    cfg = data["model"][(data.get("models") or {}).get("default") or "default-model"]
    return ModelConnection(cfg["base_url"], cfg.get("api_key"), cfg["model"], cfg.get("api_backend"))


def dsh(data, agent):
    default = data["agent-default-model"]
    service = data["llm-pi-ai"]["providers"][default.get("provider") or "custom"]
    key = (data.get("credentials") or {}).get(service.get("apiKeyEnv"))
    model = default.get("model") or service["models"][0]["id"]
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


def load_model(harness: str, agent: str, read=load_config) -> ModelConnection | None:
    """只读当前框架的配置。无法确定连接时保留客户端原有错误处理。"""
    try:
        path, parse = PARSERS[harness]
        config = parse(read(Path.home() / path), agent)
        if not config.base_url or not config.model:
            raise ValueError("缺少模型服务地址或模型名")
        return config
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, StopIteration, yaml.YAMLError):
        logging.getLogger("harness_automation").warning("无法读取 %s 的模型服务配置，按原逻辑处理", harness)
        return None
