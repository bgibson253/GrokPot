"""Agent templates and manual agent creation (v3 §12).

``POST /api/projects/{id}/agents`` lives here rather than in ``routers/projects.py``
because that module belongs to another stream; the prefix and path are the same either
way. There is deliberately no ``POST /api/agents`` with a null project: an agent with no
project has no workspace, no plan and no teammates, so the UI asks for a project first.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import db, store
from ..providers import registry
from ..providers.base import ProviderError
from ..runtime import administrator
from ..runtime import templates as templates_runtime

router = APIRouter(prefix="/api", tags=["templates"])


class TemplateBody(BaseModel):
    """A user template. ``id`` is derived from ``name`` when omitted."""

    id: str | None = None
    name: str
    role: str = ""
    system_prompt: str = ""
    recommended_tier: str = "standard"
    rationale: str = ""
    suggested_skills: list[str] = []
    tools_note: str = ""
    responsibilities: list[str] = []
    guidance: str = ""


class AgentBody(BaseModel):
    """``{template_id?, name?, role?, kind?, system_prompt?, recommended_tier?, model?, skills?}``."""

    template_id: str | None = None
    #: v3.7 §28: ``"lead"`` creates the Project Lead (one per project, never on a general
    #: project); anything else is a worker.
    kind: Literal["worker", "lead"] = "worker"
    parent_agent_id: int | None = None
    name: str | None = None
    role: str | None = None
    system_prompt: str | None = None
    recommended_tier: str | None = None
    rationale: str | None = None
    model: str | None = None
    skills: list[str] | None = None
    responsibilities: list[str] | None = None


@router.get("/templates")
async def list_templates() -> list[dict[str, Any]]:
    return templates_runtime.list_templates()


@router.post("/templates")
async def save_template(payload: TemplateBody) -> dict[str, Any]:
    try:
        return templates_runtime.save(payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/templates/{template_id}")
async def delete_template(template_id: str) -> dict[str, Any]:
    try:
        removed = templates_runtime.delete(template_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail=f"No template '{template_id}'.")
    return {"deleted": template_id}


@router.post("/projects/{project_id}/agents")
async def create_project_agent(project_id: int, payload: AgentBody) -> dict[str, Any]:
    """Create one agent on a project, optionally from a template."""
    project = await db.run_db(store.get_project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"No project {project_id}.")

    template = templates_runtime.get(payload.template_id) if payload.template_id else None
    if payload.template_id and template is None:
        raise HTTPException(status_code=404, detail=f"No template '{payload.template_id}'.")

    if payload.kind == "lead" and template is None:
        # v3.7 §28: a lead with no template named still gets the lead prompt and tier.
        template = templates_runtime.get(templates_runtime.LEAD_TEMPLATE_ID)

    name = (payload.name or "").strip() or str((template or {}).get("name") or "").strip()
    if payload.kind == "lead" and not (payload.name or "").strip():
        name = f"{project['name']} Lead"
    if not name:
        raise HTTPException(status_code=400, detail="An agent needs a name (or a template).")
    if name.lower() in await db.run_db(store.agent_names, project_id):
        raise HTTPException(status_code=409, detail=f"This project already has an agent called {name}.")
    # v3.7 §28: one lead per project, and none at all on a general project.
    refusal = await db.run_db(store.lead_refusal, project_id) if payload.kind == "lead" else None
    if refusal is not None:
        raise HTTPException(status_code=409, detail=refusal)

    model = (payload.model or "").strip() or "auto"
    if model not in ("auto", "default"):
        try:
            registry.resolve_spec(model)
        except ProviderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        agent = await administrator.create_agent(
            project_id=project_id,
            name=name,
            role=(payload.role or "").strip(),
            system_prompt=(payload.system_prompt or "").strip(),
            # Blank lets the template's tier through; `create_agent` falls back to standard.
            recommended_tier=(payload.recommended_tier or "").strip(),
            rationale=(payload.rationale or "").strip(),
            skills=payload.skills,
            template_id=payload.template_id or (template or {}).get("id"),
            responsibilities=payload.responsibilities,
            model=model,
            kind=payload.kind,
            parent_agent_id=payload.parent_agent_id,
        )
    except ValueError as exc:  # v3.7 §28: raced another lead
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return agent
