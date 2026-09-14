"""Pause, resume, cancel and retry (v3 §4).

The orchestrator owns the mechanics (a gate per agent, one asyncio task per running
task); this module is the policy layer the routers, the budget watcher and the
Administrator call: it writes the database rows, broadcasts the events and keeps the
status lights honest.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .. import db, store
from ..events import bus
from . import notify
from .inbox import CANCELLED, orchestrator, publish_state, publish_task, set_status

log = logging.getLogger("agentdesk.control")

PAUSED_DETAIL = "Paused"

#: Statuses a task can still be stopped from.
LIVE_STATUSES = frozenset({"queued", "running", "blocked"})

#: Statuses a task can be retried from.
RETRYABLE = frozenset({"failed", "cancelled", "done"})

#: How long ``cancel_task`` waits for the runner to write the ``cancelled`` row itself
#: before writing it — the runner is the one that also traces and settles the light.
CANCEL_GRACE = 2.0

#: And how long it then waits for the runner to actually let go of the task. The row is
#: written before the runner's own ``finally`` has finished (v3.7 §29 takes the ``after``
#: checkpoint there), and "Cancel" should mean *stopped*, not "marked cancelled".
STOP_GRACE = 1.5


# --------------------------------------------------------------------------- #
# Agents
# --------------------------------------------------------------------------- #


async def pause_agent(agent_id: int, by_project: bool = False) -> dict[str, Any] | None:
    """Stop an agent starting new work. Anything already queued stays queued."""
    agent = await db.run_db(store.get_agent, agent_id)
    if agent is None:
        return None
    updated = await db.run_db(
        store.update_agent, agent_id, paused=True, paused_by_project=bool(by_project)
    )
    orchestrator.set_paused(agent_id, True)
    if updated is not None:
        await set_status(agent_id, updated["status"], PAUSED_DETAIL, updated.get("waiting_on_agent_id"))
        updated = await db.run_db(store.get_agent, agent_id)
        bus.publish("agent", agent=updated)
    return updated


async def resume_agent(agent_id: int, only_if_by_project: bool = False) -> dict[str, Any] | None:
    """Let an agent start work again and kick its queue.

    ``only_if_by_project`` is how "resume the project" leaves an agent the user paused
    by hand alone.
    """
    agent = await db.run_db(store.get_agent, agent_id)
    if agent is None:
        return None
    if only_if_by_project and not agent.get("paused_by_project"):
        return agent
    updated = await db.run_db(store.update_agent, agent_id, paused=False, paused_by_project=False)
    orchestrator.set_paused(agent_id, False)
    if updated is not None:
        status, detail = await _resume_light(agent_id, updated)
        await set_status(agent_id, status, detail, updated.get("waiting_on_agent_id"))
        updated = await db.run_db(store.get_agent, agent_id)
        bus.publish("agent", agent=updated)
    return updated


async def _resume_light(agent_id: int, agent: dict[str, Any]) -> tuple[str, str]:
    """What the status light should say the moment an agent is un-paused.

    Pausing never stops a task that is already running, so "resumed" is not always
    "idle": the agent may still be mid-task, or waiting on another agent.
    """
    if agent["status"] == "yellow":  # waiting on someone — that has not changed
        return "yellow", agent["status_detail"] or "Waiting"
    running = [t for t in await db.run_db(store.list_tasks, agent_id, None, 20) if t["status"] == "running"]
    if running:
        return "green", running[0]["title"] or "Working"
    if orchestrator.pending(agent_id):
        return "green", "Starting next queued task"
    return "red", "Idle"


# --------------------------------------------------------------------------- #
# Projects
# --------------------------------------------------------------------------- #


async def pause_project(project_id: int, reason: str = "") -> dict[str, Any] | None:
    """Set the project to ``paused`` and pause every agent on it."""
    project = await db.run_db(store.get_project, project_id)
    if project is None:
        return None
    project = await db.run_db(store.update_project, project_id, status="paused")
    agents = await db.run_db(store.list_agents, project_id)
    for agent in agents:
        if not agent.get("paused"):
            await pause_agent(int(agent["id"]), by_project=True)
    if project is not None:
        project = await db.run_db(store.project_with_spend, project_id) or project
        bus.publish("project", project=project)
        await publish_state()
    if reason:
        log.info("paused project %s: %s", project_id, reason)
    return project


async def resume_project(project_id: int) -> dict[str, Any] | None:
    """Un-pause a project and only the agents the project pause put to sleep."""
    project = await db.run_db(store.get_project, project_id)
    if project is None:
        return None
    project = await db.run_db(store.update_project, project_id, status="active")
    for agent in await db.run_db(store.list_agents, project_id):
        if agent.get("paused"):
            await resume_agent(int(agent["id"]), only_if_by_project=True)
    # An agent may already have been resumed individually while its project
    # still blocked dispatch. Recheck those queued tasks as well.
    orchestrator.wake()
    if project is not None:
        project = await db.run_db(store.project_with_spend, project_id) or project
        bus.publish("project", project=project)
        await publish_state()
    return project


async def pause_all_projects(reason: str = "") -> list[dict[str, Any]]:
    """Used by the global budget: pause everything that is not already paused."""
    paused: list[dict[str, Any]] = []
    for project in await db.run_db(store.list_projects):
        if project["status"] == "paused":
            continue
        outcome = await pause_project(int(project["id"]), reason)
        if outcome is not None:
            paused.append(outcome)
    return paused


# --------------------------------------------------------------------------- #
# Tasks
# --------------------------------------------------------------------------- #


async def cancel_task(task_id: int, *, cascade: bool = True) -> dict[str, Any] | None:
    """Stop a queued or running task. Returns the updated task, or ``None`` if unknown."""
    task = await db.run_db(store.get_task, task_id)
    if task is None:
        return None
    if task["status"] not in LIVE_STATUSES:
        return task

    if cascade:
        from . import graph
        children = await db.run_db(graph.descendants, task_id, write=False)
        for child in children:
            await cancel_task(child, cascade=False)

    where = orchestrator.cancel(task_id)
    if where == "running" and task["status"] == "running":
        # The runner marks it cancelled, traces "cancelled by user" and settles the
        # light. Give it a moment, then write the row ourselves if it never got there.
        # A task still ``queued`` (dequeued but held at a pause gate) never entered the
        # runner at all, so there is nothing to wait for.
        settled = await _await_status(task_id, CANCEL_GRACE)
        if settled is not None:
            await _await_stopped(task_id, STOP_GRACE)
            return settled

    cancelled = await db.run_db(store.update_task, task_id, "cancelled", CANCELLED, True)
    if cancelled:
        publish_task(cancelled)
        await notify.notify(
            f"Task cancelled: {cancelled['title'] or task_id}",
            "It was stopped before it finished.",
            "warning",
            {"type": "agent", "id": cancelled["agent_id"]},
        )
    agent_id = int(task["agent_id"])
    if not orchestrator.pending(agent_id):
        await set_status(agent_id, "red", "Paused" if not orchestrator.gate(agent_id).is_set() else "Idle")
    return cancelled


async def _await_stopped(task_id: int, timeout: float) -> bool:
    return await orchestrator.wait_stopped(task_id, timeout)


async def _await_status(task_id: int, timeout: float) -> dict[str, Any] | None:
    await orchestrator.wait_stopped(task_id, timeout)
    task = await db.run_db(store.get_task, task_id, write=False)
    return task if task is None or task["status"] not in LIVE_STATUSES else None


async def retry_task(task_id: int) -> dict[str, Any] | None:
    """Queue a fresh copy of a finished, failed or cancelled task."""
    task = await db.run_db(store.get_task, task_id)
    if task is None or task["status"] not in RETRYABLE:
        return None
    clone = await db.run_db(
        store.create_task,
        int(task["agent_id"]),
        task["title"] or f"Retry of #{task_id}",
        task["instructions"] or task["title"],
        task["project_id"],
        depends_on=task.get("depends_on"), parent_task_id=task.get("parent_task_id"),
        priority=task.get("priority", 0), on_failure=task.get("on_failure", "fail"),
        budget_usd=task.get("budget_usd"), budget_tokens=task.get("budget_tokens"),
        origin_snapshot=task.get("origin") or {},
    )
    await db.run_db(store.update_task, clone["id"], None, f"(retry of #{task_id})")
    clone = await db.run_db(store.get_task, clone["id"])
    if clone is not None:
        publish_task(clone)
        orchestrator.submit(int(clone["id"]), int(task["agent_id"]))
        log.info("queued task %s as a retry of %s", clone["id"], task_id)
    return clone


async def settle_orphaned_tasks() -> list[dict[str, Any]]:
    """Startup-only: close interrupted work, restore gates, return queued work in id order."""
    rows = await db.run_db(store.settle_interrupted_tasks)
    for item in rows["failed"]:
        publish_task(item["task"])
    for agent in rows["agents"]:
        orchestrator.set_paused(agent["id"], bool(agent["paused"]))
        bus.publish("agent", agent=agent)
    return rows["queued"]
