"""Project export: readable Markdown, or the full structured dump (v3 §9).

Neither format carries a secret: settings, API keys and channel credentials are never
read here. The Markdown is meant to be pasted into a document — headings, a task
table, and each agent's transcript with tool calls collapsed to one line apiece.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse

from .. import db, store

router = APIRouter(prefix="/api", tags=["export"])

MAX_TRACES_PER_AGENT = 400
MAX_TRACE_CHARS = 4_000
TRANSCRIPT_KINDS = ("user", "assistant", "final", "tool_call", "tool_result", "error", "compaction")


async def _gather(project_id: int) -> dict[str, Any]:
    project = await db.run_db(store.get_project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="No such project.")
    agents = await db.run_db(store.list_agents, project_id)
    transcripts: dict[int, list[dict[str, Any]]] = {}
    for agent in agents:
        transcripts[int(agent["id"])] = await db.run_db(
            store.list_traces, int(agent["id"]), None, MAX_TRACES_PER_AGENT
        )
    return {
        "project": {
            **project,
            "spend_month_usd": await db.run_db(store.month_spend, project_id),
        },
        "plan": await db.run_db(store.current_plan, project_id),
        "plans": await db.run_db(store.list_plans, project_id),
        "agents": agents,
        "tasks": await db.run_db(store.list_tasks, None, project_id, 500),
        "tasks_summary": await db.run_db(store.tasks_summary, project_id),
        "usage": await db.run_db(store.usage_summary, "all", None, project_id),
        "memories": await db.run_db(store.list_memories, f"project:{project_id}", 200),
        "transcripts": transcripts,
    }


@router.get("/projects/{project_id}/export.json")
async def export_project_json(project_id: int) -> dict[str, Any]:
    return await _gather(project_id)


@router.get("/projects/{project_id}/export.md", response_class=PlainTextResponse)
async def export_project_markdown(project_id: int) -> PlainTextResponse:
    data = await _gather(project_id)
    return PlainTextResponse(render_markdown(data), media_type="text/markdown; charset=utf-8")


# --------------------------------------------------------------------------- #
# Markdown
# --------------------------------------------------------------------------- #


def render_markdown(data: dict[str, Any]) -> str:
    project = data["project"]
    lines: list[str] = [f"# {project['name']}", ""]
    lines += _overview(project, data)
    lines += _plan(data.get("plan"))
    lines += _agents(data["agents"])
    lines += _tasks(data["tasks"])
    lines += _memories(data.get("memories") or [])
    for agent in data["agents"]:
        lines += _transcript(agent, data["transcripts"].get(int(agent["id"])) or [])
    return "\n".join(lines).rstrip() + "\n"


def _overview(project: dict[str, Any], data: dict[str, Any]) -> list[str]:
    budget = project.get("budget_usd")
    summary = data.get("tasks_summary") or {}
    total = (data.get("usage") or {}).get("total") or {}
    rows = [
        ("Status", str(project.get("status") or "")),
        ("Goal", _flat(project.get("goal") or "—")),
        ("Workspace", str(project.get("workspace_path") or "—")),
        ("Created", str(project.get("created_at") or "—")),
        ("Spend this month", _money(project.get("spend_month_usd")) + (f" of {_money(budget)}" if budget else "")),
        ("Spend all time", _money(total.get("cost_usd"))),
        (
            "Tasks",
            ", ".join(
                f"{count} {name}"
                for name, count in summary.items()
                if name != "total" and count
            )
            or "none",
        ),
    ]
    out = ["| Field | Value |", "|---|---|"]
    out += [f"| {name} | {_cell(value)} |" for name, value in rows]
    out.append("")
    return out


def _plan(plan: dict[str, Any] | None) -> list[str]:
    if not plan:
        return ["## Plan", "", "_No plan recorded._", ""]
    body = (plan.get("markdown") or "").strip() or "_The plan has no markdown body._"
    # Push the plan's own headings down a level so the export has one document outline.
    shifted = "\n".join(f"#{line}" if line.startswith("#") else line for line in body.split("\n"))
    return [f"## Plan (v{plan.get('version')})", "", shifted, ""]


def _agents(agents: list[dict[str, Any]]) -> list[str]:
    if not agents:
        return ["## Agents", "", "_No agents._", ""]
    out = ["## Agents", "", "| Agent | Role | Tier | Model | Skills | Status |", "|---|---|---|---|---|---|"]
    for agent in agents:
        skills = ", ".join(agent.get("skills") or []) or "—"
        status = agent.get("status") or ""
        if agent.get("paused"):
            status += " (paused)"
        out.append(
            f"| {_cell(agent.get('name'))} | {_cell(agent.get('role'))} | "
            f"{_cell(agent.get('recommended_tier'))} | "
            f"{_cell(agent.get('resolved_model') or agent.get('model'))} | "
            f"{_cell(skills)} | {_cell(status)} |"
        )
    out.append("")
    return out


def _tasks(tasks: list[dict[str, Any]]) -> list[str]:
    if not tasks:
        return ["## Tasks", "", "_No tasks._", ""]
    out = ["## Tasks", "", "| # | Task | Status | Created | Finished |", "|---|---|---|---|---|"]
    for task in sorted(tasks, key=lambda t: int(t["id"])):
        out.append(
            f"| {task['id']} | {_cell(task.get('title'))} | {_cell(task.get('status'))} | "
            f"{_cell(task.get('created_at'))} | {_cell(task.get('finished_at') or '—')} |"
        )
    out.append("")
    return out


def _memories(memories: list[dict[str, Any]]) -> list[str]:
    if not memories:
        return []
    out = ["## Project memory", ""]
    for item in memories:
        key = f"**{item['key']}** — " if item.get("key") else ""
        out.append(f"- {key}{_flat(item.get('content'))}")
    out.append("")
    return out


def _transcript(agent: dict[str, Any], traces: list[dict[str, Any]]) -> list[str]:
    out = [f"## Transcript — {agent.get('name')}", ""]
    if not traces:
        out += ["_Nothing recorded._", ""]
        return out
    for trace in traces:
        kind = str(trace.get("kind") or "")
        if kind not in TRANSCRIPT_KINDS:
            continue
        content = _trim(trace.get("content") or "")
        meta = trace.get("meta") or {}
        if kind == "tool_call":
            arguments = _flat(str(meta.get("arguments") or ""), 300)
            out.append(f"`→ {meta.get('tool') or content}` {arguments}".rstrip())
        elif kind == "tool_result":
            out.append(f"`← {meta.get('tool') or 'tool'}` {_flat(content, 300)}".rstrip())
        elif kind == "user":
            out += [f"**Instructions.** {content}", ""]
        elif kind == "final":
            out += ["**Result.**", "", content, ""]
        elif kind == "error":
            out += [f"**Error.** {_flat(content, 500)}", ""]
        elif kind == "compaction":
            out += [f"_{_flat(content, 300)}_", ""]
        else:
            out += [content, ""]
    out.append("")
    return out


# -- helpers ----------------------------------------------------------------- #


def _flat(text: Any, limit: int = 400) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _trim(text: str) -> str:
    return text if len(text) <= MAX_TRACE_CHARS else text[:MAX_TRACE_CHARS] + "\n\n[…truncated]"


def _cell(value: Any) -> str:
    """One table cell: single line, pipes escaped so the table survives."""
    return _flat(value, 200).replace("|", "\\|") or "—"


def _money(value: Any) -> str:
    return f"${float(value or 0.0):,.2f}"
