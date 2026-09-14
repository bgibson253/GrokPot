"""Pause / resume / cancel / retry (SPEC-v3 §4).

The cancel test is the load-bearing one: it starts a worker whose only move is
``run_shell sleep 30``, cancels the task, and insists that the *process* is gone and
the row says ``cancelled`` within two seconds. Anything less would be a Cancel button
that only changes a label.
"""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from agentdesk import config, db, store
from agentdesk.runtime import agent_runner, control
from agentdesk.runtime.inbox import orchestrator

SLEEPER_PROMPT = "You are Sleepy. Do the work by run shell `sleep 30`, then report."


@pytest.fixture()
async def app_client(data_dir: Path) -> AsyncIterator[httpx.AsyncClient]:
    from agentdesk.app import create_app

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        try:
            yield client
        finally:
            await orchestrator.shutdown()


@pytest.fixture()
def project_with_agent(data_dir: Path) -> dict[str, Any]:
    db.with_session(store.ensure_core_agents)
    project = db.with_session(store.create_project, "Control", "Test the buttons", "active")
    agent = db.with_session(store.create_agent, name="Ctrl", project_id=project["id"])
    return {"project": project, "agent": agent}


async def _wait_for(predicate: Any, timeout: float = 2.0, message: str = "condition") -> Any:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        outcome = await predicate()
        if outcome:
            return outcome
        await asyncio.sleep(0.02)
    raise AssertionError(f"{message} did not happen within {timeout}s")


# --------------------------------------------------------------------------- #
# Pause / resume
# --------------------------------------------------------------------------- #


async def test_a_paused_agent_leaves_its_tasks_queued(project_with_agent: dict[str, Any]) -> None:
    agent = project_with_agent["agent"]
    paused = await control.pause_agent(agent["id"])
    assert paused is not None and paused["paused"] is True
    assert paused["status_detail"] == "Paused"

    task = await agent_runner.start_task(agent["id"], "Wait for me", "Say hi.", agent["project_id"])
    await asyncio.sleep(0.3)
    assert db.with_session(store.get_task, task["id"])["status"] == "queued"

    resumed = await control.resume_agent(agent["id"])
    assert resumed is not None and resumed["paused"] is False
    await _wait_for(
        lambda: db.run_db(store.get_task, task["id"]),
        message="the task never started",
    )
    finished = await _wait_for(
        lambda: _terminal(task["id"]), timeout=10.0, message="the resumed task never finished"
    )
    assert finished["status"] == "done"
    await orchestrator.shutdown()


async def _terminal(task_id: int) -> dict[str, Any] | None:
    task = await db.run_db(store.get_task, task_id)
    return task if task and task["status"] in ("done", "failed", "cancelled") else None


async def test_pausing_a_project_pauses_its_agents_and_resume_only_wakes_those(
    project_with_agent: dict[str, Any],
) -> None:
    project, agent = project_with_agent["project"], project_with_agent["agent"]
    by_hand = db.with_session(store.create_agent, name="ByHand", project_id=project["id"])
    await control.pause_agent(by_hand["id"])  # the user paused this one deliberately

    await control.pause_project(project["id"])
    assert db.with_session(store.get_project, project["id"])["status"] == "paused"
    assert db.with_session(store.get_agent, agent["id"])["paused"] is True
    assert db.with_session(store.get_agent, agent["id"])["paused_by_project"] is True

    await control.resume_project(project["id"])
    assert db.with_session(store.get_project, project["id"])["status"] == "active"
    assert db.with_session(store.get_agent, agent["id"])["paused"] is False
    assert db.with_session(store.get_agent, by_hand["id"])["paused"] is True, (
        "resuming a project must not wake an agent the user paused by hand"
    )


async def test_the_pause_endpoints_and_state(app_client: httpx.AsyncClient) -> None:
    db.with_session(store.ensure_core_agents)
    project = db.with_session(store.create_project, "Api", "", "active")
    agent = db.with_session(store.create_agent, name="Api", project_id=project["id"])

    assert (await app_client.post(f"/api/agents/{agent['id']}/pause")).json()["paused"] is True
    state = (await app_client.get("/api/state")).json()
    row = next(a for a in state["agents"] if a["id"] == agent["id"])
    assert row["paused"] is True
    assert next(p for p in state["projects"] if p["id"] == project["id"])["paused_agent_ids"] == [agent["id"]]

    assert (await app_client.post(f"/api/agents/{agent['id']}/resume")).json()["paused"] is False
    assert (await app_client.post(f"/api/projects/{project['id']}/pause")).json()["status"] == "paused"
    assert db.with_session(store.get_agent, agent["id"])["paused"] is True
    assert (await app_client.post(f"/api/projects/{project['id']}/resume")).json()["status"] == "active"
    assert (await app_client.post("/api/agents/99999/pause")).status_code == 404


async def test_project_resume_dispatches_work_for_an_already_resumed_agent(
    project_with_agent: dict[str, Any],
) -> None:
    project, agent = project_with_agent["project"], project_with_agent["agent"]
    try:
        await control.pause_project(project["id"])
        await control.resume_agent(agent["id"])
        task = await agent_runner.start_task(agent["id"], "Queued message", "Say hi.", project["id"])
        await asyncio.sleep(0.1)
        assert db.with_session(store.get_task, task["id"])["status"] == "queued"

        await control.resume_project(project["id"])
        finished = await _wait_for(
            lambda: _terminal(task["id"]), timeout=10.0,
            message="project resume did not wake its already-resumed agent",
        )
        assert finished["status"] == "done"
    finally:
        await orchestrator.shutdown()


async def test_a_channel_thread_bound_to_a_paused_agent_says_so(data_dir: Path) -> None:
    from agentdesk.channels.manager import manager

    db.with_session(store.ensure_core_agents)
    agent = db.with_session(store.create_agent, name="Bound")
    db.with_session(store.upsert_binding, "telegram", "thread-1", agent["id"])
    await control.pause_agent(agent["id"])

    reply = await manager.handle_inbound(
        "telegram", "thread-1", "Tester", "you there?", send_reply=False
    )
    assert "is paused" in reply and "Bound" in reply


# --------------------------------------------------------------------------- #
# Cancel
# --------------------------------------------------------------------------- #


async def test_cancelling_a_queued_task_stops_it_ever_running(project_with_agent: dict[str, Any]) -> None:
    agent = project_with_agent["agent"]
    await control.pause_agent(agent["id"])
    task = await agent_runner.start_task(agent["id"], "Never runs", "Say hi.", agent["project_id"])
    await asyncio.sleep(0.2)

    cancelled = await control.cancel_task(task["id"])
    assert cancelled is not None and cancelled["status"] == "cancelled"

    await control.resume_agent(agent["id"])
    await asyncio.sleep(0.4)
    assert db.with_session(store.get_task, task["id"])["status"] == "cancelled"
    await orchestrator.shutdown()


async def test_cancelling_a_running_task_kills_the_shell_it_started(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The spec's acceptance test: the process must actually die, quickly."""
    processes: list[subprocess.Popen[str]] = []
    real_popen = subprocess.Popen

    def track_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[str]:
        proc = real_popen(*args, **kwargs)
        if args and args[0] == "sleep 30":
            processes.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", track_popen)
    config.update_settings({"approval_mode": "off", "shell_backend": "local"})
    db.with_session(store.ensure_core_agents)
    project = db.with_session(store.create_project, "Cancel", "Stop the sleeper", "active")
    agent = db.with_session(
        store.create_agent,
        name="Sleepy",
        system_prompt=SLEEPER_PROMPT,
        project_id=project["id"],
    )

    task = await agent_runner.start_task(agent["id"], "Sleep", "Do your job.", project["id"])
    running = await _wait_for(
        lambda: _has_status(task["id"], "running"), timeout=5.0, message="the task never started"
    )
    assert running["status"] == "running"

    proc = await _wait_for(
        lambda: asyncio.sleep(0, result=processes[0] if processes else None),
        timeout=5.0, message="`sleep 30` never started",
    )
    assert proc.poll() is None

    cancelled = await asyncio.wait_for(control.cancel_task(task["id"]), timeout=2.0)
    assert cancelled is not None and cancelled["status"] == "cancelled"
    await _wait_for(
        lambda: asyncio.sleep(0, result=proc.poll() is not None),
        timeout=2.0,
        message="the shell command outlived the cancelled task",
    )

    traces = db.with_session(store.list_traces, agent["id"])
    assert any(t["kind"] == "error" and "cancelled by user" in t["content"] for t in traces)
    assert db.with_session(store.get_agent, agent["id"])["status"] == "red"
    assert not orchestrator.is_running(task["id"])
    await orchestrator.shutdown()


async def _has_status(task_id: int, status: str) -> dict[str, Any] | None:
    task = await db.run_db(store.get_task, task_id)
    return task if task and task["status"] == status else None


async def test_the_worker_survives_a_cancelled_task(project_with_agent: dict[str, Any]) -> None:
    """Cancelling one task must not take the agent's worker with it."""
    agent = project_with_agent["agent"]
    await control.pause_agent(agent["id"])
    first = await agent_runner.start_task(agent["id"], "Doomed", "Say hi.", agent["project_id"])
    await asyncio.sleep(0.2)
    await control.cancel_task(first["id"])
    await control.resume_agent(agent["id"])

    second = await agent_runner.start_task(agent["id"], "Fine", "Say hi again.", agent["project_id"])
    done = await _wait_for(lambda: _terminal(second["id"]), timeout=10.0, message="the next task never ran")
    assert done["status"] == "done"
    await orchestrator.shutdown()


async def test_cancel_endpoint_rejects_unknown_and_finished_tasks(app_client: httpx.AsyncClient) -> None:
    agent = db.with_session(store.create_agent, name="Done")
    task = db.with_session(store.create_task, agent["id"], "Old", "x")
    db.with_session(store.update_task, task["id"], "done", "finished", True)

    assert (await app_client.post("/api/tasks/99999/cancel")).status_code == 404
    unchanged = await app_client.post(f"/api/tasks/{task['id']}/cancel")
    assert unchanged.json()["status"] == "done", "a finished task is left alone"


# --------------------------------------------------------------------------- #
# Retry
# --------------------------------------------------------------------------- #


async def test_retry_clones_a_finished_task(app_client: httpx.AsyncClient) -> None:
    db.with_session(store.ensure_core_agents)
    agent = db.with_session(store.create_agent, name="Retryer", model="mock:mock")
    task = db.with_session(store.create_task, agent["id"], "Original", "Say hi to the tester.")
    db.with_session(store.update_task, task["id"], "failed", "[failed] nope", True)

    response = await app_client.post(f"/api/tasks/{task['id']}/retry")
    assert response.status_code == 200
    clone = response.json()
    assert clone["id"] != task["id"]
    assert clone["title"] == "Original"
    assert clone["instructions"] == "Say hi to the tester."
    assert f"retry of #{task['id']}" in clone["result"]

    fetched = await app_client.get(f"/api/tasks/{clone['id']}")
    assert fetched.status_code == 200 and fetched.json()["id"] == clone["id"]
    await _wait_for(lambda: _terminal(clone["id"]), timeout=10.0, message="the retry never ran")


async def test_a_queued_task_cannot_be_retried(app_client: httpx.AsyncClient) -> None:
    agent = db.with_session(store.create_agent, name="Waiting")
    task = db.with_session(store.create_task, agent["id"], "Queued", "x")
    response = await app_client.post(f"/api/tasks/{task['id']}/retry")
    assert response.status_code == 400
    assert "cannot be retried" in response.json()["detail"]
    assert (await app_client.post("/api/tasks/99999/retry")).status_code == 404


# --------------------------------------------------------------------------- #
# Notifications (v3 §8) raised from this stream's paths
# --------------------------------------------------------------------------- #


async def _collect_notifications(work: Any) -> list[dict[str, Any]]:
    from agentdesk.events import bus

    bus.bind_loop(asyncio.get_running_loop())
    queue = bus.subscribe()
    try:
        await work()
    finally:
        await asyncio.sleep(0.05)  # notify_soon schedules on the loop
        bus.unsubscribe(queue)
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return [e for e in events if e["type"] == "notify"]


async def test_a_failed_task_notifies_the_user(data_dir: Path) -> None:
    from agentdesk.providers import registry
    from agentdesk.providers.base import ProviderError

    db.with_session(store.ensure_core_agents)
    agent = db.with_session(store.create_agent, name="Doomed")

    def explode(spec: Any, agent: Any = None) -> Any:
        raise ProviderError("the model is on fire")

    original = registry.resolve
    registry.resolve = explode  # type: ignore[assignment]
    try:
        notifications = await _collect_notifications(
            lambda: agent_runner.run_task_now(agent["id"], "Boom", "Explode", timeout=10.0)
        )
    finally:
        registry.resolve = original  # type: ignore[assignment]
        await orchestrator.shutdown()

    assert notifications, "a failed task must tell the user"
    assert notifications[0]["level"] == "warning"
    assert "Task failed" in notifications[0]["title"]
    assert notifications[0]["link"] == {"type": "agent", "id": agent["id"]}


async def test_completing_a_project_notifies_the_user(data_dir: Path) -> None:
    project = db.with_session(store.create_project, "Finished", "Ship it", "active")

    async def finish() -> None:
        await db.run_db(store.update_project, project["id"], status="done")

    notifications = await _collect_notifications(finish)
    assert [n["title"] for n in notifications] == ["Project completed: Finished"]
    assert notifications[0]["link"] == {"type": "project", "id": project["id"]}

    # Setting it to done again must not announce it twice.
    assert await _collect_notifications(finish) == []


async def test_notifications_can_be_switched_off(data_dir: Path) -> None:
    from agentdesk.runtime import notify

    config.update_settings({"notifications_enabled": False})
    try:
        assert await notify.notify("Quiet", "nothing to see", "error") is None
    finally:
        config.update_settings({"notifications_enabled": True})


# --------------------------------------------------------------------------- #
# The on_task_end hook (v3 §11 relies on it)
# --------------------------------------------------------------------------- #


async def test_on_task_end_callbacks_run_after_every_task(data_dir: Path) -> None:
    db.with_session(store.ensure_core_agents)
    agent = db.with_session(store.create_agent, name="Hooked", model="mock:mock")
    seen: list[int] = []
    boom_called: list[int] = []

    def sync_hook(task_id: int) -> None:
        seen.append(task_id)

    async def async_hook(task_id: int) -> None:
        seen.append(-task_id)

    def broken_hook(task_id: int) -> None:
        boom_called.append(task_id)
        raise RuntimeError("cleanup failed")

    orchestrator.on_task_end(broken_hook)
    orchestrator.on_task_end(sync_hook)
    orchestrator.on_task_end(async_hook)
    try:
        task, _ = await agent_runner.run_task_now(agent["id"], "Hi", "Say hi.", timeout=10.0)
        await _wait_for(lambda: _terminal(task["id"]), timeout=10.0, message="the task never finished")
        await _wait_for(
            lambda: asyncio.sleep(0, result=len(seen) >= 2), message="the callbacks never ran"
        )
        assert task["id"] in seen and -task["id"] in seen
        assert boom_called == [task["id"]], "a failing callback must not stop the others"
    finally:
        orchestrator._task_end.clear()
        await orchestrator.shutdown()
