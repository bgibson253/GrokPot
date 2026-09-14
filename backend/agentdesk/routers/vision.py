"""Vision endpoints (v3 §10): describe an image with a vision-capable model.

Importing this module is also what registers the ``view_image`` tool on the toolkit.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import config, db, store
from ..providers import catalog
from ..runtime import vision

router = APIRouter(prefix="/api", tags=["vision"])


class DescribeRequest(BaseModel):
    """``{path | url, question?, project_id?, agent_id?}``."""

    path: str | None = None
    url: str | None = None
    question: str | None = None
    project_id: int | None = None
    agent_id: int | None = None
    model: str | None = None


@router.get("/vision/status")
async def vision_status() -> dict[str, Any]:
    """Which models can see, and which one ``view_image`` would use by default."""
    settings = config.get_settings()
    available = catalog.vision_specs()
    try:
        picked: str | None = vision.pick_model(None)
        reason = ""
    except vision.VisionError as exc:
        picked, reason = None, str(exc)
    return {
        "available": bool(picked),
        "model": picked,
        "reason": reason,
        "configured_model": settings.vision_model,
        "vision_models": available,
        "max_bytes": vision.MAX_IMAGE_BYTES,
        "media_types": sorted(set(vision.MEDIA_TYPES.values())),
    }


@router.post("/vision/describe")
async def describe_image(payload: DescribeRequest) -> dict[str, Any]:
    source = (payload.url or payload.path or "").strip()
    if not source:
        raise HTTPException(status_code=400, detail="Pass either 'path' or 'url'.")

    agent: dict[str, Any] | None = None
    if payload.agent_id:
        agent = await db.run_db(store.get_agent, payload.agent_id)
        if agent is None:
            raise HTTPException(status_code=404, detail=f"No agent {payload.agent_id}.")

    project_id = payload.project_id or (agent or {}).get("project_id")
    workspace: Path | None = None
    if project_id:
        project = await db.run_db(store.get_project, int(project_id))
        if project is None:
            raise HTTPException(status_code=404, detail=f"No project {project_id}.")
        root = config.get_settings().resolved_workspace_root()
        workspace = root / f"project-{int(project_id)}"
        linked = project.get("workspace_path")
        if linked and Path(linked).expanduser().is_dir():
            workspace = Path(linked).expanduser()
        # A missing project directory must not broaden access to every project.

    try:
        return await vision.describe(
            source,
            question=payload.question or "",
            agent=agent,
            workspace=workspace,
            model=payload.model,
        )
    except vision.VisionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
