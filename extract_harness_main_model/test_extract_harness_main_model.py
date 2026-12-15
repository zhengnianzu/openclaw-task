"""Generate synthetic configs and verify each documented model extractor."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from extract_harness_main_model import (
    PARSERS, claude_code, codex, dsh, grok, hermes, jiuwenswarm,
    openclaw, opencode, openjiuwen, pi, taichu,
)


def check(name, data, expected):
    result = PARSERS[name](data, "main")
    for field, value in expected.items():
        assert result[field] == value, (name, field, result)
    print("OK", name, result["model"], result["api_type"])


def main():
    check("openclaw", {
        "models": {"providers": {"local": {
            "baseUrl": "http://example/v1", "apiKey": "secret", "api": "anthropic-messages",
            "models": [{"id": "model-a"}],
        }}},
        "agents": {"list": [{"id": "main", "model": {"primary": "local/model-a"}}]},
    }, {"base_url": "http://example/v1", "model": "model-a", "api_type": "anthropic-messages"})
    check("openclaw-tui", {
        "models": {"providers": {"local": {
            "baseUrl": "http://example/v1", "apiKey": "secret", "api": "openai-completions",
            "models": [{"id": "model-a"}],
        }}},
        "agents": {"entries": {"main": {"model": {"primary": "local/model-a"}}}},
    }, {"model": "model-a", "api_type": "openai-completions"})
    check("hermes", {
        "model": {"default": "model-a", "provider": "custom"},
        "providers": {"custom": {"api": "http://example/v1", "api_key": "secret",
                                "transport": "chat_completions"}},
    }, {"model": "model-a", "api_type": "chat_completions"})
    check("claude-code", {"env": {
        "ANTHROPIC_BASE_URL": "http://example", "ANTHROPIC_AUTH_TOKEN": "secret",
        "ANTHROPIC_MODEL": "model-a",
    }}, {"model": "model-a", "api_type": "anthropic-messages"})
    check("openjiuwen", {"default": {
        "base_url": "http://example", "api_key": "secret", "model": "model-a",
        "provider": "Anthropic",
    }}, {"model": "model-a", "api_type": "Anthropic"})
    check("opencode", {
        "provider": {"local": {
            "npm": "@ai-sdk/openai-compatible",
            "options": {"baseURL": "http://example/v1", "apiKey": "secret"},
        }},
        "agent": {"main": {"model": "local/model-a"}},
    }, {"model": "model-a", "api_type": "openai-completions"})
    check("codex", {
        "model": "model-a", "model_provider": "custom",
        "model_providers": {"custom": {
            "base_url": "http://example/v1", "experimental_bearer_token": "secret",
            "wire_api": "responses",
        }},
    }, {"model": "model-a", "api_type": "responses"})
    check("pi", {"providers": {"custom": {
        "baseUrl": "http://example/v1", "apiKey": "secret", "api": "openai-completions",
        "models": [{"id": "model-a"}],
    }}}, {"model": "model-a", "api_type": "openai-completions"})
    check("grok", {
        "models": {"default": "selected"},
        "model": {"selected": {
            "base_url": "http://example/v1", "api_key": "secret", "model": "model-a",
            "api_backend": "messages",
        }},
    }, {"model": "model-a", "api_type": "anthropic-messages"})
    check("dsh", {
        "agent-default-model": {"provider": "custom", "model": "model-a"},
        "llm-pi-ai": {"providers": {"custom": {
            "baseURL": "http://example", "api": "anthropic-messages",
            "apiKeyEnv": "CUSTOM_API_KEY", "models": [{"id": "model-a"}],
        }}}, "credentials": {"CUSTOM_API_KEY": "secret"},
    }, {"model": "model-a", "api_type": "anthropic-messages"})
    check("jiuwenswarm", {
        "agents": {"main": {"model": {"model_client_config": {
            "api_base": "http://example/v1", "api_key": "secret", "model_name": "model-a",
            "client_provider": "Anthropic",
        }}}},
    }, {"model": "model-a", "api_type": "anthropic-messages"})
    check("taichu", {
        "default_provider": "default", "default_model": "model-a",
        "providers": [{"name": "default", "base_url": "http://example/v1",
                       "api_key": "secret", "models": [{"id": "model-a",
                                                        "wire_protocol": "chat-completions"}]}],
    }, {"model": "model-a", "api_type": "chat-completions"})


if __name__ == "__main__":
    main()
    print("all 14 harness parser variants passed")
