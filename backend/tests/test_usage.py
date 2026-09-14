"""A5: token/cost tracking — pricing, usage rows, the endpoints and the WS event."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentdesk import db, store
from agentdesk.providers import pricing

MAX_EVENTS = 200


# --------------------------------------------------------------------------- #
# Pricing
# --------------------------------------------------------------------------- #


def test_pricing_table_and_estimates() -> None:
    assert pricing.price_for("anthropic", "claude-sonnet-4-5") == (3.0, 15.0)
    assert pricing.price_for("openai", "gpt-5") == (1.25, 10.0)
    assert pricing.price_for("deepseek", "deepseek-chat") == (0.27, 1.1)
    # Local providers are free.
    assert pricing.price_for("ollama", "qwen3:8b") == (0.0, 0.0)
    assert pricing.price_for("lmstudio", "whatever") == (0.0, 0.0)
    # Unknown model -> no cost rather than a guess.
    assert pricing.price_for("anthropic", "claude-from-2030") is None
    assert pricing.estimate_cost("anthropic", "claude-from-2030", 1000, 1000) is None

    assert pricing.estimate_cost("anthropic", "claude-sonnet-4-5", 1_000_000, 0) == 3.0
    assert pricing.estimate_cost("anthropic", "claude-sonnet-4-5", 0, 1_000_000) == 15.0
    assert pricing.estimate_cost("ollama", "qwen3:8b", 5000, 5000) == 0.0


def test_openrouter_live_pricing_is_learned() -> None:
    pricing.learn("openrouter:acme/turbo", 1.5, 4.5)
    assert pricing.price_for("openrouter", "acme/turbo") == (1.5, 4.5)
    assert pricing.estimate_cost("openrouter", "acme/turbo", 2_000_000, 0) == 3.0
    assert "openrouter:acme/turbo" in pricing.known_prices()


# --------------------------------------------------------------------------- #
# Store level
# --------------------------------------------------------------------------- #


@pytest.fixture()
def seeded(data_dir: Path) -> dict[str, Any]:
    def build(session: Any) -> dict[str, Any]:
        store.ensure_core_agents(session)
        project = store.create_project(session, "Costed", "Watch the money.")
        agent_a = store.create_agent(session, name="Spender", project_id=project["id"])
        agent_b = store.create_agent(session, name="Saver", project_id=project["id"])
        store.add_usage(
            session,
            agent_id=agent_a["id"],
            project_id=project["id"],
            provider="anthropic",
            model="claude-sonnet-4-5",
            input_tokens=1_000_000,
            output_tokens=0,
            cost_usd=3.0,
        )
        store.add_usage(
            session,
            agent_id=agent_b["id"],
            project_id=project["id"],
            provider="ollama",
            model="qwen3:8b",
            input_tokens=100,
            output_tokens=50,
            cost_usd=0.0,
        )
        return {"project": project, "a": agent_a, "b": agent_b}

    return db.with_session(build)


def test_usage_summary_breakdowns(seeded: dict[str, Any]) -> None:
    summary = db.with_session(store.usage_summary, "24h")
    assert summary["window"] == "24h"
    assert summary["total"] == {"input": 1_000_100, "output": 50, "cost_usd": 3.0, "calls": 2}

    by_agent = {row["name"]: row for row in summary["by_agent"]}
    assert by_agent["Spender"]["cost_usd"] == 3.0
    assert by_agent["Spender"]["project_id"] == seeded["project"]["id"]
    assert by_agent["Saver"]["calls"] == 1
    assert summary["by_agent"][0]["name"] == "Spender"  # sorted by cost

    by_project = {row["name"]: row for row in summary["by_project"]}
    assert by_project["Costed"]["cost_usd"] == 3.0

    by_model = {row["name"]: row for row in summary["by_model"]}
    assert set(by_model) == {"anthropic:claude-sonnet-4-5", "ollama:qwen3:8b"}
    assert by_model["ollama:qwen3:8b"]["input"] == 100

    scoped = db.with_session(store.usage_summary, "24h", seeded["b"]["id"], None)
    assert scoped["total"]["calls"] == 1
    assert db.with_session(store.usage_by_agent, "24h")[seeded["a"]["id"]]["cost_usd"] == 3.0
    assert len(db.with_session(store.list_usage, "all")) == 2
    assert store.window_start("all") is None
    assert store.window_start("7d") is not None


def test_usage_endpoints(client: TestClient, seeded: dict[str, Any]) -> None:
    summary = client.get("/api/usage/summary?window=24h").json()
    assert summary["total"]["calls"] == 2
    assert summary["total"]["cost_usd"] == 3.0
    for key in ("by_project", "by_agent", "by_model"):
        assert summary[key]

    for window in ("24h", "7d", "30d", "all"):
        assert client.get(f"/api/usage/summary?window={window}").status_code == 200
    assert client.get("/api/usage/summary?window=nope").status_code == 400

    agent_view = client.get(f"/api/usage/agents/{seeded['a']['id']}?window=7d").json()
    assert agent_view["name"] == "Spender"
    assert agent_view["total"]["calls"] == 1
    assert client.get("/api/usage/agents/99999").status_code == 404

    project_view = client.get(f"/api/usage/projects/{seeded['project']['id']}").json()
    assert project_view["name"] == "Costed"
    assert project_view["total"]["calls"] == 2
    assert client.get("/api/usage/projects/99999").status_code == 404

    assert client.get("/api/usage/recent").json()["rows"]
    prices = client.get("/api/usage/pricing").json()
    assert prices["prices"]["anthropic:claude-sonnet-4-5"]["input_per_m"] == 3.0
    assert "ollama" in prices["free_providers"]


def test_state_agents_carry_usage_24h(client: TestClient, seeded: dict[str, Any]) -> None:
    state = client.get("/api/state").json()
    row = next(a for a in state["agents"] if a["id"] == seeded["a"]["id"])
    assert row["usage_24h"] == {"input": 1_000_000, "output": 0, "cost_usd": 3.0, "calls": 1}
    idle = next(a for a in state["agents"] if a["kind"] == "concierge")
    assert idle["usage_24h"] == {"input": 0, "output": 0, "cost_usd": 0.0, "calls": 0}

    project = next(p for p in state["projects"] if p["id"] == seeded["project"]["id"])
    assert project["usage_24h"]["cost_usd"] == 3.0
    assert state["usage_24h"]["calls"] == 2


# --------------------------------------------------------------------------- #
# End to end: a real run records usage and broadcasts it
# --------------------------------------------------------------------------- #


def test_running_a_task_records_usage_and_broadcasts(client: TestClient, data_dir: Path) -> None:
    agent = db.with_session(store.create_agent, name="Worker", model="mock:mock")

    with client.websocket_connect("/ws") as websocket:
        assert websocket.receive_json()["type"] == "state_snapshot"
        response = client.post(
            f"/api/agents/{agent['id']}/tasks",
            json={"title": "Say hi", "instructions": "Say hi to the tester."},
        )
        assert response.status_code == 200

        usage_events: list[dict[str, Any]] = []
        for _ in range(MAX_EVENTS):
            event = websocket.receive_json()
            if event["type"] == "usage":
                usage_events.append(event)
            if event["type"] == "agent_status" and event["agent_id"] == agent["id"] and event["status"] == "red":
                break
        else:  # pragma: no cover - would mean the run never settled
            pytest.fail("the run never settled")

    assert usage_events, "no usage event was broadcast"
    first = usage_events[0]
    assert first["agent_id"] == agent["id"]
    assert first["input_tokens"] > 0
    assert first["output_tokens"] > 0
    assert first["cost_usd"] == 0.0  # the mock provider is free

    rows = db.with_session(store.list_usage, "24h", agent["id"])
    assert rows
    assert rows[0]["provider"] == "mock"
    assert rows[0]["model"] == "mock"
    assert rows[0]["task_id"] == response.json()["id"]
    assert rows[0]["input_tokens"] > 0

    summary = client.get(f"/api/usage/agents/{agent['id']}").json()
    assert summary["total"]["calls"] == len(rows)
