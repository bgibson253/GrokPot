"""Administrator behaviour: creation primitives + the plain-text plan fallback.

The Administrator-only tools in :mod:`agentdesk.runtime.tools` call the primitives
here, and :func:`apply_plan_fallback` performs the very same steps deterministically
when the model returned a fenced ```json plan instead of tool calls.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from .. import db, store
from ..events import bus
from . import prompts
from . import templates as templates_runtime
from .inbox import orchestrator, publish_state, publish_task
from .prompts import ADMINISTRATOR_SYSTEM, lead_system_prompt, worker_system_prompt

__all__ = [
    "ADMINISTRATOR_SYSTEM",
    "apply_plan_fallback",
    "apply_plan_workflows",
    "assign_task",
    "create_agent",
    "create_lead",
    "create_plan",
    "create_project",
    "ensure_lead",
    "linear_workflow_graph",
    "parse_plan_block",
    "planning_system_prompt",
    "set_project_status",
]

log = logging.getLogger("agentdesk.administrator")

VALID_TIERS = ("frontier", "standard", "fast", "local")
_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def planning_system_prompt(agent: dict[str, Any] | None = None) -> str:
    """The Administrator's system prompt for planning: the base plus the v3 §12 templates.

    Built here rather than in the stored prompt so the list stays live — a template the
    user saves shows up on the next plan without touching the database.
    """
    parts = [ADMINISTRATOR_SYSTEM]
    block = templates_runtime.prompt_block()
    if block:
        parts.append(block)
    guidance = prompts.v3_stream_b_guidance(agent or {"kind": "administrator"})
    if guidance:
        parts.append(guidance)
    # v3.1 §20: it can run GrokPot itself, not only plan projects.
    operate = prompts.operate_section(agent or {"kind": "administrator"})
    if operate:
        parts.append(operate)
    # v3.3 §25: plan repo work as branches + PRs.
    repos = prompts.repos_section(agent or {"kind": "administrator"})
    if repos:
        parts.append(repos)
    # v3.6 §27.4: a repeatable pipeline is a workflow, not a pile of one-off tasks.
    pipelines = prompts.workflows_section(agent or {"kind": "administrator"})
    if pipelines:
        parts.append(pipelines)
    # v3.7 §28: the first agent on a project is its Project Lead.
    leads = prompts.leads_section(agent or {"kind": "administrator"})
    if leads:
        parts.append(leads)
    # v3.8 §30.5: models can run on this machine through the built-in provider.
    local_models = prompts.local_models_section(agent or {"kind": "administrator"})
    if local_models:
        parts.append(local_models)
    # v4.0 §32.3: web projects get linked to Vercel and deploy previews as work lands.
    deploy = prompts.vercel_section(agent or {"kind": "administrator"})
    if deploy:
        parts.append(deploy)
    # v4.1 §33.4: projects can be brought over from Claude Code, Codex, OpenClaw and Hermes.
    imports = prompts.import_section(agent or {"kind": "administrator"})
    if imports:
        parts.append(imports)
    parts.append(prompts.TEAM_EXECUTION_POLICY)
    return "\n\n".join(parts)


# --------------------------------------------------------------------------- #
# Primitives (shared by the tools and the fallback)
# --------------------------------------------------------------------------- #


async def create_project(
    name: str, goal: str = "", general: bool = False, vercel: bool = False, cloudflare: bool = False
) -> dict[str, Any]:
    """Create a project. ``general`` (v3.7 §28) means "a bucket, with no Project Lead".

    ``vercel`` (v4.0 §32.3) links it to a Vercel project right away — best effort: the
    outcome comes back as ``vercel_note`` on the payload, never as an error.
    """
    project = await db.run_db(
        store.create_project, name, goal, "planning", is_general=bool(general)
    )
    bus.publish("project", project=project)
    await publish_state()
    if vercel:
        note = await link_vercel_best_effort(int(project["id"]))
        project = await db.run_db(store.get_project, int(project["id"])) or project
        project = {**project, "vercel_note": note}
    if cloudflare:
        note = await link_cloudflare_best_effort(int(project["id"]))
        project = {**(await db.run_db(store.get_project, int(project["id"])) or project), "cloudflare_note": note, "vercel_note": project.get("vercel_note", "")}
    return project


async def link_cloudflare_best_effort(project_id: int) -> str:
    from . import cloudflare
    if not cloudflare.configured():
        return "Cloudflare hosting selected. Connect Cloudflare in Settings → General, then link the site from Deploy."
    try:
        state = await cloudflare.link_project(project_id, create=True)
        return f"Linked Cloudflare Pages project {state['name']}. Build the static site, then use cloudflare deploy for a preview."
    except (cloudflare.CloudflareError, LookupError) as exc:
        return "Cloudflare link needs attention: " + cloudflare.scrub(exc)


async def link_vercel_best_effort(project_id: int) -> str:
    """Create + link a Vercel project for a new project (§32.3); a sentence either way.

    Imported lazily: the Vercel runtime pulls in the toolkit registration, and this
    module is imported by ``tools.py`` before any of that exists.
    """
    from . import vercel as vercel_runtime

    if not vercel_runtime.configured():
        return "Vercel is not connected — connect it in Settings → General to deploy this project."
    try:
        state = await vercel_runtime.link_project(int(project_id), create=True)
    except Exception as exc:  # noqa: BLE001 - a failed link is a note in the plan, not an error
        message = vercel_runtime.scrub(exc)
        log.info("could not link project %s to Vercel: %s", project_id, message)
        return f"Could not link Vercel: {message}"
    return (
        f"Linked to the Vercel project {state.get('vercel_project_name')} "
        f"({state.get('deploy_source')} deploys); `vercel deploy` publishes a preview."
    )


async def create_plan(project_id: int, markdown: str, json_data: dict[str, Any] | None) -> dict[str, Any]:
    plan = await db.run_db(store.create_plan, project_id, markdown, json_data or {})
    project = await db.run_db(store.update_project, project_id, status="active")
    bus.publish("plan", plan=plan)
    if project:
        bus.publish("project", project=project)
    await publish_state()
    return plan


async def create_agent(
    project_id: int | None,
    name: str,
    role: str,
    system_prompt: str = "",
    #: Empty means "let the template decide", then fall back to ``standard``.
    recommended_tier: str = "",
    rationale: str = "",
    skills: list[str] | None = None,
    template_id: str | None = None,
    responsibilities: list[str] | None = None,
    model: str = "auto",
    kind: str = "worker",
    effort: str = "",
    parent_agent_id: int | None = None,
) -> dict[str, Any]:
    """Create a worker — or, with ``kind="lead"``, the project's Project Lead (v3.7 §28).

    ``template_id`` (v3 §12) fills in whatever the caller left blank — role, system
    prompt, tier, rationale and suggested skills — and every explicit argument still
    wins. An unknown template id is ignored rather than fatal: a plan that names a
    template the user has since deleted should still produce its agents.

    The first agent on a non-general project also serves as lead without an extra
    coordinator or changed implementation fields. ``ValueError`` comes
    back when a second lead is asked for, or a lead on a general project.
    """
    kind = "lead" if str(kind or "").strip().lower() == "lead" else "worker"
    if kind == "lead" and not template_id:
        template_id = templates_runtime.LEAD_TEMPLATE_ID
    template = templates_runtime.get(template_id) if template_id else None
    if template_id and template is None:
        log.info("unknown agent template %r — creating the agent from its own fields", template_id)

    role = role or (template or {}).get("role", "")
    rationale = rationale or (template or {}).get("rationale", "")
    if not skills and template:
        skills = list(template.get("suggested_skills") or [])
    if not recommended_tier and template:
        recommended_tier = str(template.get("recommended_tier") or "")
    tier = recommended_tier if recommended_tier in VALID_TIERS else "standard"

    prompt = system_prompt
    project = await db.run_db(store.get_project, project_id) if project_id else None
    if not prompt:
        project_name = project["name"] if project else ""
        goal = project["goal"] if project else ""
        if template:
            prompt = templates_runtime.render_prompt(
                template, name, project_name, goal, responsibilities=responsibilities
            )
        elif kind == "lead":
            prompt = lead_system_prompt(
                name=name, project=project_name, goal=goal, responsibilities=responsibilities
            )
        else:
            prompt = worker_system_prompt(
                name=name,
                role=role,
                project=project_name,
                goal=goal,
                responsibilities=responsibilities,
            )
        # v3.3 §25: an agent on a project with a repository is told about it up front.
        if (project or {}).get("repo_url"):
            prompt = f"{prompt}\n\n{prompts.repos_section({'kind': kind})}"
        # v4.0 §32: and one linked to Vercel that it can deploy previews.
        if (project or {}).get("vercel_project_name"):
            prompt = f"{prompt}\n\n{prompts.vercel_section({'kind': kind}, str(project['vercel_project_name']))}"
    agent = await db.run_db(
        store.create_agent,
        name=name,
        role=role,
        system_prompt=prompt,
        kind=kind,
        project_id=project_id,
        model=model or "auto",
        recommended_tier=tier,
        rationale=rationale,
        skills=list(skills or []),
        effort=effort,
        parent_agent_id=parent_agent_id,
        auto_lead=True,
    )
    bus.publish("agent", agent=agent)
    if agent["kind"] == "lead" and project_id:
        # ``store.create_agent`` set ``lead_agent_id``; the UI reads it off the project.
        project = await db.run_db(store.get_project, int(project_id))
        if project is not None:
            bus.publish("project", project=project)
    await publish_state()
    return agent


async def create_lead(
    project_id: int, name: str = "", role: str = "", first_task: str = ""
) -> dict[str, Any]:
    """Create the Project Lead for one project (v3.7 §28).

    Name defaults to ``<Project> Lead`` and the prompt/tier come from the ``lead``
    template. ``first_task`` assigns its kick-off task in the same breath. Raises
    ``LookupError`` for an unknown project and ``ValueError`` when the project is general
    or already has a lead.
    """
    project = await db.run_db(store.get_project, project_id)
    if project is None:
        raise LookupError(f"There is no project {project_id}.")
    refusal = await db.run_db(store.lead_refusal, int(project_id))
    if refusal is not None:
        raise ValueError(refusal)
    lead = await create_agent(
        project_id=int(project_id),
        name=(name or "").strip() or f"{project['name']} Lead",
        role=(role or "").strip() or prompts.LEAD_ROLE,
        kind="lead",
        template_id=templates_runtime.LEAD_TEMPLATE_ID,
    )
    if first_task.strip():
        await assign_task(lead, f"Kick off {project['name']}", first_task.strip())
    return lead


async def select_lead(project_id: int, agent_id: int) -> dict[str, Any]:
    """Transfer leadership to an existing agent, retaining its coding responsibilities."""
    lead = await db.run_db(store.set_project_lead, project_id, agent_id)
    for agent in await db.run_db(store.list_agents, project_id):
        bus.publish("agent", agent=agent)
    bus.publish("project", project=await db.run_db(store.get_project, project_id))
    await publish_state()
    return lead


async def ensure_lead(project_id: int) -> dict[str, Any] | None:
    """Use the sole existing project agent as lead; never create a coordinator."""
    project = await db.run_db(store.get_project, project_id)
    if project is None or project.get("is_general"):
        return None
    existing = await db.run_db(store.get_lead, project_id)
    if existing is not None:
        return existing
    agents = await db.run_db(store.list_agents, project_id)
    if len(agents) == 1 and agents[0].get("parent_agent_id") is None:
        return await select_lead(project_id, agents[0]["id"])
    return None


async def assign_task(
    agent: dict[str, Any], title: str, instructions: str, start: bool = True,
    *, sender_agent_id: int | None = None, **options: Any,
) -> dict[str, Any]:
    if sender_agent_id is None:
        admin = await db.run_db(store.get_agent_by_kind, "administrator")
        sender_agent_id = admin["id"] if admin else None
    task = await db.run_db(store.create_task, agent["id"], title, instructions, agent["project_id"],
                           sender_agent_id=sender_agent_id, **options)
    publish_task(task)
    if start:
        orchestrator.submit(task["id"], agent["id"])
    return task


async def set_project_status(project_id: int, status: str) -> dict[str, Any] | None:
    project = await db.run_db(store.update_project, project_id, status=status)
    if project:
        bus.publish("project", project=project)
        await publish_state()
    return project


# --------------------------------------------------------------------------- #
# Fallback: plan arrives as a fenced JSON block in plain text
# --------------------------------------------------------------------------- #


def parse_plan_block(text: str) -> dict[str, Any] | None:
    """Return the first fenced JSON object that looks like a plan, else ``None``.

    A plan is an object with a name or a goal and at least one agent — where "an agent"
    includes a ``lead: {...}`` entry (v3.7 §28), so a plan whose only person is the
    Project Lead is still a plan.
    """
    for match in _JSON_BLOCK_RE.finditer(text or ""):
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        if not (payload.get("name") or payload.get("goal")):
            continue
        agents = payload.get("agents")
        if isinstance(agents, list) and agents:
            return payload
        if isinstance(payload.get("lead"), dict):
            return payload
    return None


def _lead_spec(payload: dict[str, Any]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """``(lead spec, worker specs)`` from a plan payload (v3.7 §28).

    The lead is either a ``lead: {name?, role?, first_task?}`` key or the agent entry
    marked ``"lead": true`` — which is then *not* also created as a worker.
    """
    specs = [s for s in (payload.get("agents") or []) if isinstance(s, dict) and s.get("name")]
    lead = payload.get("lead") if isinstance(payload.get("lead"), dict) else None
    workers: list[dict[str, Any]] = []
    for spec in specs:
        if lead is None and (spec.get("lead") or spec.get("kind") == "lead"):
            lead = spec
            continue
        if lead is not None and spec is lead:
            continue
        workers.append(spec)
    return lead, workers


async def apply_plan_fallback(
    text: str, project_id: int | None = None, default_name: str = "New Project"
) -> dict[str, Any] | None:
    """Create project + plan + agents + first tasks from a plain-text JSON plan."""
    payload = parse_plan_block(text)
    if payload is None:
        return None

    name = str(payload.get("name") or default_name).strip() or default_name
    goal = str(payload.get("goal") or "").strip()
    general = bool(payload.get("general"))
    # v4.0 §32.3: `"vercel": true` in the plan links the project as it is created.
    wants_vercel = bool(payload.get("vercel"))
    wants_cloudflare = bool(payload.get("cloudflare"))

    if project_id is None:
        project = await create_project(name, goal, general, vercel=wants_vercel, cloudflare=wants_cloudflare)
    else:
        project = await db.run_db(store.update_project, project_id, name=name, goal=goal or None)
        if project is None:
            project = await create_project(name, goal, general, vercel=wants_vercel, cloudflare=wants_cloudflare)
        elif general and not project.get("is_general"):
            project = await db.run_db(store.set_project_general, project_id, True) or project
        if wants_vercel and not project.get("vercel_note") and not project.get("vercel_project_id"):
            project = {**project, "vercel_note": await link_vercel_best_effort(int(project["id"]))}
    if wants_cloudflare and not project.get("cloudflare_note") and not project.get("cloudflare_project_name"):
        project = {**project, "cloudflare_note": await link_cloudflare_best_effort(int(project["id"]))}
    project_id = int(project["id"])

    markdown = str(payload.get("markdown") or "").strip() or plan_markdown(payload)
    plan = await create_plan(project_id, markdown, payload)

    # Create exactly the planned roster, keeping the lead's implementation fields.
    lead_spec, worker_specs = _lead_spec(payload)
    specs = ([lead_spec] if lead_spec is not None else []) + worker_specs
    lead: dict[str, Any] | None = None
    created: list[dict[str, Any]] = []
    for spec in specs:
        explicit_lead = spec is lead_spec
        if not spec.get("name"):
            spec = {**spec, "name": f"{name} Agent"}
        # v3 §12: `"template": "engineer"` on a plan agent supplies the defaults.
        template_id = str(spec.get("template_id") or spec.get("template") or "").strip()
        template = templates_runtime.get(template_id) if template_id else None
        explicit_prompt = str(spec.get("system_prompt") or "")
        if not explicit_prompt and not template:
            explicit_prompt = worker_system_prompt(
                name=str(spec["name"]),
                role=str(spec.get("role") or ""),
                project=name,
                goal=goal,
                responsibilities=spec.get("responsibilities"),
            )
        agent = await create_agent(
            project_id=project_id,
            name=str(spec["name"]),
            role=str(spec.get("role") or ""),
            kind="lead" if explicit_lead and not project.get("is_general") else "worker",
            system_prompt=explicit_prompt,
            recommended_tier=str(spec.get("recommended_tier") or ""),
            rationale=str(spec.get("rationale") or ""),
            skills=[str(s) for s in (spec.get("skills") or []) if str(s).strip()],
            template_id=template_id or None,
            responsibilities=[str(r) for r in (spec.get("responsibilities") or []) if str(r).strip()],
        )
        created.append(agent)
        if agent["kind"] == "lead":
            lead = agent
        instructions = _first_instruction(spec)
        if instructions:
            await assign_task(agent, f"Start: {agent['role'] or agent['name']}", instructions)

    # v3.6 §27.4: `workflows` in the plan JSON becomes real pipelines, built from the
    # agents this plan just created.
    pipelines = await apply_plan_workflows(project_id, payload)

    return {
        "project": await db.run_db(store.get_project, project_id) or project,
        "plan": plan,
        # The roster includes the implementation agent that also serves as lead.
        "lead": lead,
        "agents": created,
        "workflows": pipelines,
        # v4.0 §32.3: what happened to the Vercel link the plan asked for (a note, never an error).
        "vercel_note": project.get("vercel_note") or "",
        "cloudflare_note": project.get("cloudflare_note") or "",
    }


def _first_instruction(spec: dict[str, Any]) -> str:
    """The first task text a plan's agent entry carries (``first_task``, else the first
    responsibility), or ``""``."""
    first = spec.get("first_task") or spec.get("responsibilities")
    if isinstance(first, list) and first:
        return str(first[0]).strip()
    return str(first).strip() if isinstance(first, str) else ""


# --------------------------------------------------------------------------- #
# v3.6 §27.4: `workflows` in a plan
# --------------------------------------------------------------------------- #


async def apply_plan_workflows(project_id: int, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Build one workflow per ``workflows`` entry of a plan payload.

    Each entry is ``{name, description?, trigger?, steps: [{title, agent, instructions,
    gate_before?}]}`` and becomes a linear graph: ``start → (gate →) step → … → end``. A
    schedule trigger is the Administrator's, so it files an approval and stays inert until
    the user allows it. A malformed entry is logged and skipped — a bad pipeline must not
    lose the plan that came with it.
    """
    from . import workflows as workflows_runtime

    out: list[dict[str, Any]] = []
    for spec in payload.get("workflows") or []:
        if not isinstance(spec, dict) or not str(spec.get("name") or "").strip():
            continue
        steps = [s for s in (spec.get("steps") or []) if isinstance(s, dict)]
        graph = linear_workflow_graph(steps)
        try:
            workflow = await workflows_runtime.create(
                project_id,
                name=str(spec["name"]).strip(),
                description=str(spec.get("description") or ""),
                trigger=spec.get("trigger") if isinstance(spec.get("trigger"), dict) else None,
                graph=graph,
                created_by="administrator",
            )
        except (LookupError, workflows_runtime.WorkflowError) as exc:
            log.info("skipping workflow %r from the plan: %s", spec.get("name"), exc)
            continue
        out.append(workflow)
    return out


def linear_workflow_graph(steps: list[dict[str, Any]]) -> dict[str, Any]:
    """``start → [gate →] step → … → end`` from a plan's ``steps`` list (v3.6 §27.4)."""
    nodes: list[dict[str, Any]] = [
        {"id": "start", "type": "start", "title": "Start", "position": None}
    ]
    edges: list[dict[str, Any]] = []
    previous = "start"
    for index, step in enumerate(steps, start=1):
        title = str(step.get("title") or f"Step {index}").strip() or f"Step {index}"
        if step.get("gate_before"):
            gate_id = f"gate-{index}"
            nodes.append(
                {"id": gate_id, "type": "gate", "title": f"Approve: {title}", "position": None}
            )
            edges.append({"id": f"e-{previous}-{gate_id}", "from": previous, "to": gate_id})
            previous = gate_id
        step_id = f"step-{index}"
        nodes.append(
            {
                "id": step_id,
                "type": "step",
                "title": title,
                "agent_name": str(step.get("agent") or step.get("agent_name") or "").strip() or None,
                "instructions": str(step.get("instructions") or title),
                "on_fail": str(step.get("on_fail") or "stop"),
                "position": None,
            }
        )
        edges.append({"id": f"e-{previous}-{step_id}", "from": previous, "to": step_id})
        previous = step_id
    nodes.append({"id": "end", "type": "end", "title": "Done", "position": None})
    edges.append({"id": f"e-{previous}-end", "from": previous, "to": "end"})
    return {"nodes": nodes, "edges": edges}


def plan_markdown(payload: dict[str, Any]) -> str:
    """Render a readable plan from a plan JSON payload."""
    lines = [f"# {payload.get('name', 'Plan')}", ""]
    if payload.get("goal"):
        lines += ["**Goal:** " + str(payload["goal"]), ""]
    if payload.get("summary"):
        lines += ["## Summary", str(payload["summary"]), ""]
    phases = payload.get("phases") or []
    if phases:
        lines.append("## Phases")
        for phase in phases:
            if isinstance(phase, dict):
                lines.append(f"### {phase.get('name', 'Phase')}")
                for item in phase.get("deliverables") or []:
                    lines.append(f"- {item}")
            else:
                lines.append(f"- {phase}")
        lines.append("")
    agents = payload.get("agents") or []
    if agents:
        lines += ["## Agents", "| Agent | Role | Tier | Why |", "|---|---|---|---|"]
        for agent in agents:
            if not isinstance(agent, dict):
                continue
            lines.append(
                f"| {agent.get('name', '')} | {agent.get('role', '')} | "
                f"{agent.get('recommended_tier', '')} | {agent.get('rationale', '')} |"
            )
        lines.append("")
    risks = payload.get("risks") or []
    if risks:
        lines.append("## Risks")
        lines += [f"- {risk}" for risk in risks]
    return "\n".join(lines)
