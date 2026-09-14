"""Spend budgets (SPEC-v3 §5): thresholds, the pause action, and what /api/state shows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from agentdesk import config, db, store
from agentdesk.events import bus
from agentdesk.runtime import budget


def _spend(project_id: int | None, agent_id: int, cost: float) -> None:
    db.with_session(
        store.add_usage,
        agent_id=agent_id,
        project_id=project_id,
        provider="mock",
        model="mock",
        input_tokens=1000,
        output_tokens=100,
        cost_usd=cost,
    )


def _setup(data_dir: Path) -> dict[str, Any]:
    budget.reset_state()
    db.with_session(store.ensure_core_agents)
    project = db.with_session(store.create_project, "Spendy", "Burn money", "active")
    agent = db.with_session(store.create_agent, name="Burner", project_id=project["id"])
    return {"project": project, "agent": agent}


def test_status_thresholds() -> None:
    assert budget.status(1.0, None) == "ok"
    assert budget.status(1.0, 0) == "ok"
    assert budget.status(7.9, 10) == "ok"
    assert budget.status(8.0, 10) == "warn"
    assert budget.status(10.0, 10) == "over"
    assert budget.status(11.0, 10) == "over"


async def test_a_project_warns_once_at_eighty_percent(data_dir: Path) -> None:
    fixture = _setup(data_dir)
    project, agent = fixture["project"], fixture["agent"]
    db.with_session(store.set_project_budget, project["id"], 10.0)

    _spend(project["id"], agent["id"], 8.5)
    events = await budget.check(project["id"])
    assert [e["threshold"] for e in events] == ["warn"]
    assert events[0]["notified"]["level"] == "warning"

    _spend(project["id"], agent["id"], 0.1)
    assert await budget.check(project["id"]) == [], "the warning must not repeat every call"
    assert db.with_session(store.get_project, project["id"])["status"] == "active"


async def test_hitting_a_project_budget_pauses_it(data_dir: Path) -> None:
    fixture = _setup(data_dir)
    project, agent = fixture["project"], fixture["agent"]
    db.with_session(store.set_project_budget, project["id"], 5.0)
    config.update_settings({"budget_action": "pause"})

    _spend(project["id"], agent["id"], 6.0)
    events = await budget.check(project["id"])
    thresholds = [e["threshold"] for e in events]
    assert "over" in thresholds
    over = next(e for e in events if e["threshold"] == "over")
    assert over["paused_project_ids"] == [project["id"]]
    assert over["notified"]["level"] == "error"

    assert db.with_session(store.get_project, project["id"])["status"] == "paused"
    assert db.with_session(store.get_agent, agent["id"])["paused"] is True


async def test_notify_only_leaves_the_project_running(data_dir: Path) -> None:
    fixture = _setup(data_dir)
    project, agent = fixture["project"], fixture["agent"]
    db.with_session(store.set_project_budget, project["id"], 5.0)
    config.update_settings({"budget_action": "notify"})
    try:
        _spend(project["id"], agent["id"], 6.0)
        events = await budget.check(project["id"])
        over = next(e for e in events if e["threshold"] == "over")
        assert over["paused_project_ids"] == []
        assert db.with_session(store.get_project, project["id"])["status"] == "active"
    finally:
        config.update_settings({"budget_action": "pause"})


async def test_the_global_budget_pauses_every_project(data_dir: Path) -> None:
    fixture = _setup(data_dir)
    agent = fixture["agent"]
    second = db.with_session(store.create_project, "Other", "", "active")
    db.with_session(store.create_agent, name="Second", project_id=second["id"])
    config.update_settings({"monthly_budget_usd": 4.0, "budget_action": "pause"})
    try:
        _spend(fixture["project"]["id"], agent["id"], 5.0)
        events = await budget.check(fixture["project"]["id"])
        over = next(e for e in events if e["scope"] == "global" and e["threshold"] == "over")
        assert sorted(over["paused_project_ids"]) == sorted([fixture["project"]["id"], second["id"]])
        assert {p["status"] for p in db.with_session(store.list_projects)} == {"paused"}
    finally:
        config.update_settings({"monthly_budget_usd": 0.0})


async def test_a_budget_event_reaches_the_notify_bus(data_dir: Path) -> None:
    import asyncio

    fixture = _setup(data_dir)
    db.with_session(store.set_project_budget, fixture["project"]["id"], 1.0)
    bus.bind_loop(asyncio.get_running_loop())
    queue = bus.subscribe()
    try:
        _spend(fixture["project"]["id"], fixture["agent"]["id"], 0.9)
        await budget.check(fixture["project"]["id"])
    finally:
        bus.unsubscribe(queue)

    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    notifications = [e for e in events if e["type"] == "notify"]
    assert notifications, "no notify event was published"
    assert notifications[0]["level"] == "warning"
    assert notifications[0]["link"] == {"type": "project", "id": fixture["project"]["id"]}


async def test_spending_through_the_runner_triggers_the_check(data_dir: Path) -> None:
    """usage.record is the single choke point every LLM call goes through."""
    from agentdesk.runtime import usage

    fixture = _setup(data_dir)
    project, agent = fixture["project"], fixture["agent"]
    db.with_session(store.set_project_budget, project["id"], 0.000001)
    config.update_settings({"budget_action": "pause"})

    await usage.record(
        agent={"id": agent["id"], "project_id": project["id"]},
        provider="anthropic",
        model="claude-sonnet-4-5",
        usage={"input_tokens": 100_000, "output_tokens": 10_000},
        project_id=project["id"],
    )
    assert db.with_session(store.get_project, project["id"])["status"] == "paused"


def test_state_and_projects_expose_spend_and_budget(client: TestClient) -> None:
    budget.reset_state()
    project = db.with_session(store.create_project, "Visible", "", "active")
    agent = db.with_session(store.create_agent, name="Vis", project_id=project["id"])
    _spend(project["id"], agent["id"], 2.5)

    patched = client.patch(f"/api/projects/{project['id']}", json={"budget_usd": 12.5})
    assert patched.status_code == 200 and patched.json()["budget_usd"] == 12.5

    state = client.get("/api/state").json()
    row = next(p for p in state["projects"] if p["id"] == project["id"])
    assert row["budget_usd"] == 12.5
    assert row["spend_month_usd"] == 2.5
    assert state["budget"]["spend_month_usd"] == 2.5
    assert state["budget"]["monthly_budget_usd"] == 0.0

    detail = client.get(f"/api/projects/{project['id']}").json()
    assert detail["spend_month_usd"] == 2.5 and detail["budget_usd"] == 12.5

    cleared = client.patch(f"/api/projects/{project['id']}", json={"budget_usd": None})
    assert cleared.json()["budget_usd"] is None, "sending null must clear the cap"

    renamed = client.patch(f"/api/projects/{project['id']}", json={"name": "Renamed"})
    assert renamed.json()["name"] == "Renamed" and renamed.json()["budget_usd"] is None


def test_month_spend_ignores_older_months(data_dir: Path) -> None:
    from datetime import timedelta

    from agentdesk.models import Usage, utcnow

    project = db.with_session(store.create_project, "History", "", "active")
    agent = db.with_session(store.create_agent, name="Hist", project_id=project["id"])
    _spend(project["id"], agent["id"], 1.0)

    def backdate(session: Any) -> None:
        row = Usage(
            agent_id=agent["id"],
            project_id=project["id"],
            provider="mock",
            model="mock",
            cost_usd=99.0,
            created_at=store.month_start(utcnow()) - timedelta(days=1),
        )
        session.add(row)

    db.with_session(backdate)
    assert db.with_session(store.month_spend, project["id"]) == 1.0


async def test_stop_budget_cancels_only_running_tasks_in_its_project(data_dir, monkeypatch):
    from unittest.mock import AsyncMock
    from agentdesk.runtime import control
    from agentdesk.runtime.inbox import orchestrator

    fixture = _setup(data_dir)
    project, agent = fixture["project"], fixture["agent"]
    other = db.with_session(store.create_project, "Unrelated", "", "active")
    other_agent = db.with_session(store.create_agent, name="Other", project_id=other["id"])
    task = db.with_session(store.create_task, agent["id"], "Stop me", "")
    other_task = db.with_session(store.create_task, other_agent["id"], "Continue", "")
    for row in (task, other_task):
        db.with_session(store.update_task, row["id"], "running")
    monkeypatch.setattr(orchestrator, "running_tasks", lambda: [task["id"], other_task["id"]])
    cancel = AsyncMock(wraps=control.cancel_task)
    monkeypatch.setattr(control, "cancel_task", cancel)
    config.update_settings({"budget_action": "stop"})
    db.with_session(store.set_project_budget, project["id"], 1.0)
    _spend(project["id"], agent["id"], 1.0)

    result = await budget.check(project["id"])

    cancel.assert_awaited_once_with(task["id"])
    assert db.with_session(store.get_task, task["id"])["status"] == "cancelled"
    assert db.with_session(store.get_task, other_task["id"])["status"] == "running"
    assert "Running work is stopping" in result[0]["notified"]["body"]


async def test_budget_downgrade_uses_affordable_model_and_attributes_usage(data_dir, monkeypatch):
    from unittest.mock import AsyncMock
    from agentdesk.providers import pricing, registry
    from agentdesk.providers.base import LLMReply
    from agentdesk.runtime import agent_runner, journal

    config.update_settings({"budget_downgrade": True, "tier_models": {"economy": "mock:economy"}})
    agent = db.with_session(store.create_agent, name="Budget downgrade", model="mock:expensive")
    task = db.with_session(store.create_task, agent["id"], "Save money", "", budget_usd=0.15)
    monkeypatch.setattr(agent_runner, "_system_prompt", AsyncMock(return_value="system"))
    monkeypatch.setattr(pricing, "estimate_cost", lambda provider, model, *args: 0.1 if model == "economy" else 1.0)
    chat = AsyncMock(return_value=LLMReply(text="Affordable answer", usage={"input_tokens": 1, "output_tokens": 1}))
    provider = type("Fake", (), {"chat": chat})()
    monkeypatch.setattr(registry, "get_provider", lambda *args, **kwargs: provider)

    assert await agent_runner.execute_task(task["id"], agent["id"]) == "Affordable answer"

    chat.assert_awaited_once()
    assert chat.call_args.args[0] == "economy"
    rows = db.with_session(journal.steps, task["id"])
    assert [row["payload"]["model"] for row in rows if row["kind"] == "tier_downgrade"] == ["mock:economy"]
    usage = next(row["payload"] for row in rows if row["kind"] == "usage")
    assert usage["provider"] == "mock" and usage["model"] == "economy"
    assert usage["tier"] == "economy" and usage["cost_usd"] == 0.1
