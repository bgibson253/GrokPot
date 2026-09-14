"""Session-bound data access helpers.

Every function takes an open :class:`~sqlalchemy.orm.Session` as its first argument
and returns plain dicts, so it can be handed to ``db.with_session`` (sync) or
``db.run_db`` (async, runs in a thread).
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import case
from sqlalchemy import delete as sql_delete
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from . import config, db
from .models import (
    Agent,
    AppMeta,
    Approval,
    ChannelBinding,
    Checkpoint,
    CronJob,
    CustomTool,
    Deployment,
    Memory,
    Message,
    Plan,
    Project,
    Skill,
    SkillProposal,
    Task,
    ToolUsage,
    Trace,
    Usage,
    Workflow,
    WorkflowRun,
    iso_utc,
    utcnow,
)
from .schemas import (
    agent_dict,
    approval_dict,
    binding_dict,
    checkpoint_dict,
    cron_dict,
    custom_tool_dict,
    deployment_dict,
    json_list,
    json_object,
    memory_dict,
    message_dict,
    plan_dict,
    project_dict,
    proposal_dict,
    skill_dict,
    task_dict,
    usage_dict,
    trace_dict,
    workflow_dict,
    workflow_run_dict,
)

log = logging.getLogger("agentdesk.store")

#: v3.7 §28: the kinds an agent that belongs to a project can have. A ``lead`` is a
#: worker with coordination tools — one per project, and never on a general project.
LEAD_KIND = "lead"
PROJECT_KINDS: tuple[str, ...] = ("worker", LEAD_KIND)
CORE_KINDS: tuple[str, ...] = ("concierge", "administrator")

# --------------------------------------------------------------------------- #
# Agents
# --------------------------------------------------------------------------- #


def get_agent(session: Session, agent_id: int) -> dict[str, Any] | None:
    agent = session.get(Agent, agent_id)
    return agent_dict(agent) if agent else None


def list_agents(session: Session, project_id: int | None = None, kind: str | None = None) -> list[dict[str, Any]]:
    """Agents by id — but inside one project the lead comes first (v3.7 §28)."""
    stmt = select(Agent)
    if project_id is not None:
        stmt = stmt.where(Agent.project_id == project_id)
        stmt = stmt.order_by(case((Agent.kind == LEAD_KIND, 0), else_=1), Agent.id)
    else:
        stmt = stmt.order_by(Agent.id)
    if kind is not None:
        stmt = stmt.where(Agent.kind == kind)
    return [agent_dict(a) for a in session.scalars(stmt)]


def agent_names(session: Session, project_id: int) -> set[str]:
    """Lower-cased, stripped names of one project's agents — for "is this name taken?"."""
    rows = session.scalars(select(Agent.name).where(Agent.project_id == project_id))
    return {str(n or "").strip().lower() for n in rows}


def lead_first(agents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order one project's agent dicts the way :func:`list_agents` would (lead, then id).

    For callers that already have the whole agent list in hand (``build_state``) and only
    need it sorted per project.
    """
    return sorted(agents, key=lambda a: (0 if a.get("kind") == LEAD_KIND else 1, int(a.get("id") or 0)))


def get_lead(session: Session, project_id: int) -> dict[str, Any] | None:
    """The project's lead agent, or ``None``."""
    agent = session.scalars(
        select(Agent).where(Agent.project_id == project_id, Agent.kind == LEAD_KIND).order_by(Agent.id)
    ).first()
    return agent_dict(agent) if agent else None


def lead_refusal(session: Session, project_id: int | None) -> str | None:
    """Why this project cannot have a (another) lead, or ``None`` when it can.

    One message, used by the store, the routers and ``operate_agentdesk`` so the wording
    the user sees never drifts.
    """
    if not project_id:
        return "A Project Lead needs a project."
    project = session.get(Project, project_id)
    if project is None:
        return f"There is no project {project_id}."
    if bool(getattr(project, "is_general", False)):
        return f"{project.name} is a general project, so it has no Project Lead."
    existing = get_lead(session, int(project_id))
    if existing is not None:
        return f"{project.name} already has a Project Lead ({existing['name']})."
    return None


def get_agent_by_kind(session: Session, kind: str) -> dict[str, Any] | None:
    agent = session.scalars(select(Agent).where(Agent.kind == kind).order_by(Agent.id)).first()
    return agent_dict(agent) if agent else None


def find_agent_by_name(
    session: Session, name: str, project_id: int | None = None
) -> dict[str, Any] | None:
    """Case-insensitive lookup: same project first, then the core agents, then global."""
    lowered = (name or "").strip().lower()
    if not lowered:
        return None
    candidates = list(session.scalars(select(Agent).where(func.lower(Agent.name) == lowered).order_by(Agent.id)))
    if not candidates:
        return None
    if project_id is not None:
        for agent in candidates:
            if agent.project_id == project_id:
                return agent_dict(agent)
    for agent in candidates:
        if agent.kind in ("administrator", "concierge"):
            return agent_dict(agent)
    return agent_dict(candidates[0])


def _validate_parent(session: Session, parent_id: int | None, project_id: int | None,
                     kind: str, agent_id: int | None = None) -> None:
    if parent_id is None:
        return
    # Serialize hierarchy edits before reading ancestry (including new children).
    session.execute(update(Agent).where(Agent.id == parent_id).values(name=Agent.name))
    parent = session.get(Agent, parent_id)
    if kind != "worker" or not project_id or parent is None or parent.project_id != project_id:
        raise ValueError("A subagent needs a parent in the same project and must be a worker.")
    if parent.kind not in PROJECT_KINDS:
        raise ValueError("A subagent's parent must be a project agent.")
    seen = {agent_id} if agent_id is not None else set()
    while parent is not None:
        if parent.id in seen:
            raise ValueError("Agent parent links cannot form a cycle.")
        seen.add(parent.id)
        parent = session.get(Agent, parent.parent_agent_id) if parent.parent_agent_id else None


def create_agent(
    session: Session,
    *,
    name: str,
    role: str = "",
    system_prompt: str = "",
    kind: str = "worker",
    project_id: int | None = None,
    model: str = "default",
    recommended_tier: str = "standard",
    rationale: str = "",
    skills: list[str] | None = None,
    effort: str = "",
    parent_agent_id: int | None = None,
    auto_lead: bool = False,
) -> dict[str, Any]:
    """Create an agent.

    ``kind="lead"`` (v3.7 §28) is refused with a clear :class:`ValueError` when the
    project already has a lead, when it is a general project, or when there is no
    project at all; on success the project's ``lead_agent_id`` is kept in sync.
    """
    if project_id and (auto_lead or kind == LEAD_KIND):
        # Serialize creation and selection before reading the current roster.
        session.execute(update(Project).where(Project.id == project_id).values(name=Project.name))
    if auto_lead and kind == "worker" and project_id and parent_agent_id is None:
        project = session.get(Project, project_id)
        if project and not project.is_general and not session.scalar(
            select(Agent.id).where(Agent.project_id == project_id).limit(1)
        ):
            kind = LEAD_KIND
    if kind == LEAD_KIND:
        refusal = lead_refusal(session, project_id)
        if refusal is not None:
            raise ValueError(refusal)
    _validate_parent(session, parent_agent_id, project_id, kind)
    if recommended_tier not in {"frontier", "standard", "fast", "local"}:
        raise ValueError("Unknown model tier.")
    agent = Agent(
        parent_agent_id=parent_agent_id,
        name=name,
        role=role,
        system_prompt=system_prompt,
        kind=kind,
        project_id=project_id,
        model=model,
        effort=str(effort or "").strip().lower(),
        recommended_tier=recommended_tier,
        rationale=rationale,
        status="red",
        status_detail="Idle",
        skills_json=json.dumps(resolve_skill_slugs(session, skills)),
    )
    session.add(agent)
    session.flush()
    if kind == LEAD_KIND and project_id:
        project = session.get(Project, project_id)
        if project is not None:
            project.lead_agent_id = int(agent.id)
            session.flush()
    return agent_dict(agent)


def clear_project_lead(session: Session, project_id: int) -> None:
    session.execute(update(Project).where(Project.id == project_id).values(lead_agent_id=None))
    session.execute(update(Agent).where(Agent.project_id == project_id, Agent.kind == LEAD_KIND).values(kind="worker"))
    session.flush()


def set_project_lead(session: Session, project_id: int, agent_id: int) -> dict[str, Any]:
    """Designate an existing project agent without changing its work or configuration."""
    session.execute(update(Project).where(Project.id == project_id).values(name=Project.name))
    project = session.get(Project, project_id)
    if project is None:
        raise LookupError(f"There is no project {project_id}.")
    agent = session.get(Agent, agent_id)
    if agent is None:
        raise LookupError(f"There is no agent {agent_id}.")
    if agent.project_id != project_id or agent.kind not in PROJECT_KINDS:
        raise ValueError("The lead must be an agent in this project.")
    if project.is_general:
        raise ValueError("A general project has no Project Lead.")
    if agent.parent_agent_id is not None:
        raise ValueError("A temporary subagent cannot lead the project; choose its parent.")
    for current in session.scalars(select(Agent).where(Agent.project_id == project_id, Agent.kind == LEAD_KIND)):
        if current.id != agent_id:
            current.kind = "worker"
    agent.kind = LEAD_KIND
    project.lead_agent_id = agent_id
    session.flush()
    return agent_dict(agent)


def update_agent(session: Session, agent_id: int, **fields: Any) -> dict[str, Any] | None:
    agent = session.get(Agent, agent_id)
    if agent is None:
        return None
    if "recommended_tier" in fields and fields["recommended_tier"] not in {"frontier", "standard", "fast", "local"}:
        raise ValueError("Unknown model tier.")
    if {"parent_agent_id", "project_id", "kind"}.intersection(fields):
        session.execute(update(Agent).where(Agent.id == agent_id).values(name=Agent.name))
        session.refresh(agent)
        project_id = fields.get("project_id", agent.project_id)
        kind = fields.get("kind", agent.kind)
        if (project_id != agent.project_id or kind != agent.kind) and session.scalar(
            select(Agent.id).where(Agent.parent_agent_id == agent_id).limit(1)
        ):
            raise ValueError("Detach subagents before moving or converting their parent.")
        _validate_parent(session, fields.get("parent_agent_id", agent.parent_agent_id), project_id, kind, agent_id)
    for key, value in fields.items():
        if (value is not None or key in {"per_task_budget_usd", "per_task_budget_tokens", "parent_agent_id"}) and hasattr(agent, key):
            setattr(agent, key, value)
    session.flush()
    return agent_dict(agent)


def set_agent_status(
    session: Session,
    agent_id: int,
    status: str,
    status_detail: str = "",
    waiting_on_agent_id: int | None = None,
) -> dict[str, Any] | None:
    agent = session.get(Agent, agent_id)
    if agent is None:
        return None
    agent.status = status
    agent.status_detail = status_detail
    agent.waiting_on_agent_id = waiting_on_agent_id
    session.flush()
    return agent_dict(agent)


def _purge_agent(session: Session, agent_id: int) -> dict[str, list[int]]:
    """Delete everything that belongs to one agent. Returns the ids the caller needs.

    The ``ondelete="CASCADE"`` clauses only fire when SQLite foreign keys are on
    *and* the table was created with them, which is not true of databases created
    by older versions — so every dependent row is deleted explicitly here.
    """
    session.execute(update(Agent).where(Agent.parent_agent_id == agent_id).values(parent_agent_id=None))
    cron_ids: list[int] = []
    task_ids: list[int] = []
    for job in session.scalars(select(CronJob).where(CronJob.agent_id == agent_id)):
        cron_ids.append(int(job.id))
        session.delete(job)
    for task in session.scalars(select(Task).where(Task.agent_id == agent_id)):
        if task.status in ("queued", "running", "blocked"):
            task_ids.append(int(task.id))
        session.delete(task)
    for binding in session.scalars(select(ChannelBinding).where(ChannelBinding.agent_id == agent_id)):
        session.delete(binding)
    for trace in session.scalars(select(Trace).where(Trace.agent_id == agent_id)):
        session.delete(trace)
    for row in session.scalars(select(Usage).where(Usage.agent_id == agent_id)):
        session.delete(row)
    for approval in session.scalars(select(Approval).where(Approval.agent_id == agent_id)):
        session.delete(approval)
    for message in session.scalars(
        select(Message).where((Message.from_agent_id == agent_id) | (Message.to_agent_id == agent_id))
    ):
        session.delete(message)
    for memory in session.scalars(select(Memory).where(Memory.scope == f"agent:{agent_id}")):
        session.delete(memory)
    # Preserve catalogue totals anonymously before removing per-agent history.
    _archive_tool_counts(session, agent_id)
    # v5.2: per-agent use counters (the roll-up rows, agent_id 0, are not the agent's).
    session.execute(sql_delete(ToolUsage).where(ToolUsage.agent_id == agent_id))
    for other in session.scalars(select(Agent).where(Agent.waiting_on_agent_id == agent_id)):
        other.waiting_on_agent_id = None
    # v3.7 §28: deleting the lead is allowed (the user may recreate one), so the
    # project's pointer has to let go of it.
    for project in session.scalars(select(Project).where(Project.lead_agent_id == agent_id)):
        project.lead_agent_id = None
    session.flush()
    return {"cron_ids": cron_ids, "task_ids": task_ids}


def delete_agent(session: Session, agent_id: int) -> dict[str, Any] | None:
    """Delete an agent plus its tasks, cron jobs, bindings, traces, usage and messages.

    Returns ``{"agent_ids", "cron_ids", "task_ids"}`` so the caller can unregister the
    cron jobs from the scheduler and cancel queued work; ``None`` when there is nothing
    to delete (unknown agent, or one of the two core agents).
    """
    agent = session.get(Agent, agent_id)
    if agent is None or agent.kind in ("concierge", "administrator"):
        return None
    removed = _purge_agent(session, agent_id)
    session.delete(agent)
    session.flush()
    return {"agent_ids": [agent_id], **removed}


def ensure_core_agents(session: Session) -> dict[str, dict[str, Any]]:
    """Create the Concierge and Administrator if they do not exist yet."""
    from .runtime.prompts import ADMINISTRATOR_SYSTEM, CONCIERGE_SYSTEM

    result: dict[str, dict[str, Any]] = {}
    for kind, name, role, prompt in (
        (
            "concierge",
            "Concierge",
            "Main agent — the only agent the user talks to",
            CONCIERGE_SYSTEM,
        ),
        (
            "administrator",
            "Administrator",
            "Plans projects, creates agents, assigns work",
            ADMINISTRATOR_SYSTEM,
        ),
    ):
        existing = session.scalars(select(Agent).where(Agent.kind == kind).order_by(Agent.id)).first()
        if existing is None:
            result[kind] = create_agent(
                session,
                name=name,
                role=role,
                system_prompt=prompt,
                kind=kind,
                recommended_tier="frontier" if kind == "administrator" else "standard",
                rationale=(
                    "Owns all planning and architecture decisions."
                    if kind == "administrator"
                    else "Short conversational turns and routing; standard is plenty."
                ),
            )
        else:
            result[kind] = agent_dict(existing)
    return result


# --------------------------------------------------------------------------- #
# Projects & plans
# --------------------------------------------------------------------------- #


def create_project(
    session: Session,
    name: str,
    goal: str = "",
    status: str = "planning",
    repo_url: str = "",
    repo_branch: str = "",
    is_general: bool = False,
) -> dict[str, Any]:
    """Create a project and its workspace.

    ``repo_url`` (v3.3 §25) links a GitHub repository at creation time; the clone path
    is derived from the workspace, so it can only be filled in once the row exists.
    Cloning itself is a job — see ``runtime.gitops.start_clone_job``.

    ``is_general`` (v3.7 §28) marks a bucket project that gets no Project Lead.
    """
    project = Project(name=name, goal=goal, status=status, is_general=bool(is_general))
    session.add(project)
    session.flush()
    workspace = config.get_settings().resolved_workspace_root() / f"project-{project.id}"
    workspace.mkdir(parents=True, exist_ok=True)
    project.workspace_path = str(workspace)
    if str(repo_url or "").strip():
        project.repo_url = str(repo_url).strip()
        project.repo_branch = str(repo_branch or "").strip()
        project.repo_path = str(default_repo_path(int(project.id), project.repo_url))
    session.flush()
    return project_dict(project)


def get_project(session: Session, project_id: int) -> dict[str, Any] | None:
    project = session.get(Project, project_id)
    return project_dict(project) if project else None


def list_projects(session: Session) -> list[dict[str, Any]]:
    return [project_dict(p) for p in session.scalars(select(Project).order_by(Project.id))]


def project_workspace_path(session: Session, project_id: int) -> str:
    """Just the ``workspace_path`` column (v4.1 §33.2: the file tools read it per call)."""
    value = session.scalar(select(Project.workspace_path).where(Project.id == int(project_id)))
    return str(value or "")


def update_project(session: Session, project_id: int, **fields: Any) -> dict[str, Any] | None:
    project = session.get(Project, project_id)
    if project is None:
        return None
    was = project.status
    for key, value in fields.items():
        if value is not None and hasattr(project, key):
            setattr(project, key, value)
    session.flush()
    if project.status == "done" and was != "done":
        # v3 §8: the one choke point every "the project is finished" path goes through —
        # the Administrator's tool, the API and the UI all land here.
        from .runtime.notify import notify_soon

        notify_soon(
            f"Project completed: {project.name}",
            project.goal or "",
            "info",
            {"type": "project", "id": int(project.id)},
        )
    return project_dict(project)


def set_project_general(session: Session, project_id: int, general: bool) -> dict[str, Any] | None:
    """Mark (or unmark) a project as general (v3.7 §28).

    Its own setter because :func:`update_project` skips ``None`` and would need a
    special case for ``False`` to be legible.
    """
    project = session.get(Project, project_id)
    if project is None:
        return None
    project.is_general = bool(general)
    session.flush()
    return project_dict(project)


def delete_project(session: Session, project_id: int) -> dict[str, Any] | None:
    """Delete a project and everything that hangs off it.

    Returns ``{"agent_ids", "cron_ids", "task_ids", "workflow_ids"}`` (see
    :func:`delete_agent`) so the caller can unregister cron jobs and workflow schedules
    and cancel queued tasks; ``None`` when unknown.
    """
    project = session.get(Project, project_id)
    if project is None:
        return None
    agent_ids: list[int] = []
    cron_ids: list[int] = []
    task_ids: list[int] = []
    workflow_ids: list[int] = []
    for agent in list(session.scalars(select(Agent).where(Agent.project_id == project_id))):
        removed = _purge_agent(session, int(agent.id))
        agent_ids.append(int(agent.id))
        cron_ids += removed["cron_ids"]
        task_ids += removed["task_ids"]
        session.delete(agent)
    for plan in session.scalars(select(Plan).where(Plan.project_id == project_id)):
        session.delete(plan)
    for task in session.scalars(select(Task).where(Task.project_id == project_id)):
        if task.status in ("queued", "running", "blocked"):
            task_ids.append(int(task.id))
        session.delete(task)
    for trace in session.scalars(select(Trace).where(Trace.project_id == project_id)):
        session.delete(trace)
    for row in session.scalars(select(Usage).where(Usage.project_id == project_id)):
        session.delete(row)
    for approval in session.scalars(select(Approval).where(Approval.project_id == project_id)):
        session.delete(approval)
    for message in session.scalars(select(Message).where(Message.project_id == project_id)):
        session.delete(message)
    for memory in session.scalars(select(Memory).where(Memory.scope == f"project:{project_id}")):
        session.delete(memory)
    # v3.7 §29: the history rows go with the project (the git directory under
    # ``<data_dir>/history`` is removed by ``runtime.checkpoints.forget``).
    for row in session.scalars(select(Checkpoint).where(Checkpoint.project_id == project_id)):
        session.delete(row)
    # v4.0 §32: the deployment rows go with the project (nothing on Vercel is touched).
    for row in session.scalars(select(Deployment).where(Deployment.project_id == project_id)):
        session.delete(row)
    # v3.6 §27: the workflows and their runs go too, and their ids come back so the
    # caller can drop the ``wf-<id>`` scheduler jobs.
    workflow_ids += [
        int(row)
        for row in session.scalars(select(Workflow.id).where(Workflow.project_id == project_id))
    ]
    if workflow_ids:
        session.execute(sql_delete(WorkflowRun).where(WorkflowRun.workflow_id.in_(workflow_ids)))
        session.execute(sql_delete(Workflow).where(Workflow.id.in_(workflow_ids)))
    session.delete(project)
    session.flush()
    return {
        "agent_ids": agent_ids,
        "cron_ids": cron_ids,
        "task_ids": task_ids,
        "workflow_ids": workflow_ids,
    }


def create_plan(
    session: Session, project_id: int, markdown: str = "", json_data: dict[str, Any] | None = None
) -> dict[str, Any]:
    latest = session.scalar(select(func.max(Plan.version)).where(Plan.project_id == project_id))
    plan = Plan(
        project_id=project_id,
        version=int(latest or 0) + 1,
        markdown=markdown,
        json_text=json.dumps(json_data or {}, default=str),
    )
    session.add(plan)
    session.flush()
    return plan_dict(plan)


def list_plans(session: Session, project_id: int) -> list[dict[str, Any]]:
    stmt = select(Plan).where(Plan.project_id == project_id).order_by(Plan.version.desc())
    return [plan_dict(p) for p in session.scalars(stmt)]


def current_plan(session: Session, project_id: int) -> dict[str, Any] | None:
    stmt = select(Plan).where(Plan.project_id == project_id).order_by(Plan.version.desc()).limit(1)
    plan = session.scalars(stmt).first()
    return plan_dict(plan) if plan else None


# --------------------------------------------------------------------------- #
# Tasks
# --------------------------------------------------------------------------- #


def create_task(
    session: Session,
    agent_id: int,
    title: str,
    instructions: str = "",
    project_id: int | None = None,
    *, depends_on: list[int] | None = None, parent_task_id: int | None = None,
    priority: int = 0, on_failure: str = "fail", budget_usd: float | None = None,
    budget_tokens: int | None = None,
    sender_agent_id: int | None = None,
    origin: str = "system",
    origin_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    recipient = session.get(Agent, agent_id)
    sender = session.get(Agent, sender_agent_id) if sender_agent_id is not None else None
    if sender_agent_id is not None and sender is None:
        raise ValueError("Task sender does not exist.")
    if origin not in {"user", "system", "agent"} or (origin == "agent" and sender is None):
        raise ValueError("Invalid task origin.")
    route = {"origin": "agent" if sender else origin,
             "sender_agent_id": sender.id if sender else None,
             "sender_name": sender.name if sender else ("You" if origin == "user" else "Automation"),
             "recipient_agent_id": agent_id,
             "recipient_name": recipient.name if recipient else f"Agent {agent_id}"}
    if project_id is None:
        agent = session.get(Agent, agent_id)
        project_id = agent.project_id if agent else None
    from .runtime import graph, journal
    graph.validate(session, None, project_id, depends_on or [], parent_task_id)
    if on_failure not in {"fail", "continue"} or not isinstance(priority, int) or not -100 <= priority <= 100:
        raise ValueError("Invalid task scheduling policy")
    agent = session.get(Agent, agent_id)
    if agent is None or agent.project_id != project_id:
        raise ValueError("Task agent must belong to the project")
    settings = config.get_settings()
    if budget_usd is None:
        budget_usd = agent.per_task_budget_usd if agent.per_task_budget_usd is not None else settings.default_task_budget_usd
    if budget_tokens is None:
        budget_tokens = agent.per_task_budget_tokens if agent.per_task_budget_tokens is not None else settings.default_task_budget_tokens
    if origin_snapshot is not None:
        route = dict(origin_snapshot)
    task = Task(
        agent_id=agent_id,
        project_id=project_id,
        title=title,
        instructions=instructions,
        origin_json=json.dumps(route),
        status="queued",
        depends_on_json=json.dumps(depends_on or []), parent_task_id=parent_task_id,
        priority=priority, on_failure=on_failure,
        budget_usd=graph.budget_value(budget_usd), budget_tokens=graph.budget_value(budget_tokens, tokens=True),
    )
    session.add(task)
    session.flush()
    return journal.task_changed(session, task)


def get_task(session: Session, task_id: int) -> dict[str, Any] | None:
    task = session.get(Task, task_id)
    return task_dict(task) if task else None


def update_task(
    session: Session,
    task_id: int,
    status: str | None = None,
    result: str | None = None,
    finished: bool = False,
) -> dict[str, Any] | None:
    task = session.get(Task, task_id)
    if task is None:
        return None
    if task.status in {"done", "failed", "cancelled"} and status in {"queued", "running", "blocked"}:
        return task_dict(task)
    if status is not None:
        task.status = status
    if result is not None:
        task.result = result
    if finished:
        task.finished_at = utcnow()
    session.flush()
    from .runtime import journal
    return journal.task_changed(session, task)


def list_tasks(
    session: Session, agent_id: int | None = None, project_id: int | None = None, limit: int = 200
) -> list[dict[str, Any]]:
    stmt = select(Task).order_by(Task.id.desc()).limit(limit)
    if agent_id is not None:
        stmt = stmt.where(Task.agent_id == agent_id)
    if project_id is not None:
        stmt = stmt.where(Task.project_id == project_id)
    return [task_dict(t) for t in session.scalars(stmt)]


def tasks_summary(session: Session, project_id: int) -> dict[str, int]:
    rows = session.execute(
        select(Task.status, func.count(Task.id)).where(Task.project_id == project_id).group_by(Task.status)
    ).all()
    summary = {"queued": 0, "running": 0, "blocked": 0, "done": 0, "failed": 0}
    for status, count in rows:
        summary[str(status)] = int(count)
    summary["total"] = sum(count for _, count in rows)
    return summary


# --------------------------------------------------------------------------- #
# Traces (per-agent transcript)
# --------------------------------------------------------------------------- #


def add_trace(
    session: Session,
    *,
    agent_id: int,
    kind: str,
    content: str,
    task_id: int | None = None,
    project_id: int | None = None,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    trace = Trace(
        agent_id=agent_id,
        task_id=task_id,
        project_id=project_id,
        kind=kind,
        content=content or "",
        meta_json=json.dumps(meta or {}, default=str),
    )
    session.add(trace)
    session.flush()
    return trace_dict(trace)


def latest_user_prompt(session: Session, agent_id: int | None = None, project_id: int | None = None):
    """Latest human input, including prompts outside the loaded transcript window."""
    if agent_id is None and project_id is None:
        row = session.scalar(select(Message).where(
            Message.role == 'user', Message.project_id.is_(None), Message.channel != 'internal',
            Message.from_agent_id.is_(None),
        ).order_by(Message.id.desc()).limit(1))
        return {'message': message_dict(row)} if row else None
    source = func.coalesce(func.json_extract(Trace.meta_json, '$.route.origin'),
                           func.json_extract(Task.origin_json, '$.origin'))
    stmt = select(Trace).outerjoin(Task, Trace.task_id == Task.id).where(Trace.kind == 'user', source == 'user')
    if agent_id is not None:
        stmt = stmt.where(Trace.agent_id == agent_id)
    if project_id is not None:
        stmt = stmt.where(Trace.project_id == project_id)
    row = session.scalar(stmt.order_by(Trace.id.desc()).limit(1))
    return {'trace': trace_dict(row)} if row else None


def list_traces(
    session: Session,
    agent_id: int | None = None,
    task_id: int | None = None,
    limit: int = 300,
    before_id: int | None = None,
) -> list[dict[str, Any]]:
    stmt = select(Trace).order_by(Trace.id.desc()).limit(limit)
    if agent_id is not None:
        stmt = stmt.where(Trace.agent_id == agent_id)
    if task_id is not None:
        stmt = stmt.where(Trace.task_id == task_id)
    if before_id is not None:
        stmt = stmt.where(Trace.id < before_id)
    rows = list(session.scalars(stmt))
    return [trace_dict(t) for t in reversed(rows)]


def list_project_traces(
    session: Session,
    project_id: int,
    limit: int = 400,
    before_id: int | None = None,
    kinds: list[str] | None = None,
) -> list[dict[str, Any]]:
    """One transcript for a whole project: every agent's rows, oldest first.

    ``kinds`` narrows to e.g. the conversational rows (``task_start``, ``user``,
    ``assistant``, ``final``, ``error``) so the project view can show what each
    agent is doing without the tool-by-tool stream.
    """
    stmt = select(Trace).where(Trace.project_id == project_id).order_by(Trace.id.desc()).limit(limit)
    if kinds:
        stmt = stmt.where(Trace.kind.in_(list(kinds)))
    if before_id is not None:
        stmt = stmt.where(Trace.id < before_id)
    rows = list(session.scalars(stmt))
    return [trace_dict(t) for t in reversed(rows)]


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #


def add_message(
    session: Session,
    *,
    content: str,
    role: str = "user",
    channel: str = "chat",
    project_id: int | None = None,
    from_agent_id: int | None = None,
    to_agent_id: int | None = None,
) -> dict[str, Any]:
    message = Message(
        content=content,
        role=role,
        channel=channel,
        project_id=project_id,
        from_agent_id=from_agent_id,
        to_agent_id=to_agent_id,
    )
    session.add(message)
    session.flush()
    return message_dict(message)


def list_messages(
    session: Session,
    project_id: int | None = None,
    agent_id: int | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    stmt = select(Message).order_by(Message.id.desc()).limit(limit)
    if project_id is not None:
        stmt = stmt.where(Message.project_id == project_id)
    if agent_id is not None:
        stmt = stmt.where((Message.from_agent_id == agent_id) | (Message.to_agent_id == agent_id))
    rows = list(session.scalars(stmt))
    return [message_dict(m) for m in reversed(rows)]


# --------------------------------------------------------------------------- #
# Cron
# --------------------------------------------------------------------------- #


def create_cron(
    session: Session,
    agent_id: int,
    cron_expr: str,
    instructions: str,
    human_freq: str,
    next_run_at: datetime | None = None,
    enabled: bool = True,
    approved: bool = True,
) -> dict[str, Any]:
    """Create a cron row.

    v3.6 §27.3: ``schedule_cron`` passes ``enabled=False, approved=False`` so an
    Administrator-proposed schedule sits inert until the user approves it; everything the
    user creates keeps the defaults.
    """
    job = CronJob(
        agent_id=agent_id,
        cron_expr=cron_expr,
        instructions=instructions,
        human_freq=human_freq,
        enabled=enabled,
        approved=approved,
        next_run_at=next_run_at,
    )
    session.add(job)
    session.flush()
    return cron_dict(job)


def get_cron(session: Session, cron_id: int) -> dict[str, Any] | None:
    job = session.get(CronJob, cron_id)
    return cron_dict(job) if job else None


def list_cron(session: Session, agent_id: int | None = None, enabled_only: bool = False) -> list[dict[str, Any]]:
    stmt = select(CronJob).order_by(CronJob.id)
    if agent_id is not None:
        stmt = stmt.where(CronJob.agent_id == agent_id)
    if enabled_only:
        stmt = stmt.where(CronJob.enabled.is_(True))
    return [cron_dict(j) for j in session.scalars(stmt)]


def update_cron(session: Session, cron_id: int, **fields: Any) -> dict[str, Any] | None:
    job = session.get(CronJob, cron_id)
    if job is None:
        return None
    for key, value in fields.items():
        if value is not None and hasattr(job, key):
            setattr(job, key, value)
    session.flush()
    return cron_dict(job)


def mark_cron_run(session: Session, cron_id: int, next_run_at: datetime | None) -> dict[str, Any] | None:
    job = session.get(CronJob, cron_id)
    if job is None:
        return None
    job.last_run_at = utcnow()
    job.next_run_at = next_run_at
    session.flush()
    return cron_dict(job)


def delete_cron(session: Session, cron_id: int) -> int | None:
    """Delete a cron job; returns the owning agent id (for the broadcast) or None."""
    job = session.get(CronJob, cron_id)
    if job is None:
        return None
    agent_id = job.agent_id
    session.delete(job)
    return agent_id


# --------------------------------------------------------------------------- #
# Workflows (v3.6 §27)
# --------------------------------------------------------------------------- #

#: What a graph column holds when nothing has been drawn yet.
EMPTY_GRAPH: dict[str, Any] = {"nodes": [], "edges": []}

#: The trigger every workflow starts with.
MANUAL_TRIGGER: dict[str, Any] = {"type": "manual"}


def create_workflow(
    session: Session,
    project_id: int,
    name: str,
    description: str = "",
    trigger: dict[str, Any] | None = None,
    graph: dict[str, Any] | None = None,
    status: str = "active",
    created_by: str = "user",
    schedule_approved: bool = False,
) -> dict[str, Any]:
    workflow = Workflow(
        project_id=project_id,
        name=name,
        description=description or "",
        trigger_json=json.dumps(trigger or MANUAL_TRIGGER, default=str),
        graph_json=json.dumps(graph or EMPTY_GRAPH, default=str),
        status=status,
        version=1,
        created_by=created_by,
        schedule_approved=bool(schedule_approved),
    )
    session.add(workflow)
    session.flush()
    return workflow_dict(workflow, None, 0)


def get_workflow(session: Session, workflow_id: int) -> dict[str, Any] | None:
    workflow = session.get(Workflow, workflow_id)
    return workflow_dict(workflow, None, 0) if workflow else None


def list_workflows(session: Session, project_id: int | None = None) -> list[dict[str, Any]]:
    stmt = select(Workflow).order_by(Workflow.id)
    if project_id is not None:
        stmt = stmt.where(Workflow.project_id == project_id)
    return [_workflow_detail(session, w) for w in session.scalars(stmt)]


def workflow_detail(session: Session, workflow_id: int) -> dict[str, Any] | None:
    """``WorkflowDict`` with ``last_run`` and ``runs_count`` filled in."""
    workflow = session.get(Workflow, workflow_id)
    return _workflow_detail(session, workflow) if workflow else None


def _workflow_detail(session: Session, workflow: Workflow) -> dict[str, Any]:
    runs = list(
        session.scalars(
            select(WorkflowRun)
            .where(WorkflowRun.workflow_id == workflow.id)
            .order_by(WorkflowRun.id.desc())
            .limit(1)
        )
    )
    total = session.scalar(
        select(func.count(WorkflowRun.id)).where(WorkflowRun.workflow_id == workflow.id)
    )
    last = workflow_run_dict(runs[0]) if runs else None
    return workflow_dict(workflow, last, int(total or 0))


#: Fields :func:`update_workflow` writes straight through.
_WORKFLOW_FIELDS = ("name", "description", "status", "created_by")


def update_workflow(
    session: Session,
    workflow_id: int,
    bump_version: bool = False,
    **fields: Any,
) -> dict[str, Any] | None:
    """Update a workflow. ``trigger``/``graph`` are dicts; ``bump_version`` adds one."""
    workflow = session.get(Workflow, workflow_id)
    if workflow is None:
        return None
    for key in _WORKFLOW_FIELDS:
        value = fields.get(key)
        if value is not None:
            setattr(workflow, key, value)
    if fields.get("trigger") is not None:
        workflow.trigger_json = json.dumps(fields["trigger"], default=str)
    if fields.get("graph") is not None:
        workflow.graph_json = json.dumps(fields["graph"], default=str)
    if fields.get("schedule_approved") is not None:
        workflow.schedule_approved = bool(fields["schedule_approved"])
    if fields.get("last_run_at") is not None:
        workflow.last_run_at = fields["last_run_at"]
    if bump_version:
        workflow.version = int(workflow.version or 1) + 1
    workflow.updated_at = utcnow()
    session.flush()
    return _workflow_detail(session, workflow)


def mark_workflow_run(session: Session, workflow_id: int) -> dict[str, Any] | None:
    """Stamp ``last_run_at`` — the list shows "last run" from it."""
    workflow = session.get(Workflow, workflow_id)
    if workflow is None:
        return None
    workflow.last_run_at = utcnow()
    session.flush()
    return _workflow_detail(session, workflow)


def delete_workflow(session: Session, workflow_id: int) -> dict[str, Any] | None:
    """Delete a workflow and its runs; returns ``{id, project_id}`` or ``None``.

    The runs go first, as one statement: SQLite's ``ON DELETE CASCADE`` would take them
    anyway, and issuing it here means the order is ours rather than the unit of work's.
    """
    workflow = session.get(Workflow, workflow_id)
    if workflow is None:
        return None
    payload = {"id": int(workflow.id), "project_id": workflow.project_id}
    session.execute(sql_delete(WorkflowRun).where(WorkflowRun.workflow_id == workflow_id))
    session.delete(workflow)
    session.flush()
    return payload


def workflow_summaries(session: Session, project_id: int) -> list[dict[str, Any]]:
    """``/api/state`` project summaries: ``[{id, name, status, trigger_type, …}]``."""
    out: list[dict[str, Any]] = []
    for workflow in session.scalars(
        select(Workflow).where(Workflow.project_id == project_id).order_by(Workflow.id)
    ):
        detail = _workflow_detail(session, workflow)
        last = detail.get("last_run") or {}
        out.append(
            {
                "id": detail["id"],
                "name": detail["name"],
                "status": detail["status"],
                "trigger_type": str((detail["trigger"] or {}).get("type") or "manual"),
                "schedule_approved": detail["schedule_approved"],
                "last_run_status": last.get("status"),
            }
        )
    return out


# -- runs -------------------------------------------------------------------- #


def create_workflow_run(
    session: Session,
    workflow_id: int,
    trigger: str = "manual",
    state: dict[str, Any] | None = None,
    status: str = "queued",
) -> dict[str, Any] | None:
    workflow = session.get(Workflow, workflow_id)
    if workflow is None:
        return None
    run = WorkflowRun(
        workflow_id=workflow_id,
        project_id=workflow.project_id,
        status=status,
        trigger=trigger or "manual",
        state_json=json.dumps(state or {}, default=str),
    )
    session.add(run)
    session.flush()
    return workflow_run_dict(run)


def get_workflow_run(session: Session, run_id: int) -> dict[str, Any] | None:
    run = session.get(WorkflowRun, run_id)
    return workflow_run_dict(run) if run else None


def list_workflow_runs(session: Session, workflow_id: int, limit: int = 20) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(WorkflowRun)
        .where(WorkflowRun.workflow_id == workflow_id)
        .order_by(WorkflowRun.id.desc())
        .limit(max(1, min(int(limit or 20), 200)))
    )
    return [workflow_run_dict(r) for r in rows]


def update_workflow_run(
    session: Session,
    run_id: int,
    status: str | None = None,
    state: dict[str, Any] | None = None,
    error: str | None = None,
    finished: bool = False,
) -> dict[str, Any] | None:
    run = session.get(WorkflowRun, run_id)
    if run is None:
        return None
    if status is not None:
        run.status = status
    if state is not None:
        run.state_json = json.dumps(state, default=str)
    if error is not None:
        run.error = error
    if finished and run.finished_at is None:
        run.finished_at = utcnow()
    session.flush()
    return workflow_run_dict(run)


def active_workflow_runs(session: Session) -> list[dict[str, Any]]:
    """Runs that were still in flight — used to settle them after a restart."""
    rows = session.scalars(
        select(WorkflowRun)
        .where(WorkflowRun.status.in_(("queued", "running", "waiting")))
        .order_by(WorkflowRun.id)
    )
    return [workflow_run_dict(r) for r in rows]


# --------------------------------------------------------------------------- #
# Usage / cost (Stream A)
# --------------------------------------------------------------------------- #

WINDOWS: dict[str, timedelta | None] = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
    "all": None,
}


def window_start(window: str = "24h") -> datetime | None:
    """Cut-off timestamp for a window name; ``None`` means "no limit"."""
    delta = WINDOWS.get((window or "24h").lower(), WINDOWS["24h"])
    return None if delta is None else utcnow() - delta


def add_usage(
    session: Session,
    *,
    agent_id: int,
    provider: str,
    model: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cached_tokens: int = 0,
    cost_usd: float | None = None,
    project_id: int | None = None,
    task_id: int | None = None,
    account: str = "default",
    tier: str = "", budget_remaining: float | None = None,
) -> dict[str, Any]:
    row = Usage(
        agent_id=agent_id,
        project_id=project_id,
        task_id=task_id,
        provider=provider,
        model=model,
        account=(account or "default").strip().lower() or "default",
        input_tokens=int(input_tokens or 0),
        output_tokens=int(output_tokens or 0),
        cached_tokens=int(cached_tokens or 0),
        cost_usd=cost_usd, tier=tier, budget_remaining=budget_remaining,
    )
    session.add(row)
    session.flush()
    return usage_dict(row)


def list_usage(
    session: Session,
    window: str = "24h",
    agent_id: int | None = None,
    project_id: int | None = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    stmt = select(Usage).order_by(Usage.id.desc()).limit(limit)
    start = window_start(window)
    if start is not None:
        stmt = stmt.where(Usage.created_at >= start)
    if agent_id is not None:
        stmt = stmt.where(Usage.agent_id == agent_id)
    if project_id is not None:
        stmt = stmt.where(Usage.project_id == project_id)
    return [usage_dict(row) for row in session.scalars(stmt)]


_TOTAL_COLUMNS = (
    func.coalesce(func.sum(Usage.input_tokens), 0),
    func.coalesce(func.sum(Usage.output_tokens), 0),
    func.coalesce(func.sum(Usage.cost_usd), 0.0),
    func.count(Usage.id),
)


def _totals_row(row: Any) -> dict[str, Any]:
    return {
        "input": int(row[0] or 0),
        "output": int(row[1] or 0),
        "cost_usd": round(float(row[2] or 0.0), 6),
        "calls": int(row[3] or 0),
    }


def _usage_filter(stmt: Any, start: datetime | None, agent_id: int | None, project_id: int | None) -> Any:
    if start is not None:
        stmt = stmt.where(Usage.created_at >= start)
    if agent_id is not None:
        stmt = stmt.where(Usage.agent_id == agent_id)
    if project_id is not None:
        stmt = stmt.where(Usage.project_id == project_id)
    return stmt


def usage_totals(
    session: Session,
    window: str = "24h",
    agent_id: int | None = None,
    project_id: int | None = None,
) -> dict[str, Any]:
    stmt = _usage_filter(select(*_TOTAL_COLUMNS), window_start(window), agent_id, project_id)
    return _totals_row(session.execute(stmt).one())


def usage_summary(
    session: Session,
    window: str = "24h",
    agent_id: int | None = None,
    project_id: int | None = None,
) -> dict[str, Any]:
    """Totals plus breakdowns by project, agent, model and provider account (v3.3 §24)."""
    start = window_start(window)
    project_names = {p.id: p.name for p in session.scalars(select(Project))}
    agents = {a.id: a for a in session.scalars(select(Agent))}

    by_project: list[dict[str, Any]] = []
    stmt = _usage_filter(select(Usage.project_id, *_TOTAL_COLUMNS), start, agent_id, project_id).group_by(
        Usage.project_id
    )
    for row in session.execute(stmt).all():
        by_project.append(
            {
                "project_id": row[0],
                "name": project_names.get(row[0], "No project"),
                **_totals_row(row[1:]),
            }
        )

    by_agent: list[dict[str, Any]] = []
    stmt = _usage_filter(select(Usage.agent_id, *_TOTAL_COLUMNS), start, agent_id, project_id).group_by(
        Usage.agent_id
    )
    for row in session.execute(stmt).all():
        agent = agents.get(row[0])
        by_agent.append(
            {
                "agent_id": row[0],
                "name": agent.name if agent else f"agent {row[0]}",
                "project_id": agent.project_id if agent else None,
                **_totals_row(row[1:]),
            }
        )

    by_model: list[dict[str, Any]] = []
    stmt = _usage_filter(
        select(Usage.provider, Usage.model, Usage.account, *_TOTAL_COLUMNS), start, agent_id, project_id
    ).group_by(Usage.provider, Usage.model, Usage.account)
    for row in session.execute(stmt).all():
        account = row[2] or "default"
        by_model.append(
            {
                "provider": row[0],
                "model": row[1],
                # v3.3 §24: the same model can be billed to more than one subscription.
                "account": account,
                "name": _model_spec(row[0], account, row[1]),
                **_totals_row(row[3:]),
            }
        )

    by_account: list[dict[str, Any]] = []
    stmt = _usage_filter(
        select(Usage.provider, Usage.account, *_TOTAL_COLUMNS), start, agent_id, project_id
    ).group_by(Usage.provider, Usage.account)
    for row in session.execute(stmt).all():
        account = row[1] or "default"
        by_account.append(
            {
                "provider": row[0],
                "account": account,
                "label": _account_label(row[0], account),
                **_totals_row(row[2:]),
            }
        )

    for bucket in (by_project, by_agent, by_model, by_account):
        bucket.sort(key=lambda item: (item["cost_usd"], item["input"] + item["output"]), reverse=True)

    return {
        "window": (window or "24h").lower(),
        "total": usage_totals(session, window, agent_id, project_id),
        "by_project": by_project,
        "by_agent": by_agent,
        "by_model": by_model,
        "by_account": by_account,
    }


def _model_spec(provider: str, account: str, model: str) -> str:
    """``provider:model``, or ``provider@account:model`` for an extra subscription."""
    account_id = (account or "default").strip().lower()
    return f"{provider}:{model}" if account_id == "default" else f"{provider}@{account_id}:{model}"


def _account_label(provider: str, account: str) -> str:
    """The label the user gave this subscription in Settings ("Default" for the legacy key)."""
    account_id = (account or "default").strip().lower()
    if account_id == "default":
        return "Default"
    entry = config.get_settings().account(provider, account_id)
    return (entry.label if entry and entry.label else account_id) or account_id


def usage_by_agent(session: Session, window: str = "24h") -> dict[int, dict[str, Any]]:
    """``agent_id -> {input, output, cost_usd, calls}`` for the agent payloads."""
    stmt = _usage_filter(select(Usage.agent_id, *_TOTAL_COLUMNS), window_start(window), None, None).group_by(
        Usage.agent_id
    )
    return {int(row[0]): _totals_row(row[1:]) for row in session.execute(stmt).all()}


# --------------------------------------------------------------------------- #
# Channel bindings (Stream B consumes these)
# --------------------------------------------------------------------------- #


def list_bindings(
    session: Session, agent_id: int | None = None, channel_id: str | None = None
) -> list[dict[str, Any]]:
    stmt = select(ChannelBinding).order_by(ChannelBinding.id)
    if agent_id is not None:
        stmt = stmt.where(ChannelBinding.agent_id == agent_id)
    if channel_id is not None:
        stmt = stmt.where(ChannelBinding.channel_id == channel_id)
    return [binding_dict(b) for b in session.scalars(stmt)]


def get_binding(session: Session, channel_id: str, thread_key: str) -> dict[str, Any] | None:
    binding = session.scalars(
        select(ChannelBinding)
        .where(ChannelBinding.channel_id == channel_id, ChannelBinding.thread_key == str(thread_key))
        .limit(1)
    ).first()
    return binding_dict(binding) if binding else None


def get_binding_by_id(session: Session, binding_id: int) -> dict[str, Any] | None:
    binding = session.get(ChannelBinding, binding_id)
    return binding_dict(binding) if binding else None


def upsert_binding(session: Session, channel_id: str, thread_key: str, agent_id: int) -> dict[str, Any]:
    """Create or repoint the binding for ``(channel_id, thread_key)``."""
    existing = session.scalars(
        select(ChannelBinding)
        .where(ChannelBinding.channel_id == channel_id, ChannelBinding.thread_key == str(thread_key))
        .limit(1)
    ).first()
    if existing is not None:
        existing.agent_id = agent_id
        session.flush()
        return binding_dict(existing)
    binding = ChannelBinding(channel_id=channel_id, thread_key=str(thread_key), agent_id=agent_id)
    session.add(binding)
    session.flush()
    return binding_dict(binding)


def delete_binding(
    session: Session,
    binding_id: int | None = None,
    channel_id: str | None = None,
    thread_key: str | None = None,
) -> dict[str, Any] | None:
    """Delete by id, or by ``(channel_id, thread_key)``; returns the deleted row."""
    binding = None
    if binding_id is not None:
        binding = session.get(ChannelBinding, binding_id)
    elif channel_id is not None and thread_key is not None:
        binding = session.scalars(
            select(ChannelBinding)
            .where(ChannelBinding.channel_id == channel_id, ChannelBinding.thread_key == str(thread_key))
            .limit(1)
        ).first()
    if binding is None:
        return None
    payload = binding_dict(binding)
    session.delete(binding)
    return payload


# --------------------------------------------------------------------------- #
# Approvals (Stream B consumes these)
# --------------------------------------------------------------------------- #


def create_approval(
    session: Session,
    *,
    agent_id: int,
    tool: str,
    arguments: dict[str, Any] | None = None,
    reason: str = "",
    project_id: int | None = None,
    task_id: int | None = None,
) -> dict[str, Any]:
    approval = Approval(
        agent_id=agent_id,
        project_id=project_id,
        task_id=task_id,
        tool=tool,
        arguments_json=json.dumps(arguments or {}, default=str),
        reason=reason,
        status="pending",
    )
    session.add(approval)
    session.flush()
    return approval_dict(approval)


def get_approval(session: Session, approval_id: int) -> dict[str, Any] | None:
    approval = session.get(Approval, approval_id)
    return approval_dict(approval) if approval else None


def set_approval_status(
    session: Session,
    approval_id: int,
    status: str,
    decided_via: str = "",
    note: str = "",
) -> dict[str, Any] | None:
    """Claim a pending approval once, inside the serialized write transaction.

    A None result means missing or already decided; callers must not execute
    decision side effects unless they won this transition.
    """
    if status not in {"approved", "denied", "expired"}:
        raise ValueError("Invalid approval decision.")
    approval = session.get(Approval, approval_id)
    if approval is None or approval.status != "pending":
        return None
    approval.status = status
    approval.decided_via = decided_via or approval.decided_via
    if note:
        approval.note = note
    if status != "pending":
        approval.decided_at = utcnow()
    session.flush()
    return approval_dict(approval)


def list_approvals(
    session: Session,
    status: str | None = None,
    agent_id: int | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    stmt = select(Approval).order_by(Approval.id.desc()).limit(limit)
    if status:
        stmt = stmt.where(Approval.status == status)
    if agent_id is not None:
        stmt = stmt.where(Approval.agent_id == agent_id)
    rows = [approval_dict(a) for a in session.scalars(stmt)]
    agent_names = {a.id: a.name for a in session.scalars(select(Agent))}
    for row in rows:
        row["agent_name"] = agent_names.get(row["agent_id"], "")
    return rows


def expire_stale_approvals(session: Session, older_than_seconds: int) -> list[dict[str, Any]]:
    """Mark pending approvals older than the timeout as expired."""
    cutoff = utcnow() - timedelta(seconds=max(1, int(older_than_seconds)))
    stale = session.scalars(
        select(Approval).where(Approval.status == "pending", Approval.created_at < cutoff)
    ).all()
    out: list[dict[str, Any]] = []
    for approval in stale:
        approval.status = "expired"
        approval.decided_at = utcnow()
        approval.decided_via = approval.decided_via or "timeout"
        out.append(approval_dict(approval))
    session.flush()
    return out


# --------------------------------------------------------------------------- #
# Skills (v2.1)
# --------------------------------------------------------------------------- #


def list_skills(session: Session, enabled_only: bool = False) -> list[dict[str, Any]]:
    stmt = select(Skill).order_by(Skill.name, Skill.slug)
    if enabled_only:
        stmt = stmt.where(Skill.enabled.is_(True))
    return [skill_dict(s) for s in session.scalars(stmt)]


def _skill_row(session: Session, ident: str | int) -> Skill | None:
    """Look a skill up by slug (case-insensitive), by name, or by numeric id."""
    if isinstance(ident, int):
        return session.get(Skill, ident)
    text = str(ident or "").strip()
    if not text:
        return None
    if text.isdigit():
        row = session.get(Skill, int(text))
        if row is not None:
            return row
    lowered = text.lower()
    row = session.scalars(select(Skill).where(func.lower(Skill.slug) == lowered).limit(1)).first()
    if row is not None:
        return row
    return session.scalars(select(Skill).where(func.lower(Skill.name) == lowered).limit(1)).first()


def get_skill(session: Session, ident: str | int) -> dict[str, Any] | None:
    row = _skill_row(session, ident)
    return skill_dict(row) if row else None


def upsert_skill(
    session: Session,
    *,
    slug: str,
    name: str | None = None,
    description: str | None = None,
    body: str | None = None,
    tags: list[str] | None = None,
    version: str | None = None,
    source: str | None = None,
    source_url: str | None = None,
    path: str | None = None,
    enabled: bool | None = None,
    scope: str | None = None,
) -> dict[str, Any]:
    """Create the skill if the slug is new, otherwise update the fields given."""
    slug = str(slug or "").strip().lower()
    existing = session.scalars(select(Skill).where(Skill.slug == slug).limit(1)).first()
    created = existing is None
    row = existing or Skill(slug=slug)
    if created:
        row.name = slug
        row.source = "local"
        session.add(row)
    if name is not None:
        row.name = name
    if description is not None:
        row.description = description
    if body is not None:
        row.body = body
    if tags is not None:
        row.tags_json = json.dumps([str(t) for t in tags])
    if version is not None:
        row.version = str(version)
    if source is not None:
        row.source = source
    if source_url is not None:
        row.source_url = source_url
    if path is not None:
        row.path = str(path)
    if enabled is not None:
        row.enabled = bool(enabled)
    if scope is not None:
        row.scope = scope if scope in ("all", "assigned") else "assigned"
    row.updated_at = utcnow()
    session.flush()
    return skill_dict(row)


def delete_skill(session: Session, ident: str | int) -> dict[str, Any] | None:
    """Delete a skill row and detach it from every agent; returns the deleted row."""
    row = _skill_row(session, ident)
    if row is None:
        return None
    payload = skill_dict(row)
    session.delete(row)
    session.flush()
    for agent in session.scalars(select(Agent)):
        slugs = json_list(agent.skills_json)
        if payload["slug"] in slugs:
            agent.skills_json = json.dumps([s for s in slugs if s != payload["slug"]])
    session.flush()
    return payload


def resolve_skill_slugs(session: Session, values: Any) -> list[str]:
    """Map slugs/names to known slugs, dropping unknown entries and duplicates."""
    if not isinstance(values, (list, tuple, set)):
        return []
    out: list[str] = []
    for value in values:
        row = _skill_row(session, str(value))
        if row is not None and row.slug not in out:
            out.append(row.slug)
    return out


def set_agent_skills(session: Session, agent_id: int, slugs: Any) -> dict[str, Any] | None:
    agent = session.get(Agent, agent_id)
    if agent is None:
        return None
    agent.skills_json = json.dumps(resolve_skill_slugs(session, slugs))
    session.flush()
    return agent_dict(agent)


def skills_for_agent(session: Session, agent: dict[str, Any] | int) -> list[dict[str, Any]]:
    """Full records for an agent's effective skills (attached ∪ enabled scope ``all``)."""
    if isinstance(agent, int):
        row = session.get(Agent, agent)
        attached = json_list(row.skills_json) if row else []
    else:
        attached = [str(s) for s in (agent.get("skills") or [])]
    wanted = {s.lower() for s in attached}
    stmt = select(Skill).where(Skill.enabled.is_(True)).order_by(Skill.name, Skill.slug)
    return [
        skill_dict(row)
        for row in session.scalars(stmt)
        if row.scope == "all" or row.slug.lower() in wanted
    ]


def skills_with_usage(session: Session) -> list[dict[str, Any]]:
    """Every skill plus ``used_by``: the agents that have it (scope ``all`` → all agents)."""
    agents = list(session.scalars(select(Agent).order_by(Agent.id)))
    attached: dict[str, list[str]] = {}
    for agent in agents:
        for slug in json_list(agent.skills_json):
            attached.setdefault(slug.lower(), []).append(agent.name)
    out: list[dict[str, Any]] = []
    for skill in list_skills(session):
        used_by = ["all agents"] if skill["scope"] == "all" else attached.get(skill["slug"].lower(), [])
        out.append({**skill, "used_by": used_by})
    return out


# --------------------------------------------------------------------------- #
# Custom tools (v3.1 §19)
# --------------------------------------------------------------------------- #

#: v3.7 §28: a lead gets a custom tool wherever a worker would.
DEFAULT_TOOL_KINDS: tuple[str, ...] = ("worker", LEAD_KIND, "administrator")
VALID_TOOL_KINDS: tuple[str, ...] = ("worker", LEAD_KIND, "administrator", "concierge")


def list_custom_tools(session: Session, enabled_only: bool = False) -> list[dict[str, Any]]:
    stmt = select(CustomTool).order_by(CustomTool.name, CustomTool.slug)
    if enabled_only:
        stmt = stmt.where(CustomTool.enabled.is_(True))
    return [custom_tool_dict(row) for row in session.scalars(stmt)]


def _custom_tool_row(session: Session, ident: str | int) -> CustomTool | None:
    if isinstance(ident, int) or str(ident).isdigit():
        row = session.get(CustomTool, int(ident))
        if row is not None:
            return row
    slug = str(ident or "").strip().lower()
    if not slug:
        return None
    return session.scalars(select(CustomTool).where(func.lower(CustomTool.slug) == slug)).first()


def get_custom_tool(session: Session, ident: str | int) -> dict[str, Any] | None:
    row = _custom_tool_row(session, ident)
    return custom_tool_dict(row) if row else None


def normalise_tool_kinds(values: Any) -> list[str]:
    """The agent kinds a custom tool is offered to; falls back to worker+administrator."""
    if isinstance(values, str):
        values = [part.strip() for part in values.split(",")]
    if not isinstance(values, (list, tuple, set)):
        return list(DEFAULT_TOOL_KINDS)
    out = [str(v).strip().lower() for v in values if str(v).strip().lower() in VALID_TOOL_KINDS]
    return list(dict.fromkeys(out)) or list(DEFAULT_TOOL_KINDS)


def upsert_custom_tool(
    session: Session,
    *,
    slug: str,
    name: str | None = None,
    title: str | None = None,
    icon: str | None = None,
    body: str | None = None,
    description: str | None = None,
    kind: str | None = None,
    parameters: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    scope: str | None = None,
    kinds: Any = None,
    enabled: bool | None = None,
    requires_approval: bool | None = None,
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    """Create or edit a custom tool. Only the fields that are given are touched."""
    resolved = str(slug or "").strip().lower()
    row = _custom_tool_row(session, resolved)
    if row is None:
        row = CustomTool(slug=resolved, name=name or resolved, kinds_json=json.dumps(list(DEFAULT_TOOL_KINDS)))
        session.add(row)
    if name is not None:
        row.name = name or resolved
    if title is not None:
        row.title = title
    if icon is not None:
        row.icon = str(icon).strip()[:120]
    if body is not None:
        row.body = body
    if description is not None:
        row.description = description
    if kind is not None:
        row.kind = "script" if str(kind).strip().lower() == "script" else "http"
    if parameters is not None:
        row.parameters_json = json.dumps(parameters if isinstance(parameters, dict) else {})
    if config is not None:
        row.config_json = json.dumps(config if isinstance(config, dict) else {})
    if scope is not None:
        row.scope = "all" if str(scope).strip().lower() == "all" else "assigned"
    if kinds is not None:
        row.kinds_json = json.dumps(normalise_tool_kinds(kinds))
    if enabled is not None:
        row.enabled = bool(enabled)
    if requires_approval is not None:
        row.requires_approval = bool(requires_approval)
    if timeout_seconds is not None:
        row.timeout_seconds = max(1, min(int(timeout_seconds), 600))
    row.updated_at = utcnow()
    session.flush()
    return custom_tool_dict(row)


def delete_custom_tool(session: Session, ident: str | int) -> dict[str, Any] | None:
    row = _custom_tool_row(session, ident)
    if row is None:
        return None
    record = custom_tool_dict(row)
    slug = row.slug
    session.delete(row)
    # Detach it from every agent that had it, so no payload advertises a tool that is gone.
    for agent in session.scalars(select(Agent)):
        attached = json_list(agent.custom_tools_json)
        if slug in attached:
            agent.custom_tools_json = json.dumps([s for s in attached if s != slug])
    session.flush()
    return record


def touch_custom_tool(session: Session, ident: str | int) -> dict[str, Any] | None:
    """Record one use (the workbench shows ``use_count`` / ``last_used_at``)."""
    row = _custom_tool_row(session, ident)
    if row is None:
        return None
    row.use_count = int(row.use_count or 0) + 1
    row.last_used_at = utcnow()
    session.flush()
    return custom_tool_dict(row)


# --------------------------------------------------------------------------- #
# Usage tracking (v5.2): last-used stamps for tools, skills and MCP servers
# --------------------------------------------------------------------------- #

#: ``(agent_id, kind, name)`` — one :class:`ToolUsage` row. Agent 0 = the roll-up row.
UsageKey = tuple[int, str, str]


def get_meta(session: Session, key: str) -> str | None:
    row = session.get(AppMeta, key)
    return row.value if row is not None else None


def set_meta(session: Session, key: str, value: str) -> None:
    row = session.get(AppMeta, key)
    if row is None:
        session.add(AppMeta(key=key, value=value))
    else:
        row.value = value
    session.flush()


def usage_tracking_since(session: Session) -> datetime:
    """When usage tracking began here (``db.ensure_app_meta``); now if never written."""
    raw = get_meta(session, db.USAGE_TRACKING_KEY)
    if raw:
        try:
            stamp = datetime.fromisoformat(raw)
            return stamp.astimezone(timezone.utc).replace(tzinfo=None) if stamp.tzinfo else stamp
        except ValueError:
            log.warning("unreadable %s in app_meta: %r", db.USAGE_TRACKING_KEY, raw)
    return utcnow()


def record_uses(session: Session, keys: list[UsageKey], at: datetime | None = None) -> None:
    """Count one use for each key, creating rows as needed (atomic upsert, race-safe)."""
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    now = at or utcnow()
    for agent_id, kind, name in keys:
        stmt = sqlite_insert(ToolUsage).values(
            agent_id=int(agent_id), kind=kind, name=name, use_count=1, tracked_since=now, last_used_at=now
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["agent_id", "kind", "name"],
            set_={"use_count": ToolUsage.use_count + 1, "last_used_at": now},
        )
        session.execute(stmt)
    session.flush()


def ensure_tracked(session: Session, keys: list[UsageKey]) -> None:
    """Make sure a row exists for each key (``tracked_since`` = now, no use counted)."""
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    now = utcnow()
    for agent_id, kind, name in keys:
        stmt = sqlite_insert(ToolUsage).values(
            agent_id=int(agent_id), kind=kind, name=name, use_count=0, tracked_since=now
        )
        session.execute(stmt.on_conflict_do_nothing(index_elements=["agent_id", "kind", "name"]))
    session.flush()


def record_skill_use(session: Session, agent_id: int, ident: str | int) -> dict[str, Any] | None:
    """One skill load: bump the skill's own stamp and the (agent, skill) counter."""
    row = _skill_row(session, ident)
    if row is None:
        return None
    now = utcnow()
    row.use_count = int(row.use_count or 0) + 1
    row.last_used_at = now
    if int(agent_id) > 0:
        record_uses(session, [(int(agent_id), "skill", row.slug)], at=now)
    session.flush()
    return skill_dict(row)


def tool_usage_dict(row: ToolUsage) -> dict[str, Any]:
    return {
        "agent_id": int(row.agent_id or 0),
        "kind": row.kind,
        "name": row.name,
        "use_count": int(row.use_count or 0),
        "tracked_since": iso_utc(row.tracked_since),
        "last_used_at": iso_utc(row.last_used_at),
    }


def _archive_tool_counts(session: Session, agent_id: int) -> None:
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    rows = session.scalars(select(ToolUsage).where(
        ToolUsage.agent_id == agent_id, ToolUsage.kind == "tool"
    ))
    for row in rows:
        stmt = sqlite_insert(ToolUsage).values(
            agent_id=0, kind="tool", name=row.name, use_count=row.use_count,
            tracked_since=row.tracked_since, last_used_at=row.last_used_at,
        )
        session.execute(stmt.on_conflict_do_update(
            index_elements=["agent_id", "kind", "name"],
            set_={
                "use_count": ToolUsage.use_count + row.use_count,
                "tracked_since": func.min(ToolUsage.tracked_since, row.tracked_since),
                "last_used_at": func.max(
                    func.coalesce(ToolUsage.last_used_at, row.last_used_at),
                    func.coalesce(row.last_used_at, ToolUsage.last_used_at),
                ),
            },
        ))


def tool_use_counts(session: Session) -> dict[str, int]:
    """Recorded calls across agents, excluding skill and MCP-server rollups."""
    rows = session.execute(
        select(ToolUsage.name, func.sum(ToolUsage.use_count))
        .where(ToolUsage.kind == "tool")
        .group_by(ToolUsage.name)
    )
    return {name: int(count or 0) for name, count in rows}


def list_tool_usage(session: Session, kind: str | None = None) -> list[dict[str, Any]]:
    stmt = select(ToolUsage).order_by(ToolUsage.agent_id, ToolUsage.kind, ToolUsage.name)
    if kind:
        stmt = stmt.where(ToolUsage.kind == kind)
    return [tool_usage_dict(row) for row in session.scalars(stmt)]


def resolve_tool_slugs(session: Session, values: Any) -> list[str]:
    """Map values to known custom-tool slugs, dropping unknown entries and duplicates."""
    if isinstance(values, str):
        values = [part.strip() for part in values.split(",")]
    if not isinstance(values, (list, tuple, set)):
        return []
    out: list[str] = []
    for value in values:
        row = _custom_tool_row(session, str(value))
        if row is not None and row.slug not in out:
            out.append(row.slug)
    return out


def set_agent_tools(
    session: Session, agent_id: int, custom_tools: Any = None, disabled_tools: Any = None
) -> dict[str, Any] | None:
    """Per-agent tool switches (v3.1 §18). ``None`` leaves that list alone."""
    agent = session.get(Agent, agent_id)
    if agent is None:
        return None
    if custom_tools is not None:
        agent.custom_tools_json = json.dumps(resolve_tool_slugs(session, custom_tools))
    if disabled_tools is not None:
        if isinstance(disabled_tools, str):
            disabled_tools = [part.strip() for part in disabled_tools.split(",")]
        names = [str(n).strip() for n in (disabled_tools or []) if str(n).strip()]
        agent.disabled_tools_json = json.dumps(list(dict.fromkeys(names)))
    session.flush()
    return agent_dict(agent)


# --------------------------------------------------------------------------- #
# Memory (v3 §1)
# --------------------------------------------------------------------------- #

GLOBAL_SCOPE = "global"
MEMORY_LIMIT = 200


def normalise_scope(raw: Any) -> str:
    """``"Agent:4 " -> "agent:4"``; anything unrecognised becomes ``global``."""
    text = str(raw or "").strip().lower()
    if not text or text in ("global", "all"):
        return GLOBAL_SCOPE if text != "all" else "all"
    for prefix in ("agent", "project"):
        if text.startswith(f"{prefix}:"):
            suffix = text.split(":", 1)[1].strip()
            return f"{prefix}:{int(suffix)}" if suffix.isdigit() else GLOBAL_SCOPE
    return GLOBAL_SCOPE


def scope_label(scope: str, names: dict[str, str] | None = None) -> str:
    """A human label for a scope: ``"Global"``, ``"Agent: Builder"``, ``"Project: Apollo"``."""
    if scope == GLOBAL_SCOPE:
        return "Global"
    kind, _, ident = scope.partition(":")
    known = (names or {}).get(scope)
    if known:
        return f"{kind.capitalize()}: {known}"
    return f"{kind.capitalize()} {ident}"


def _memory_row(session: Session, memory_id: int) -> Memory | None:
    return session.get(Memory, int(memory_id))


def get_memory(session: Session, memory_id: int) -> dict[str, Any] | None:
    row = _memory_row(session, memory_id)
    return memory_dict(row) if row else None


def list_memories(
    session: Session,
    scope: str | None = None,
    limit: int = MEMORY_LIMIT,
    query: str | None = None,
) -> list[dict[str, Any]]:
    """Pinned first, then most recently used or updated. ``scope=None``/``"all"`` = every scope."""
    stmt = select(Memory)
    if scope and normalise_scope(scope) != "all":
        stmt = stmt.where(Memory.scope == normalise_scope(scope))
    text = (query or "").strip()
    if text:
        like = f"%{text.lower()}%"
        stmt = stmt.where(
            func.lower(Memory.content).like(like)
            | func.lower(Memory.key).like(like)
            | func.lower(Memory.tags_json).like(like)
        )
    stmt = stmt.order_by(
        Memory.pinned.desc(),
        func.coalesce(Memory.last_used_at, Memory.updated_at).desc(),
        Memory.id.desc(),
    ).limit(max(1, min(int(limit or MEMORY_LIMIT), 1000)))
    return [memory_dict(row) for row in session.scalars(stmt)]


def upsert_memory(
    session: Session,
    *,
    scope: str = GLOBAL_SCOPE,
    key: str = "",
    content: str = "",
    tags: list[str] | None = None,
    pinned: bool | None = None,
    source: str | None = None,
    memory_id: int | None = None,
) -> dict[str, Any]:
    """Create or update one memory.

    ``memory_id`` edits that row. Otherwise a non-empty ``key`` replaces the entry with
    the same key inside the scope — that is where "unique within scope" is enforced,
    which keeps an empty key legal for as many rows as the agent likes.
    """
    resolved = normalise_scope(scope)
    if resolved == "all":  # "all" is a query filter, never a place to store something
        resolved = GLOBAL_SCOPE
    label = str(key or "").strip()[:120]
    row = _memory_row(session, memory_id) if memory_id else None
    if row is None and label:
        row = session.scalars(
            select(Memory).where(Memory.scope == resolved, func.lower(Memory.key) == label.lower()).limit(1)
        ).first()
    if row is None:
        row = Memory(scope=resolved, key=label, content="", source=source or "user")
        session.add(row)
    else:
        row.scope = resolved
        if label or memory_id:
            row.key = label
    if content is not None and str(content).strip():
        row.content = str(content).strip()
    if tags is not None:
        row.tags_json = json.dumps([str(t).strip() for t in tags if str(t).strip()])
    if pinned is not None:
        row.pinned = bool(pinned)
    if source:
        row.source = source
    row.updated_at = utcnow()
    session.flush()
    return memory_dict(row)


def delete_memory(session: Session, memory_id: int) -> dict[str, Any] | None:
    row = _memory_row(session, memory_id)
    if row is None:
        return None
    payload = memory_dict(row)
    session.delete(row)
    session.flush()
    return payload


def touch_memory(session: Session, memory_id: int | list[int]) -> int:
    """Stamp ``last_used_at`` on the memories an agent just read. Returns how many."""
    ids = [int(memory_id)] if isinstance(memory_id, int) else [int(i) for i in memory_id]
    stamped = 0
    for ident in ids:
        row = _memory_row(session, ident)
        if row is not None:
            row.last_used_at = utcnow()
            stamped += 1
    session.flush()
    return stamped


def search_memories(
    session: Session,
    query: str,
    scopes: list[str] | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """FTS5 search over content/key/tags, narrowed to ``scopes``; LIKE when FTS is absent."""
    text = (query or "").strip()
    wanted = [normalise_scope(s) for s in (scopes or []) if str(s or "").strip()]
    wanted = [s for s in wanted if s != "all"]
    capped = max(1, min(int(limit or 8), 200))
    if not text:
        rows = list_memories(session, None, capped)
        return [row for row in rows if not wanted or row["scope"] in wanted][:capped]

    hits: list[dict[str, Any]] = []
    for row_id, score in _fts_hits(session, "memory_fts", text, capped * 4):
        record = get_memory(session, row_id)
        if record is None or (wanted and record["scope"] not in wanted):
            continue
        hits.append({**record, "score": score})
        if len(hits) >= capped:
            break
    if hits or db.fts_available():
        return hits
    return [
        row
        for row in list_memories(session, None, capped * 4, text)
        if not wanted or row["scope"] in wanted
    ][:capped]


def memory_scopes(session: Session) -> list[dict[str, Any]]:
    """``[{scope, label, count}]`` — every scope that has at least one memory, plus Global."""
    names: dict[str, str] = {}
    for agent in session.scalars(select(Agent)):
        names[f"agent:{agent.id}"] = agent.name
    for project in session.scalars(select(Project)):
        names[f"project:{project.id}"] = project.name
    counts = {
        str(scope): int(count)
        for scope, count in session.execute(
            select(Memory.scope, func.count(Memory.id)).group_by(Memory.scope)
        ).all()
    }
    out = [{"scope": GLOBAL_SCOPE, "label": "Global", "count": counts.pop(GLOBAL_SCOPE, 0)}]
    for scope in sorted(counts):
        out.append({"scope": scope, "label": scope_label(scope, names), "count": counts[scope]})
    return out


def prompt_memories(
    session: Session, scopes: list[str], limit: int = 12
) -> list[dict[str, Any]]:
    """The memories a prompt should carry: pinned first, then most recently used."""
    wanted = [normalise_scope(s) for s in scopes if str(s or "").strip()]
    wanted = [s for s in wanted if s != "all"]
    if not wanted:
        return []
    stmt = (
        select(Memory)
        .where(Memory.scope.in_(wanted))
        .order_by(
            Memory.pinned.desc(),
            func.coalesce(Memory.last_used_at, Memory.updated_at).desc(),
            Memory.id.desc(),
        )
        .limit(max(0, int(limit or 0)))
    )
    return [memory_dict(row) for row in session.scalars(stmt)]


# --------------------------------------------------------------------------- #
# Skill proposals (v3 §2)
# --------------------------------------------------------------------------- #


def create_proposal(
    session: Session,
    *,
    slug: str,
    name: str = "",
    description: str = "",
    body: str = "",
    rationale: str = "",
    proposed_by_agent_id: int | None = None,
    project_id: int | None = None,
    existing_slug: str | None = None,
    status: str = "pending",
) -> dict[str, Any]:
    row = SkillProposal(
        slug=str(slug or "").strip().lower(),
        name=name or slug,
        description=description,
        body=body,
        rationale=rationale,
        proposed_by_agent_id=proposed_by_agent_id,
        project_id=project_id,
        existing_slug=existing_slug,
        status=status,
    )
    if status != "pending":
        row.decided_at = utcnow()
    session.add(row)
    session.flush()
    return proposal_dict(row)


def get_proposal(session: Session, proposal_id: int) -> dict[str, Any] | None:
    row = session.get(SkillProposal, int(proposal_id))
    return proposal_dict(row) if row else None


def list_proposals(
    session: Session, status: str | None = "pending", limit: int = 100
) -> list[dict[str, Any]]:
    stmt = select(SkillProposal).order_by(SkillProposal.id.desc()).limit(max(1, min(int(limit or 100), 500)))
    if status and status != "all":
        stmt = stmt.where(SkillProposal.status == status)
    rows = [proposal_dict(row) for row in session.scalars(stmt)]
    agent_names = {a.id: a.name for a in session.scalars(select(Agent))}
    for row in rows:
        row["proposed_by"] = agent_names.get(row["proposed_by_agent_id"] or 0, "")
    return rows


def set_proposal_status(session: Session, proposal_id: int, status: str) -> dict[str, Any] | None:
    row = session.get(SkillProposal, int(proposal_id))
    if row is None:
        return None
    row.status = status
    row.decided_at = utcnow() if status != "pending" else None
    session.flush()
    return proposal_dict(row)


def count_pending_proposals(session: Session) -> int:
    return int(
        session.scalar(select(func.count(SkillProposal.id)).where(SkillProposal.status == "pending")) or 0
    )


# --------------------------------------------------------------------------- #
# Budgets (v3 §5)
# --------------------------------------------------------------------------- #


def month_start(now: datetime | None = None) -> datetime:
    """Midnight on the first of the current (UTC) calendar month."""
    anchor = now or utcnow()
    return anchor.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def month_spend(session: Session, project_id: int | None = None, everything: bool = False) -> float:
    """Month-to-date cost in USD for one project, or across every project."""
    stmt = select(func.coalesce(func.sum(Usage.cost_usd), 0.0)).where(Usage.created_at >= month_start())
    if not everything:
        stmt = stmt.where(Usage.project_id == project_id)
    return round(float(session.scalar(stmt) or 0.0), 6)


def month_spend_by_project(session: Session) -> dict[int, float]:
    rows = session.execute(
        select(Usage.project_id, func.coalesce(func.sum(Usage.cost_usd), 0.0))
        .where(Usage.created_at >= month_start())
        .group_by(Usage.project_id)
    ).all()
    return {int(pid): round(float(total or 0.0), 6) for pid, total in rows if pid is not None}


def project_with_spend(session: Session, project_id: int) -> dict[str, Any] | None:
    """A project payload carrying ``spend_month_usd`` — what the ``project`` event sends."""
    project = session.get(Project, project_id)
    if project is None:
        return None
    return {**project_dict(project), "spend_month_usd": month_spend(session, project_id)}


def budget_state(session: Session, project_id: int | None = None) -> dict[str, Any]:
    """Everything :mod:`agentdesk.runtime.budget` needs, in one session.

    Called after every LLM call, so it is one database hop rather than three — and it
    skips the spend query entirely when nothing is capped.
    """
    settings = config.get_settings()
    monthly = float(settings.monthly_budget_usd or 0.0)
    project = session.get(Project, project_id) if project_id else None
    project_budget = float(project.budget_usd) if project is not None and project.budget_usd else 0.0
    out: dict[str, Any] = {
        "project_id": project_id,
        "project_name": project.name if project is not None else "",
        "project_budget_usd": project_budget,
        "project_spend_month_usd": 0.0,
        "monthly_budget_usd": monthly,
        "spend_month_usd": 0.0,
    }
    if project_budget > 0:
        out["project_spend_month_usd"] = month_spend(session, project_id)
    if monthly > 0:
        out["spend_month_usd"] = month_spend(session, None, True)
    return out


def set_project_budget(session: Session, project_id: int, budget_usd: float | None) -> dict[str, Any] | None:
    """Set (or clear, with ``None``) a project's monthly cap. ``update_project`` cannot
    clear it, because it skips ``None`` values by design."""
    project = session.get(Project, project_id)
    if project is None:
        return None
    project.budget_usd = None if budget_usd is None else float(budget_usd)
    session.flush()
    return project_dict(project)


# --------------------------------------------------------------------------- #
# Search (v3 §6)
# --------------------------------------------------------------------------- #

SEARCH_TYPES: tuple[str, ...] = ("traces", "messages", "skills", "memory", "agents", "projects")

#: Everything but the ``"``-quoting FTS5 needs for a literal term.
_FTS_TOKEN_RE = re.compile(r"[^\w]+", re.UNICODE)


def fts_match_expression(query: str) -> str:
    """A safe FTS5 ``MATCH`` expression: every word becomes a quoted prefix term.

    Free text goes straight into the query language otherwise, where a stray ``"`` or a
    bare ``NEAR`` is a syntax error rather than a search for that word.
    """
    tokens = [token for token in _FTS_TOKEN_RE.split(str(query or "")) if token]
    return " AND ".join(f'"{token}"*' for token in tokens)


def _fts_hits(session: Session, table: str, query: str, limit: int) -> list[tuple[int, float]]:
    """``[(rowid, score)]`` for an FTS5 table; ``[]`` when FTS5 or the table is absent."""
    if not db.fts_available():
        return []
    match = fts_match_expression(query)
    if not match:
        return []
    # ``table`` is one of db.FTS_INDEXES, never user input; the query itself is bound.
    sql = (
        f"SELECT rowid, bm25({table}) AS score FROM {table} "  # noqa: S608
        f"WHERE {table} MATCH ? ORDER BY score LIMIT ?"
    )
    try:
        rows = session.connection().exec_driver_sql(sql, (match, max(1, int(limit)))).all()
    except Exception as exc:  # noqa: BLE001 - a bad query must degrade, not 500
        log.debug("fts query on %s failed: %s", table, exc)
        return []
    # bm25() is negative and "more negative = better"; flip it so bigger is better.
    return [(int(row[0]), round(-float(row[1] or 0.0), 6)) for row in rows]


def _snippet(text: str, query: str, width: int = 160) -> str:
    """A window of ``text`` around the first query word, collapsed to one line."""
    flat = " ".join(str(text or "").split())
    tokens = [t for t in _FTS_TOKEN_RE.split(str(query or "")) if t]
    lowered = flat.lower()
    position = -1
    for token in tokens:
        position = lowered.find(token.lower())
        if position >= 0:
            break
    if position < 0:
        return flat[:width] + ("…" if len(flat) > width else "")
    start = max(0, position - width // 3)
    end = min(len(flat), start + width)
    return ("…" if start else "") + flat[start:end] + ("…" if end < len(flat) else "")


def _like_rows(session: Session, model: Any, columns: list[Any], query: str, limit: int) -> list[Any]:
    like = f"%{query.lower()}%"
    condition = None
    for column in columns:
        clause = func.lower(func.coalesce(column, "")).like(like)
        condition = clause if condition is None else (condition | clause)
    stmt = select(model).order_by(model.id.desc()).limit(limit)
    if condition is not None:
        stmt = stmt.where(condition)
    return list(session.scalars(stmt))


def search_all(
    session: Session, query: str, limit: int = 20, types: list[str] | None = None
) -> list[dict[str, Any]]:
    """Cross-entity search for the command palette. Ordered best-first, then newest."""
    text = (query or "").strip()
    if not text:
        return []
    wanted = [t.strip().lower() for t in (types or SEARCH_TYPES) if t and t.strip()]
    wanted = [t for t in wanted if t in SEARCH_TYPES] or list(SEARCH_TYPES)
    capped = max(1, min(int(limit or 20), 100))
    per_type = capped
    results: list[dict[str, Any]] = []
    agent_names = {a.id: a.name for a in session.scalars(select(Agent))}

    if "traces" in wanted:
        for row, score in _hits(session, Trace, "trace_fts", [Trace.content], text, per_type):
            results.append(
                {
                    "type": "trace",
                    "id": int(row.id),
                    "title": f"{agent_names.get(row.agent_id, 'Agent')} — {row.kind}",
                    "snippet": _snippet(row.content, text),
                    "agent_id": row.agent_id,
                    "project_id": row.project_id,
                    "task_id": row.task_id,
                    "created_at": iso_utc(row.created_at),
                    "score": score,
                }
            )
    if "messages" in wanted:
        for row, score in _hits(session, Message, "message_fts", [Message.content], text, per_type):
            who = agent_names.get(row.from_agent_id or 0) or ("You" if row.role == "user" else "Message")
            results.append(
                {
                    "type": "message",
                    "id": int(row.id),
                    "title": f"{who} — {row.channel}",
                    "snippet": _snippet(row.content, text),
                    "agent_id": row.from_agent_id or row.to_agent_id,
                    "project_id": row.project_id,
                    "created_at": iso_utc(row.created_at),
                    "score": score,
                }
            )
    if "skills" in wanted:
        columns = [Skill.name, Skill.description, Skill.body]
        for row, score in _hits(session, Skill, "skill_fts", columns, text, per_type):
            results.append(
                {
                    "type": "skill",
                    "id": int(row.id),
                    "title": row.name or row.slug,
                    "snippet": _snippet(row.description or row.body, text),
                    "slug": row.slug,
                    "created_at": iso_utc(row.created_at),
                    "score": score,
                }
            )
    if "memory" in wanted:
        for record in search_memories(session, text, None, per_type):
            results.append(
                {
                    "type": "memory",
                    "id": int(record["id"]),
                    "title": record["key"] or scope_label(record["scope"]),
                    "snippet": _snippet(record["content"], text),
                    "scope": record["scope"],
                    "created_at": record["created_at"],
                    "score": float(record.get("score") or 0.0),
                }
            )
    if "agents" in wanted:
        for row in _like_rows(session, Agent, [Agent.name, Agent.role, Agent.rationale], text, per_type):
            results.append(
                {
                    "type": "agent",
                    "id": int(row.id),
                    "title": row.name,
                    "snippet": _snippet(row.role or row.status_detail, text),
                    "agent_id": int(row.id),
                    "project_id": row.project_id,
                    "created_at": iso_utc(row.created_at),
                    "score": 0.0,
                }
            )
    if "projects" in wanted:
        for row in _like_rows(session, Project, [Project.name, Project.goal], text, per_type):
            results.append(
                {
                    "type": "project",
                    "id": int(row.id),
                    "title": row.name,
                    "snippet": _snippet(row.goal, text),
                    "project_id": int(row.id),
                    "created_at": iso_utc(row.created_at),
                    "score": 0.0,
                }
            )

    results.sort(key=lambda item: (-(item.get("score") or 0.0), str(item.get("created_at") or "")))
    return results[:capped]


def _hits(
    session: Session,
    model: Any,
    fts_table: str,
    columns: list[Any],
    query: str,
    limit: int,
) -> list[tuple[Any, float]]:
    """FTS5 rows for ``model``, falling back to LIKE when FTS5 found nothing usable."""
    rows: list[tuple[Any, float]] = []
    for row_id, score in _fts_hits(session, fts_table, query, limit):
        row = session.get(model, row_id)
        if row is not None:
            rows.append((row, score))
    if rows or db.fts_available():
        return rows
    return [(row, 0.0) for row in _like_rows(session, model, columns, query, limit)]


# --------------------------------------------------------------------------- #
# Aggregate state (GET /api/state and the websocket snapshot)
# --------------------------------------------------------------------------- #


ZERO_USAGE: dict[str, Any] = {"input": 0, "output": 0, "cost_usd": 0.0, "calls": 0}


def build_state(session: Session) -> dict[str, Any]:
    all_cron = list_cron(session)
    cron_by_agent: dict[int, list[dict[str, Any]]] = {}
    for job in all_cron:
        cron_by_agent.setdefault(job["agent_id"], []).append(job)

    usage_24h = usage_by_agent(session, "24h")
    bindings_by_agent: dict[int, list[dict[str, Any]]] = {}
    for binding in list_bindings(session):
        bindings_by_agent.setdefault(binding["agent_id"], []).append(binding)

    def decorate(agent: dict[str, Any]) -> dict[str, Any]:
        jobs = cron_by_agent.get(agent["id"], [])
        enabled = [j for j in jobs if j["enabled"]]
        return {
            **agent,
            "cron": jobs,
            "cron_badge": enabled[0]["human_freq"] if enabled else None,
            "usage_24h": usage_24h.get(agent["id"], dict(ZERO_USAGE)),
            "bindings": bindings_by_agent.get(agent["id"], []),
        }

    agents = [decorate(a) for a in list_agents(session)]
    by_id = {a["id"]: a for a in agents}
    for agent in agents:
        waiting = agent.get("waiting_on_agent_id")
        agent["waiting_on_agent_name"] = by_id[waiting]["name"] if waiting in by_id else None

    spend_by_project = month_spend_by_project(session)
    projects: list[dict[str, Any]] = []
    for project in list_projects(session):
        # v3.7 §28: inside a project the lead is listed first, as in ``list_agents``.
        project_agents = lead_first([a for a in agents if a["project_id"] == project["id"]])
        projects.append(
            {
                **project,
                "agents": project_agents,
                "current_plan": current_plan(session, project["id"]),
                "tasks_summary": tasks_summary(session, project["id"]),
                "usage_24h": _sum_usage(a["usage_24h"] for a in project_agents),
                # v3 budgets: month-to-date spend next to the cap the UI draws the bar from.
                "spend_month_usd": spend_by_project.get(project["id"], 0.0),
                "paused_agent_ids": [a["id"] for a in project_agents if a.get("paused")],
                # v3.6 §27.5: the Workflows tab's list, without a second request.
                "workflows": workflow_summaries(session, project["id"]),
            }
        )

    agent_names = {a["id"]: a["name"] for a in agents}
    cron = [{**job, "agent_name": agent_names.get(job["agent_id"], "")} for job in all_cron]

    concierge = next((a for a in agents if a["kind"] == "concierge"), None)
    administrator = next((a for a in agents if a["kind"] == "administrator"), None)
    settings = config.get_settings()
    return {
        "concierge": concierge,
        "administrator": administrator,
        "projects": projects,
        "agents": agents,
        "cron": cron,
        "skills": skills_with_usage(session),
        "pending_approvals": list_approvals(session, status="pending"),
        "usage_24h": usage_totals(session, "24h"),
        # --- v3 -----------------------------------------------------------
        "budget": {
            "monthly_budget_usd": float(settings.monthly_budget_usd or 0.0),
            "spend_month_usd": month_spend(session, everything=True),
        },
        "pending_proposals": count_pending_proposals(session),
        "settings": {
            "default_model": settings.default_model,
            "tier_models": dict(settings.tier_models),
            "model_favorites": list(settings.model_favorites),
            "approval_mode": settings.approval_mode,
            "preferred_channel": settings.preferred_channel,
            "skills_root": str(settings.resolved_skills_root()),
        },
    }


def _sum_usage(rows: Any) -> dict[str, Any]:
    total = dict(ZERO_USAGE)
    for row in rows:
        total["input"] += int(row.get("input") or 0)
        total["output"] += int(row.get("output") or 0)
        total["cost_usd"] = round(total["cost_usd"] + float(row.get("cost_usd") or 0.0), 6)
        total["calls"] += int(row.get("calls") or 0)
    return total


# --------------------------------------------------------------------------- #
# GitHub repositories (v3.3 §25)
# --------------------------------------------------------------------------- #

#: Characters kept when a repository name becomes a folder name.
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _repo_slug(repo_url: str) -> str:
    """``https://github.com/acme/widget.git`` -> ``widget`` (a safe folder name)."""
    text = str(repo_url or "").strip().rstrip("/")
    if text.endswith(".git"):
        text = text[: -len(".git")]
    tail = text.replace("\\", "/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    slug = _SAFE_NAME_RE.sub("-", tail).strip("-._")
    return slug or "repo"


def default_repo_path(project_id: int, repo_url: str = "") -> Path:
    """Where a project's clone lives.

    ``settings.github_clone_root`` empty (the default) means ``<workspace>/repo``, which
    is what §25 wants: the clone sits inside the project workspace, so ``read_file`` /
    ``write_file`` / ``run_shell`` reach it as ``repo/…`` with no extra plumbing. A
    configured clone root gets one folder per project instead
    (``<root>/project-<id>-<repo name>``), so two projects never share a working tree.
    """
    settings = config.get_settings()
    root = str(settings.github_clone_root or "").strip()
    if not root:
        return settings.resolved_workspace_root() / f"project-{int(project_id)}" / "repo"
    base = Path(root).expanduser()
    return base / f"project-{int(project_id)}-{_repo_slug(repo_url)}"


def set_project_repo(
    session: Session,
    project_id: int,
    repo_url: str | None = None,
    repo_branch: str | None = None,
    repo_path: str | None = None,
    repo_status: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Link (or re-link) a project's repository. Only the fields given are written.

    Passing a ``repo_url`` with no ``repo_path`` recomputes the default clone path, so
    re-linking to another repository never keeps the old clone's path.
    """
    project = session.get(Project, project_id)
    if project is None:
        return None
    if repo_url is not None:
        url = str(repo_url).strip()
        changed = url != (project.repo_url or "")
        project.repo_url = url
        if changed:
            project.repo_status_json = "{}"
            if repo_path is None:
                project.repo_path = str(default_repo_path(int(project.id), url)) if url else ""
    if repo_branch is not None:
        project.repo_branch = str(repo_branch).strip()
    if repo_path is not None:
        project.repo_path = str(repo_path).strip()
    if repo_status is not None:
        project.repo_status_json = json.dumps(repo_status, default=str)
    session.flush()
    return project_dict(project)


def clear_project_repo(session: Session, project_id: int) -> dict[str, Any] | None:
    """Unlink the repository. The clone on disk is the caller's problem (§25)."""
    project = session.get(Project, project_id)
    if project is None:
        return None
    project.repo_url = ""
    project.repo_branch = ""
    project.repo_path = ""
    project.repo_status_json = "{}"
    session.flush()
    return project_dict(project)


def set_repo_status(session: Session, project_id: int, status: dict[str, Any]) -> dict[str, Any] | None:
    """Cache a freshly measured status dict (also what the ``project`` event carries)."""
    return set_project_repo(session, project_id, repo_status=dict(status or {}))


def get_project_repo(session: Session, project_id: int) -> dict[str, Any] | None:
    """``{project_id, project_name, repo_url, branch, path, status, workspace_path}``.

    ``None`` when the project does not exist or has no repository linked — every repo
    tool and endpoint uses that to tell the agent (or the user) to link one first.
    """
    project = session.get(Project, project_id)
    if project is None or not (project.repo_url or "").strip():
        return None
    return {
        "project_id": int(project.id),
        "project_name": project.name,
        "repo_url": project.repo_url,
        "branch": project.repo_branch or "",
        "path": project.repo_path or str(default_repo_path(int(project.id), project.repo_url)),
        "status": json_object(project.repo_status_json),
        "workspace_path": project.workspace_path or "",
    }


def projects_with_repos(session: Session) -> list[dict[str, Any]]:
    """Every project that has a repository linked (the digest and the UI list these)."""
    return [
        payload
        for project in session.scalars(select(Project).order_by(Project.id))
        if (payload := get_project_repo(session, int(project.id))) is not None
    ]


# --------------------------------------------------------------------------- #
# Checkpoints (v3.7 §29)
# --------------------------------------------------------------------------- #

#: The phases a checkpoint can be taken at. ``before``/``after`` bracket a task,
#: ``manual`` is the user's own snapshot and ``pre-rollback`` is the one a rollback takes
#: of the state it is about to replace — so a rollback can itself be undone.
CHECKPOINT_PHASES: tuple[str, ...] = ("before", "after", "manual", "pre-rollback")

#: How many rows ``GET /api/projects/{id}/checkpoints`` returns by default.
CHECKPOINT_LIMIT = 100


def _checkpoint_payload(session: Session, row: Checkpoint) -> dict[str, Any]:
    """One row plus the two names the History timeline shows."""
    agent = session.get(Agent, row.agent_id) if row.agent_id else None
    task = session.get(Task, row.task_id) if row.task_id else None
    return checkpoint_dict(
        row,
        agent_name=(agent.name if agent else ""),
        task_title=((task.title or "") if task else ""),
    )


def create_checkpoint(
    session: Session,
    *,
    project_id: int,
    commit_sha: str,
    phase: str = "manual",
    label: str = "",
    task_id: int | None = None,
    agent_id: int | None = None,
    repo_head: str | None = None,
    repo_stash: str | None = None,
    repo_branch: str | None = None,
    files_changed: int = 0,
    summary: str = "",
) -> dict[str, Any]:
    row = Checkpoint(
        project_id=int(project_id),
        task_id=int(task_id) if task_id else None,
        agent_id=int(agent_id) if agent_id else None,
        phase=phase if phase in CHECKPOINT_PHASES else "manual",
        label=label or "",
        commit_sha=commit_sha or "",
        repo_head=repo_head or None,
        repo_stash=repo_stash or None,
        repo_branch=repo_branch or None,
        files_changed=int(files_changed or 0),
        summary=summary or "",
    )
    session.add(row)
    session.flush()
    return _checkpoint_payload(session, row)


def get_checkpoint(session: Session, checkpoint_id: int) -> dict[str, Any] | None:
    row = session.get(Checkpoint, checkpoint_id)
    return _checkpoint_payload(session, row) if row else None


def list_checkpoints(
    session: Session, project_id: int, limit: int = CHECKPOINT_LIMIT
) -> list[dict[str, Any]]:
    """Newest first — the order the History timeline renders."""
    stmt = (
        select(Checkpoint)
        .where(Checkpoint.project_id == project_id)
        .order_by(Checkpoint.id.desc())
        .limit(max(1, min(int(limit or CHECKPOINT_LIMIT), 500)))
    )
    return [_checkpoint_payload(session, row) for row in session.scalars(stmt)]


def latest_checkpoint(session: Session, project_id: int) -> dict[str, Any] | None:
    """The most recent checkpoint of a project — what a new one is compared against."""
    row = session.scalars(
        select(Checkpoint).where(Checkpoint.project_id == project_id).order_by(Checkpoint.id.desc()).limit(1)
    ).first()
    return _checkpoint_payload(session, row) if row else None


def task_checkpoints(session: Session, task_id: int) -> dict[str, Any]:
    """``{"before": …|None, "after": …|None}`` for one task (§29)."""
    out: dict[str, Any] = {"before": None, "after": None}
    for phase in ("before", "after"):
        row = session.scalars(
            select(Checkpoint)
            .where(Checkpoint.task_id == task_id, Checkpoint.phase == phase)
            .order_by(Checkpoint.id)
            .limit(1)
        ).first()
        if row is not None:
            out[phase] = _checkpoint_payload(session, row)
    return out


def message_rollback_points(session: Session, message_id: int) -> list[dict[str, Any]] | None:
    """Per project, the earliest ``before`` checkpoint taken after that message (§29).

    This is what "roll back to before this chat request" means: the first thing any agent
    did in that project once the user had asked. ``None`` when the message is unknown.
    """
    message = session.get(Message, message_id)
    if message is None:
        return None
    out: list[dict[str, Any]] = []
    for project in session.scalars(select(Project).order_by(Project.id)):
        row = session.scalars(
            select(Checkpoint)
            .where(
                Checkpoint.project_id == project.id,
                Checkpoint.phase == "before",
                Checkpoint.created_at >= message.created_at,
            )
            .order_by(Checkpoint.created_at, Checkpoint.id)
            .limit(1)
        ).first()
        if row is None:
            continue
        out.append(
            {
                "project_id": int(project.id),
                "project_name": project.name,
                "checkpoint": _checkpoint_payload(session, row),
            }
        )
    return out


def traces_since(
    session: Session, project_id: int, since: datetime, limit: int = 500
) -> list[dict[str, Any]]:
    """Tool calls made on a project since a moment (v3.7 §29: the external actions).

    Oldest first, capped: a rollback lists what it cannot undo, not the whole transcript.
    """
    stmt = (
        select(Trace)
        .where(
            Trace.project_id == project_id,
            Trace.kind == "tool_call",
            Trace.created_at >= since,
        )
        .order_by(Trace.id)
        .limit(max(1, int(limit)))
    )
    return [trace_dict(row) for row in session.scalars(stmt)]


def running_tasks(session: Session, project_id: int) -> list[dict[str, Any]]:
    """The project's tasks that are actually running (a rollback refuses while any is)."""
    stmt = select(Task).where(Task.project_id == project_id, Task.status == "running").order_by(Task.id)
    return [task_dict(row) for row in session.scalars(stmt)]


# --------------------------------------------------------------------------- #
# Vercel (v4.0 §32)
# --------------------------------------------------------------------------- #

#: What a deployment can be in, in the order Vercel moves through them.
DEPLOYMENT_STATES: tuple[str, ...] = ("QUEUED", "INITIALIZING", "BUILDING", "READY", "ERROR", "CANCELED")

#: How many rows ``GET /api/projects/{id}/vercel/deployments`` returns by default.
DEPLOYMENT_LIMIT = 20


def set_project_vercel(
    session: Session,
    project_id: int,
    project_id_v: str | None = None,
    name: str | None = None,
    url: str | None = None,
    deploy_root: str | None = None,
) -> dict[str, Any] | None:
    """Link (or update the link of) a project's Vercel project. Only the fields given are written.

    ``project_id_v`` is the Vercel project id, ``name`` its name, ``url`` the production
    URL and ``deploy_root`` the folder deployed when there is no git link (``""`` = auto).
    """
    project = session.get(Project, project_id)
    if project is None:
        return None
    if project_id_v is not None:
        project.vercel_project_id = str(project_id_v).strip()
    if name is not None:
        project.vercel_project_name = str(name).strip()
    if url is not None:
        project.vercel_url = str(url).strip()
    if deploy_root is not None:
        project.vercel_deploy_root = str(deploy_root).strip()
    session.flush()
    return project_dict(project)


def clear_project_vercel(session: Session, project_id: int) -> dict[str, Any] | None:
    """Forget the Vercel link. The deployment rows stay (they are history); Vercel is untouched."""
    project = session.get(Project, project_id)
    if project is None:
        return None
    project.vercel_project_id = ""
    project.vercel_project_name = ""
    project.vercel_url = ""
    project.vercel_deploy_root = ""
    session.flush()
    return project_dict(project)


def _parse_stamp(value: Any) -> datetime | None:
    """A naive-UTC ``datetime`` from a datetime, an ISO string or ``None`` (what the engine passes)."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _deployment_payload(session: Session, row: Deployment) -> dict[str, Any]:
    agent = session.get(Agent, row.agent_id) if row.agent_id else None
    return deployment_dict(row, agent_name=(agent.name if agent else ""))


def add_deployment(
    session: Session,
    *,
    project_id: int,
    vercel_id: str = "",
    url: str = "",
    inspector_url: str = "",
    state: str = "QUEUED",
    target: str = "preview",
    source: str = "files",
    ref: str = "",
    sha: str = "",
    agent_id: int | None = None,
    task_id: int | None = None,
    error: str = "",
    created_at: Any = None,
    ready_at: Any = None,
) -> dict[str, Any]:
    """One deployment row — started by GrokPot, or seen on Vercel and mirrored here."""
    row = Deployment(
        project_id=int(project_id),
        vercel_id=str(vercel_id or ""),
        url=str(url or ""),
        inspector_url=str(inspector_url or ""),
        state=str(state or "QUEUED").upper(),
        target="production" if str(target or "").lower() == "production" else "preview",
        source="git" if str(source or "").lower() == "git" else "files",
        ref=str(ref or ""),
        sha=str(sha or ""),
        agent_id=int(agent_id) if agent_id else None,
        task_id=int(task_id) if task_id else None,
        error=str(error or ""),
        ready_at=_parse_stamp(ready_at),
    )
    stamp = _parse_stamp(created_at)
    if stamp is not None:
        row.created_at = stamp
    session.add(row)
    session.flush()
    return _deployment_payload(session, row)


def update_deployment(session: Session, deployment_id: int, **fields: Any) -> dict[str, Any] | None:
    """Write the fields given (``None`` = leave alone); timestamps accept ISO strings."""
    row = session.get(Deployment, deployment_id)
    if row is None:
        return None
    for key, value in fields.items():
        if value is None or not hasattr(row, key):
            continue
        if key in ("created_at", "ready_at"):
            stamp = _parse_stamp(value)
            if stamp is not None:
                setattr(row, key, stamp)
            continue
        if key == "state":
            value = str(value or "QUEUED").upper()
        setattr(row, key, value)
    session.flush()
    return _deployment_payload(session, row)


def get_deployment(session: Session, deployment_id: int) -> dict[str, Any] | None:
    row = session.get(Deployment, deployment_id)
    return _deployment_payload(session, row) if row else None


def get_deployment_by_vercel_id(
    session: Session, vercel_id: str, project_id: int | None = None
) -> dict[str, Any] | None:
    """The local row mirroring one Vercel deployment id, or ``None``."""
    ident = str(vercel_id or "").strip()
    if not ident:
        return None
    stmt = select(Deployment).where(Deployment.vercel_id == ident).order_by(Deployment.id.desc()).limit(1)
    if project_id is not None:
        stmt = stmt.where(Deployment.project_id == int(project_id))
    row = session.scalars(stmt).first()
    return _deployment_payload(session, row) if row else None


def list_deployments(
    session: Session, project_id: int, limit: int = DEPLOYMENT_LIMIT
) -> list[dict[str, Any]]:
    """Newest first — the order the Deploy tab renders."""
    stmt = (
        select(Deployment)
        .where(Deployment.project_id == int(project_id))
        .order_by(Deployment.created_at.desc(), Deployment.id.desc())
        .limit(max(1, min(int(limit or DEPLOYMENT_LIMIT), 200)))
    )
    return [_deployment_payload(session, row) for row in session.scalars(stmt)]


def latest_deployment(session: Session, project_id: int) -> dict[str, Any] | None:
    """The most recent deployment of a project (what the header chip shows)."""
    rows = list_deployments(session, project_id, 1)
    return rows[0] if rows else None


# Reliability transitions are atomic: the task and its agent never disagree after commit.
def fail_task(session: Session, task_id: int, detail: str, prefix: str = "[failed]") -> dict[str, Any] | None:
    task = session.get(Task, task_id)
    if task is None or task.status not in {"queued", "running", "blocked"}:
        return None
    now = utcnow()
    task.status, task.result, task.finished_at = "failed", f"{prefix} {detail}", now
    agent = session.get(Agent, task.agent_id)
    if agent is not None:
        agent.last_error_json = json.dumps({"message": detail, "task_id": task.id, "at": iso_utc(now)})
        agent.status = "red"
        agent.status_detail = "Paused" if agent.paused else detail[:200]
        agent.waiting_on_agent_id = None
    session.flush()
    from .runtime import journal
    return {"task": journal.task_changed(session, task), "agent": agent_dict(agent) if agent else None}


def clear_agent_error(session: Session, agent_id: int) -> dict[str, Any] | None:
    agent = session.get(Agent, agent_id)
    if agent is None:
        return None
    agent.last_error_json = None
    session.flush()
    return agent_dict(agent)


def settle_interrupted_tasks(session: Session) -> dict[str, Any]:
    failed = []
    for task in session.scalars(select(Task).where(Task.status.in_(["running", "blocked"])).order_by(Task.id)):
        from .runtime import journal
        if journal.last_checkpoint(session, task.id) is not None or json.loads(task.depends_on_json or "[]"):
            task.status, task.resume = "queued", True
            task.blocked_on_json = "[]"
            session.flush()
            journal.task_changed(session, task)
        else:
            failed.append(fail_task(session, task.id, "GrokPot restarted before this task finished. Retry the task.", "[interrupted]"))
    paused_projects = set(session.scalars(select(Project.id).where(Project.status == "paused")))
    agents = list(session.scalars(select(Agent).order_by(Agent.id)))
    for agent in agents:
        if agent.project_id in paused_projects and not agent.paused:
            agent.paused = agent.paused_by_project = True
        agent.status = "red"
        agent.status_detail = "Paused" if agent.paused else "Idle"
        agent.waiting_on_agent_id = None
    session.flush()
    queued = [task_dict(t) for t in session.scalars(select(Task).where(Task.status == "queued").order_by(Task.id))]
    return {"failed": [f for f in failed if f], "queued": queued, "agents": [agent_dict(a) for a in agents]}


def create_cron_task(session: Session, cron_id: int, agent_id: int, title: str, instructions: str,
                     project_id: int | None) -> dict[str, Any] | None:
    # Serialize this read-then-insert even if fire() is called concurrently outside APScheduler.
    existing = session.scalar(select(Task.id).where(Task.source_cron_id == cron_id,
                               Task.status.in_(["queued", "running", "blocked"])).limit(1))
    if existing is not None:
        return None
    payload = create_task(session, agent_id, title, instructions, project_id)
    task = session.get(Task, payload["id"])
    task.source_cron_id = cron_id
    session.flush()
    return payload


def task_usage(session: Session, task_id: int, limit: int = 100) -> dict[str, Any]:
    rows = session.scalars(select(Usage).where(Usage.task_id == task_id).order_by(Usage.id.desc()).limit(limit))
    totals = session.execute(select(*_TOTAL_COLUMNS, func.coalesce(func.sum(Usage.cached_tokens), 0))
                             .where(Usage.task_id == task_id)).one()
    return {"task_id": task_id, "rows": [usage_dict(row) for row in rows],
            "totals": {**_totals_row(totals), "cached_tokens": int(totals[4])}}



def complete_task(session: Session, task_id: int, result: str) -> dict[str, Any] | None:
    task = session.get(Task, task_id)
    if task is None or task.status not in {"queued", "running", "blocked"}:
        return None
    task.status, task.result, task.finished_at = "done", result, utcnow()
    agent = session.get(Agent, task.agent_id)
    if agent is not None:
        agent.last_error_json = None
    session.flush()
    from .runtime import journal
    return {"task": journal.task_changed(session, task), "agent": agent_dict(agent) if agent else None}


def mark_task_resumable(session: Session, task_id: int) -> None:
    task = session.get(Task, task_id)
    if task and task.status in {"running", "blocked", "queued"}:
        task.status, task.resume = "queued", True
        session.flush()
        from .runtime import journal
        journal.task_changed(session, task)


def set_project_cloudflare(session: Session, project_id: int, **fields: str) -> dict[str, Any] | None:
    """Save only Cloudflare link fields; Vercel links remain independent."""
    project = session.get(Project, project_id)
    if project is None:
        return None
    allowed = {"cloudflare_project_name", "cloudflare_account_id", "cloudflare_deploy_root", "cloudflare_url"}
    if not set(fields) <= allowed:
        raise ValueError("Unknown Cloudflare link field")
    for key, value in fields.items():
        setattr(project, key, str(value).strip())
    session.flush()
    return project_dict(project)
