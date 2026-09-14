"""Deleting an agent or a project must not leave anything behind.

Orphans here are not cosmetic: a cron job whose agent is gone keeps firing, an
orphaned usage row keeps counting money, and a queued task keeps a caller waiting.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from agentdesk import db, store
from agentdesk.models import Approval, ChannelBinding, CronJob, Message, Task, Trace, Usage
from agentdesk.runtime import scheduler
from agentdesk.runtime.inbox import orchestrator


def _counts(session: Any) -> dict[str, int]:
    return {
        model.__tablename__: int(session.scalar(select(func.count()).select_from(model)) or 0)
        for model in (Task, CronJob, ChannelBinding, Trace, Usage, Approval, Message)
    }


@pytest.fixture()
def loaded(data_dir: Path) -> dict[str, Any]:
    """A project with one worker that owns one of everything."""

    def build(session: Any) -> dict[str, Any]:
        store.ensure_core_agents(session)
        project = store.create_project(session, "Doomed", "Everything gets deleted.")
        agent = store.create_agent(session, name="Doomed Worker", project_id=project["id"])
        store.create_task(session, agent["id"], "A task", "do it", project["id"])
        job = store.create_cron(session, agent["id"], "0 9 * * *", "check", "daily at 09:00")
        store.upsert_binding(session, "telegram", "12345", agent["id"])
        store.add_trace(session, agent_id=agent["id"], kind="final", content="done", project_id=project["id"])
        store.add_usage(
            session,
            agent_id=agent["id"],
            project_id=project["id"],
            provider="mock",
            model="mock",
            input_tokens=10,
        )
        store.create_approval(
            session, agent_id=agent["id"], tool="run_shell", project_id=project["id"]
        )
        store.add_message(
            session, content="hi", role="user", project_id=project["id"], to_agent_id=agent["id"]
        )
        return {"project": project, "agent": agent, "cron": job}

    return db.with_session(build)


def test_deleting_an_agent_removes_everything_it_owned(client: TestClient, loaded: dict[str, Any]) -> None:
    agent_id = loaded["agent"]["id"]
    before = db.with_session(_counts)
    assert all(count >= 1 for count in before.values())

    assert client.delete(f"/api/agents/{agent_id}").status_code == 200

    after = db.with_session(_counts)
    assert after == dict.fromkeys(before, 0), f"orphans left behind: {after}"
    assert db.with_session(store.get_agent, agent_id) is None
    assert db.with_session(store.list_cron) == []
    assert client.get("/api/state").json()["cron"] == []


def test_deleting_an_agent_unregisters_its_cron_job(client: TestClient, loaded: dict[str, Any]) -> None:
    """A timer left behind fires forever for an agent that no longer exists."""
    scheduler.service.start()
    scheduler.service.register(loaded["cron"])
    job_id = f"cron-{loaded['cron']['id']}"
    assert scheduler.service._scheduler is not None
    assert scheduler.service._scheduler.get_job(job_id) is not None

    assert client.delete(f"/api/agents/{loaded['agent']['id']}").status_code == 200
    assert scheduler.service._scheduler.get_job(job_id) is None


def test_deleting_a_project_removes_its_agents_and_their_rows(
    client: TestClient, loaded: dict[str, Any]
) -> None:
    project_id = loaded["project"]["id"]
    agent_id = loaded["agent"]["id"]

    body = client.delete(f"/api/projects/{project_id}")
    assert body.status_code == 200
    assert body.json()["agent_ids"] == [agent_id]

    assert db.with_session(_counts) == {
        "tasks": 0,
        "cron_jobs": 0,
        "channel_bindings": 0,
        "traces": 0,
        "usage": 0,
        "approvals": 0,
        "messages": 0,
    }
    assert db.with_session(store.get_agent, agent_id) is None
    assert db.with_session(store.list_plans, project_id) == []
    state = client.get("/api/state").json()
    assert state["projects"] == []
    assert state["cron"] == []
    assert state["pending_approvals"] == []
    assert state["usage_24h"]["calls"] == 0
    assert agent_id not in [a["id"] for a in state["agents"]]


async def test_forgetting_an_agent_releases_whoever_was_waiting(data_dir: Path) -> None:
    """Queued tasks on a deleted agent resolve instead of hanging until the timeout."""
    db.with_session(store.ensure_core_agents)
    agent = db.with_session(store.create_agent, name="Ghost")
    first = db.with_session(store.create_task, agent["id"], "Never runs", "…")
    second = db.with_session(store.create_task, agent["id"], "Nor this", "…")
    futures = [
        orchestrator.submit(first["id"], agent["id"]),
        orchestrator.submit(second["id"], agent["id"]),
    ]

    # The queue is drained before the worker coroutine gets its first slice.
    dropped = await orchestrator.forget_agent(agent["id"])

    assert dropped == [first["id"], second["id"]]
    assert all(future.done() for future in futures)
    assert all("cancelled" in future.result() for future in futures)
    assert orchestrator.pending(agent["id"]) == 0


def test_delete_project_can_remove_its_workspace(client, data_dir):
    """``?delete_files=1`` removes the workspace folder; without it the files stay."""
    from pathlib import Path

    keep = client.post("/api/projects", json={"name": "Keep files", "goal": "g"}).json()
    ws_keep = Path(keep["workspace_path"])
    ws_keep.mkdir(parents=True, exist_ok=True)
    (ws_keep / "note.txt").write_text("hello")
    res = client.delete(f"/api/projects/{keep['id']}")
    assert res.status_code == 200 and res.json()["files_removed"] is False
    assert (ws_keep / "note.txt").exists()

    gone = client.post("/api/projects", json={"name": "Drop files", "goal": "g"}).json()
    ws_gone = Path(gone["workspace_path"])
    ws_gone.mkdir(parents=True, exist_ok=True)
    (ws_gone / "note.txt").write_text("bye")
    res = client.delete(f"/api/projects/{gone['id']}?delete_files=1")
    assert res.status_code == 200 and res.json()["files_removed"] is True
    assert not ws_gone.exists()
