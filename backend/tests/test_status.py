"""Status lights: delegation turns the delegator yellow, then both go red."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentdesk import db, store
from agentdesk.runtime.prompts import worker_system_prompt

MAX_EVENTS = 200


@pytest.fixture()
def duo(data_dir) -> dict[str, Any]:
    """A project with agent A (told to delegate to B) and agent B."""
    def build(session: Any) -> dict[str, Any]:
        store.ensure_core_agents(session)
        project = store.create_project(session, "Relay", "Prove the yellow light works.")
        base = worker_system_prompt(
            name="Alpha", role="Coordinator", project="Relay", goal="Prove the yellow light works."
        )
        alpha = store.create_agent(
            session,
            name="Alpha",
            role="Coordinator",
            project_id=project["id"],
            system_prompt=base + "\n\nWhen you get a task, delegate to Beta and report what they say.",
        )
        beta = store.create_agent(
            session,
            name="Beta",
            role="Specialist",
            project_id=project["id"],
            system_prompt=worker_system_prompt(
                name="Beta", role="Specialist", project="Relay", goal="Answer Alpha."
            ),
        )
        return {"project": project, "alpha": alpha, "beta": beta}

    return db.with_session(build)


def test_delegation_status_transitions_and_websocket_events(client: TestClient, duo: dict[str, Any]) -> None:
    alpha, beta = duo["alpha"], duo["beta"]

    with client.websocket_connect("/ws") as websocket:
        snapshot = websocket.receive_json()
        assert snapshot["type"] == "state_snapshot"
        assert {a["name"] for a in snapshot["state"]["agents"]} >= {"Alpha", "Beta"}

        response = client.post(
            f"/api/agents/{alpha['id']}/tasks",
            json={"title": "Ask Beta", "instructions": "Find out what Beta thinks about the relay."},
        )
        assert response.status_code == 200
        task_id = response.json()["id"]

        statuses: list[dict[str, Any]] = []
        tasks: list[dict[str, Any]] = []
        for _ in range(MAX_EVENTS):
            event = websocket.receive_json()
            if event["type"] == "agent_status":
                statuses.append(event)
                if event["agent_id"] == alpha["id"] and event["status"] == "red":
                    break
            elif event["type"] == "task":
                tasks.append(event["task"])
        else:  # pragma: no cover - would mean the run never settled
            pytest.fail("Alpha never returned to idle")

    def for_agent(agent_id: int) -> list[dict[str, Any]]:
        return [e for e in statuses if e["agent_id"] == agent_id]

    alpha_events = for_agent(alpha["id"])
    beta_events = for_agent(beta["id"])

    # Alpha: green -> yellow (waiting on Beta) -> green -> red
    assert [e["status"] for e in alpha_events][:2] == ["green", "yellow"]
    yellow = alpha_events[1]
    assert yellow["waiting_on_agent_id"] == beta["id"]
    assert yellow["status_detail"] == "Waiting on Beta"
    assert alpha_events[-1]["status"] == "red"
    assert alpha_events[-1]["waiting_on_agent_id"] is None

    # Beta actually worked and finished.
    assert [e["status"] for e in beta_events][0] == "green"
    assert beta_events[-1]["status"] == "red"

    # Task rows: Alpha blocked while waiting, and a task was created for Beta.
    assert any(t["id"] == task_id and t["status"] == "blocked" for t in tasks)
    assert any(t["agent_id"] == beta["id"] for t in tasks)

    final_alpha = db.with_session(store.get_agent, alpha["id"])
    final_beta = db.with_session(store.get_agent, beta["id"])
    assert final_alpha["status"] == "red"
    assert final_alpha["waiting_on_agent_id"] is None
    assert final_beta["status"] == "red"

    alpha_task = db.with_session(store.get_task, task_id)
    assert alpha_task["status"] == "done"
    assert alpha_task["result"].strip()

    beta_tasks = db.with_session(store.list_tasks, beta["id"])
    assert beta_tasks and beta_tasks[0]["status"] == "done"


async def test_agent_settles_before_the_task_is_marked_done(data_dir: Path) -> None:
    """Whoever sees ``status="done"`` must not still see the agent working.

    ``done`` is what every client polls for (the REST API, the approval tests, the UI),
    so the light has to be settled before the task row flips.
    """
    from agentdesk.events import bus
    from agentdesk.runtime import agent_runner
    from agentdesk.runtime.inbox import orchestrator

    db.with_session(store.ensure_core_agents)
    agent = db.with_session(store.create_agent, name="Solo", model="mock:mock")
    bus.bind_loop(asyncio.get_running_loop())
    queue = bus.subscribe()
    try:
        task, _ = await agent_runner.run_task_now(agent["id"], "Say hi", "Say hi to the tester.")
    finally:
        bus.unsubscribe(queue)
        await orchestrator.shutdown()

    events: list[dict[str, Any]] = []
    while not queue.empty():
        events.append(queue.get_nowait())

    def index(predicate: Any) -> int:
        return next(i for i, event in enumerate(events) if predicate(event))

    done_at = index(
        lambda e: e["type"] == "task" and e["task"]["id"] == task["id"] and e["task"]["status"] == "done"
    )
    red_at = index(
        lambda e: e["type"] == "agent_status" and e["agent_id"] == agent["id"] and e["status"] == "red"
    )
    assert red_at < done_at, "the agent was still green when the task was published as done"

    stored = db.with_session(store.get_agent, agent["id"])
    assert stored is not None and stored["status"] == "red"


async def test_an_agent_runs_one_task_at_a_time(data_dir: Path) -> None:
    """Three tasks queued at once must run in sequence, never overlapping."""
    from agentdesk.runtime import agent_runner
    from agentdesk.runtime.inbox import orchestrator

    db.with_session(store.ensure_core_agents)
    agent = db.with_session(store.create_agent, name="Sequential", model="mock:mock")
    try:
        tasks = [
            await agent_runner.start_task(agent["id"], f"Task {n}", f"Do thing {n}") for n in range(3)
        ]
        results = await asyncio.gather(
            *(orchestrator.run_to_completion(task["id"], agent["id"], 10.0) for task in tasks)
        )
    finally:
        await orchestrator.shutdown()

    assert all(not r.startswith("[timeout]") for r in results)
    assert all(db.with_session(store.get_task, t["id"])["status"] == "done" for t in tasks)

    # The transcript is ordered, so overlapping runs would interleave their markers.
    traces = db.with_session(store.list_traces, agent["id"], None, 500)
    open_task: int | None = None
    for trace in traces:
        if trace["kind"] == "task_start":
            assert open_task is None, f"task {trace['task_id']} started while {open_task} was running"
            open_task = trace["task_id"]
        elif trace["kind"] == "final":
            assert open_task == trace["task_id"]
            open_task = None
    assert open_task is None


async def test_the_loop_completes_beyond_the_former_iteration_limit(data_dir: Path, monkeypatch: Any) -> None:
    """A long task reaches its own final answer, even after the former 40 steps."""
    from agentdesk.providers import registry
    from agentdesk.providers.base import LLMProvider, LLMReply, ToolCall
    from agentdesk.runtime import agent_runner
    from agentdesk.runtime.inbox import orchestrator

    calls = 0

    class LongTask(LLMProvider):
        name = "loopy"

        async def chat(self, model, system, messages, tools=None):  # type: ignore[no-untyped-def]
            nonlocal calls
            calls += 1
            if calls == 52:
                return LLMReply(text="Long task complete.")
            return LLMReply(
                text="thinking",
                tool_calls=[ToolCall(id=f"c{calls}", name="list_skills", arguments={})],
            )

    monkeypatch.setattr(registry, "resolve", lambda spec, agent=None: (LongTask(), "loopy"))

    db.with_session(store.ensure_core_agents)
    agent = db.with_session(store.create_agent, name="Loopy")
    try:
        _, result = await agent_runner.run_task_now(agent["id"], "Spin", "Spin forever", timeout=30.0)
    finally:
        await orchestrator.shutdown()

    assert calls == 52
    assert result == "Long task complete."
    stored = db.with_session(store.get_agent, agent["id"])
    assert stored is not None and stored["status"] == "red"


def test_state_exposes_waiting_target_name(client: TestClient, duo: dict[str, Any]) -> None:
    alpha, beta = duo["alpha"], duo["beta"]
    db.with_session(store.set_agent_status, alpha["id"], "yellow", "Waiting on Beta", beta["id"])

    state = client.get("/api/state").json()
    row = next(a for a in state["agents"] if a["id"] == alpha["id"])
    assert row["status"] == "yellow"
    assert row["waiting_on_agent_id"] == beta["id"]
    assert row["waiting_on_agent_name"] == "Beta"
