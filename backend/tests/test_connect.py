"""One-click provider connection endpoints."""

from __future__ import annotations

import json
from urllib.parse import parse_qsl, urlparse

from agentdesk.providers import catalog


def test_connect_mock_provider_saves_and_verifies(client):
    res = client.post("/api/providers/mock/connect", json={})
    assert res.status_code == 200
    body = res.json()
    assert body["provider"] == "mock"
    assert body["ok"] is True
    assert body["models_count"] >= 1


def test_connect_saves_key_and_reports_unreachable(client):
    res = client.post("/api/providers/groq/connect", json={"api_key": "fixture-groq-key"})
    assert res.status_code == 200
    body = res.json()
    assert body["configured"] is True
    # no network in tests: the ping fails but the key is stored and the call does not raise
    settings = (client.get("/api/settings")).json()
    assert settings["groq_api_key"] == "***"


def test_connect_unknown_provider(client):
    res = client.post("/api/providers/nope/connect", json={"api_key": "x"})
    assert res.status_code == 404


def test_openrouter_oauth_start_and_bad_callback(client):
    res = client.get("/api/providers/openrouter/oauth/start")
    assert res.status_code == 200
    url = res.json()["url"]
    assert url.startswith("https://openrouter.ai/auth?callback_url=")
    assert "code_challenge_method=S256" in url
    bad = client.get("/api/providers/openrouter/oauth/callback?code=abc&state=wrong")
    assert bad.status_code == 400


def test_openrouter_callback_url_is_encoded_and_hits_this_server(client):
    """The callback carries its own query string, so it has to be percent-encoded."""
    body = client.get("/api/providers/openrouter/oauth/start").json()
    url, callback, state = body["url"], body["callback_url"], body["state"]

    assert "callback_url=http%3A%2F%2F" in url  # encoded, not spliced in raw
    params = dict(parse_qsl(urlparse(url).query))
    assert params["callback_url"] == callback
    assert params["code_challenge_method"] == "S256"
    assert params["code_challenge"]

    # It must point at this server's own callback route, with the state attached.
    assert callback.endswith(f"/api/providers/openrouter/oauth/callback?state={state}")
    assert client.get(callback.replace("http://testserver", "")).status_code == 400  # no code yet


def test_provider_health_survives_a_restart(client, data_dir):
    """A rejected key must still read as rejected after the app is restarted."""
    catalog.set_health("groq", False, "401 invalid api key")

    providers = {p["id"]: p for p in client.get("/api/models").json()["providers"]}
    assert providers["groq"]["verified"] is False
    assert "401" in providers["groq"]["verify_error"]

    cached = json.loads((data_dir / "models_cache.json").read_text())
    assert cached[catalog.HEALTH_KEY]["groq"]["ok"] is False

    # Simulate a restart: nothing left in memory, everything re-read from disk.
    catalog._cache.clear()
    catalog.health.clear()
    catalog._cache_loaded = False

    providers = {p["id"]: p for p in client.get("/api/models").json()["providers"]}
    assert providers["groq"]["verified"] is False
    assert "401" in providers["groq"]["verify_error"]

    # Pasting a new key clears the stale verdict.
    catalog.forget_health("groq")
    providers = {p["id"]: p for p in client.get("/api/models").json()["providers"]}
    assert providers["groq"]["verified"] is None
    assert json.loads((data_dir / "models_cache.json").read_text())[catalog.HEALTH_KEY] == {}


def test_setup_guides_have_key_urls(client):
    res = client.get("/api/providers/setup")
    guides = {g["id"]: g for g in res.json()["providers"]}
    assert guides["anthropic"]["key_url"].startswith("https://console.anthropic.com")
    assert guides["openrouter"]["connect"] == "oauth"
    assert guides["ollama"]["connect"] == "install"
    assert guides["ollama"]["recommended_models"]


def test_system_open_rejects_non_http(client):
    res = client.post("/api/system/open", json={"url": "file:///etc/passwd"})
    assert res.status_code == 400
    res = client.post("/api/system/open", json={"url": "javascript:alert(1)"})
    assert res.status_code == 400
