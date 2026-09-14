"""Multiple subscriptions per provider (SPEC-v3 §24).

Spec parsing, per-account provider instances, the accounts endpoints, failover /
round-robin between accounts, and the per-account usage breakdown.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentdesk import config, db, store
from agentdesk.providers import catalog, failover, registry
from agentdesk.providers.base import ProviderError
from agentdesk.providers.mock_provider import MockProvider
from agentdesk.providers.openai_compat import OpenAICompatibleProvider
from agentdesk.runtime import agent_runner
from agentdesk.runtime.inbox import orchestrator

WORK_KEY = "sk-ant-work-000000001234"


def _accounts(provider: str, *rows: dict[str, Any]) -> None:
    config.update_settings({"provider_accounts": {provider: list(rows)}})
    catalog.reset_cache()
    failover.reset_round_robin()


def _account(
    account_id: str = "work", label: str = "Work", key: str = WORK_KEY, **extra: Any
) -> dict[str, Any]:
    return {"id": account_id, "label": label, "api_key": key, "enabled": True, **extra}


# --------------------------------------------------------------------------- #
# Spec grammar: provider[@account]:model
# --------------------------------------------------------------------------- #


def test_spec_grammar_parses_and_keeps_the_account(data_dir: Path) -> None:
    assert registry.parse_spec("anthropic:claude-x") == ("anthropic", "", "claude-x")
    assert registry.parse_spec("anthropic@work:claude-x") == ("anthropic", "work", "claude-x")
    # Case and padding are normalised; a model id may itself contain colons.
    assert registry.parse_spec(" Anthropic@Work : claude-x ") == ("anthropic", "work", "claude-x")
    assert registry.parse_spec("ollama@box:qwen3:8b") == ("ollama", "box", "qwen3:8b")

    for bad in ("claude-x", "anthropic:", "@work:claude-x", "anthropic@:claude-x", "anthropic@WORK!:x"):
        with pytest.raises(ProviderError):
            registry.parse_spec(bad)


def test_resolve_keeps_the_two_tuple_and_adds_the_account(data_dir: Path) -> None:
    _accounts("mock", _account())
    # The old two-tuple caller contract is untouched: the account is stripped.
    assert registry.resolve_spec("mock@work:mock") == ("mock", "mock")
    assert registry.resolve_spec3("mock@work:mock") == ("mock", "work", "mock")
    assert registry.resolve_spec3("mock:mock") == ("mock", "", "mock")

    provider, model = registry.resolve("mock@work:mock")
    assert model == "mock" and provider.api_key() == "mock-key-work"

    name, account, model, instance = registry.resolve_full("mock@work:mock")
    assert (name, account, model) == ("mock", "work", "mock")
    assert instance is provider  # cached per (provider, account)

    # "default"/"auto" go through the tier map and keep whatever account they name.
    config.update_settings({"default_model": "mock@work:mock", "tier_models": {}})
    assert registry.resolved_label(None) == "mock@work:mock"
    assert registry.resolve_full("default")[1] == "work"
    assert registry.describe_model({"model": "mock@work:mock"}) == {
        "model_mode": "explicit",
        "resolved_model": "mock@work:mock",
        "account": "work",
    }
    assert registry.describe_model({"model": "mock:mock"})["account"] == "default"
    assert registry.spec_label("mock", None, "mock") == "mock:mock"
    assert registry.spec_label("mock", "work", "mock") == "mock@work:mock"


def test_account_ids_are_validated(data_dir: Path) -> None:
    assert registry.valid_account_id("work") is True
    assert registry.valid_account_id("work-2") is True
    assert registry.valid_account_id("default") is False  # reserved for the legacy key
    assert registry.valid_account_id("Work Laptop") is False
    assert registry.valid_account_id("x" * 33) is False
    assert registry.normalise_account(" WORK ") == "work"
    assert registry.normalise_account("") == "default"


# --------------------------------------------------------------------------- #
# Per-account provider instances
# --------------------------------------------------------------------------- #


def test_per_account_instances_read_their_own_key_live(data_dir: Path) -> None:
    config.update_settings({"anthropic_api_key": "sk-ant-default"})
    _accounts("anthropic", _account())

    base = registry.get_provider("anthropic")
    work = registry.get_provider("anthropic", "work")
    assert base is not work
    assert base.api_key() == "sk-ant-default"
    assert work.api_key() == WORK_KEY
    assert work.configured() is True
    assert registry.get_provider("anthropic", "work") is work  # cached

    # A key change needs no restart and no cache reset.
    _accounts("anthropic", _account(key="sk-ant-work-rotated"))
    assert work.api_key() == "sk-ant-work-rotated"

    # Deleting the account leaves the instance harmlessly unconfigured.
    _accounts("anthropic")
    assert work.api_key() == ""
    assert work.configured() is False
    assert catalog.is_configured("anthropic", "work") is False
    assert catalog.is_configured("anthropic") is True


def test_account_base_url_and_org_id(data_dir: Path) -> None:
    _accounts("openai", _account(key="sk-openai-work", base_url="https://proxy.example/v1", org_id="org-42"))
    provider = registry.get_provider("openai", "work")
    assert provider.base_url() == "https://proxy.example/v1"
    assert provider.org_id() == "org-42"
    # The default account keeps talking to api.openai.com with no organisation header.
    assert registry.get_provider("openai").base_url() == ""
    assert registry.get_provider("openai").org_id() == ""

    # OpenAI-compatible vendors inherit the vendor base URL unless the account overrides it.
    _accounts("groq", _account(key="gsk_work_key_1234567890"))
    groq = registry.get_provider("groq", "work")
    assert isinstance(groq, OpenAICompatibleProvider)
    assert groq.base_url() == "https://api.groq.com/openai/v1"
    assert groq.api_key() == "gsk_work_key_1234567890"
    _accounts("groq", _account(key="gsk_work_key_1234567890", base_url="http://localhost:9/v1"))
    assert registry.get_provider("groq", "work").base_url() == "http://localhost:9/v1"


def test_mock_provider_exposes_its_account_and_can_be_scripted_to_fail(data_dir: Path) -> None:
    import asyncio

    assert MockProvider().api_key() == "mock-key-default"
    assert registry.get_provider("mock", "work").api_key() == "mock-key-work"

    system = "You are Tester. fail account `default`"
    with pytest.raises(ProviderError) as error:
        asyncio.run(MockProvider().chat("mock", system, [{"role": "user", "content": "hi"}], []))
    assert "429" in str(error.value)
    # Another account is unaffected.
    reply = asyncio.run(
        MockProvider(account="work").chat("mock", system, [{"role": "user", "content": "hi"}], [])
    )
    assert reply.text


def test_settings_merge_keeps_a_masked_account_key(client: TestClient) -> None:
    _accounts("anthropic", _account())
    redacted = client.get("/api/settings").json()
    assert redacted["provider_accounts"]["anthropic"][0]["api_key"] == config.MASK

    # Re-submitting exactly what the UI was shown must not wipe the stored key.
    assert client.put("/api/settings", json={"provider_accounts": redacted["provider_accounts"]}).status_code == 200
    assert config.get_settings().account("anthropic", "work").api_key == WORK_KEY

    # A real value still replaces it.
    client.put(
        "/api/settings",
        json={"provider_accounts": {"anthropic": [_account(key="sk-ant-new-key")]}},
    )
    assert config.get_settings().account("anthropic", "work").api_key == "sk-ant-new-key"


# --------------------------------------------------------------------------- #
# GET /api/models — accounts + strategy
# --------------------------------------------------------------------------- #


def test_models_payload_lists_accounts_default_first(client: TestClient) -> None:
    config.update_settings({"anthropic_api_key": "sk-ant-api03-abcdefwxyz"})
    _accounts("anthropic", _account(), _account("spare", "Spare", "", enabled=False))

    providers = {p["id"]: p for p in client.get("/api/models").json()["providers"]}
    anthropic = providers["anthropic"]
    assert anthropic["strategy"] == "failover"
    accounts = anthropic["accounts"]
    assert [a["id"] for a in accounts] == ["default", "work", "spare"]
    assert accounts[0] == {
        "id": "default",
        "label": "Default",
        "configured": True,
        "verified": None,
        "verify_error": None,
        "is_default": True,
        "enabled": True,
        "masked_key": "sk-…wxyz",
        "base_url": "",
        "org_id": "",
    }
    assert accounts[1]["label"] == "Work"
    assert accounts[1]["configured"] is True
    assert accounts[1]["is_default"] is False
    assert accounts[1]["masked_key"] == "sk-…1234"
    # A keyless, switched-off account is still listed — just not usable.
    assert accounts[2]["enabled"] is False
    assert accounts[2]["configured"] is False
    assert accounts[2]["masked_key"] == ""

    # `default` is listed even for a provider with no key at all, and models are listed
    # once per provider rather than once per account.
    assert [a["id"] for a in providers["groq"]["accounts"]] == ["default"]
    assert providers["groq"]["accounts"][0]["configured"] is False
    assert all(m["provider"] == "anthropic" for m in anthropic["models"])


def test_health_is_kept_per_account(client: TestClient) -> None:
    _accounts("groq", _account(key="gsk_work_key_1234567890"))
    catalog.set_health(catalog.health_key("groq", "work"), False, "401 invalid api key")
    catalog.set_health(catalog.health_key("groq"), True, None)

    accounts = {a["id"]: a for a in client.get("/api/providers/groq/accounts").json()}
    assert accounts["default"]["verified"] is True
    assert accounts["work"]["verified"] is False
    assert "401" in accounts["work"]["verify_error"]
    assert catalog.health_key("groq", "work") == "groq@work"
    assert catalog.health_key("groq") == "groq"  # the legacy key's verdict stays where it was


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #


def test_accounts_crud_endpoints(client: TestClient) -> None:
    created = client.post(
        "/api/providers/mock/accounts", json={"label": "Work Laptop", "api_key": "mock-key"}
    )
    assert created.status_code == 200
    body = created.json()
    assert body["account"]["id"] == "work-laptop"  # id derived from the label
    assert body["account"]["label"] == "Work Laptop"
    assert body["ok"] is True  # the mock provider answers the ping
    assert body["models_count"] >= 1

    # Ids are unique per provider.
    assert client.post("/api/providers/mock/accounts", json={"id": "work-laptop", "label": "x"}).status_code == 409
    # …and `default` is not a legal id.
    assert client.post("/api/providers/mock/accounts", json={"id": "default", "label": "x"}).status_code == 400
    assert client.post("/api/providers/nope/accounts", json={"label": "x"}).status_code == 404

    listed = client.get("/api/providers/mock/accounts").json()
    assert [a["id"] for a in listed] == ["default", "work-laptop"]

    updated = client.put(
        "/api/providers/mock/accounts/work-laptop",
        json={"label": "Renamed", "enabled": False, "api_key": config.MASK},
    ).json()
    assert updated["label"] == "Renamed"
    assert updated["enabled"] is False
    assert config.get_settings().account("mock", "work-laptop").api_key == "mock-key"  # mask kept
    assert client.put("/api/providers/mock/accounts/ghost", json={"label": "x"}).status_code == 404

    tested = client.post("/api/providers/mock/accounts/work-laptop/test").json()
    assert tested["ok"] is True
    assert tested["latency_ms"] >= 0
    assert client.post("/api/providers/mock/accounts/ghost/test").status_code == 404

    strategy = client.put("/api/providers/mock/strategy", json={"strategy": "round_robin"}).json()
    assert strategy == {"provider": "mock", "strategy": "round_robin"}
    assert failover.strategy_for("mock") == "round_robin"
    assert client.put("/api/providers/mock/strategy", json={"strategy": "nonsense"}).status_code == 400


def test_connect_can_target_one_account(client: TestClient) -> None:
    result = client.post(
        "/api/providers/mock/connect", json={"account": "work", "api_key": "mock-key", "label": "Work"}
    ).json()
    assert result["account"] == "work"
    assert result["ok"] is True
    assert config.get_settings().account("mock", "work").api_key == "mock-key"
    # The legacy key field is untouched by an account connect.
    assert client.post("/api/providers/mock/connect", json={}).json()["account"] == "default"
    assert client.post("/api/providers/mock/connect", json={"account": "Not Valid"}).status_code == 400


def test_openrouter_oauth_start_remembers_the_account(client: TestClient) -> None:
    body = client.get("/api/providers/openrouter/oauth/start?account=work").json()
    assert body["account"] == "work"
    assert body["url"].startswith("https://openrouter.ai/auth?")
    assert client.get("/api/providers/openrouter/oauth/start?account=no good").status_code == 400


def test_deleting_an_account_rewrites_every_spec_that_used_it(client: TestClient) -> None:
    _accounts("mock", _account(key="mock-key"))
    config.update_settings(
        {
            "default_model": "mock@work:mock",
            "tier_models": {"frontier": "mock@work:mock", "fast": "mock:mock"},
            "vision_model": "mock@work:mock",
        }
    )
    pinned = db.with_session(store.create_agent, name="Pinned", model="mock@work:mock")
    other = db.with_session(store.create_agent, name="Other", model="mock:mock")

    assert client.delete("/api/providers/mock/accounts/default").status_code == 400
    assert client.delete("/api/providers/mock/accounts/ghost").status_code == 404

    deleted = client.delete("/api/providers/mock/accounts/work").json()
    assert deleted["ok"] is True
    # default_model + one tier + vision_model + one agent
    assert deleted["rewritten"] == 4

    settings = config.get_settings()
    assert settings.default_model == "mock:mock"
    assert settings.tier_models == {"frontier": "mock:mock", "fast": "mock:mock"}
    assert settings.vision_model == "mock:mock"
    assert settings.accounts_for("mock") == []
    assert db.with_session(store.get_agent, pinned["id"])["model"] == "mock:mock"
    assert db.with_session(store.get_agent, other["id"])["model"] == "mock:mock"

    # Another provider's identically named account is left alone.
    _accounts("groq", _account(key="fixture-groq-key"))
    db.with_session(store.create_agent, name="Groqqer", model="groq@work:llama")
    client.delete("/api/providers/mock/accounts/work")
    assert config.get_settings().account("groq", "work") is not None


# --------------------------------------------------------------------------- #
# Failover / round-robin
# --------------------------------------------------------------------------- #


def test_retryable_classification() -> None:
    for message in (
        "429 Too Many Requests",
        "rate_limit_error: slow down",
        "402 Payment Required",
        "insufficient_quota",
        "You have run out of credit",
        "billing hard limit reached",
        "Overloaded",
        "529 overloaded_error",
    ):
        assert failover.is_retryable(ProviderError(message)) is True, message
    for message in ("401 invalid api key", "model not found", "connection refused", ""):
        assert failover.is_retryable(ProviderError(message)) is False, message
    assert failover.reason_for(ProviderError("429 slow down")) == "rate limited"
    assert failover.reason_for(ProviderError("insufficient_quota")) == "out of credit"
    assert failover.reason_for(ProviderError("529 overloaded")) == "overloaded"


async def test_failover_moves_to_the_next_account(data_dir: Path) -> None:
    _accounts("mock", _account(key="mock-key"))
    system = "You are Tester. fail account `default`"

    reply, account, switched = await failover.chat_with_failover(
        "mock:mock", None, system, [{"role": "user", "content": "hello"}], []
    )
    assert reply.text
    assert account == "work"
    assert {k: v for k, v in switched.items() if k not in {"detail", "kind", "attempt"}} == {
        "provider": "mock",
        "from": "default",
        "to": "work",
        "reason": "rate limited",
    }
    assert "rate limit" in switched["detail"]
    assert switched["kind"] == "rate_limit" and switched["attempt"] == 1
    assert failover.switch_message(switched) == "Switched to account work (rate limited on default)"

    # Nothing to switch to → the provider error surfaces.
    with pytest.raises(ProviderError):
        await failover.chat_with_failover(
            "mock:mock",
            None,
            "You are Tester. fail account `default` fail account `work`",
            [{"role": "user", "content": "hello"}],
            [],
        )


async def test_an_explicit_account_is_tried_first(data_dir: Path) -> None:
    _accounts("mock", _account(key="mock-key"))
    assert failover.account_order("mock") == ["default", "work"]
    assert failover.account_order("mock", "work") == ["work", "default"]

    _reply, account, switched = await failover.chat_with_failover(
        "mock@work:mock", None, "You are Tester.", [{"role": "user", "content": "hi"}], []
    )
    assert account == "work"
    assert switched is None

    # A pinned account that is rate limited still falls back under the failover strategy.
    _reply, account, switched = await failover.chat_with_failover(
        "mock@work:mock",
        None,
        "You are Tester. fail account `work`",
        [{"role": "user", "content": "hi"}],
        [],
    )
    assert account == "default"
    assert switched["from"] == "work"


async def test_round_robin_alternates_between_accounts(data_dir: Path) -> None:
    _accounts("mock", _account(key="mock-key"))
    config.update_settings({"provider_strategy": {"mock": "round_robin"}})
    failover.reset_round_robin()

    used = []
    for _ in range(4):
        _reply, account, _switched = await failover.chat_with_failover(
            "mock:mock", None, "You are Tester.", [{"role": "user", "content": "hi"}], []
        )
        used.append(account)
    assert used == ["default", "work", "default", "work"]

    # An explicit account opts out of the rotation.
    for _ in range(2):
        _reply, account, _switched = await failover.chat_with_failover(
            "mock@work:mock", None, "You are Tester.", [{"role": "user", "content": "hi"}], []
        )
        assert account == "work"

    # Disabled accounts are never rotated into.
    _accounts("mock", _account(key="mock-key", enabled=False))
    config.update_settings({"provider_strategy": {"mock": "round_robin"}})
    assert failover.account_order("mock") == ["default"]


async def test_the_default_strategy_never_switches(data_dir: Path) -> None:
    _accounts("mock", _account(key="mock-key"))
    config.update_settings({"provider_strategy": {"mock": "default"}})
    assert failover.account_order("mock") == ["default"]
    assert failover.account_order("mock", "work") == ["work"]

    with pytest.raises(ProviderError) as error:
        await failover.chat_with_failover(
            "mock:mock",
            None,
            "You are Tester. fail account `default`",
            [{"role": "user", "content": "hi"}],
            [],
        )
    assert error.value.kind == "rate_limit" and error.value.status == 429
    assert "rate limit" in str(error.value)


async def test_a_run_records_the_account_that_answered(data_dir: Path) -> None:
    _accounts("mock", _account(key="mock-key"))
    agent = db.with_session(
        store.create_agent,
        name="Failing",
        model="mock:mock",
        system_prompt="You are Failing. fail account `default`",
    )
    try:
        _task, result = await agent_runner.run_task_now(
            agent["id"], "Say hi", "Say hi to the tester.", timeout=30.0
        )
    finally:
        await orchestrator.shutdown()

    assert not result.startswith("[failed]")
    rows = db.with_session(store.list_usage, "24h", agent["id"])
    assert rows and all(row["account"] == "work" for row in rows)

    traces = db.with_session(store.list_traces, agent["id"])
    switch = next(t for t in traces if (t.get("meta") or {}).get("failover"))
    assert switch["content"] == "Switched to account work (rate limited on default)"
    assert switch["meta"]["failover"]["to"] == "work"


async def test_an_agent_pinned_to_an_account_bills_that_account(client: TestClient) -> None:
    _accounts("mock", _account(key="mock-key"))
    agent = db.with_session(store.create_agent, name="Pinned", model="mock@work:mock")
    assert client.get(f"/api/agents/{agent['id']}").json()["resolved_model"] == "mock@work:mock"

    try:
        _task, result = await agent_runner.run_task_now(
            agent["id"], "Say hi", "Say hi to the tester.", timeout=30.0
        )
    finally:
        await orchestrator.shutdown()

    assert not result.startswith("[failed]")
    rows = db.with_session(store.list_usage, "24h", agent["id"])
    assert rows and all(row["account"] == "work" for row in rows)
    traces = db.with_session(store.list_traces, agent["id"])
    assert not any((t.get("meta") or {}).get("failover") for t in traces)


# --------------------------------------------------------------------------- #
# Usage by account
# --------------------------------------------------------------------------- #


def test_usage_summary_breaks_down_by_account(client: TestClient) -> None:
    _accounts("anthropic", _account())

    def seed(session: Any) -> dict[str, Any]:
        agent = store.create_agent(session, name="Spender")
        store.add_usage(
            session,
            agent_id=agent["id"],
            provider="anthropic",
            model="claude-sonnet-4-5",
            account="work",
            input_tokens=1_000_000,
            output_tokens=0,
            cost_usd=3.0,
        )
        store.add_usage(
            session,
            agent_id=agent["id"],
            provider="anthropic",
            model="claude-sonnet-4-5",
            input_tokens=1000,
            output_tokens=100,
            cost_usd=0.005,
        )
        return agent

    db.with_session(seed)

    summary = client.get("/api/usage/summary?window=24h").json()
    by_account = {row["account"]: row for row in summary["by_account"]}
    assert set(by_account) == {"default", "work"}
    assert by_account["work"] == {
        "provider": "anthropic",
        "account": "work",
        "label": "Work",
        "input": 1_000_000,
        "output": 0,
        "cost_usd": 3.0,
        "calls": 1,
    }
    assert by_account["default"]["label"] == "Default"
    assert summary["by_account"][0]["account"] == "work"  # sorted by cost

    # The same model billed to two accounts stays two rows, each labelled with its spec.
    by_model = {row["name"]: row for row in summary["by_model"]}
    assert set(by_model) == {"anthropic:claude-sonnet-4-5", "anthropic@work:claude-sonnet-4-5"}
    assert by_model["anthropic@work:claude-sonnet-4-5"]["account"] == "work"
    assert by_model["anthropic:claude-sonnet-4-5"]["account"] == "default"

    rows = client.get("/api/usage/recent").json()["rows"]
    assert {row["account"] for row in rows} == {"default", "work"}


def test_usage_account_column_is_migrated_into_an_old_database(data_dir: Path) -> None:
    """A pre-v3.3 ``usage`` table has no ``account``; every existing row becomes "default"."""
    import sqlite3

    db.reset()
    path = config.db_path()
    path.unlink(missing_ok=True)
    connection = sqlite3.connect(path)
    with connection:
        connection.execute(
            """CREATE TABLE usage (
                id INTEGER NOT NULL PRIMARY KEY,
                agent_id INTEGER NOT NULL,
                project_id INTEGER,
                task_id INTEGER,
                provider VARCHAR(60) NOT NULL,
                model VARCHAR(200) NOT NULL,
                input_tokens INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL,
                cached_tokens INTEGER NOT NULL,
                cost_usd FLOAT,
                created_at DATETIME NOT NULL
            )"""
        )
        connection.execute(
            "INSERT INTO usage VALUES (1, 1, NULL, NULL, 'anthropic', 'claude-x', 10, 5, 0, 0.1, "
            "datetime('now'))"
        )
    connection.close()

    db.init()
    rows = db.with_session(store.list_usage, "all")
    assert rows and rows[0]["account"] == "default"
    summary = db.with_session(store.usage_summary, "all")
    assert summary["by_account"][0]["account"] == "default"


# --------------------------------------------------------------------------- #
# A provider that is only keyed through an extra account
# --------------------------------------------------------------------------- #


def test_a_provider_keyed_only_through_an_extra_account_is_usable(client: TestClient) -> None:
    _accounts("groq", _account(key="gsk_work_key_1234567890"))
    assert catalog.configured_accounts("groq") == ["work"]
    assert catalog.first_configured_account("groq") == "work"

    providers = {p["id"]: p for p in client.get("/api/models").json()["providers"]}
    # The provider reads as configured, and its models are still listed once.
    assert providers["groq"]["configured"] is True
    assert providers["groq"]["accounts"][0]["configured"] is False

    # Tier suggestions and the vision list name the account that actually has the key.
    suggestions = client.get("/api/models/suggest-tiers").json()["tier_models"]
    assert suggestions["standard"].startswith("groq@work:")
    assert registry.resolve_full(suggestions["standard"])[1] == "work"

    config.update_settings({"anthropic_api_key": ""})
    _accounts("anthropic", _account())
    assert any(spec.startswith("anthropic@work:") for spec in catalog.vision_specs())
