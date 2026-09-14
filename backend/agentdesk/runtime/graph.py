"""Persisted dependency constraints; graph scheduling is owned by the orchestrator."""
from __future__ import annotations
import json
import math
from sqlalchemy import select
from ..models import Task, Agent, Project
from . import journal

TERMINAL = {"done", "failed", "cancelled"}


def validate(session, task_id: int | None, project_id: int | None, depends_on: list[int], parent_task_id: int | None) -> None:
    if len(depends_on) > 100 or len(set(depends_on)) != len(depends_on):
        raise ValueError("Dependencies must be unique (maximum 100)")
    for ident in [*depends_on, *([parent_task_id] if parent_task_id is not None else [])]:
        if not isinstance(ident, int) or isinstance(ident, bool) or ident <= 0:
            raise ValueError("Invalid task reference")
        other = session.get(Task, ident)
        if other is None or other.project_id != project_id:
            raise ValueError("Task references must exist in the same project")
        if ident == task_id:
            raise ValueError("Task graph would create a cycle")
    # Iterative traversal handles deep graphs without a Python recursion limit.
    for roots, parent in ((depends_on, False), ([parent_task_id] if parent_task_id else [], True)):
        pending, seen = list(roots), set()
        while pending:
            ident = pending.pop()
            if ident == task_id:
                raise ValueError("Task graph would create a cycle")
            if ident in seen:
                continue
            seen.add(ident)
            row = session.get(Task, ident)
            if row:
                pending.extend(([row.parent_task_id] if row.parent_task_id else []) if parent else json.loads(row.depends_on_json or "[]"))


def budget_value(value, *, tokens=False):
    if value is not None and (isinstance(value, bool) or not math.isfinite(value) or value < 0 or (tokens and not isinstance(value, int))):
        raise ValueError("Budget must be a finite nonnegative number")
    return value


def set_graph(session, task_id: int, depends_on: list[int], parent_task_id: int | None = None):
    row = session.get(Task, task_id)
    if row is None:
        raise ValueError("No such task")
    if row.status not in {"queued", "blocked"}:
        raise ValueError("Only queued tasks can change dependencies")
    validate(session, task_id, row.project_id, depends_on, parent_task_id)
    row.depends_on_json = json.dumps(depends_on)
    row.parent_task_id = parent_task_id
    session.flush()
    return journal.task_changed(session, row)


def readiness(session, ids: list[int]) -> list[dict]:
    from .. import store
    from ..schemas import task_dict
    out = []
    for row in session.scalars(select(Task).where(Task.id.in_(ids)).order_by(Task.priority, Task.id)):
        if row.status not in {"queued", "blocked"}:
            out.append(task_dict(row))
            continue
        dependencies = json.loads(row.depends_on_json or "[]")
        related = {r.id: r for r in session.scalars(select(Task).where(Task.id.in_(dependencies)))} if dependencies else {}
        failed = [i for i in dependencies if i not in related or related[i].status in {"failed", "cancelled"}]
        if failed and row.on_failure != "continue":
            result = store.fail_task(session, row.id, f"Dependency #{failed[0]} failed or was removed", "[blocked]")
            out.append(result["task"])
            continue
        blocked = [i for i in dependencies if i in related and related[i].status not in TERMINAL]
        wanted = "blocked" if blocked else "queued"
        if row.status != wanted or json.loads(row.blocked_on_json or "[]") != blocked:
            row.status, row.blocked_on_json = wanted, json.dumps(blocked)
            session.flush()
            payload = journal.task_changed(session, row)
        else:
            payload = task_dict(row)
        agent = session.get(Agent, row.agent_id)
        project = session.get(Project, row.project_id) if row.project_id else None
        payload["runnable"] = bool(agent and not agent.paused and (not project or project.status not in {"paused", "done"}) and not blocked)
        payload["max_parallel_agents"] = max(1, int(project.max_parallel_agents or 4)) if project else 64
        out.append(payload)
    return out


def descendants(session, task_id: int) -> list[int]:
    pending, found = [task_id], set()
    while pending:
        parent = pending.pop()
        for ident in session.scalars(select(Task.id).where(Task.parent_task_id == parent)):
            if ident not in found and ident != task_id:
                found.add(ident)
                pending.append(ident)
    return sorted(found, reverse=True)
