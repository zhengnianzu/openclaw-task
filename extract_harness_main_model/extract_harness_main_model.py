#!/usr/bin/env python3
"""Extract the effective model connection from a Hive harness configuration.

Usage (from any directory):
  python3 -I /root/zengxiang/openclaw-hive/doc/extract_harness_main_model.py \
      --harness taichu /path/to/.taichu.json
  python3 -I ... --harness all --show-key /path/to/openclaw.json

API keys are fully redacted by default. ``--show-key`` deliberately includes the raw
key in stdout; never paste that output into tickets, logs or this document.
This is a read-only diagnostic, not the runtime model-selection implementation.
The source of truth is prepare_config.py and the per-harness clients.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tomllib

try:
    import yaml
except ImportError:
    yaml = None


class ConfigError(ValueError):
    pass


def _load(path: Path):
    suffix = path.suffix.lower()
    text = path.read_text(encoding="utf-8-sig")
    if suffix == ".json" or path.name.startswith(".taichu"):
        return json.loads(text)
    if suffix in (".yaml", ".yml"):
        if yaml is None:
            raise ConfigError("YAML requires PyYAML in the interpreter running this script")
        return yaml.safe_load(text)
    if suffix == ".toml":
        return tomllib.loads(text)
    raise ConfigError(f"unsupported configuration format: {path}")


def _provider(config: dict, section: str, name: str | None = None) -> tuple[str, dict]:
    providers = config.get(section) or {}
    if not isinstance(providers, dict):
        raise ConfigError(f"{section} must be a mapping")
    if name is not None:
        if name not in providers:
            raise ConfigError(f"provider {name!r} not found in {section}")
        return name, providers[name]
    if len(providers) == 1:
        return next(iter(providers.items()))
    raise ConfigError(f"more than one provider in {section}; specify it in the script")


def _ref(reference: str) -> tuple[str, str]:
    provider, separator, model = str(reference).partition("/")
    if not separator or not provider or not model:
        raise ConfigError(f"expected provider/model, got {reference!r}")
    return provider, model


def _result(harness, agent, provider, base_url, api_key, model, api_type,
            *, transport=None, notes=()):
    return {
        "harness": harness, "agent": agent, "provider": provider,
        "base_url": base_url, "api_key": api_key, "model": model,
        "api_type": api_type, "transport": transport,
        "notes": list(notes),
    }


def openclaw(data: dict, agent: str) -> dict:
    agents = data.get("agents") or {}
    if isinstance(agents.get("entries"), dict):
        entry = agents["entries"].get(agent)
        entries = True
    else:
        entry = next((item for item in agents.get("list") or []
                      if isinstance(item, dict) and item.get("id") == agent), None)
        entries = False
    if not entry:
        raise ConfigError(f"agent {agent!r} not found")
    reference = (entry.get("model") or {}).get("primary")
    if reference:
        provider, model = _ref(reference)
    else:
        provider = next(iter(data["models"]["providers"]))
        models = data["models"]["providers"][provider].get("models") or []
        model = models[0]["id"] if models else None
    definition = data["models"]["providers"][provider]
    api = definition.get("api")
    if len(definition.get("models") or []) > 1:
        definition = next((item for item in definition["models"]
                           if item.get("id") == model), definition)
    return _result("openclaw/openclaw-tui", agent, provider,
                   definition.get("baseUrl"), definition.get("apiKey"), model, api,
                   transport=definition.get("api"),
                   notes=[f"agents.{'entries' if entries else 'list'}"])


def hermes(data: dict, agent: str) -> dict:
    model = data.get("model") or {}
    name = model.get("provider") or "custom"
    definition = (data.get("providers") or {}).get(name) or {}
    return _result("hermes", agent, name, definition.get("api"),
                   definition.get("api_key"), model.get("default"),
                   definition.get("transport"), transport=definition.get("transport"))


def claude_code(data: dict, agent: str) -> dict:
    env = data.get("env") or {}
    return _result("claude-code", agent, "anthropic", env.get("ANTHROPIC_BASE_URL"),
                   env.get("ANTHROPIC_AUTH_TOKEN"), env.get("ANTHROPIC_MODEL"),
                   "anthropic-messages", transport="ANTHROPIC_*")


def openjiuwen(data: dict, agent: str) -> dict:
    definition = (data.get("agents") or {}).get(agent) or data.get("default") or {}
    return _result("openjiuwen", agent, definition.get("provider"),
                   definition.get("base_url"), definition.get("api_key"),
                   definition.get("model"), definition.get("provider"),
                   transport="provider (Anthropic/OpenAI)",
                   notes=["simulator_config[agent] takes precedence at runtime"])


def opencode(data: dict, agent: str) -> dict:
    entry = (data.get("agent") or {}).get(agent) or {}
    provider, model = _ref(entry.get("model") or "")
    name, definition = _provider(data, "provider", provider)
    options = definition.get("options") or {}
    npm = definition.get("npm")
    api = {"@ai-sdk/anthropic": "anthropic-messages",
           "@ai-sdk/openai-compatible": "openai-completions"}.get(npm, npm)
    return _result("opencode", agent, name, options.get("baseURL"),
                   options.get("apiKey"), model, api, transport=npm)


def codex(data: dict, agent: str) -> dict:
    name = data.get("model_provider") or "custom"
    _, definition = _provider(data, "model_providers", name)
    return _result("codex", agent, name, definition.get("base_url"),
                   definition.get("experimental_bearer_token"), data.get("model"),
                   definition.get("wire_api"), transport=definition.get("wire_api"))


def pi(data: dict, agent: str) -> dict:
    # Hive's main-agent writer uses providers.custom; multiple custom providers
    # require an explicit policy not present in models.json itself.
    name, definition = _provider(data, "providers", "custom")
    models = definition.get("models") or []
    if not models:
        raise ConfigError("providers.custom.models is empty")
    return _result("pi", agent, name, definition.get("baseUrl"),
                   definition.get("apiKey"), models[0].get("id"), definition.get("api"),
                   transport=definition.get("api"),
                   notes=["Hive main agent convention: providers.custom, models[0]"])


def grok(data: dict, agent: str) -> dict:
    name = (data.get("models") or {}).get("default") or "default-model"
    definition = (data.get("model") or {}).get(name) or {}
    backend = definition.get("api_backend")
    api = {"messages": "anthropic-messages", "chat_completions": "openai-completions"}.get(backend, backend)
    return _result("grok", agent, name, definition.get("base_url"),
                   definition.get("api_key"), definition.get("model"), api,
                   transport=backend)


def dsh(data: dict, agent: str) -> dict:
    default = data.get("agent-default-model") or {}
    name = default.get("provider") or "custom"
    definition = (data.get("llm-pi-ai", {}).get("providers") or {}).get(name) or {}
    env_name = definition.get("apiKeyEnv")
    key = (data.get("credentials") or {}).get(env_name)
    # Do not read environment credentials implicitly in a forensic report.
    models = definition.get("models") or []
    return _result("dsh", agent, name, definition.get("baseURL"), key,
                   default.get("model") or (models[0].get("id") if models else None),
                   definition.get("api"), transport=env_name)


def jiuwenswarm(data: dict, agent: str) -> dict:
    entry = (data.get("agents") or {}).get(agent) or {}
    model = entry.get("model") or {}
    if model:
        definition = model.get("model_client_config") or {}
        notes = ["agents.<name>.model"]
    else:
        defaults = (data.get("models") or {}).get("defaults") or []
        candidates = [item for item in defaults if item.get("is_default")]
        if not candidates:
            raise ConfigError("no agents.<name>.model or is_default model")
        definition = candidates[0].get("model_client_config") or {}
        notes = ["models.defaults[is_default=true]"]
    provider = definition.get("client_provider")
    api = {"Anthropic": "anthropic-messages", "OpenAI": "openai-completions"}.get(provider, provider)
    return _result("jiuwenswarm family", agent, provider, definition.get("api_base"),
                   definition.get("api_key"), definition.get("model_name"), api,
                   transport=provider, notes=notes)


def taichu(data: dict, agent: str) -> dict:
    providers = data.get("providers") or []
    name = data.get("default_provider") or "default"
    definition = next((item for item in providers if item.get("name") == name), None)
    if definition is None:
        raise ConfigError(f"TaiChu default_provider {name!r} not found")
    models = definition.get("models") or []
    model = data.get("default_model") or (models[0].get("id") if models else None)
    selected = next((item for item in models if item.get("id") == model),
                    models[0] if models else {})
    protocol = selected.get("wire_protocol") or "chat-completions"
    return _result("taichu", agent, name, definition.get("base_url"),
                   definition.get("api_key"), model, protocol, transport=protocol,
                   notes=["Use .taichu.<agent>.json for per-agent settings"])


PARSERS = {
    "openclaw": openclaw, "openclaw-tui": openclaw, "hermes": hermes,
    "claude-code": claude_code, "openjiuwen": openjiuwen, "opencode": opencode,
    "codex": codex, "pi": pi, "grok": grok, "dsh": dsh,
    "jiuwenswarm": jiuwenswarm, "jiuwenswarm-dev": jiuwenswarm,
    "jiuwenswarm-xiaoyi": jiuwenswarm, "taichu": taichu,
}


def mask(key):
    return "<redacted>" if key else key


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--harness", choices=["all", *PARSERS], required=True)
    parser.add_argument("config", type=Path)
    parser.add_argument("--agent", default="main")
    parser.add_argument("--show-key", action="store_true",
                        help="include raw API key in stdout (sensitive)")
    args = parser.parse_args()
    data = _load(args.config.expanduser())
    harnesses = list(PARSERS) if args.harness == "all" else [args.harness]
    successes, failures = [], []
    for harness in harnesses:
        try:
            result = PARSERS[harness](data, args.agent)
            result["harness"] = harness
            if not args.show_key:
                result["api_key"] = mask(result["api_key"])
            successes.append(result)
        except (ConfigError, KeyError, IndexError, TypeError, AttributeError) as error:
            failures.append({"harness": harness, "error": str(error)})
    print(json.dumps({"results": successes, "failures": failures},
                     ensure_ascii=False, indent=2))
    if not successes:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
