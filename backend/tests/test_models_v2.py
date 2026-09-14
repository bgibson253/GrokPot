"""v2 providers: generic OpenAI-compatible provider, discovery payload, auto mode."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentdesk import config, db, store
from agentdesk.providers import catalog, registry, tiers
from agentdesk.providers.base import ProviderError
from agentdesk.providers.openai_compat import OPENROUTER_HEADERS, OpenAICompatibleProvider


# --------------------------------------------------------------------------- #
# A1 — provider list / generic openai-compatible provider
# --------------------------------------------------------------------------- #


def test_every_openai_compatible_provider_is_registered(data_dir: Path) -> None:
    # v4.0 §32.4: the Vercel AI Gateway is one more OpenAI-compatible vendor.
    expected = {"openrouter", "vercel", "gemini", "groq", "xai", "mistral", "deepseek", "lmstudio"}
    assert expected <= set(registry.provider_names())
    for provider_id in expected:
        provider = registry.get_provider(provider_id)
        assert isinstance(provider, OpenAICompatibleProvider)
        assert provider.base_url()

    assert registry.get_provider("openrouter").base_url() == "https://openrouter.ai/api/v1"
    assert registry.get_provider("openrouter").extra_headers == OPENROUTER_HEADERS
    assert registry.get_provider("gemini").base_url().endswith("/v1beta/openai")
    assert registry.get_provider("vercel").base_url() == "https://ai-gateway.vercel.sh/v1"
    assert registry.get_provider("vercel").configured() is False  # no vck_ key yet
    assert registry.get_provider("lmstudio").configured() is True  # no key needed
    assert registry.get_provider("groq").configured() is False  # no key yet


def test_configured_flips_when_a_key_is_saved(data_dir: Path) -> None:
    assert registry.get_provider("groq").configured() is False
    config.update_settings({"groq_api_key": "gsk_test"})
    assert registry.get_provider("groq").configured() is True


def test_custom_providers_work_without_restart(data_dir: Path) -> None:
    with pytest.raises(ProviderError):
        registry.get_provider("myvllm")
    config.update_settings(
        {
            "custom_providers": [
                {"id": "myvllm", "name": "My vLLM", "base_url": "http://box:8000/v1", "api_key": "k"}
            ]
        }
    )
    provider = registry.get_provider("myvllm")
    assert provider.base_url() == "http://box:8000/v1"
    assert "myvllm" in registry.provider_names()
    assert "myvllm" in catalog.provider_ids()
    assert catalog.provider_meta("myvllm")["kind"] == "custom"


# --------------------------------------------------------------------------- #
# A2 — settings & secret preservation
# --------------------------------------------------------------------------- #


def test_all_new_settings_fields_exist() -> None:
    fields = set(config.Settings.model_fields)
    stream_a = {
        "openrouter_api_key",
        "gemini_api_key",
        "groq_api_key",
        "xai_api_key",
        "mistral_api_key",
        "deepseek_api_key",
        "lmstudio_base_url",
        "custom_providers",
        "tier_models",
        "model_favorites",
    }
    stream_b = {
        "telegram_bot_token",
        "telegram_allowed_user_ids",
        "discord_bot_token",
        "discord_allowed_user_ids",
        "discord_channel_ids",
        "slack_bot_token",
        "slack_app_token",
        "slack_allowed_user_ids",
        "twilio_whatsapp_from",
        "email_imap_host",
        "email_imap_port",
        "email_smtp_host",
        "email_smtp_port",
        "email_address",
        "email_password",
        "email_allowed_senders",
        "email_poll_seconds",
        "imessage_enabled",
        "imessage_allowed_handles",
        "channels_enabled",
        "preferred_channel",
        "approval_mode",
        "approval_timeout_seconds",
        "approval_notify_channel",
        "approval_keywords",
        "mcp_servers",
    }
    assert stream_a <= fields
    assert stream_b <= fields
    defaults = config.Settings()
    assert defaults.lmstudio_base_url == "http://localhost:1234/v1"
    assert defaults.approval_mode == "risky"
    assert defaults.approval_timeout_seconds == 900
    assert defaults.approval_notify_channel == "chat"
    assert defaults.preferred_channel == "chat"
    assert "rm -rf" in defaults.approval_keywords


def test_settings_masks_and_preserves_every_secret(client: TestClient) -> None:
    body = client.put(
        "/api/settings",
        json={
            "openrouter_api_key": "sk-or-v1-abc",
            "groq_api_key": "gsk_abc",
            "telegram_bot_token": "123:abc",
            "custom_providers": [
                {"id": "vllm", "name": "vLLM", "base_url": "http://box:8000/v1", "api_key": "secret"}
            ],
        },
    ).json()
    assert body["openrouter_api_key"] == "***"
    assert body["groq_api_key"] == "***"
    assert body["telegram_bot_token"] == "***"  # noqa: S105 - the mask, not a secret
    assert body["custom_providers"][0]["api_key"] == "***"

    # Sending the mask back must not clobber the stored values.
    client.put(
        "/api/settings",
        json={
            "openrouter_api_key": "***",
            "groq_api_key": "***",
            "custom_providers": [
                {"id": "vllm", "name": "vLLM", "base_url": "http://box:8000/v1", "api_key": "***"}
            ],
        },
    )
    settings = config.get_settings()
    assert settings.openrouter_api_key == "sk-or-v1-abc"
    assert settings.groq_api_key == "gsk_abc"
    assert settings.custom_providers[0].api_key == "secret"

    assert client.put("/api/settings", json={"tier_models": {"fast": "nonsense"}}).status_code == 400


# --------------------------------------------------------------------------- #
# A3 — discovery payload, cache, refresh, test, setup guides
# --------------------------------------------------------------------------- #


def test_models_payload_shape(client: TestClient) -> None:
    body = client.get("/api/models").json()
    for key in ("default_model", "resolved_default", "tier_models", "favorites", "providers"):
        assert key in body
    assert body["resolved_default"] == "mock:mock"

    providers = {p["id"]: p for p in body["providers"]}
    assert {"anthropic", "openai", "openrouter", "vercel", "gemini", "groq", "xai", "mistral", "deepseek",
            "ollama", "lmstudio", "mock"} <= set(providers)
    for provider in providers.values():
        assert set(provider) >= {
            "id",
            "name",
            "kind",
            "configured",
            "reachable",
            "error",
            "needs",
            "signup_url",
            "models",
            "cached_at",
        }
        assert provider["kind"] in ("cloud", "local", "custom")

    # Unconfigured cloud providers: no key, so nothing was even attempted.
    assert providers["groq"]["configured"] is False
    assert providers["groq"]["reachable"] is None
    assert providers["groq"]["needs"] == "api_key"
    assert providers["groq"]["signup_url"] == "https://console.groq.com/keys"

    # Anthropic falls back to the static list when there is no key.
    anthropic = providers["anthropic"]["models"]
    assert anthropic and all(m["provider"] == "anthropic" for m in anthropic)
    assert {"id", "label", "provider", "context_length", "input_price_per_m", "output_price_per_m", "tags"} <= set(
        anthropic[0]
    )
    assert any(m["id"] == "claude-sonnet-4-5" for m in anthropic)
    priced = next(m for m in anthropic if m["id"] == "claude-sonnet-4-5")
    assert priced["input_price_per_m"] == 3.0

    # mock stays usable so the offline/test path keeps working.
    assert providers["mock"]["configured"] is True
    assert [m["id"] for m in providers["mock"]["models"]] == ["mock"]


def test_discovery_cache_is_persisted(client: TestClient, data_dir: Path) -> None:
    client.get("/api/models")
    cache_file = data_dir / "models_cache.json"
    assert cache_file.exists()
    cached = json.loads(cache_file.read_text())
    assert "anthropic" in cached
    assert cached["anthropic"]["models"]
    assert "cached_at" in cached["anthropic"]

    refreshed = client.post("/api/models/refresh", json={"provider": "anthropic"}).json()
    assert refreshed["provider"] == "anthropic"
    assert refreshed["models"]
    assert client.post("/api/models/refresh", json={"provider": "nope"}).status_code == 404
    assert "providers" in client.post("/api/models/refresh", json={}).json()


def test_models_test_endpoint(client: TestClient) -> None:
    ok = client.post("/api/models/test", json={"provider": "mock", "model": "mock"}).json()
    assert ok["ok"] is True
    assert ok["model"] == "mock:mock"
    assert isinstance(ok["latency_ms"], int)

    bad = client.post("/api/models/test", json={"provider": "groq"}).json()
    assert bad["ok"] is False
    assert "api key" in bad["error"].lower()
    assert "latency_ms" in bad


def test_provider_setup_guides(client: TestClient) -> None:
    guides = {g["id"]: g for g in client.get("/api/providers/setup").json()["providers"]}
    assert {"anthropic", "openai", "openrouter", "gemini", "groq", "xai", "mistral", "deepseek",
            "ollama", "lmstudio"} <= set(guides)
    signup = {
        "anthropic": "https://console.anthropic.com",
        "openai": "https://platform.openai.com/api-keys",
        "openrouter": "https://openrouter.ai/keys",
        "gemini": "https://aistudio.google.com/apikey",
        "groq": "https://console.groq.com/keys",
        "xai": "https://console.x.ai",
        "mistral": "https://console.mistral.ai/api-keys",
        "deepseek": "https://platform.deepseek.com/api_keys",
        "ollama": "https://ollama.com/download",
        "lmstudio": "https://lmstudio.ai",
    }
    for provider_id, url in signup.items():
        assert guides[provider_id]["signup_url"] == url
        assert len(guides[provider_id]["steps"]) >= 1
        assert guides[provider_id]["notes"]
    assert guides["anthropic"]["key_hint"] == "sk-ant-…"
    # Free tiers must be advertised where they exist.
    for provider_id in ("gemini", "groq", "openrouter", "mistral", "ollama", "lmstudio"):
        assert guides[provider_id]["free_tier"] is True
    for provider_id in ("anthropic", "openai", "xai", "deepseek"):
        assert guides[provider_id]["free_tier"] is False


# --------------------------------------------------------------------------- #
# A4 — auto (tier) mode
# --------------------------------------------------------------------------- #


def test_auto_mode_resolves_through_tier_models(data_dir: Path) -> None:
    config.update_settings({"tier_models": {"frontier": "mock:mock", "fast": "mock:mock"}})
    frontier = {"model": "auto", "recommended_tier": "frontier"}
    assert registry.resolve_spec("auto", frontier) == ("mock", "mock")
    assert registry.model_mode("auto") == "auto"
    assert registry.model_mode("default") == "default"
    assert registry.model_mode("mock:mock") == "explicit"

    # An unmapped tier falls back to the default model.
    unmapped = {"model": "auto", "recommended_tier": "standard"}
    assert registry.resolved_label("auto", unmapped) == "mock:mock"
    # v3.3 §24: `describe_model` also reports which provider account the spec resolves to.
    assert registry.describe_model(frontier) == {
        "model_mode": "auto",
        "resolved_model": "mock:mock",
        "account": "default",
    }


def test_administrator_created_agents_default_to_auto(data_dir: Path, core_agents: Any) -> None:
    import asyncio

    from agentdesk.runtime import administrator

    agent = asyncio.run(
        administrator.create_agent(project_id=None, name="Researcher", role="research", rationale="x")
    )
    assert agent["model"] == "auto"
    assert agent["model_mode"] == "auto"
    assert agent["resolved_model"] == "mock:mock"


def test_agent_payloads_expose_model_mode(client: TestClient, core_agents: Any) -> None:
    agents = client.get("/api/agents").json()
    assert all(a["model_mode"] in ("auto", "default", "explicit") for a in agents)
    assert all(a["resolved_model"] == "mock:mock" for a in agents)

    concierge_id = core_agents["concierge"]["id"]
    patched = client.patch(f"/api/agents/{concierge_id}", json={"model": "auto"}).json()
    assert patched["model"] == "auto"
    assert patched["model_mode"] == "auto"
    assert client.patch(f"/api/agents/{concierge_id}", json={"model": "bogus"}).status_code == 400


def test_tier_suggestions_prefer_configured_providers() -> None:
    payload = {
        "providers": [
            {"id": "anthropic", "configured": True, "models": [{"id": "claude-sonnet-4-5"}, {"id": "claude-opus-4-5"}]},
            {"id": "openai", "configured": True, "models": [{"id": "gpt-5"}]},
            {"id": "groq", "configured": False, "models": []},
            {"id": "ollama", "configured": True, "models": [{"id": "qwen3:8b"}]},
        ]
    }
    suggestions = tiers.suggest_tier_models(payload)
    assert suggestions["frontier"] == "anthropic:claude-opus-4-5"
    assert suggestions["standard"] == "anthropic:claude-sonnet-4-5"
    assert suggestions["local"] == "ollama:qwen3:8b"

    only_openai = {"providers": [{"id": "openai", "configured": True, "models": [{"id": "gpt-5-mini"}]}]}
    assert tiers.suggest_tier_models(only_openai)["standard"] == "openai:gpt-5-mini"
    assert tiers.suggest_tier_models({"providers": []}) == {}


def test_mock_is_only_suggested_when_it_is_the_chosen_default(data_dir: Path) -> None:
    """"Suggest" must never quietly map a tier to the canned offline provider."""
    payload: dict[str, Any] = {
        "default_model": "anthropic:claude-sonnet-4-5",
        "providers": [
            {"id": "anthropic", "configured": False, "models": []},
            {"id": "mock", "configured": True, "models": [{"id": "mock"}]},
        ],
    }
    assert tiers.suggest_tier_models(payload) == {}

    # The offline/demo path still works when the user picked mock themselves.
    payload["default_model"] = "mock:mock"
    suggestions = tiers.suggest_tier_models(payload)
    assert suggestions["standard"] == "mock:mock"


def test_resolve_reports_the_missing_key_instead_of_falling_back_to_mock(data_dir: Path) -> None:
    import asyncio

    config.update_settings({"default_model": "anthropic:claude-sonnet-4-5", "tier_models": {}})
    provider, model = registry.resolve("auto", {"model": "auto", "recommended_tier": "standard"})
    assert provider.name == "anthropic"
    assert provider.configured() is False

    with pytest.raises(ProviderError) as error:
        asyncio.run(provider.chat(model, "system", [{"role": "user", "content": "ping"}], []))
    assert "api key" in str(error.value).lower()


def test_models_payload_includes_suggestions(client: TestClient) -> None:
    body = client.get("/api/models").json()
    assert body["tier_suggestions"]["standard"].startswith("mock:")
    assert body["resolved_tier_models"]["standard"] == "mock:mock"
    assert client.get("/api/models/suggest-tiers").json()["tier_models"]


def test_mock_path_still_works_end_to_end(client: TestClient) -> None:
    """tier_models mapped to mock:mock keeps the offline/test path alive."""
    client.put("/api/settings", json={"tier_models": {tier: "mock:mock" for tier in catalog.TIERS}})
    agent = db.with_session(
        store.create_agent, name="Auto Worker", model="auto", recommended_tier="frontier"
    )
    response = client.post(f"/api/agents/{agent['id']}/tasks", json={"title": "Say hi", "instructions": "Say hi"})
    assert response.status_code == 200
    tasks = client.get(f"/api/agents/{agent['id']}/tasks").json()
    assert tasks


# --------------------------------------------------------------------------- #
# Discovery parsing internals
# --------------------------------------------------------------------------- #


def test_openai_chat_filter_excludes_non_chat_models() -> None:
    keep = ["gpt-5", "gpt-4.1-mini", "o3", "o4-mini", "chatgpt-4o-latest"]
    drop = [
        "text-embedding-3-large",
        "tts-1",
        "whisper-1",
        "dall-e-3",
        "omni-moderation-latest",
        "gpt-4o-realtime-preview",
        "gpt-4o-audio-preview",
        "gpt-4o-transcribe",
        "davinci-002",
        "sora-2",
    ]
    assert all(catalog._openai_chat_capable(m) for m in keep)
    assert not any(catalog._openai_chat_capable(m) for m in drop)


def test_openrouter_pricing_is_converted_per_million() -> None:
    entry = {"id": "acme/turbo", "pricing": {"prompt": "0.0000015", "completion": "0.0000045"}}
    assert catalog._prices_from_entry(entry) == (1.5, 4.5)
    assert catalog._prices_from_entry({"id": "x"}) == (None, None)
    assert catalog._prices_from_entry({"pricing": {"prompt": "n/a"}}) == (None, None)


def test_model_info_fills_known_prices() -> None:
    info = catalog.model_info("anthropic", "claude-sonnet-4-5")
    assert info["input_price_per_m"] == 3.0
    assert info["output_price_per_m"] == 15.0
    # v3 §10: a vision-capable model is tagged as one; nothing else is added.
    assert info["tags"] == ["vision"]
    assert info["vision"] is True
    assert catalog.model_info("deepseek", "deepseek-chat")["tags"] == []
    unknown = catalog.model_info("anthropic", "claude-from-2030")
    assert unknown["input_price_per_m"] is None
