"""Checkpoint / rollback endpoints (v3.7 §29).

The History tab, the transcript's "↶ Roll back to before this", the Tasks tab and the
Concierge chat all read from here. The engine is :mod:`agentdesk.runtime.checkpoints`;
this module only translates its three failure modes into status codes:

* git missing → **503** (with the message that says what to install),
* unknown project / checkpoint / task / message → **404**,
* the project is still working → **409** (retry with ``cancel_running``).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import db, store
from ..runtime import checkpoints as checkpoints_runtime

router = APIRouter(prefix="/api", tags=["checkpoints"])


class CheckpointBody(BaseModel):
    """``POST /api/projects/{id}/checkpoints`` — a snapshot the user asked for."""

    label: str = ""


class RollbackBody(BaseModel):
    """``POST /api/checkpoints/{id}/rollback``."""

    cancel_running: bool = False


def _raise(exc: checkpoints_runtime.CheckpointError) -> None:
    """Turn an engine error into the right HTTP status (never returns)."""
    if isinstance(exc, checkpoints_runtime.GitMissing):
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if isinstance(exc, checkpoints_runtime.ProjectBusy):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if "no checkpoint" in str(exc) or "no project" in str(exc):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _require_project(project_id: int) -> dict[str, Any]:
    project = await db.run_db(store.get_project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"No project {project_id}.")
    return project


@router.get("/projects/{project_id}/checkpoints")
async def list_checkpoints(project_id: int, limit: int = store.CHECKPOINT_LIMIT) -> list[dict[str, Any]]:
    """The project's history, newest first, with ``agent_name`` and ``task_title``."""
    await _require_project(project_id)
    return await db.run_db(store.list_checkpoints, project_id, limit)


@router.post("/projects/{project_id}/checkpoints")
async def take_checkpoint(project_id: int, payload: CheckpointBody | None = None) -> dict[str, Any]:
    """Take a snapshot now ("Save a checkpoint" in the History tab)."""
    project = await _require_project(project_id)
    if not checkpoints_runtime.git_available():
        raise HTTPException(status_code=503, detail=checkpoints_runtime.GIT_MISSING_MESSAGE)
    label = ((payload.label if payload else "") or "").strip() or "Manual checkpoint"
    row = await checkpoints_runtime.take(project_id, phase="manual", label=label)
    if row is None:
        raise HTTPException(
            status_code=400,
            detail=f"Could not snapshot the workspace of {project['name']} — see the log.",
        )
    return row


@router.get("/checkpoints/{checkpoint_id}/diff")
async def checkpoint_diff(checkpoint_id: int, patch: bool = False) -> dict[str, Any]:
    """What changed since this checkpoint — i.e. what rolling back to it would undo."""
    try:
        return await checkpoints_runtime.diff(0, checkpoint_id, patch=True) if patch else await checkpoints_runtime.diff(0, checkpoint_id)
    except checkpoints_runtime.CheckpointError as exc:
        _raise(exc)
        raise  # pragma: no cover - _raise always raises


@router.post("/checkpoints/{checkpoint_id}/rollback")
async def checkpoint_rollback(
    checkpoint_id: int, payload: RollbackBody | None = None
) -> dict[str, Any]:
    """Restore the workspace (and the ``repo/`` clone) to this checkpoint."""
    try:
        return await checkpoints_runtime.rollback(
            0, checkpoint_id, cancel_running=bool(payload.cancel_running if payload else False)
        )
    except checkpoints_runtime.CheckpointError as exc:
        _raise(exc)
        raise  # pragma: no cover - _raise always raises


@router.get("/tasks/{task_id}/checkpoints")
async def task_checkpoints(task_id: int) -> dict[str, Any]:
    """``{before, after}`` — what the transcript's and the Tasks tab's ↶ action uses."""
    if await db.run_db(store.get_task, task_id) is None:
        raise HTTPException(status_code=404, detail=f"No task {task_id}.")
    return await db.run_db(store.task_checkpoints, task_id)


@router.get("/messages/{message_id}/rollback-points")
async def message_rollback_points(message_id: int) -> list[dict[str, Any]]:
    """Per project, the earliest ``before`` checkpoint taken after this chat message."""
    points = await db.run_db(store.message_rollback_points, message_id)
    if points is None:
        raise HTTPException(status_code=404, detail=f"No message {message_id}.")
    return points
