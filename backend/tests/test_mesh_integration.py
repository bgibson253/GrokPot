"""Parent route/preflight/replay integration uses only local fake providers."""
from unittest.mock import AsyncMock

import httpx
import pytest

from agentdesk import config, db, store
from agentdesk.app import create_app
from agentdesk.providers import catalog, failover, health, mesh, registry
from agentdesk.providers.base import LLMReply, ProviderError, ToolCall
from agentdesk.runtime import agent_context, agent_runner, journal, tools


@pytest.fixture()
def routes(data_dir, monkeypatch):
    config.update_settings({"anthropic_api_key": "test-only", "openrouter_api_key": "test-only", "tier_models": {"economy": "openai:small"}})
    monkeypatch.setattr(catalog, "cached_models", lambda name: [])
    monkeypatch.setattr(catalog, "static_models", lambda name: [
        {"id": value} for value in {"anthropic": ["claude-test"], "openrouter": ["anthropic/claude-test"], "openai": ["small"]}.get(name, [])])
    monkeypatch.setattr(catalog, "is_configured", lambda name, account="default": name in {"anthropic", "openrouter", "openai"})


async def test_same_model_routes_across_providers_and_records_winner(routes, monkeypatch):
    original = AsyncMock(side_effect=ProviderError("quota", kind="quota"))
    alternative = AsyncMock(return_value=LLMReply(text="alternate"))
    class Fake:
        def __init__(self, chat):
            self.chat = chat
    providers = {"anthropic": Fake(original), "openrouter": Fake(alternative)}
    monkeypatch.setattr(registry, "get_provider", lambda name, account="default": providers[name])
    agent = db.with_session(store.create_agent, name="Routing", model="anthropic:claude-test")
    task = db.with_session(store.create_task, agent["id"], "Route", "test")
    with agent_context.calling(agent=agent, task_id=task["id"]):
        reply, account, switched = await failover.chat_with_failover(agent["model"], agent, "system", [], [])
    assert reply.text == "alternate" and reply.provider == "openrouter" and reply.model == "anthropic/claude-test"
    assert switched["provider_from"] == "anthropic" and switched["provider_to"] == "openrouter"
    assert original.await_count == alternative.await_count == 1
    assert "openrouter" in failover.switch_message(switched)
    assert failover.blocked_for(agent["model"], agent)[0] == 0


def test_route_explains_health_and_explicit_strategy(routes):
    health.failure("anthropic", "default", ProviderError("quota", kind="quota"), down=True)
    result = mesh.plan("anthropic:claude-test")
    assert result.eligible[0].provider == "openrouter"
    assert result.candidates[0].health == "unhealthy"
    config.update_settings({"provider_strategy": {"anthropic": "default"}})
    assert mesh.plan("anthropic:claude-test").eligible == ()


async def test_preflight_route_api_never_calls_discovery_or_provider(routes, monkeypatch):
    forbidden = AsyncMock(side_effect=AssertionError("network was called"))
    monkeypatch.setattr(catalog, "discover", forbidden)
    monkeypatch.setattr(catalog, "models_payload", forbidden)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://127.0.0.1") as client:
        response = await client.get("/api/models/preflight")
        assert response.status_code == 200 and response.json()["offline"]
        response = await client.get("/api/models/route", params={"spec": "anthropic:claude-test"})
        assert response.status_code == 200 and response.json()["eligible_specs"][0] == "anthropic:claude-test"
        assert (await client.get("/api/models/route", params={"spec": "bad"})).status_code == 400
        assert (await client.get("/api/models/route", params={"agent": 987654})).status_code == 404
    forbidden.assert_not_awaited()


async def test_runner_journal_replays_through_offline_provider_without_tool_side_effects(data_dir, monkeypatch):
    agent = db.with_session(store.create_agent, name="Replay", model="mock:mock")
    task = db.with_session(store.create_task, agent["id"], "Replay", "test")
    monkeypatch.setattr(agent_runner, "_system_prompt", AsyncMock(return_value="system"))
    scripted = AsyncMock(side_effect=[(LLMReply(tool_calls=[ToolCall("one", "read_file", {"path": "x"})]), "default", None),
                                     (LLMReply(text="reproduced"), "default", None)])
    executor = AsyncMock(return_value="recorded output")
    monkeypatch.setattr(failover, "chat_with_failover", scripted)
    monkeypatch.setattr(tools, "execute", executor)
    assert await agent_runner.execute_task(task["id"], agent["id"]) == "reproduced"
    before = db.with_session(journal.steps, task["id"])
    scripted.side_effect = AssertionError("paid provider called during replay")
    executor.side_effect = AssertionError("tool reexecuted during replay")
    result = await journal.replay_offline(task["id"])
    assert result["mode"] == "recorded_provider_replay"
    assert result["final_text"] == "reproduced" and result["matches_recorded_final"]
    assert result["complete"] and not result["missing_tool_results"]
    assert any(e.get("text") == "recorded output" for e in result["events"])
    assert db.with_session(journal.steps, task["id"]) == before
    executor.assert_awaited_once()


def test_preflight_preserves_free_and_unknown_price_semantics(data_dir, monkeypatch):
    config.update_settings({'tier_models': {'standard': 'chatgpt:gpt-test', 'economy': 'openai:unpriced'}})
    monkeypatch.setattr(catalog, 'cached_models', lambda name: [])
    rows = {row['tier']: row for row in mesh.preflight()['tiers']}
    assert rows['standard']['pricing'] == {'input_per_m': 0.0, 'output_per_m': 0.0, 'source': 'catalog'}
    assert rows['economy']['pricing'] == {'input_per_m': None, 'output_per_m': None, 'source': 'unknown'}


async def test_runner_preserves_neutral_reply_metadata_for_replay(data_dir, monkeypatch):
    agent = db.with_session(store.create_agent, name="Replay metadata", model="mock:mock")
    task = db.with_session(store.create_task, agent["id"], "Replay metadata", "test")
    monkeypatch.setattr(agent_runner, "_system_prompt", AsyncMock(return_value="system"))
    monkeypatch.setattr(failover, "chat_with_failover", AsyncMock(return_value=(
        LLMReply(text="answer", note="recorded note", accounted=True,
                 usage={"input_tokens": 7}, raw={"private": "never persist raw"}), "secondary", None)))
    assert await agent_runner.execute_task(task["id"], agent["id"]) == "answer"
    result = await journal.replay_offline(task["id"])
    assert result["replies"] == [{
        "text": "answer", "tool_calls": [], "note": "recorded note", "usage": {"input_tokens": 7},
        "stop_reason": "", "accounted": True, "provider": "mock", "model": "mock", "account": "secondary"}]
    assert result["matches_recorded_final"]


async def test_runner_records_sanitized_provider_error_for_offline_replay(data_dir, monkeypatch):
    agent = db.with_session(store.create_agent, name="Replay failure", model="mock:mock")
    task = db.with_session(store.create_task, agent["id"], "Replay failure", "test")
    monkeypatch.setattr(agent_runner, "_system_prompt", AsyncMock(return_value="system"))
    provider = AsyncMock(side_effect=ProviderError("secret vendor response", kind="quota", status=402))
    monkeypatch.setattr(failover, "chat_with_failover", provider)
    assert (await agent_runner.execute_task(task["id"], agent["id"])).startswith("[failed]")
    before = db.with_session(journal.steps, task["id"])
    recorded = [row for row in before if row["kind"] == "provider_error"]
    assert len(recorded) == 1
    assert recorded[0]["payload"] == {"kind": "quota", "status": 402, "retry_after": None}
    provider.side_effect = AssertionError("provider called during replay")
    result = await journal.replay_offline(task["id"])
    assert result["errors"] == [{"seq": recorded[0]["seq"], "kind": "quota", "status": 402}]
    assert not result["complete"]
    assert db.with_session(journal.steps, task["id"]) == before
    provider.assert_awaited_once()


async def test_native_budget_downgrade_marks_uncertain_turn_before_call(data_dir, monkeypatch):
    import asyncio
    from agentdesk.runtime import budget

    config.update_settings({"tier_models": {"economy": "chatgpt:gpt-test"}, "budget_downgrade": True})
    agent = db.with_session(store.create_agent, name="Native downgrade", model="mock:mock")
    task = db.with_session(store.create_task, agent["id"], "Native downgrade", "test")
    monkeypatch.setattr(agent_runner, "_system_prompt", AsyncMock(return_value="system"))

    async def request(spec, *_args):
        if spec == "mock:mock":
            raise budget.BudgetExceeded("too expensive")
        assert spec == "chatgpt:gpt-test"
        saved = db.with_session(journal.last_checkpoint, task["id"])
        assert saved["native_inflight"] is True
        raise asyncio.CancelledError()

    monkeypatch.setattr(failover, "chat_with_failover", request)
    ctx = tools.ToolContext(agent=agent, task_id=task["id"], scratch={})
    with pytest.raises(asyncio.CancelledError):
        await agent_runner._run_loop(ctx, task)
    with pytest.raises(RuntimeError, match="Native provider turn interrupted"):
        await agent_runner._run_loop(ctx, {**task, "resume": True})
