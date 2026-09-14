"""Workflows: visual pipelines the project's agents run (v3.6 §27).

A workflow is a DAG. ``start`` begins it, ``step`` gives one agent one instruction,
``gate`` stops for the user, ``branch`` asks the model a yes/no question about the last
output, ``join`` waits for several branches and ``end`` finishes the run. Successors run
concurrently; every node transition rewrites :attr:`WorkflowRun.state_json` and
publishes ``workflow_run`` so the editor's run overlay follows along live.

Three seams the rest of the runtime uses:

* :func:`validate` / :func:`normalise` — the graph rules, shared by the API, the
  Administrator's ``create_workflow`` tool and the engine itself.
* :func:`start_run` / :func:`cancel_run` — one asyncio task per run, kept in a registry.
* :func:`sync_schedules` — the ``wf-<id>`` timers, at startup and after every change.

Approvals are deferred (§27.3): a ``gate`` files ``workflow_gate`` and waits on a future
resolved by its decision handler, and a schedule the Administrator proposed files
``workflow_schedule`` and only starts firing once the user says yes.
"""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import suppress
from typing import Any

from .. import config, db, store
from ..events import bus
from ..models import iso_utc, utcnow
from . import approvals
from .inbox import orchestrator, publish_state, publish_task

log = logging.getLogger("agentdesk.workflows")

NODE_TYPES: tuple[str, ...] = ("start", "step", "gate", "branch", "join", "end")
ON_FAIL_POLICIES: tuple[str, ...] = ("stop", "continue", "retry")
WORKFLOW_STATUSES: tuple[str, ...] = ("active", "paused", "draft")
TRIGGER_TYPES: tuple[str, ...] = ("manual", "schedule", "event")
EVENT_SOURCES: tuple[str, ...] = ("github_issue", "github_pr", "message", "memory", "task_done")

#: Run statuses, and the ones that mean "this run is over".
RUN_STATUSES: tuple[str, ...] = ("queued", "running", "waiting", "done", "failed", "cancelled")
TERMINAL_RUN_STATUSES = frozenset({"done", "failed", "cancelled"})

#: How long one step's task may take before the engine gives up on it (§27.2).
STEP_TIMEOUT = 1800.0

#: Per-upstream-output cap in a step's "Context from previous steps" section (§27.2).
MAX_CONTEXT_CHARS = 4000

#: ``on_fail: "retry"`` without a ``retries`` number.
DEFAULT_RETRIES = 1

GATE_TOOL = "workflow_gate"
SCHEDULE_TOOL = "workflow_schedule"

#: Result prefixes the runner uses for a task that did not produce a real answer.
FAILURE_PREFIXES: tuple[str, ...] = ("[failed]", "[timeout]", "[cancelled]", "[error]", "[stopped]")

#: The branch judge's system prompt. It contains the words "workflow branch" on purpose:
#: :mod:`agentdesk.providers.mock_provider` keys its offline answer off them.
BRANCH_SYSTEM = (
    "You are the workflow branch judge. The previous part of a pipeline has just produced "
    "the output below and the workflow asks one yes/no question about it. Answer with "
    "exactly one word: yes or no. No explanation, no punctuation."
)

#: First line of every step's instructions — the same words the mock provider looks for.
STEP_MARKER = "Workflow step:"

_YES = frozenset({"yes", "y", "true", "affirmative", "approved", "pass", "passed", "ok"})
_NO = frozenset({"no", "n", "false", "negative", "denied", "fail", "failed", "reject", "rejected"})
_WORD_RE = re.compile(r"[a-z]+")

#: run id -> the asyncio task executing it, so :func:`cancel_run` can stop it.
_tasks: dict[int, asyncio.Task[None]] = {}

#: approval id -> future resolved with the user's decision on one ``gate`` node.
_gate_waiters: dict[int, asyncio.Future[str]] = {}


# --------------------------------------------------------------------------- #
# Graph shape
# --------------------------------------------------------------------------- #


def _nodes(graph: Any) -> list[dict[str, Any]]:
    raw = (graph or {}).get("nodes") if isinstance(graph, dict) else None
    return [n for n in raw if isinstance(n, dict)] if isinstance(raw, list) else []


def _edges(graph: Any) -> list[dict[str, Any]]:
    raw = (graph or {}).get("edges") if isinstance(graph, dict) else None
    return [e for e in raw if isinstance(e, dict)] if isinstance(raw, list) else []


def _node_type(node: dict[str, Any]) -> str:
    return str(node.get("type") or "step").strip().lower()


def _on_fail(node: dict[str, Any]) -> str:
    policy = str(node.get("on_fail") or "stop").strip().lower()
    return policy if policy in ON_FAIL_POLICIES else "stop"


def _retries(node: dict[str, Any]) -> int:
    """``retries``, defaulting to one. An explicit ``0`` is honoured, and 5 is the cap."""
    raw = node.get("retries")
    if raw is None or raw == "":
        return DEFAULT_RETRIES
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_RETRIES
    return max(0, min(value, 5))


def _label(edge: dict[str, Any]) -> str:
    return str(edge.get("label") or "").strip().lower()


def validate(graph: Any) -> list[str]:
    """Every problem with a graph, in the words the editor shows (§27.1).

    Cycles are not allowed in this version: a retry loop is ``on_fail: "retry"``.
    """
    errors: list[str] = []
    nodes = _nodes(graph)
    edges = _edges(graph)
    if not nodes:
        return ["The workflow has no nodes — add a start and an end."]

    ids: list[str] = []
    for index, node in enumerate(nodes, start=1):
        node_id = str(node.get("id") or "").strip()
        if not node_id:
            errors.append(f"Node {index} ({_node_type(node) or 'step'}) has no id.")
            continue
        if node_id in ids:
            errors.append(f"Two nodes share the id '{node_id}'.")
        ids.append(node_id)
    by_id = {str(n.get("id") or ""): n for n in nodes}

    starts = [n for n in nodes if _node_type(n) == "start"]
    if not starts:
        errors.append("The workflow needs exactly one start node.")
    elif len(starts) > 1:
        errors.append(f"The workflow has {len(starts)} start nodes — it needs exactly one.")
    if not [n for n in nodes if _node_type(n) == "end"]:
        errors.append("The workflow needs at least one end node.")

    outgoing: dict[str, list[dict[str, Any]]] = {node_id: [] for node_id in by_id}
    incoming: dict[str, list[dict[str, Any]]] = {node_id: [] for node_id in by_id}
    for index, edge in enumerate(edges, start=1):
        source = str(edge.get("from") or "").strip()
        target = str(edge.get("to") or "").strip()
        name = str(edge.get("id") or f"edge {index}")
        if source not in by_id or target not in by_id:
            errors.append(f"Edge {name} connects a node that does not exist.")
            continue
        if source == target:
            errors.append(f"Edge {name} connects '{source}' to itself.")
            continue
        outgoing[source].append(edge)
        incoming[target].append(edge)

    for node in nodes:
        node_id = str(node.get("id") or "")
        kind = _node_type(node)
        title = str(node.get("title") or node_id or kind)
        if kind not in NODE_TYPES:
            errors.append(f"'{title}' has an unknown type '{kind}'.")
            continue
        if kind == "step" and not (node.get("agent_id") or str(node.get("agent_name") or "").strip()):
            errors.append(f"Step '{title}' has no agent.")
        if kind == "branch":
            if not str(node.get("condition") or "").strip():
                errors.append(f"Branch '{title}' has no condition — it needs a yes/no question.")
            labels = sorted(_label(e) for e in outgoing.get(node_id, []))
            if labels != ["no", "yes"]:
                errors.append(
                    f"Branch '{title}' needs exactly two outgoing edges labelled 'yes' and 'no'."
                )
        if kind == "join" and not incoming.get(node_id):
            errors.append(f"Join '{title}' has nothing coming into it.")
        if kind == "end" and outgoing.get(node_id):
            errors.append(f"End '{title}' cannot have outgoing edges.")
        if kind == "start" and incoming.get(node_id):
            errors.append(f"Start '{title}' cannot have incoming edges.")

    if starts:
        start_id = str(starts[0].get("id") or "")
        seen = {start_id}
        queue = [start_id]
        while queue:
            current = queue.pop()
            for edge in outgoing.get(current, []):
                target = str(edge["to"])
                if target not in seen:
                    seen.add(target)
                    queue.append(target)
        for node in nodes:
            node_id = str(node.get("id") or "")
            if node_id and node_id not in seen:
                title = str(node.get("title") or node_id)
                errors.append(f"'{title}' cannot be reached from the start.")

    cycle = _find_cycle(by_id, outgoing)
    if cycle:
        errors.append(
            "The workflow has a loop (" + " → ".join(cycle) + "). Use on_fail: retry instead."
        )
    return errors


def _find_cycle(
    by_id: dict[str, dict[str, Any]], outgoing: dict[str, list[dict[str, Any]]]
) -> list[str]:
    """The first cycle found, as a list of node ids, else ``[]`` (iterative DFS)."""
    state: dict[str, int] = {}  # 0 unseen, 1 on the stack, 2 finished

    for root in by_id:
        if state.get(root):
            continue
        stack: list[tuple[str, int]] = [(root, 0)]
        path: list[str] = []
        while stack:
            node_id, index = stack.pop()
            if index == 0:
                if state.get(node_id) == 2:
                    continue
                state[node_id] = 1
                path.append(node_id)
            edges = outgoing.get(node_id, [])
            if index < len(edges):
                stack.append((node_id, index + 1))
                target = str(edges[index]["to"])
                if state.get(target) == 1:
                    return path[path.index(target) :] + [target]
                if state.get(target) != 2:
                    stack.append((target, 0))
                continue
            state[node_id] = 2
            if path and path[-1] == node_id:
                path.pop()
    return []


def normalise(graph: Any, agents: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Fill a graph in: ids, defaults, and ``agent_name`` resolved to ``agent_id``.

    Positions are left exactly as they came (``None`` included — the editor lays those
    out with dagre), so normalising never moves a node the user placed by hand.
    """
    by_name = {
        str(a.get("name") or "").strip().lower(): a for a in (agents or []) if a.get("name")
    }
    by_agent_id = {int(a["id"]): a for a in (agents or []) if a.get("id")}

    nodes: list[dict[str, Any]] = []
    used: set[str] = set()
    for index, raw in enumerate(_nodes(graph), start=1):
        node = dict(raw)
        kind = _node_type(node)
        node["type"] = kind if kind in NODE_TYPES else "step"
        node_id = str(node.get("id") or "").strip() or f"{node['type']}-{index}"
        while node_id in used:
            node_id = f"{node_id}-{index}"
        used.add(node_id)
        node["id"] = node_id
        node["title"] = str(node.get("title") or "").strip() or _default_title(node["type"], index)
        node["position"] = _position(node.get("position"))

        if node["type"] == "step":
            node["instructions"] = str(node.get("instructions") or "")
            node["on_fail"] = _on_fail(node)
            node["retries"] = _retries(node)
            agent = _match_agent(node, by_name, by_agent_id)
            node["agent_id"] = int(agent["id"]) if agent else (node.get("agent_id") or None)
            node["agent_name"] = str(agent["name"]) if agent else (node.get("agent_name") or None)
        elif node["type"] == "branch":
            node["condition"] = str(node.get("condition") or "").strip()
        nodes.append(node)

    edges: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(_edges(graph), start=1):
        edge = dict(raw)
        edge_id = str(edge.get("id") or "").strip() or f"e{index}"
        while edge_id in seen:
            edge_id = f"{edge_id}-{index}"
        seen.add(edge_id)
        edge["id"] = edge_id
        edge["from"] = str(edge.get("from") or "").strip()
        edge["to"] = str(edge.get("to") or "").strip()
        label = _label(edge)
        edge["label"] = label or None
        edges.append(edge)
    return {"nodes": nodes, "edges": edges}


def _match_agent(
    node: dict[str, Any],
    by_name: dict[str, dict[str, Any]],
    by_agent_id: dict[int, dict[str, Any]],
) -> dict[str, Any] | None:
    """The project agent a step points at, by id first and then by name."""
    raw_id = node.get("agent_id")
    if raw_id:
        try:
            found = by_agent_id.get(int(raw_id))
        except (TypeError, ValueError):
            found = None
        if found is not None:
            return found
    name = str(node.get("agent_name") or "").strip().lower()
    return by_name.get(name)


def _default_title(kind: str, index: int) -> str:
    return {
        "start": "Start",
        "end": "End",
        "join": "Join",
        "gate": "Your approval",
        "branch": "Decision",
    }.get(kind, f"Step {index}")


def _position(raw: Any) -> dict[str, float] | None:
    if not isinstance(raw, dict):
        return None
    try:
        return {"x": float(raw.get("x", 0.0)), "y": float(raw.get("y", 0.0))}
    except (TypeError, ValueError):
        return None


def normalise_trigger(raw: Any) -> dict[str, Any]:
    """A trigger dict the engine and the UI can both rely on (§27.1)."""
    trigger = raw if isinstance(raw, dict) else {}
    kind = str(trigger.get("type") or "manual").strip().lower()
    if kind not in TRIGGER_TYPES:
        kind = "manual"
    if kind == "schedule":
        from . import scheduler

        expression = str(trigger.get("cron_expr") or "").strip()
        return {
            "type": "schedule",
            "cron_expr": expression,
            "human_freq": str(trigger.get("human_freq") or "").strip()
            or (scheduler.human_freq(expression) if expression else ""),
        }
    if kind == "event":
        source = str(trigger.get("source") or "").strip().lower()
        payload = trigger.get("filter")
        return {
            "type": "event",
            "source": source if source in EVENT_SOURCES else "message",
            "filter": payload if isinstance(payload, dict) else {},
        }
    return {"type": "manual"}


def trigger_errors(trigger: dict[str, Any]) -> list[str]:
    """Why a trigger cannot be saved (only the cron expression can be wrong)."""
    if trigger.get("type") != "schedule":
        return []
    from . import scheduler

    expression = str(trigger.get("cron_expr") or "").strip()
    if not expression:
        return ["A schedule trigger needs a 5-field cron expression."]
    if not scheduler.validate(expression):
        return [f"'{expression}' is not a valid 5-field cron expression."]
    return []


# --------------------------------------------------------------------------- #
# Templates (§27.5)
# --------------------------------------------------------------------------- #

TEMPLATES: list[dict[str, str]] = [
    {
        "id": "blank",
        "name": "Blank",
        "description": "Just a start and an end — add the steps yourself.",
    },
    {
        "id": "linear",
        "name": "Linear pipeline",
        "description": "One step per agent, in order: research → draft → review → publish.",
    },
    {
        "id": "review-loop",
        "name": "Review loop",
        "description": "Draft, review, then branch: publish behind your approval, or revise.",
    },
    {
        "id": "parallel-merge",
        "name": "Parallel research + merge",
        "description": "Two agents work at the same time, a join merges them, one writes it up.",
    },
]

TEMPLATE_IDS: tuple[str, ...] = tuple(t["id"] for t in TEMPLATES)


def _step(node_id: str, title: str, agent: dict[str, Any] | None, instructions: str) -> dict[str, Any]:
    return {
        "id": node_id,
        "type": "step",
        "title": title,
        "agent_id": int(agent["id"]) if agent else None,
        "agent_name": str(agent["name"]) if agent else None,
        "instructions": instructions,
        "on_fail": "stop",
        "retries": DEFAULT_RETRIES,
        "position": None,
    }


def _plain(node_id: str, kind: str, title: str, **extra: Any) -> dict[str, Any]:
    return {"id": node_id, "type": kind, "title": title, "position": None, **extra}


def _edge(edge_id: str, source: str, target: str, label: str | None = None) -> dict[str, Any]:
    return {"id": edge_id, "from": source, "to": target, "label": label}


def template_graph(template: str, agents: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """A starter graph built from the project's agents (§27.5).

    Positions are left null — the editor lays the nodes out with dagre. A template that
    would need an agent the project does not have falls back to the blank pipeline, so
    what comes back always validates.
    """
    workers = [a for a in (agents or []) if str(a.get("kind") or "worker") == "worker"]
    chosen = str(template or "blank").strip().lower()
    if chosen not in TEMPLATE_IDS:
        chosen = "blank"
    if not workers and chosen != "blank":
        log.info("template %r needs an agent — starting from a blank pipeline instead", chosen)
        chosen = "blank"

    def agent_at(index: int) -> dict[str, Any]:
        return workers[index % len(workers)]

    if chosen == "linear":
        titles = ["Research", "Draft", "Review", "Publish"]
        count = max(2, min(len(workers), 4))
        nodes = [_plain("start", "start", "Start")]
        edges = [_edge("e1", "start", "step-1")]
        for index in range(count):
            node_id = f"step-{index + 1}"
            title = titles[index] if index < len(titles) else f"Step {index + 1}"
            nodes.append(
                _step(
                    node_id,
                    title,
                    agent_at(index),
                    f"{title} for this workflow. Use the context from the previous steps.",
                )
            )
            target = f"step-{index + 2}" if index + 1 < count else "end"
            edges.append(_edge(f"e{index + 2}", node_id, target))
        nodes.append(_plain("end", "end", "Done"))
        return {"nodes": nodes, "edges": edges}

    if chosen == "review-loop":
        author, reviewer = agent_at(0), agent_at(1)
        nodes = [
            _plain("start", "start", "Start"),
            _step("draft", "Draft", author, "Write the first version."),
            _step("review", "Review", reviewer, "Review the draft. Say clearly whether it is ready."),
            _plain(
                "check",
                "branch",
                "Ready to publish?",
                condition="Does the review say the draft is ready to publish?",
            ),
            _plain("gate", "gate", "Publish?"),
            _step("publish", "Publish", author, "Publish the approved version."),
            _step("revise", "Revise", author, "Apply the review's feedback and say what changed."),
            _plain("end", "end", "Done"),
        ]
        edges = [
            _edge("e1", "start", "draft"),
            _edge("e2", "draft", "review"),
            _edge("e3", "review", "check"),
            _edge("e4", "check", "gate", "yes"),
            _edge("e5", "check", "revise", "no"),
            _edge("e6", "gate", "publish"),
            _edge("e7", "publish", "end"),
            _edge("e8", "revise", "end"),
        ]
        return {"nodes": nodes, "edges": edges}

    if chosen == "parallel-merge":
        first, second, writer = agent_at(0), agent_at(1), agent_at(2)
        nodes = [
            _plain("start", "start", "Start"),
            _step("research-a", "Research (A)", first, "Research your half and report the findings."),
            _step("research-b", "Research (B)", second, "Research your half and report the findings."),
            _plain("merge", "join", "Merge"),
            _step("summarise", "Summarise", writer, "Merge both research reports into one summary."),
            _plain("end", "end", "Done"),
        ]
        edges = [
            _edge("e1", "start", "research-a"),
            _edge("e2", "start", "research-b"),
            _edge("e3", "research-a", "merge"),
            _edge("e4", "research-b", "merge"),
            _edge("e5", "merge", "summarise"),
            _edge("e6", "summarise", "end"),
        ]
        return {"nodes": nodes, "edges": edges}

    return {
        "nodes": [_plain("start", "start", "Start"), _plain("end", "end", "Done")],
        "edges": [_edge("e1", "start", "end")],
    }


# --------------------------------------------------------------------------- #
# CRUD (the API, the Administrator's tools and `operate_agentdesk` all land here)
# --------------------------------------------------------------------------- #


class WorkflowError(ValueError):
    """A graph or trigger the engine refuses. ``errors`` is the list the UI shows."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors) or "the workflow is not valid.")
        self.errors = list(errors)


def _publish_workflow(workflow: dict[str, Any]) -> None:
    bus.publish("workflow", workflow=workflow)


def _publish_run(run: dict[str, Any] | None) -> None:
    if run is not None:
        bus.publish("workflow_run", run=run)


async def _project_agents(project_id: int | None) -> list[dict[str, Any]]:
    if not project_id:
        return []
    return await db.run_db(store.list_agents, int(project_id))


async def create(
    project_id: int,
    name: str,
    description: str = "",
    trigger: dict[str, Any] | None = None,
    graph: dict[str, Any] | None = None,
    template: str = "",
    created_by: str = "user",
    status: str = "active",
    schedule_approved: bool | None = None,
) -> dict[str, Any]:
    """Create a workflow. Raises :class:`WorkflowError` when the graph does not hold up.

    A schedule the **user** set is live immediately; one the **Administrator** proposed is
    saved with ``schedule_approved=False`` and files a ``workflow_schedule`` approval.
    """
    project = await db.run_db(store.get_project, int(project_id))
    if project is None:
        raise LookupError(f"there is no project {project_id}.")
    agents = await _project_agents(int(project_id))
    shape = graph if graph else template_graph(template or "blank", agents)
    normalised = normalise(shape, agents)
    wanted = normalise_trigger(trigger)
    errors = validate(normalised) + trigger_errors(wanted)
    if errors:
        raise WorkflowError(errors)

    approved = (
        bool(schedule_approved)
        if schedule_approved is not None
        else (created_by != "administrator")
    )
    workflow = await db.run_db(
        store.create_workflow,
        int(project_id),
        str(name).strip() or "Workflow",
        description or "",
        wanted,
        normalised,
        status if status in WORKFLOW_STATUSES else "active",
        created_by,
        approved and wanted["type"] == "schedule",
    )
    workflow = await _after_change(workflow)
    if wanted["type"] == "schedule" and not workflow["schedule_approved"]:
        await file_schedule_approval(workflow)
    return workflow


async def update(
    workflow_id: int,
    name: str | None = None,
    description: str | None = None,
    trigger: dict[str, Any] | None = None,
    graph: dict[str, Any] | None = None,
    status: str | None = None,
    by: str = "user",
) -> dict[str, Any] | None:
    """Change a workflow (validating, bumping the version when the shape changed).

    A schedule the user sets in the UI is approved on the spot; one the Administrator
    changes files a fresh ``workflow_schedule`` approval and stays inert until it is
    decided.
    """
    existing = await db.run_db(store.get_workflow, int(workflow_id))
    if existing is None:
        return None
    agents = await _project_agents(existing.get("project_id"))
    fields: dict[str, Any] = {}
    errors: list[str] = []

    if graph is not None:
        normalised = normalise(graph, agents)
        errors += validate(normalised)
        fields["graph"] = normalised
    wanted: dict[str, Any] | None = None
    if trigger is not None:
        wanted = normalise_trigger(trigger)
        errors += trigger_errors(wanted)
        fields["trigger"] = wanted
    if errors:
        raise WorkflowError(errors)

    if name is not None and str(name).strip():
        fields["name"] = str(name).strip()
    if description is not None:
        fields["description"] = description
    if status is not None:
        if status not in WORKFLOW_STATUSES:
            raise WorkflowError([f"'{status}' is not a workflow status."])
        fields["status"] = status

    changed_shape = "graph" in fields or "trigger" in fields
    if wanted is not None:
        schedule_changed = wanted != (existing.get("trigger") or {})
        if wanted["type"] != "schedule":
            fields["schedule_approved"] = False
        elif by != "administrator":
            fields["schedule_approved"] = True
        elif schedule_changed:
            fields["schedule_approved"] = False
    if not fields:
        return existing

    workflow = await db.run_db(
        store.update_workflow, int(workflow_id), changed_shape, **fields
    )
    if workflow is None:
        return None
    workflow = await _after_change(workflow)
    if (
        wanted is not None
        and wanted["type"] == "schedule"
        and not workflow["schedule_approved"]
    ):
        await file_schedule_approval(workflow)
    return workflow


async def _after_change(workflow: dict[str, Any]) -> dict[str, Any]:
    """Re-register the timer, publish ``workflow`` and refresh the state snapshot."""
    from . import scheduler

    scheduler.register_workflow(workflow)
    _publish_workflow(workflow)
    await publish_state()
    return workflow


async def remove(workflow_id: int) -> bool:
    """Delete a workflow: cancel its runs, drop its timer, tell the UI."""
    from . import scheduler

    for run in await db.run_db(store.list_workflow_runs, int(workflow_id), 200):
        if run["status"] not in TERMINAL_RUN_STATUSES:
            await cancel_run(int(run["id"]))
    removed = await db.run_db(store.delete_workflow, int(workflow_id))
    if removed is None:
        return False
    scheduler.unregister_workflow(int(workflow_id))
    bus.publish("workflow", workflow={"id": int(workflow_id), "deleted": True})
    await publish_state()
    return True


async def set_status(workflow_id: int, status: str) -> dict[str, Any] | None:
    """``pause`` / ``resume`` — a paused workflow keeps its timer but skips every fire."""
    return await update(int(workflow_id), status=status)


async def detail(workflow_id: int) -> dict[str, Any] | None:
    return await db.run_db(store.workflow_detail, int(workflow_id))


async def list_for_project(project_id: int) -> list[dict[str, Any]]:
    return await db.run_db(store.list_workflows, int(project_id))


async def list_for_state(project_id: int) -> list[dict[str, Any]]:
    """The compact summaries ``/api/state`` puts on each project (§27.5)."""
    return await db.run_db(store.workflow_summaries, int(project_id))


async def runs(workflow_id: int, limit: int = 20) -> list[dict[str, Any]]:
    return await db.run_db(store.list_workflow_runs, int(workflow_id), limit)


# --------------------------------------------------------------------------- #
# Schedules (§27.2 / §27.3)
# --------------------------------------------------------------------------- #


async def file_schedule_approval(workflow: dict[str, Any]) -> dict[str, Any] | None:
    """Ask the user to allow this workflow's schedule (deferred approval)."""
    trigger = workflow.get("trigger") or {}
    administrator = await db.run_db(store.get_agent_by_kind, "administrator")
    if administrator is None:  # pragma: no cover - the core agents always exist
        log.warning("no Administrator agent — workflow %s cannot ask for its schedule", workflow["id"])
        return None
    return await approvals.file_deferred(
        agent_id=int(administrator["id"]),
        tool=SCHEDULE_TOOL,
        arguments={
            "workflow_id": int(workflow["id"]),
            "name": workflow["name"],
            "cron_expr": str(trigger.get("cron_expr") or ""),
            "human_freq": str(trigger.get("human_freq") or ""),
        },
        reason="schedules recurring work",
        project_id=workflow.get("project_id"),
    )


async def approve_schedule(workflow_id: int) -> dict[str, Any] | None:
    """The user allowed the schedule: mark it approved and start the timer."""
    workflow = await db.run_db(store.update_workflow, int(workflow_id), False, schedule_approved=True)
    if workflow is None:
        return None
    log.info("workflow %s schedule approved (%s)", workflow_id, (workflow["trigger"] or {}).get("human_freq"))
    return await _after_change(workflow)


async def reject_schedule(workflow_id: int) -> dict[str, Any] | None:
    """The user said no: the trigger reverts to manual and the timer goes away."""
    workflow = await db.run_db(
        store.update_workflow,
        int(workflow_id),
        False,
        trigger={"type": "manual"},
        schedule_approved=False,
    )
    if workflow is None:
        return None
    log.info("workflow %s schedule rejected — back to manual", workflow_id)
    return await _after_change(workflow)


async def decide_schedule(workflow_id: int, status: str) -> dict[str, Any] | None:
    """``POST …/schedule/approve|reject``: decide the approval if there is one.

    Deciding it runs the same handler the bell would, so the two paths cannot drift.
    """
    pending = await db.run_db(store.list_approvals, "pending")
    for approval in pending:
        if approval["tool"] != SCHEDULE_TOOL:
            continue
        if int((approval.get("arguments") or {}).get("workflow_id") or 0) != int(workflow_id):
            continue
        await approvals.decide(int(approval["id"]), status, decided_via="ui")
        return await detail(int(workflow_id))
    return await (approve_schedule if status == "approved" else reject_schedule)(int(workflow_id))


async def settle_orphaned_runs() -> list[int]:
    """Close runs that were in flight when the app stopped (startup).

    The engine task died with the process, so a run left ``running`` or ``waiting`` would
    sit there for ever. They are marked cancelled — with the reason — and any gate they
    were waiting on is retired, since approving it could no longer wake anything.
    """
    settled: list[int] = []
    for run in await db.run_db(store.active_workflow_runs):
        run_id = int(run["id"])
        if run_id in _tasks:  # pragma: no cover - nothing is running at startup
            continue
        nodes = dict((run.get("state") or {}).get("nodes") or {})
        for node in nodes.values():
            if node.get("status") == "waiting" and node.get("approval_id"):
                await _cancel_gate(int(node["approval_id"]))
            if node.get("status") in ("running", "waiting"):
                node["status"] = "failed"
                node["error"] = "the app restarted while this run was in flight."
                node["finished_at"] = _stamp()
            elif node.get("status") == "pending":
                node["status"] = "skipped"
        updated = await db.run_db(
            store.update_workflow_run,
            run_id,
            "cancelled",
            {"nodes": nodes, "outputs": dict((run.get("state") or {}).get("outputs") or {}), "current": []},
            "the app restarted while this run was in flight.",
            True,
        )
        _publish_run(updated)
        settled.append(run_id)
    if settled:
        log.info("settled %s workflow run(s) left over from the last process", len(settled))
    return settled


async def sync_schedules() -> list[int]:
    """(Re)register every approved schedule; drop the rest. Startup + after updates."""
    from . import scheduler

    registered: list[int] = []
    for workflow in await db.run_db(store.list_workflows):
        if scheduler.register_workflow(workflow):
            registered.append(int(workflow["id"]))
        else:
            scheduler.unregister_workflow(int(workflow["id"]))
    if registered:
        log.info("workflow schedules registered: %s", ", ".join(f"wf-{i}" for i in registered))
    return registered


async def fire_schedule(workflow_id: int) -> dict[str, Any] | None:
    """The ``wf-<id>`` job: start a run unless something is paused (§27.2)."""
    from . import scheduler

    workflow = await db.run_db(store.get_workflow, int(workflow_id))
    if workflow is None:
        log.info("workflow %s is gone — dropping its schedule", workflow_id)
        scheduler.unregister_workflow(int(workflow_id))
        return None
    trigger = workflow.get("trigger") or {}
    if trigger.get("type") != "schedule" or not workflow.get("schedule_approved"):
        scheduler.unregister_workflow(int(workflow_id))
        return None
    if workflow["status"] == "paused":
        log.info("workflow %s skipped: it is paused", workflow_id)
        return None
    project = await db.run_db(store.get_project, int(workflow["project_id"]))
    if project is not None and project["status"] == "paused":
        log.info("workflow %s skipped: project %s is paused", workflow_id, project["id"])
        return None
    return await start_run(int(workflow_id), "schedule")


# --------------------------------------------------------------------------- #
# The engine (§27.2)
# --------------------------------------------------------------------------- #


def initial_state(graph: dict[str, Any]) -> dict[str, Any]:
    return {
        "nodes": {str(n["id"]): {"status": "pending"} for n in _nodes(graph) if n.get("id")},
        "outputs": {},
        "current": [],
    }


class _Run:
    """One run in flight: the graph, the state overlay and how to save it."""

    def __init__(self, run: dict[str, Any], workflow: dict[str, Any], graph: dict[str, Any]) -> None:
        self.run_id = int(run["id"])
        self.workflow = workflow
        self.graph = graph
        self.nodes: dict[str, dict[str, Any]] = {str(n["id"]): n for n in _nodes(graph)}
        self.edges: list[dict[str, Any]] = _edges(graph)
        state = run.get("state") or {}
        self.state: dict[str, Any] = {
            "nodes": dict(state.get("nodes") or {}),
            "outputs": dict(state.get("outputs") or {}),
            "current": list(state.get("current") or []),
        }
        for node_id in self.nodes:
            self.state["nodes"].setdefault(node_id, {"status": "pending"})
        #: Edge ids the branch decisions did not take.
        self.untaken: set[str] = set()
        self.error = ""

    # -- state ------------------------------------------------------------- #

    def node_state(self, node_id: str) -> dict[str, Any]:
        return self.state["nodes"].setdefault(node_id, {"status": "pending"})

    def incoming(self, node_id: str) -> list[dict[str, Any]]:
        return [e for e in self.edges if str(e.get("to")) == node_id]

    def outgoing(self, node_id: str) -> list[dict[str, Any]]:
        return [e for e in self.edges if str(e.get("from")) == node_id]

    def title(self, node_id: str) -> str:
        node = self.nodes.get(node_id) or {}
        return str(node.get("title") or node_id)

    async def save(self, status: str | None = None, finished: bool = False) -> dict[str, Any] | None:
        self.state["current"] = [
            node_id
            for node_id, node in self.state["nodes"].items()
            if node.get("status") in ("running", "waiting")
        ]
        run = await db.run_db(
            store.update_workflow_run,
            self.run_id,
            status,
            self.state,
            self.error or None,
            finished,
        )
        _publish_run(run)
        return run


async def start_run(workflow_id: int, trigger: str = "manual") -> dict[str, Any] | None:
    """Create a run and execute it in the background (§27.2)."""
    workflow = await db.run_db(store.get_workflow, int(workflow_id))
    if workflow is None:
        return None
    graph = normalise(workflow["graph"], await _project_agents(workflow.get("project_id")))
    run = await db.run_db(
        store.create_workflow_run, int(workflow_id), trigger, initial_state(graph)
    )
    if run is None:  # pragma: no cover - the workflow was read a line ago
        return None
    _publish_run(run)

    errors = validate(graph)
    if errors:
        run = await db.run_db(
            store.update_workflow_run,
            int(run["id"]),
            "failed",
            initial_state(graph),
            "; ".join(errors),
            True,
        )
        _publish_run(run)
        log.warning("workflow %s cannot run: %s", workflow_id, "; ".join(errors))
        return run

    task = asyncio.create_task(_execute(int(run["id"])), name=f"workflow-run-{run['id']}")
    _tasks[int(run["id"])] = task
    task.add_done_callback(_forget)
    return run


def _forget(task: asyncio.Task[None]) -> None:
    for run_id, candidate in list(_tasks.items()):
        if candidate is task:
            _tasks.pop(run_id, None)
    if task.cancelled():
        return
    exception = task.exception()
    if exception is not None:  # pragma: no cover - _execute catches its own errors
        log.warning("workflow run task failed: %s", exception)


def active_runs() -> list[int]:
    return [run_id for run_id, task in _tasks.items() if not task.done()]


async def shutdown() -> None:
    """Stop every in-flight run (called from the app's lifespan)."""
    for task in list(_tasks.values()):
        task.cancel()
    for task in list(_tasks.values()):
        with suppress(BaseException):  # draining on shutdown
            await task
    _tasks.clear()
    _gate_waiters.clear()


async def _execute(run_id: int) -> None:
    """Walk the graph. Every transition is written and published as it happens."""
    run = await db.run_db(store.get_workflow_run, run_id)
    if run is None:  # pragma: no cover - deleted between start_run and here
        return
    workflow = await db.run_db(store.get_workflow, int(run["workflow_id"]))
    if workflow is None:
        await db.run_db(
            store.update_workflow_run, run_id, "failed", None, "the workflow was deleted.", True
        )
        _publish_run(await db.run_db(store.get_workflow_run, run_id))
        return
    graph = normalise(workflow["graph"], await _project_agents(workflow.get("project_id")))
    ctx = _Run(run, workflow, graph)
    await ctx.save(status="running")

    try:
        outcome = await _drive(ctx)
    except asyncio.CancelledError:
        raise  # cancel_run writes the cancelled state
    except Exception as exc:  # noqa: BLE001 - a broken graph must not kill the loop
        log.exception("workflow run %s failed", run_id)
        ctx.error = ctx.error or f"{type(exc).__name__}: {exc}"
        outcome = "stop"

    status = {"end": "done", "ok": "done", "stop": "failed", "cancelled": "cancelled"}[outcome]
    for node_id, node in ctx.state["nodes"].items():
        if node.get("status") in ("pending", "running", "waiting"):
            node["status"] = "skipped" if node.get("status") == "pending" else "failed"
            node.setdefault("finished_at", _stamp())
            if node["status"] == "failed":
                node["error"] = node.get("error") or f"the run {status} before this finished."
            log.debug("workflow run %s left node %s %s", run_id, node_id, node["status"])
    # ``last_run_at`` is stamped *before* the run says it is over: "done" is what every
    # observer polls for, and a finished run next to a workflow that never ran is a lie.
    workflow = await db.run_db(store.mark_workflow_run, int(ctx.workflow["id"]))
    await ctx.save(status=status, finished=True)
    await _finish(ctx, status, workflow)


async def _finish(ctx: _Run, status: str, workflow: dict[str, Any] | None) -> None:
    """Publish the workflow and tell the user how its run went."""
    from . import notify as notify_bus

    if workflow is not None:
        _publish_workflow(workflow)
    await publish_state()
    name = ctx.workflow["name"]
    if status == "done":
        await notify_bus.notify(
            f"Workflow {name} finished",
            _last_outputs_summary(ctx),
            "info",
            {"type": "project", "id": ctx.workflow.get("project_id"), "tab": "workflows"},
        )
    elif status == "failed":
        await notify_bus.notify(
            f"Workflow {name} failed",
            _short(ctx.error, 300) or "A step failed and the workflow stopped.",
            "warning",
            {"type": "project", "id": ctx.workflow.get("project_id"), "tab": "workflows"},
        )
    log.info("workflow run %s %s (%s)", ctx.run_id, status, name)


async def _drive(ctx: _Run) -> str:
    """The scheduler loop: start every ready node, wait for whichever finishes first."""
    running: dict[str, asyncio.Task[str]] = {}
    outcome = "ok"
    try:
        while True:
            progressed = False
            for node_id in _ready(ctx, set(running)):
                if not _has_live_incoming(ctx, node_id):
                    await _skip(ctx, node_id)
                    progressed = True
                    continue
                state = ctx.node_state(node_id)
                state["status"] = "running"
                state["started_at"] = _stamp()
                running[node_id] = asyncio.create_task(
                    _run_node(ctx, ctx.nodes[node_id]), name=f"wf-{ctx.run_id}-{node_id}"
                )
                progressed = True
            if running:
                await ctx.save()
                done, _pending = await asyncio.wait(
                    set(running.values()), return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    node_id = next(nid for nid, candidate in running.items() if candidate is task)
                    running.pop(node_id, None)
                    result = task.result()
                    if result != "ok" and outcome == "ok":
                        outcome = result
                if outcome != "ok":
                    return outcome
                continue
            if not progressed:
                return outcome
    finally:
        # However we leave — a stopped run, a cancelled one, or a node that raised —
        # no node task outlives the loop that started it.
        for task in running.values():
            task.cancel()
        for task in running.values():
            with suppress(BaseException):  # the run is over either way
                await task


def _ready(ctx: _Run, busy: set[str]) -> list[str]:
    """Nodes whose every incoming edge has a resolved source (and are not running)."""
    out: list[str] = []
    for node_id in ctx.nodes:
        if node_id in busy or ctx.node_state(node_id).get("status") != "pending":
            continue
        if all(_resolved(ctx, str(e.get("from"))) for e in ctx.incoming(node_id)):
            out.append(node_id)
    return out


def _resolved(ctx: _Run, node_id: str) -> bool:
    return ctx.node_state(node_id).get("status") in ("done", "failed", "skipped")


def _has_live_incoming(ctx: _Run, node_id: str) -> bool:
    """Whether anything actually reached this node.

    The start node has no incoming edges. Everything else needs at least one edge the run
    took: a branch's untaken side, or a skipped predecessor, is dead — which is how the
    subtree behind the branch it did not take ends up ``skipped``. A node whose
    predecessor failed under ``on_fail: "continue"`` still runs.
    """
    edges = ctx.incoming(node_id)
    if not edges:
        return _node_type(ctx.nodes[node_id]) == "start"
    return any(_live(ctx, edge) for edge in edges)


def _live(ctx: _Run, edge: dict[str, Any]) -> bool:
    if str(edge.get("id")) in ctx.untaken:
        return False
    source = str(edge.get("from"))
    status = ctx.node_state(source).get("status")
    if status == "done":
        return True
    return status == "failed" and _on_fail(ctx.nodes.get(source) or {}) == "continue"


async def _skip(ctx: _Run, node_id: str) -> None:
    state = ctx.node_state(node_id)
    state["status"] = "skipped"
    state["finished_at"] = _stamp()
    await ctx.save()


async def _run_node(ctx: _Run, node: dict[str, Any]) -> str:
    """Run one node. Returns ``ok`` | ``end`` | ``stop`` | ``cancelled``."""
    kind = _node_type(node)
    if kind == "step":
        return await _run_step(ctx, node)
    if kind == "gate":
        return await _run_gate(ctx, node)
    if kind == "branch":
        return await _run_branch(ctx, node)
    if kind == "end":
        await _done(ctx, node, "")
        return "end"
    # start / join: nothing to do but let the successors go.
    await _done(ctx, node, "")
    return "ok"


async def _done(ctx: _Run, node: dict[str, Any], output: str) -> None:
    node_id = str(node["id"])
    state = ctx.node_state(node_id)
    state["status"] = "done"
    state["finished_at"] = _stamp()
    if output:
        state["output"] = _short(output, MAX_CONTEXT_CHARS)
        ctx.state["outputs"][node_id] = _short(output, MAX_CONTEXT_CHARS)
    await ctx.save()


async def _failed(ctx: _Run, node: dict[str, Any], error: str) -> str:
    """Apply ``on_fail``: ``continue`` carries on, everything else stops the run."""
    node_id = str(node["id"])
    state = ctx.node_state(node_id)
    state["status"] = "failed"
    state["error"] = _short(error, 1000)
    state["finished_at"] = _stamp()
    policy = _on_fail(node)
    if policy == "continue":
        await ctx.save()
        log.info("workflow run %s: step %s failed, continuing", ctx.run_id, node_id)
        return "ok"
    ctx.error = f"{ctx.title(node_id)}: {_short(error, 300)}"
    await ctx.save()
    return "stop"


# -- step -------------------------------------------------------------------- #


async def _run_step(ctx: _Run, node: dict[str, Any]) -> str:
    agent = await _step_agent(ctx, node)
    if agent is None:
        wanted = node.get("agent_name") or node.get("agent_id") or "?"
        return await _failed(ctx, node, f"no agent '{wanted}' on this project.")

    attempts = 1 + (_retries(node) if _on_fail(node) == "retry" else 0)
    error = ""
    for attempt in range(1, attempts + 1):
        # Not ``agent_runner.run_task_now``: the run overlay needs the task id while the
        # step is still running, so the task is created, published and only then awaited.
        task = await db.run_db(
            store.create_task,
            int(agent["id"]),
            _step_title(ctx, node),
            _step_instructions(ctx, node),
            ctx.workflow.get("project_id"),
        )
        publish_task(task)
        state = ctx.node_state(str(node["id"]))
        state["task_id"] = int(task["id"])
        state.pop("error", None)
        await ctx.save()
        result = await orchestrator.run_to_completion(
            int(task["id"]), int(agent["id"]), STEP_TIMEOUT
        )
        if not _is_failure(result):
            await _done(ctx, node, result)
            return "ok"
        error = result
        if attempt < attempts:
            log.info(
                "workflow run %s: step %s failed (attempt %s/%s) — retrying",
                ctx.run_id,
                node["id"],
                attempt,
                attempts,
            )
    return await _failed(ctx, node, error)


async def _step_agent(ctx: _Run, node: dict[str, Any]) -> dict[str, Any] | None:
    """The agent this step runs on — by id, else by name inside the project."""
    raw_id = node.get("agent_id")
    if raw_id:
        agent = await db.run_db(store.get_agent, int(raw_id))
        if agent is not None:
            return agent
    name = str(node.get("agent_name") or "").strip()
    if not name:
        return None
    return await db.run_db(store.find_agent_by_name, name, ctx.workflow.get("project_id"))


def _step_title(ctx: _Run, node: dict[str, Any]) -> str:
    return f"Workflow {ctx.workflow['name']} · {node.get('title') or node['id']}"


def _step_instructions(ctx: _Run, node: dict[str, Any]) -> str:
    """The step's own instructions plus the outputs of everything upstream (§27.2)."""
    parts = [f"{STEP_MARKER} {node.get('title') or node['id']}"]
    own = str(node.get("instructions") or "").strip()
    if own:
        parts.append(own)
    context = _upstream_outputs(ctx, str(node["id"]))
    if context:
        lines = ["Context from previous steps:"]
        for title, output in context:
            lines.append(f"\n--- {title} ---\n{_short(output, MAX_CONTEXT_CHARS)}")
        parts.append("\n".join(lines))
    parts.append("Reply with the result of this step only.")
    return "\n\n".join(parts)


def _upstream_outputs(ctx: _Run, node_id: str) -> list[tuple[str, str]]:
    """``[(node title, output)]`` for every ancestor that produced something.

    In graph order, so the second step reads the first step's output first however the
    branches were laid out.
    """
    ancestors = _ancestors(ctx, node_id)
    out: list[tuple[str, str]] = []
    for candidate in ctx.nodes:
        if candidate in ancestors and ctx.state["outputs"].get(candidate):
            out.append((ctx.title(candidate), str(ctx.state["outputs"][candidate])))
    return out


def _ancestors(ctx: _Run, node_id: str) -> set[str]:
    seen: set[str] = set()
    queue = [node_id]
    while queue:
        current = queue.pop()
        for edge in ctx.incoming(current):
            source = str(edge.get("from"))
            if source not in seen:
                seen.add(source)
                queue.append(source)
    return seen


def _is_failure(result: str) -> bool:
    return str(result or "").lstrip().startswith(FAILURE_PREFIXES)


# -- gate -------------------------------------------------------------------- #


def _gate_timeout() -> float:
    """How long a gate waits before it treats itself as expired.

    The approval expiry loop normally gets there first; this is the belt and braces for a
    process where that loop is not running.
    """
    return max(60.0, float(config.get_settings().approval_timeout_seconds or 900) + 30.0)


async def _run_gate(ctx: _Run, node: dict[str, Any]) -> str:
    administrator = await db.run_db(store.get_agent_by_kind, "administrator")
    if administrator is None:  # pragma: no cover - the core agents always exist
        return await _failed(ctx, node, "there is no Administrator agent to ask through.")
    title = str(node.get("title") or "Continue?")
    approval = await approvals.file_deferred(
        agent_id=int(administrator["id"]),
        tool=GATE_TOOL,
        arguments={
            "run_id": ctx.run_id,
            "node_id": str(node["id"]),
            "workflow_id": int(ctx.workflow["id"]),
            "workflow": ctx.workflow["name"],
            "title": title,
            "summary": _context_summary(ctx, str(node["id"])),
        },
        reason=f"'{ctx.workflow['name']}' is waiting at the gate '{title}'.",
        project_id=ctx.workflow.get("project_id"),
    )
    approval_id = int(approval["id"])
    future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    _gate_waiters[approval_id] = future

    state = ctx.node_state(str(node["id"]))
    state["status"] = "waiting"
    state["approval_id"] = approval_id
    await ctx.save(status="waiting")

    try:
        status = await asyncio.wait_for(asyncio.shield(future), _gate_timeout())
    except (asyncio.TimeoutError, TimeoutError):
        status = "expired"
    finally:
        _gate_waiters.pop(approval_id, None)

    state["decision"] = status
    if status == "approved":
        await ctx.save(status="running")
        await _done(ctx, node, f"Approved by the user: {title}")
        return "ok"
    state["status"] = "failed"
    state["error"] = f"the gate was {status}."
    state["finished_at"] = _stamp()
    ctx.error = f"{title}: the gate was {status}."
    await ctx.save()
    return "cancelled"


def _context_summary(ctx: _Run, node_id: str) -> str:
    """What the approval card shows: the upstream outputs, kept short."""
    context = _upstream_outputs(ctx, node_id)
    if not context:
        return "Nothing has run yet."
    return "\n".join(f"{title}: {_short(output, 300)}" for title, output in context[-3:])


def _last_outputs_summary(ctx: _Run) -> str:
    outputs = [
        f"{ctx.title(node_id)}: {_short(output, 200)}"
        for node_id, output in ctx.state["outputs"].items()
        if output
    ]
    return "\n".join(outputs[-3:]) or "Nothing to report."


# -- branch ------------------------------------------------------------------ #


async def _run_branch(ctx: _Run, node: dict[str, Any]) -> str:
    condition = str(node.get("condition") or "").strip()
    context = _upstream_outputs(ctx, str(node["id"]))
    upstream = context[-1][1] if context else ""
    answer = await _judge(condition, upstream)
    state = ctx.node_state(str(node["id"]))
    state["decision"] = answer
    for edge in ctx.outgoing(str(node["id"])):
        if _label(edge) != answer:
            ctx.untaken.add(str(edge.get("id")))
    log.info("workflow run %s: branch %s → %s", ctx.run_id, node["id"], answer)
    await _done(ctx, node, answer)
    return "ok"


async def _judge(condition: str, output: str) -> str:
    """Ask the Administrator's model the branch question. Anything unclear is ``no``."""
    from ..providers import failover

    administrator = await db.run_db(store.get_agent_by_kind, "administrator")
    messages = [
        {
            "role": "user",
            "content": (
                f"Question: {condition or 'Should the workflow take the yes path?'}\n\n"
                f"Output of the previous step:\n{_short(output, MAX_CONTEXT_CHARS) or '(nothing)'}\n\n"
                "Reply with one word."
            ),
        }
    ]
    try:
        reply, _account, _switched = await failover.chat_with_failover(
            (administrator or {}).get("model"), administrator, BRANCH_SYSTEM, messages
        )
    except Exception as exc:  # noqa: BLE001 - a model problem must not hang the run
        log.warning("branch judge failed (%s) — taking the 'no' path", exc)
        return "no"
    return parse_yes_no(reply.text)


def parse_yes_no(text: str) -> str:
    """Lenient yes/no parsing: the first word that means either, else ``no``."""
    for word in _WORD_RE.findall(str(text or "").lower())[:8]:
        if word in _YES:
            return "yes"
        if word in _NO:
            return "no"
    return "no"


# --------------------------------------------------------------------------- #
# Cancelling (§27.2)
# --------------------------------------------------------------------------- #


async def cancel_run(run_id: int) -> dict[str, Any] | None:
    """Stop a run: its running step, its pending gate, and the engine task itself."""
    run = await db.run_db(store.get_workflow_run, int(run_id))
    if run is None:
        return None
    if run["status"] in TERMINAL_RUN_STATUSES:
        return run
    from . import control

    state = run.get("state") or {}
    nodes = dict(state.get("nodes") or {})
    for node_id, node in nodes.items():
        if node.get("status") == "waiting" and node.get("approval_id"):
            await _cancel_gate(int(node["approval_id"]))
        if node.get("status") == "running" and node.get("task_id"):
            log.info("cancelling task %s for workflow node %s", node["task_id"], node_id)
            await control.cancel_task(int(node["task_id"]))

    task = _tasks.pop(int(run_id), None)
    if task is not None and not task.done():
        task.cancel()
        with suppress(BaseException):  # we are the ones cancelling it
            await task

    for node in nodes.values():
        if node.get("status") in ("running", "waiting"):
            node["status"] = "failed"
            node["error"] = node.get("error") or "the run was cancelled."
            node["finished_at"] = _stamp()
        elif node.get("status") == "pending":
            node["status"] = "skipped"
            node["finished_at"] = _stamp()
    cancelled = await db.run_db(
        store.update_workflow_run,
        int(run_id),
        "cancelled",
        {"nodes": nodes, "outputs": dict(state.get("outputs") or {}), "current": []},
        run.get("error") or None,
        True,
    )
    _publish_run(cancelled)
    workflow = await db.run_db(store.get_workflow, int(run["workflow_id"]))
    if workflow is not None:
        _publish_workflow(workflow)
    await publish_state()
    log.info("workflow run %s cancelled", run_id)
    return cancelled


async def _cancel_gate(approval_id: int) -> None:
    """Retire a gate's approval so the bell does not keep asking about a dead run."""
    future = _gate_waiters.pop(approval_id, None)
    if future is not None and not future.done():
        future.set_result("cancelled")
    approval = await db.run_db(store.get_approval, approval_id)
    if approval is None or approval["status"] != "pending":
        return
    updated = await db.run_db(
        store.set_approval_status, approval_id, "expired", "workflow_cancelled", ""
    )
    if updated is not None:
        bus.publish("approval", approval=updated)


# --------------------------------------------------------------------------- #
# Decision handlers (§27.3)
# --------------------------------------------------------------------------- #


async def _on_gate_decision(approval: dict[str, Any], status: str) -> None:
    """Wake the run waiting on this gate (the engine does the rest)."""
    future = _gate_waiters.get(int(approval["id"]))
    if future is not None and not future.done():
        future.set_result(status)


async def _on_schedule_decision(approval: dict[str, Any], status: str) -> None:
    """Approve the workflow's schedule, or revert its trigger to manual."""
    workflow_id = int((approval.get("arguments") or {}).get("workflow_id") or 0)
    if not workflow_id:
        return
    if status == "approved":
        await approve_schedule(workflow_id)
    else:
        await reject_schedule(workflow_id)


approvals.register_decision_handler(GATE_TOOL, _on_gate_decision)
approvals.register_decision_handler(SCHEDULE_TOOL, _on_schedule_decision)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _stamp() -> str:
    return iso_utc(utcnow())


def _short(text: Any, limit: int) -> str:
    value = str(text or "")
    return value if len(value) <= limit else value[: limit - 1] + "…"
