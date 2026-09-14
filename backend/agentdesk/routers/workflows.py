"""Workflow endpoints (v3.6 §27.5).

Everything here is a thin shell over :mod:`agentdesk.runtime.workflows`: the engine owns
validation, the schedule timers and the run registry, so the API, the Administrator's
tools and ``operate_agentdesk`` cannot drift apart. Schedules created here are the
**user's**, so they are approved on the spot (§27.3).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from .. import db, store
from ..runtime import workflows as engine
from ..schemas import WorkflowCreate, WorkflowGraphIn, WorkflowUpdate

router = APIRouter(prefix="/api", tags=["workflows"])


async def _require(workflow_id: int) -> dict[str, Any]:
    workflow = await engine.detail(workflow_id)
    if workflow is None:
        raise HTTPException(status_code=404, detail="No such workflow.")
    return workflow


@router.get("/projects/{project_id}/workflows")
async def list_project_workflows(project_id: int) -> list[dict[str, Any]]:
    if await db.run_db(store.get_project, project_id) is None:
        raise HTTPException(status_code=404, detail="No such project.")
    return await engine.list_for_project(project_id)


@router.post("/projects/{project_id}/workflows")
async def create_project_workflow(project_id: int, payload: WorkflowCreate) -> dict[str, Any]:
    """Create a workflow, from a template when no graph is given."""
    if not payload.name.strip():
        raise HTTPException(status_code=400, detail="A workflow name is required.")
    try:
        return await engine.create(
            project_id,
            name=payload.name,
            description=payload.description,
            trigger=payload.trigger,
            graph=payload.graph,
            template=payload.template,
            created_by="user",
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="No such project.") from exc
    except engine.WorkflowError as exc:
        raise HTTPException(status_code=400, detail={"errors": exc.errors}) from exc


# Declared before ``/workflows/{workflow_id}`` so "templates" is not read as an id.
@router.get("/workflows/templates")
async def list_templates() -> list[dict[str, str]]:
    return engine.TEMPLATES


@router.get("/workflows/{workflow_id}")
async def get_workflow(workflow_id: int) -> dict[str, Any]:
    return await _require(workflow_id)


@router.put("/workflows/{workflow_id}")
async def put_workflow(workflow_id: int, payload: WorkflowUpdate) -> dict[str, Any]:
    await _require(workflow_id)
    try:
        workflow = await engine.update(
            workflow_id,
            name=payload.name,
            description=payload.description,
            trigger=payload.trigger,
            graph=payload.graph,
            status=payload.status,
            by="user",
        )
    except engine.WorkflowError as exc:
        raise HTTPException(status_code=400, detail={"errors": exc.errors}) from exc
    if workflow is None:  # pragma: no cover - it existed a line ago
        raise HTTPException(status_code=404, detail="No such workflow.")
    return workflow


@router.delete("/workflows/{workflow_id}")
async def delete_workflow(workflow_id: int) -> dict[str, Any]:
    if not await engine.remove(workflow_id):
        raise HTTPException(status_code=404, detail="No such workflow.")
    return {"ok": True, "deleted": workflow_id}


@router.post("/workflows/{workflow_id}/validate")
async def validate_workflow(workflow_id: int, payload: WorkflowGraphIn) -> dict[str, Any]:
    """Check a graph the editor has not saved yet."""
    workflow = await _require(workflow_id)
    graph = payload.graph or workflow["graph"]
    agents = await db.run_db(store.list_agents, workflow["project_id"])
    errors = engine.validate(engine.normalise(graph, agents))
    return {"ok": not errors, "errors": errors}


@router.post("/workflows/{workflow_id}/run")
async def run_workflow(workflow_id: int) -> dict[str, Any]:
    await _require(workflow_id)
    run = await engine.start_run(workflow_id, "manual")
    if run is None:  # pragma: no cover - it existed a line ago
        raise HTTPException(status_code=404, detail="No such workflow.")
    return run


@router.post("/workflows/{workflow_id}/pause")
async def pause_workflow(workflow_id: int) -> dict[str, Any]:
    await _require(workflow_id)
    return await _set_status(workflow_id, "paused")


@router.post("/workflows/{workflow_id}/resume")
async def resume_workflow(workflow_id: int) -> dict[str, Any]:
    await _require(workflow_id)
    return await _set_status(workflow_id, "active")


async def _set_status(workflow_id: int, status: str) -> dict[str, Any]:
    workflow = await engine.set_status(workflow_id, status)
    if workflow is None:  # pragma: no cover - it existed a line ago
        raise HTTPException(status_code=404, detail="No such workflow.")
    return workflow


@router.get("/workflows/{workflow_id}/runs")
async def list_runs(workflow_id: int, limit: int = 20) -> list[dict[str, Any]]:
    await _require(workflow_id)
    return await engine.runs(workflow_id, limit)


@router.post("/workflows/{workflow_id}/schedule/approve")
async def approve_schedule(workflow_id: int) -> dict[str, Any]:
    await _require(workflow_id)
    return await _decide_schedule(workflow_id, "approved")


@router.post("/workflows/{workflow_id}/schedule/reject")
async def reject_schedule(workflow_id: int) -> dict[str, Any]:
    await _require(workflow_id)
    return await _decide_schedule(workflow_id, "denied")


async def _decide_schedule(workflow_id: int, status: str) -> dict[str, Any]:
    workflow = await engine.decide_schedule(workflow_id, status)
    if workflow is None:  # pragma: no cover - it existed a line ago
        raise HTTPException(status_code=404, detail="No such workflow.")
    return workflow


@router.get("/workflow-runs/{run_id}")
async def get_run(run_id: int) -> dict[str, Any]:
    run = await db.run_db(store.get_workflow_run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="No such workflow run.")
    return run


@router.post("/workflow-runs/{run_id}/cancel")
async def cancel_run(run_id: int) -> dict[str, Any]:
    run = await engine.cancel_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="No such workflow run.")
    return run
