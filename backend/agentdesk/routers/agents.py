"""Agents and their tasks."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from .. import db, store
from ..events import bus
from ..providers import registry
from ..providers.base import ProviderError
from ..runtime import agent_runner
from ..runtime import inbox
from ..runtime.inbox import publish_state
from ..schemas import AgentCopy, AgentPatch, TaskCreate

router = APIRouter(prefix="/api", tags=["agents"])


def _with_resolved(agent: dict[str, Any]) -> dict[str, Any]:
    """``resolved_model`` / ``model_mode`` for one agent ("default", "auto" or explicit)."""
    return {**agent, **registry.describe_model(agent)}


@router.get("/agents")
async def list_agents(project_id: int | None = None, kind: str | None = None) -> list[dict[str, Any]]:
    agents = await db.run_db(store.list_agents, project_id, kind)
    return [_with_resolved(a) for a in agents]


@router.get("/agents/{agent_id}")
async def get_agent(agent_id: int) -> dict[str, Any]:
    agent = await db.run_db(store.get_agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="No such agent.")
    return {
        **_with_resolved(agent),
        "tasks": await db.run_db(store.list_tasks, agent_id),
        "cron": await db.run_db(store.list_cron, agent_id),
    }


@router.patch("/agents/{agent_id}")
async def patch_agent(agent_id: int, payload: AgentPatch) -> dict[str, Any]:
    fields = payload.model_dump(exclude_unset=True)
    if "model" in fields and fields["model"] not in ("", "default", "auto"):
        try:
            registry.resolve_spec(fields["model"])
        except ProviderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    # `skills` is a list of slugs, not a column: it goes through set_agent_skills,
    # which drops anything that is not a known skill.
    slugs = fields.pop("skills", None)
    # v3.1 §18: the two per-agent tool lists go through set_agent_tools, which resolves
    # custom-tool slugs against the ones that actually exist.
    custom_tools = fields.pop("custom_tools", None)
    disabled_tools = fields.pop("disabled_tools", None)
    try:
        agent = await db.run_db(store.update_agent, agent_id, **fields) if fields else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if slugs is not None:
        agent = await db.run_db(store.set_agent_skills, agent_id, slugs)
    if custom_tools is not None or disabled_tools is not None:
        agent = await db.run_db(store.set_agent_tools, agent_id, custom_tools, disabled_tools)
    if agent is None and not fields and slugs is None and custom_tools is None and disabled_tools is None:
        agent = await db.run_db(store.get_agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="No such agent.")
    bus.publish("agent", agent=agent)
    if slugs is not None:
        bus.publish("skills_changed", skills=await db.run_db(store.skills_with_usage))
    await publish_state()
    return _with_resolved(agent)


def _unique_agent_name(name: str, taken: set[str]) -> str:
    """``name``, or ``name (copy)`` / ``name (copy 2)`` … when ``taken`` (lower-cased) has it."""
    if name.lower() not in taken:
        return name
    candidate = f"{name} (copy)"
    n = 2
    while candidate.lower() in taken:
        candidate = f"{name} (copy {n})"
        n += 1
    return candidate


@router.post("/agents/{agent_id}/copy")
async def copy_agent(agent_id: int, payload: AgentCopy) -> dict[str, Any]:
    """Duplicate one agent's configuration into another (or the same) project.

    The copy is a fresh worker: it gets the source's role, system prompt, model,
    effort, tier, rationale, budgets, skills and tool switches, but none of its
    tasks, transcript, cron jobs, channel bindings, parent or lead status. The
    prompt is copied verbatim (a user's edits must survive), so a prompt that names
    the source project keeps doing so; the runtime still tells the agent which
    project it actually runs on, and the UI says to review it.
    """
    source = await db.run_db(store.get_agent, agent_id)
    if source is None:
        raise HTTPException(status_code=404, detail="No such agent.")
    if source["kind"] in ("concierge", "administrator"):
        raise HTTPException(status_code=400, detail="The Concierge and Administrator cannot be copied.")
    project = await db.run_db(store.get_project, payload.project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"No project {payload.project_id}.")

    wanted = (payload.name or "").strip() or str(source.get("name") or "").strip()
    if not wanted:
        raise HTTPException(status_code=400, detail="An agent needs a name.")
    name = _unique_agent_name(wanted, await db.run_db(store.agent_names, payload.project_id))

    try:
        agent = await db.run_db(
            store.create_agent,
            name=name,
            role=str(source.get("role") or ""),
            system_prompt=str(source.get("system_prompt") or ""),
            kind="worker",
            project_id=payload.project_id,
            model=str(source.get("model") or "auto"),
            recommended_tier=str(source.get("recommended_tier") or "standard"),
            rationale=str(source.get("rationale") or ""),
            skills=list(source.get("skills") or []),
            effort=str(source.get("effort") or ""),
            # A copy joins the target project as an ordinary worker; leadership and
            # helper parentage belong to the source project, not the configuration.
            parent_agent_id=None,
            auto_lead=True,
        )
        new_id = int(agent["id"])
        budgets = {
            key: source[key]
            for key in ("per_task_budget_usd", "per_task_budget_tokens")
            if source.get(key) is not None
        }
        if budgets:
            await db.run_db(store.update_agent, new_id, **budgets)
        agent = await db.run_db(
            store.set_agent_tools,
            new_id,
            list(source.get("custom_tools") or []),
            list(source.get("disabled_tools") or []),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if agent is None:  # pragma: no cover - just created
        raise HTTPException(status_code=500, detail="The copy could not be saved.")
    bus.publish("agent", agent=agent)
    if agent["kind"] == "lead":
        # ``store.create_agent`` made the first agent of an empty non-general project
        # its lead and set ``lead_agent_id``; the tree draws the chip from the project.
        target = await db.run_db(store.get_project, payload.project_id)
        if target is not None:
            bus.publish("project", project=target)
    await publish_state()
    return _with_resolved(agent)


@router.delete("/agents/{agent_id}")
async def delete_agent(agent_id: int) -> dict[str, Any]:
    agent = await db.run_db(store.get_agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="No such agent.")
    if agent["kind"] in ("concierge", "administrator"):
        raise HTTPException(status_code=400, detail="The Concierge and Administrator cannot be deleted.")
    removed = await inbox.remove_agent(agent_id)
    if removed is None:  # pragma: no cover - re-checked above
        raise HTTPException(status_code=404, detail="No such agent.")
    if removed["cron_ids"]:
        # The purple badge has to disappear with the agent.
        bus.publish("agent_cron", agent_id=agent_id, cron=[])
    bus.publish("agent", agent={"id": agent_id, "deleted": True})
    if agent["kind"] == "lead" and agent["project_id"]:
        # v3.7 §28: deleting the lead is allowed; the project's ``lead_agent_id`` has just
        # been cleared, and the tree draws its chip from that.
        project = await db.run_db(store.get_project, int(agent["project_id"]))
        if project is not None:
            bus.publish("project", project=project)
    await publish_state()
    return {"deleted": agent_id, **removed}


@router.get("/agents/{agent_id}/tasks")
async def list_tasks(agent_id: int) -> list[dict[str, Any]]:
    if await db.run_db(store.get_agent, agent_id) is None:
        raise HTTPException(status_code=404, detail="No such agent.")
    return await db.run_db(store.list_tasks, agent_id)


@router.post("/agents/{agent_id}/tasks")
async def create_task(agent_id: int, payload: TaskCreate) -> dict[str, Any]:
    agent = await db.run_db(store.get_agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="No such agent.")
    try:
        return await agent_runner.start_task(
            agent_id, payload.title, payload.instructions or payload.title, agent["project_id"],
            **payload.model_dump(exclude={"title", "instructions"}),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# --------------------------------------------------------------------------- #
# Transcript + direct messages (the right-hand console for any agent)
# --------------------------------------------------------------------------- #


@router.get("/agents/{agent_id}/transcript")
async def agent_transcript(
    agent_id: int, limit: int = 300, before_id: int | None = None, task_id: int | None = None
) -> dict[str, Any]:
    """Everything this agent has seen and said: instructions, replies, tool calls, results."""
    agent = await db.run_db(store.get_agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="No such agent.")
    traces = await db.run_db(store.list_traces, agent_id, task_id, max(1, min(limit, 2000)), before_id)
    return {"agent_id": agent_id, "traces": traces}


@router.post("/agents/{agent_id}/chat")
async def agent_chat(agent_id: int, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Talk to one agent directly. The Concierge stays the front door; this is the side door."""
    text = str((body or {}).get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Message text is empty.")
    agent = await db.run_db(store.get_agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="No such agent.")
    if agent.get("kind") == "concierge":
        from ..runtime import concierge

        return await concierge.handle_user_message(text, "chat")

    if agent.get("paused"):
        # v3 §4: a paused agent would queue this and answer nothing until it is
        # resumed — say so now instead of holding the request open for two minutes.
        raise HTTPException(
            status_code=409, detail=f"{agent['name']} is paused. Resume it to send this."
        )

    # UI callers receive acceptance immediately; completion uses the live feed.
    # Preserve the synchronous contract for existing callers.
    if (body or {}).get("enqueue_only") is True:
        task = await agent_runner.start_task(
            agent_id, "Message from you", text, agent.get("project_id")
        )
        return {"reply": None, "task_id": task["id"], "task": task, "queued": True}

    wait = float((body or {}).get("wait_seconds") or 120)
    task, reply = await agent_runner.run_task_now(
        agent_id,
        "Message from you",
        text,
        agent.get("project_id"),
        timeout=max(5.0, min(wait, 600.0)),
    )
    if reply.startswith("[timeout]"):
        return {
            "reply": None,
            "task_id": task["id"],
            "queued": True,
            "detail": "The agent is still working — its transcript keeps updating.",
        }
    return {"reply": reply, "task_id": task["id"], "queued": False}
