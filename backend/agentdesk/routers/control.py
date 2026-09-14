"""Pause / resume / cancel / retry, and reading one task (v3 §4)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from .. import db, store
from ..runtime import control
from ..runtime.inbox import publish_state

router = APIRouter(prefix="/api", tags=["control"])


# --------------------------------------------------------------------------- #
# Agents
# --------------------------------------------------------------------------- #


@router.post("/agents/{agent_id}/pause")
async def pause_agent(agent_id: int) -> dict[str, Any]:
    agent = await control.pause_agent(agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="No such agent.")
    await publish_state()
    return agent


@router.post("/agents/{agent_id}/resume")
async def resume_agent(agent_id: int) -> dict[str, Any]:
    agent = await control.resume_agent(agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="No such agent.")
    await publish_state()
    return agent


# --------------------------------------------------------------------------- #
# Projects
# --------------------------------------------------------------------------- #


@router.post("/projects/{project_id}/pause")
async def pause_project(project_id: int) -> dict[str, Any]:
    project = await control.pause_project(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="No such project.")
    return project


@router.post("/projects/{project_id}/resume")
async def resume_project(project_id: int) -> dict[str, Any]:
    project = await control.resume_project(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="No such project.")
    return project


# --------------------------------------------------------------------------- #
# Tasks
# --------------------------------------------------------------------------- #


@router.get("/tasks/{task_id}")
async def get_task(task_id: int) -> dict[str, Any]:
    task = await db.run_db(store.get_task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="No such task.")
    return task


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(task_id: int) -> dict[str, Any]:
    task = await control.cancel_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="No such task.")
    return task


@router.post("/tasks/{task_id}/retry")
async def retry_task(task_id: int) -> dict[str, Any]:
    existing = await db.run_db(store.get_task, task_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="No such task.")
    clone = await control.retry_task(task_id)
    if clone is None:
        raise HTTPException(
            status_code=400,
            detail=(
                f"A {existing['status']} task cannot be retried — "
                "only failed, cancelled or finished ones can."
            ),
        )
    return clone


@router.get("/tasks/{task_id}/journal")
async def task_journal(task_id: int, since: int = 0, limit: int = 1000) -> dict[str, Any]:
    from ..runtime import journal
    await get_task(task_id)
    rows = await db.run_db(journal.steps, task_id, max(0, since), max(1, min(limit, 10000)), write=False)
    return {"task_id": task_id, "steps": rows}


@router.get("/tasks/{task_id}/replay")
async def replay_task(task_id: int) -> dict[str, Any]:
    from ..runtime import journal
    await get_task(task_id)
    from ..providers.replay_provider import ReplayFormatError
    try:
        return await journal.replay_offline(task_id)
    except ReplayFormatError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
