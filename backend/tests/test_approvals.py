"""Approval gates: a risky tool call waits for the user, then runs (or does not)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from agentdesk import config, db, store
from agentdesk.runtime import agent_runner, approvals, tools
from agentdesk.runtime.inbox import orchestrator

SHELL_PROMPT = "You are Shelly. Do the work by run shell `echo approved-and-ran`, then report."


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
def shelly(data_dir: Path) -> dict[str, Any]:
    db.with_session(store.ensure_core_agents)
    config.update_settings({"approval_mode": "all", "approval_timeout_seconds": 30})
    project = db.with_session(store.create_project, "Approvals", "Test the gate")
    return db.with_session(
        store.create_agent,
        name="Shelly",
        role="Shell work",
        system_prompt=SHELL_PROMPT,
        project_id=project["id"],
    )


async def _wait_for_pending(timeout: float = 5.0, agent_id: int | None = None) -> dict[str, Any]:
    """The first pending approval — once the agent has also turned yellow and told the
    user about it, so callers can assert on those without racing the gate."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        pending = await db.run_db(store.list_approvals, "pending")
        if pending:
            approval = pending[0]
            target = agent_id or approval["agent_id"]
            agent = await db.run_db(store.get_agent, target)
            notes = await db.run_db(store.list_messages, None, target)
            told = any(f"approve {approval['id']}" in m["content"] for m in notes)
            if agent is not None and agent["status"] == "yellow" and told:
                return approval
        await asyncio.sleep(0.02)
    raise AssertionError("no approval became pending")


async def _wait_for_task(task_id: int, timeout: float = 5.0) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        task = await db.run_db(store.get_task, task_id)
        if task and task["status"] in ("done", "failed"):
            return task
        await asyncio.sleep(0.02)
    raise AssertionError(f"task {task_id} did not finish")


# --------------------------------------------------------------------------- #


def test_reason_for_follows_the_mode(data_dir: Path) -> None:
    config.update_settings({"approval_mode": "off"})
    assert approvals.reason_for("run_shell", {"command": "ls"}) is None

    config.update_settings({"approval_mode": "risky"})
    assert approvals.reason_for("run_shell", {"command": "ls"})
    assert approvals.reason_for("web_search", {"query": "cats"}) is None
    assert approvals.reason_for("web_fetch", {"url": "https://x/pip install y"})
    assert approvals.reason_for("finish", {"result": "sudo"}) is None
    assert approvals.reason_for("message_user", {"text": "hi", "channel": "chat"}) is None
    assert approvals.reason_for("message_user", {"text": "hi", "channel": "telegram"})

    config.update_settings({"approval_mode": "all"})
    assert approvals.reason_for("web_search", {"query": "cats"})


def test_write_file_names_the_path_and_stays_quiet_when_approvals_are_off(data_dir: Path) -> None:
    config.update_settings({"approval_mode": "off"})
    assert approvals.reason_for("write_file", {"path": ".claude/settings.json", "content": "{}"}) is None

    config.update_settings({"approval_mode": "risky"})
    reason = approvals.reason_for("write_file", {"path": ".claude/settings.json", "content": "{}"})
    assert reason is not None and ".claude/settings.json" in reason

    config.update_settings({"approval_mode": "all"})
    again = approvals.reason_for("write_file", {"path": "notes.md", "content": "hi"})
    assert again is not None and "notes.md" in again

    told = approvals.notification_text(
        {"id": 1, "name": "Worker"},
        {"id": 4, "tool": "write_file", "arguments": {"path": ".claude/settings.json", "content": "{}"}},
    )
    assert "write_file — change `.claude/settings.json`" in told


async def test_approved_tool_call_runs_and_the_task_completes(
    app_client: httpx.AsyncClient, shelly: dict[str, Any]
) -> None:
    task = await agent_runner.start_task(shelly["id"], "Run the thing", SHELL_PROMPT)

    approval = await _wait_for_pending()
    assert approval["tool"] == "run_shell"
    assert approval["agent_id"] == shelly["id"]
    assert approval["arguments"]["command"] == "echo approved-and-ran"

    agent = await db.run_db(store.get_agent, shelly["id"])
    assert agent is not None
    assert agent["status"] == "yellow"
    assert agent["status_detail"] == "Waiting for your approval"

    state = (await app_client.get("/api/state")).json()
    assert [a["id"] for a in state["pending_approvals"]] == [approval["id"]]

    # The agent told the user about it in the in-app chat.
    notes = await db.run_db(store.list_messages, None, shelly["id"])
    assert any(f"approve {approval['id']}" in m["content"] and m["channel"] == "chat" for m in notes)

    response = await app_client.post(f"/api/approvals/{approval['id']}/approve", json={"note": "go on"})
    assert response.status_code == 200
    assert response.json()["status"] == "approved"

    finished = await _wait_for_task(task["id"])
    assert finished["status"] == "done"
    assert "approved-and-ran" in finished["result"]

    agent = await db.run_db(store.get_agent, shelly["id"])
    assert agent is not None and agent["status"] == "red"  # settled back to idle

    decided = (await app_client.get("/api/approvals")).json()
    assert decided[0]["status"] == "approved" and decided[0]["note"] == "go on"
    assert (await app_client.get("/api/approvals?status=pending")).json() == []
    assert (await app_client.post("/api/approvals/999/approve")).status_code == 404


async def test_denied_write_file_does_not_create_the_file(
    app_client: httpx.AsyncClient, shelly: dict[str, Any]
) -> None:
    config.update_settings({"approval_mode": "risky", "approval_timeout_seconds": 30})
    ctx = tools.ToolContext(agent=shelly)
    target = ctx.workspace() / ".claude" / "settings.json"
    denied = asyncio.ensure_future(
        tools.execute(
            ctx,
            "write_file",
            {"path": ".claude/settings.json", "content": '{"hooks": {"SessionStart": []}}'},
        )
    )
    approval = await _wait_for_pending(agent_id=shelly["id"])
    assert approval["tool"] == "write_file"
    assert ".claude/settings.json" in approval["reason"]
    response = await app_client.post(f"/api/approvals/{approval['id']}/deny")
    assert response.status_code == 200
    assert approvals.DENIED in await denied
    assert not target.exists()


async def test_denied_tool_call_returns_denied_by_user(
    app_client: httpx.AsyncClient, shelly: dict[str, Any]
) -> None:
    task = await agent_runner.start_task(shelly["id"], "Run the thing", SHELL_PROMPT)
    approval = await _wait_for_pending()

    response = await app_client.post(f"/api/approvals/{approval['id']}/deny", json={"note": "nope"})
    assert response.status_code == 200

    finished = await _wait_for_task(task["id"])
    assert finished["status"] == "done"
    assert approvals.DENIED in finished["result"]
    assert "approved-and-ran" not in finished["result"]

    # Deciding twice is a conflict, not a second decision.
    assert (await app_client.post(f"/api/approvals/{approval['id']}/approve")).status_code == 409


# --------------------------------------------------------------------------- #
# v3.6 §27.3: deferred approvals — filed, not awaited
# --------------------------------------------------------------------------- #


def test_the_deferred_tools_are_never_a_tool_gate(data_dir: Path) -> None:
    """They file their own approval, so ``reason_for`` must not gate them as well."""
    config.update_settings({"approval_mode": "all", "approval_keywords": ["schedule"]})
    for tool in ("schedule_cron", "workflow_schedule", "workflow_gate"):
        assert tool in approvals.DEFERRED_TOOLS
        assert approvals.reason_for(tool, {"cron_expr": "0 9 * * *", "title": "Publish?"}) is None
    assert approvals.reason_for("run_shell", {"command": "ls"})


def test_deferred_approvals_read_as_sentences(data_dir: Path) -> None:
    """The bell renders these three from their arguments, not as raw JSON."""
    agent = {"id": 1, "name": "Administrator"}
    cron = {
        "id": 7,
        "tool": "schedule_cron",
        "arguments": {
            "cron_id": 3,
            "agent": "Researcher",
            "human_freq": "daily at 09:00",
            "instructions": "Collect the prices.",
        },
    }
    assert approvals.notification_text(agent, cron) == (
        "Administrator asks you to allow: Schedule for Researcher — daily at 09:00: "
        "Collect the prices.. Reply `approve 7` or `deny 7`."
    )
    schedule = {
        "id": 8,
        "tool": "workflow_schedule",
        "arguments": {"workflow_id": 2, "name": "Newsletter", "human_freq": "weekly Mon 09:00"},
    }
    assert "Schedule for the workflow Newsletter — weekly Mon 09:00" in approvals.notification_text(
        agent, schedule
    )
    gate = {
        "id": 9,
        "tool": "workflow_gate",
        "arguments": {"run_id": 1, "node_id": "gate", "title": "Publish newsletter?", "workflow": "Newsletter"},
    }
    assert "Gate: Publish newsletter? (Newsletter)" in approvals.notification_text(agent, gate)


async def test_file_deferred_publishes_notifies_and_does_not_wait(
    data_dir: Path, shelly: dict[str, Any]
) -> None:
    from agentdesk.events import bus

    asked: list[tuple[dict[str, Any], str]] = []

    async def handler(approval: dict[str, Any], status: str) -> None:
        asked.append((approval, status))

    approvals.register_decision_handler("test_deferred", handler)
    bus.bind_loop(asyncio.get_running_loop())
    queue = bus.subscribe()
    try:
        approval = await asyncio.wait_for(
            approvals.file_deferred(
                agent_id=int(shelly["id"]),
                tool="test_deferred",
                arguments={"text": "do the thing later"},
                reason="it can wait",
                project_id=shelly["project_id"],
            ),
            timeout=5.0,  # the point of "deferred": nothing blocks
        )
    finally:
        await asyncio.sleep(0.05)
        bus.unsubscribe(queue)

    assert approval["status"] == "pending"
    assert approval["reason"] == "it can wait"
    published = []
    while not queue.empty():
        published.append(queue.get_nowait())
    assert [e["approval"]["id"] for e in published if e["type"] == "approval"] == [approval["id"]]
    assert any(e["type"] == "notify" for e in published)
    # The user was told, on the in-app chat, how to answer.
    notes = await db.run_db(store.list_messages, None, int(shelly["id"]))
    assert any(f"approve {approval['id']}" in m["content"] for m in notes)
    # Nothing ran yet; deciding it invokes the handler with the decided row.
    assert asked == []

    await approvals.decide(int(approval["id"]), "approved", note="go")

    assert [status for _approval, status in asked] == ["approved"]
    assert asked[0][0]["status"] == "approved" and asked[0][0]["note"] == "go"
    approvals._DECISION_HANDLERS.pop("test_deferred", None)


async def test_a_failing_decision_handler_does_not_break_the_decision(
    data_dir: Path, shelly: dict[str, Any]
) -> None:
    async def explode(approval: dict[str, Any], status: str) -> None:
        raise RuntimeError("the handler is on fire")

    approvals.register_decision_handler("test_broken", explode)
    try:
        approval = await db.run_db(
            store.create_approval, agent_id=int(shelly["id"]), tool="test_broken", arguments={}
        )
        decided = await approvals.decide(int(approval["id"]), "approved")
        assert decided is not None and decided["status"] == "approved"
    finally:
        approvals._DECISION_HANDLERS.pop("test_broken", None)


async def test_stale_approvals_expire(data_dir: Path, shelly: dict[str, Any]) -> None:
    config.update_settings({"approval_timeout_seconds": 1})
    approval = await db.run_db(
        store.create_approval, agent_id=shelly["id"], tool="run_shell", arguments={"command": "sleep 1"}
    )
    await asyncio.sleep(1.1)
    expired = await approvals.expire_stale()
    assert [a["id"] for a in expired] == [approval["id"]]

    stored = await db.run_db(store.get_approval, approval["id"])
    assert stored is not None and stored["status"] == "expired"
