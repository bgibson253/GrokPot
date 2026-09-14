"""Tool implementations and their neutral JSON schemas."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import signal
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from .. import config, db, store
from . import administrator, approvals, sandbox, tooldocs, toolkit
from . import mcp as mcp_runtime
from . import operate as operate_runtime  # noqa: F401 - registers `operate_agentdesk`
from . import skills as skills_runtime
from . import tool_usage
from . import workflows as workflows_runtime  # v3.6 §27: registers the decision handlers
from .inbox import request_from_agent

log = logging.getLogger("agentdesk.tools")

MAX_FETCH_CHARS = 12_000
#: Hard cap on what ``web_fetch`` reads off the wire before extracting text.
MAX_FETCH_BYTES = 4 * 1024 * 1024
MAX_SHELL_CHARS = 8_000
MAX_FILE_CHARS = 40_000
FINISH_TOOL = "finish"

#: v4.0 §32: tool arguments the transcript and the approvals table must never store
#: verbatim — ``tool -> {action: (parameter, …)}`` (``"*"`` = every action). The model's
#: own message keeps the value (it wrote it); only what is persisted is redacted.
SECRET_ARGUMENTS: dict[str, dict[str, tuple[str, ...]]] = {"vercel": {"env_set": ("value",)}}
REDACTED = "[redacted]"


def redact_arguments(name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
    """A copy of ``arguments`` with the secret parameters of ``name`` replaced (§32)."""
    if not isinstance(arguments, dict):
        return dict(arguments or {})
    rules = SECRET_ARGUMENTS.get(str(name or ""))
    if not rules:
        return arguments
    action = str(arguments.get("action") or "").strip().lower()
    secret = rules.get(action) or rules.get("*") or ()
    if not secret:
        return arguments
    return {
        key: (REDACTED if key in secret and value not in (None, "") else value) for key, value in arguments.items()
    }


@dataclass
class ToolContext:
    """Everything a tool needs to know about the agent that called it."""

    agent: dict[str, Any]
    task_id: int | None = None
    scratch: dict[str, Any] = field(default_factory=dict)

    @property
    def agent_id(self) -> int:
        return int(self.agent["id"])

    @property
    def kind(self) -> str:
        return str(self.agent.get("kind") or "worker")

    @property
    def project_id(self) -> int | None:
        project_id = self.agent.get("project_id")
        return int(project_id) if project_id else self.scratch.get("project_id")

    def workspace(self) -> Path:
        root = config.get_settings().resolved_workspace_root()
        project_id = self.project_id
        if project_id:
            linked = self._linked_workspace(int(project_id))
            if linked is not None:
                return linked
        path = root / (f"project-{project_id}" if project_id else "shared")
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _linked_workspace(self, project_id: int) -> Path | None:
        """A project whose ``workspace_path`` points outside the workspace root (v4.1 §33.2).

        An imported project can be used *in place* — its workspace is the folder the
        user already had — and the file tools then work there. One cheap column read
        per call (never cached: a task may outlive a re-link); anything odd (no such
        project, a path that is not a directory) falls back to the default folder.
        """
        try:
            raw = db.with_session(store.project_workspace_path, project_id)
        except Exception as exc:  # noqa: BLE001 - the default folder always works
            log.debug("could not read project %s for its workspace: %s", project_id, exc)
            return None
        if not raw:
            return None
        candidate = Path(raw).expanduser()
        default = config.get_settings().resolved_workspace_root() / f"project-{project_id}"
        try:
            if not candidate.is_dir() or candidate.resolve() == default.resolve():
                return None
        except OSError:
            return None
        return candidate

    def shell_env(self) -> dict[str, str]:
        """Environment for ``run_shell``: the skills folder, plus the loaded skill's dir."""
        env = dict(os.environ)
        try:
            env["AGENTDESK_SKILLS_DIR"] = str(skills_runtime.skills_root())
        except Exception as exc:  # noqa: BLE001 - a bad skills path must not block the shell
            log.warning("could not resolve the skills folder: %s", exc)
        loaded = self.scratch.get("skill_dir")
        if loaded:
            env["AGENTDESK_SKILL_DIR"] = str(loaded)
        env["AGENTDESK_WORKSPACE"] = str(self.workspace())
        return env


# --------------------------------------------------------------------------- #
# Schemas
# --------------------------------------------------------------------------- #


def _schema(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required},
    }


COMMON_TOOLS: list[dict[str, Any]] = [
    _schema(
        "web_search",
        "Search the web (DuckDuckGo) and return the top results with titles, URLs and snippets.",
        {
            "query": {"type": "string", "description": "Search query."},
            "max_results": {"type": "integer", "description": "How many results (default 5, max 10)."},
        },
        ["query"],
    ),
    _schema(
        "web_fetch",
        "Fetch a URL and return its main text content (truncated).",
        {"url": {"type": "string", "description": "Absolute http(s) URL."}},
        ["url"],
    ),
    _schema(
        "read_file",
        "Read a UTF-8 text file from the project workspace.",
        {"path": {"type": "string", "description": "Path relative to the project workspace."}},
        ["path"],
    ),
    _schema(
        "write_file",
        "Write (create or overwrite) a UTF-8 text file in the project workspace.",
        {
            "path": {"type": "string", "description": "Path relative to the project workspace."},
            "content": {"type": "string", "description": "Full file content."},
        },
        ["path", "content"],
    ),
    _schema(
        "list_files",
        "List files and folders in the project workspace.",
        {"path": {"type": "string", "description": "Directory relative to the workspace (default '.')."}},
        [],
    ),
    _schema(
        "run_shell",
        "Run a shell command inside the project workspace and return stdout, stderr and the exit code.",
        {
            "command": {"type": "string", "description": "Shell command to run."},
            "timeout": {"type": "integer", "description": "Seconds before the command is killed (default 60)."},
        },
        ["command"],
    ),
    _schema(
        "send_message_to_agent",
        "Send a message to another agent on this project (or the Administrator). "
        "With wait_for_reply you block until they answer and your status shows as waiting on them.",
        {
            "agent_name": {"type": "string"},
            "message": {"type": "string"},
            "wait_for_reply": {"type": "boolean", "description": "Default true."},
        },
        ["agent_name", "message"],
    ),
    _schema(
        "delegate_task",
        "Give another agent a task and wait for its result. Your status shows as waiting on them.",
        {
            "agent_name": {"type": "string"},
            "title": {"type": "string"},
            "instructions": {"type": "string"},
        },
        ["agent_name", "title", "instructions"],
    ),
    _schema(
        FINISH_TOOL,
        "Finish this task and report the result. Optional — a plain text answer also finishes the task.",
        {"result": {"type": "string", "description": "Your final report."}},
        ["result"],
    ),
]

MESSAGE_USER_TOOL: dict[str, Any] = _schema(
    "message_user",
    "Send a message straight to the user, without waiting to be asked. Use it for something "
    "they need to know now — a finding, a blocker, or a question.",
    {
        "text": {"type": "string", "description": "What to tell the user."},
        "channel": {
            "type": "string",
            "description": (
                "Where to send it: 'chat' for the in-app chat, or a channel id "
                "(telegram, discord, slack, whatsapp, email, imessage, twilio_sms). "
                "Omit to use the user's preferred channel."
            ),
        },
    },
    ["text"],
)

COMMON_TOOLS.insert(len(COMMON_TOOLS) - 1, MESSAGE_USER_TOOL)

#: Skills (v2.1) — every agent gets these, including the Concierge.
SKILL_TOOLS: list[dict[str, Any]] = [
    _schema(
        "list_skills",
        "List the skills available to you: name, description and what each is for.",
        {},
        [],
    ),
    _schema(
        "use_skill",
        "Load a skill's full instructions before you rely on it. Returns the SKILL.md "
        "body, the skill's folder path and the files it ships with.",
        {"name": {"type": "string", "description": "The skill's slug or name."}},
        ["name"],
    ),
    _schema(
        "read_skill_file",
        "Read one of a skill's supporting files (references, templates, scripts). "
        "Paths are relative to the skill folder.",
        {
            "name": {"type": "string", "description": "The skill's slug or name."},
            "path": {"type": "string", "description": "Path relative to the skill folder."},
        },
        ["name", "path"],
    ),
]

# Keep `finish` last so the model sees it as the closing move.
COMMON_TOOLS[-1:-1] = SKILL_TOOLS

WORKER_TOOLS: list[dict[str, Any]] = [
    _schema(
        "ask_administrator",
        "Ask the Administrator a question about scope, priorities or the plan, and wait for the answer.",
        {"question": {"type": "string"}},
        ["question"],
    ),
]

ADMIN_TOOLS: list[dict[str, Any]] = [
    _schema(
        "create_project",
        "Create a new project. Returns its project_id.",
        {
            "name": {"type": "string"},
            "goal": {"type": "string"},
            "general": {
                "type": "boolean",
                "description": (
                    "True for a general 'bucket' project: no Project Lead, no plan to "
                    "coordinate. Default false."
                ),
            },
            "cloudflare": {"type": "boolean", "description": "Create and link Cloudflare Pages hosting; setup failures return a note."},
            "vercel": {
                "type": "boolean",
                "description": (
                    "True to link the new project to Vercel right away (a Vercel project is "
                    "created for it; git-connected when it has a repo). Best effort — a "
                    "failure comes back as a note. Default false."
                ),
            },
        },
        ["name", "goal"],
    ),
    _schema(
        "create_plan",
        "Record a plan version for a project: human-readable markdown plus structured JSON "
        "(summary, phases, agents with recommended_tier and rationale, risks).",
        {
            "project_id": {"type": "integer"},
            "markdown": {"type": "string"},
            "json": {"type": "object", "description": "Structured plan payload."},
        },
        ["project_id", "markdown", "json"],
    ),
    _schema(
        "create_agent",
        "Create an agent on a project with its system prompt, recommended tier and "
        'rationale. The first project agent also leads while retaining its work. Explicit kind: "lead" designates a lead on a '
        "project, one per project, and never on a general project.",
        {
            "project_id": {"type": "integer"},
            "name": {"type": "string"},
            "role": {"type": "string"},
            "kind": {
                "type": "string",
                "enum": ["worker", "lead"],
                "description": 'Default "worker". "lead" creates the Project Lead.',
            },
            "parent_agent_id": {"type": "integer", "description": "For a coder-requested helper, the owning coder ID. Keeps the helper nested under its parent."},
            "system_prompt": {"type": "string"},
            "recommended_tier": {
                "type": "string",
                "enum": list(administrator.VALID_TIERS),
            },
            "rationale": {"type": "string", "description": "One line: why this tier."},
            "effort": {
                "type": "string",
                "enum": ["", "low", "medium", "high", "xhigh", "max"],
                "description": "Reasoning effort for this agent's model; omit for the model's default. "
                "Use low for routine, repetitive work and high/xhigh for planning, review and hard debugging.",
            },
            "skills": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Slugs of the skills this agent should have (see your Skills list).",
            },
        },
        ["project_id", "name", "role", "recommended_tier", "rationale"],
    ),
    _schema(
        "assign_task",
        "Assign a task to an agent by name and start it (does not block).",
        {"agent_name": {"type": "string"}, "title": {"type": "string"}, "instructions": {"type": "string"},
         "depends_on": {"type": "array", "items": {"type": "integer"}, "maxItems": 100},
         "parent_task_id": {"type": "integer"}, "priority": {"type": "integer", "minimum": -100, "maximum": 100},
         "on_failure": {"type": "string", "enum": ["fail", "continue"]},
         "budget_usd": {"type": "number", "minimum": 0}, "budget_tokens": {"type": "integer", "minimum": 0}},
        ["agent_name", "title", "instructions"],
    ),
    _schema(
        "schedule_cron",
        "Give an agent a recurring instruction using a 5-field cron expression.",
        {
            "agent_name": {"type": "string"},
            "cron_expr": {"type": "string", "description": "e.g. '0 9 * * 1' or '*/15 * * * *'."},
            "instructions": {"type": "string"},
        },
        ["agent_name", "cron_expr", "instructions"],
    ),
    _schema(
        "set_project_status",
        "Set a project's status.",
        {
            "project_id": {"type": "integer"},
            "status": {"type": "string", "enum": ["planning", "active", "paused", "done"]},
        },
        ["project_id", "status"],
    ),
    _schema(
        "list_projects",
        "List all projects with their status and agents.",
        {},
        [],
    ),
    # --- v3.6 §27.4: workflows -------------------------------------------- #
    _schema(
        "create_workflow",
        "Define a repeatable pipeline for a project: steps assigned to its agents, run "
        "in order, with optional gates (your approval), branches (a yes/no decision) and "
        "joins (parallel work merged). Returns the workflow, or the graph's errors.",
        {
            "project_id": {"type": "integer"},
            "name": {"type": "string"},
            "description": {"type": "string"},
            "trigger": {
                "type": "object",
                "description": (
                    'One of {"type":"manual"}, '
                    '{"type":"schedule","cron_expr":"0 9 * * 1"} (waits for the user\'s '
                    'approval) or {"type":"event","source":"github_issue|github_pr|'
                    'message|memory|task_done"} (stored, not fired yet).'
                ),
            },
            "nodes": {
                "type": "array",
                "items": {"type": "object"},
                "description": (
                    "Nodes: {id, type: start|step|gate|branch|join|end, title, "
                    "agent_name (steps: one of the project's agents), instructions, "
                    "on_fail: stop|continue|retry, retries, condition (branch: a yes/no "
                    "question about the previous output)}. Exactly one start, at least one end."
                ),
            },
            "edges": {
                "type": "array",
                "items": {"type": "object"},
                "description": (
                    "Edges: {id, from, to, label}. A branch needs exactly two outgoing "
                    "edges labelled 'yes' and 'no'. No loops — use on_fail: retry."
                ),
            },
        },
        ["project_id", "name", "nodes"],
    ),
    _schema(
        "update_workflow",
        "Change a workflow: its name, description, trigger, status or whole graph. "
        "Sending nodes/edges replaces the graph and bumps its version.",
        {
            "workflow_id": {"type": "integer"},
            "name": {"type": "string"},
            "description": {"type": "string"},
            "trigger": {"type": "object"},
            "nodes": {"type": "array", "items": {"type": "object"}},
            "edges": {"type": "array", "items": {"type": "object"}},
            "status": {"type": "string", "enum": list(workflows_runtime.WORKFLOW_STATUSES)},
        },
        ["workflow_id"],
    ),
    _schema(
        "run_workflow",
        "Start a workflow now and return its run id (it runs in the background).",
        {"workflow_id": {"type": "integer"}},
        ["workflow_id"],
    ),
    _schema(
        "list_workflows",
        "List a project's workflows with their trigger, status and last run.",
        {"project_id": {"type": "integer"}},
        [],
    ),
]

#: v3.7 §28: a Project Lead gets the worker set plus the four coordination tools, every
#: one of them scoped to its own project by the handlers below. It cannot create agents,
#: schedule recurring work or touch another project — for that it asks the Administrator.
LEAD_TOOLS: list[dict[str, Any]] = [
    _schema(
        "assign_task",
        "Assign a task to one of your project's agents and start it (does not block). "
        "You may only assign to agents on your own project.",
        {"agent_name": {"type": "string"}, "title": {"type": "string"}, "instructions": {"type": "string"},
         "depends_on": {"type": "array", "items": {"type": "integer"}, "maxItems": 100},
         "parent_task_id": {"type": "integer"}, "priority": {"type": "integer", "minimum": -100, "maximum": 100},
         "on_failure": {"type": "string", "enum": ["fail", "continue"]},
         "budget_usd": {"type": "number", "minimum": 0}, "budget_tokens": {"type": "integer", "minimum": 0}},
        ["agent_name", "title", "instructions"],
    ),
    _schema(
        "get_status_summary",
        "A short summary of your project's agents: status light, what each is doing, and "
        "any schedules.",
        {},
        [],
    ),
    _schema(
        "list_workflows",
        "List your project's workflows with their trigger, status and last run.",
        {},
        [],
    ),
    _schema(
        "run_workflow",
        "Start one of your project's workflows now and return its run id (it runs in the "
        "background).",
        {"workflow_id": {"type": "integer"}},
        ["workflow_id"],
    ),
]

CONCIERGE_TOOLS: list[dict[str, Any]] = [
    _schema(
        "relay_to_administrator",
        "Hand a user request to the Administrator and wait for the answer. Use this for anything "
        "that needs work done, planned, or changed.",
        {"request": {"type": "string", "description": "The user's request, restated faithfully."}},
        ["request"],
    ),
    _schema("list_projects", "List all projects with their status and agents.", {}, []),
    _schema(
        "get_status_summary",
        "A short summary of every agent: status light, what it is doing, and any schedules.",
        {},
        [],
    ),
    MESSAGE_USER_TOOL,
    *SKILL_TOOLS,
    _schema(
        FINISH_TOOL,
        "Finish this turn with the reply the user should hear. Optional — plain text also finishes it.",
        {"result": {"type": "string"}},
        ["result"],
    ),
]


def extra_tools_for(agent: dict[str, Any]) -> list[dict[str, Any]]:
    """Dynamic tools: registry plug-ins (runtime/toolkit.py) + MCP servers."""
    out: list[dict[str, Any]] = []
    try:
        out.extend(toolkit.schemas_for(agent))
    except Exception as exc:  # noqa: BLE001 - never break the agent loop
        log.warning("listing registered tools failed: %s", exc)
    try:
        out.extend(mcp_runtime.manager.tools_for(agent))
    except Exception as exc:  # noqa: BLE001 - never break the agent loop
        log.warning("listing MCP tools failed: %s", exc)
    return out


# --------------------------------------------------------------------------- #
# The catalogue (v3.1 §18)
# --------------------------------------------------------------------------- #

#: Which workbench section each built-in belongs to. Plug-ins carry their own group
#: (``toolkit.register(group=…)``) and MCP tools are all in ``mcp``.
_GROUPS: dict[str, str] = {
    "web_search": "web",
    "web_fetch": "web",
    "read_file": "files",
    "write_file": "files",
    "list_files": "files",
    "run_shell": "shell",
    "send_message_to_agent": "agents",
    "delegate_task": "agents",
    "ask_administrator": "agents",
    "relay_to_administrator": "agents",
    FINISH_TOOL: "agents",
    "message_user": "messaging",
    "list_skills": "skills",
    "use_skill": "skills",
    "read_skill_file": "skills",
    "create_project": "planning",
    "create_plan": "planning",
    "create_agent": "planning",
    "assign_task": "planning",
    "schedule_cron": "planning",
    "set_project_status": "planning",
    "list_projects": "planning",
    "get_status_summary": "planning",
    # v3.6 §27.4: workflows are part of planning a project.
    "create_workflow": "planning",
    "update_workflow": "planning",
    "run_workflow": "planning",
    "list_workflows": "planning",
}

#: Tools no switch may take away: without ``finish`` an agent cannot end a task.
UNDROPPABLE: frozenset[str] = frozenset({FINISH_TOOL})


def group_of(name: str) -> str:
    """The workbench group for any tool name, whatever its source."""
    if name.startswith(mcp_runtime.PREFIX):
        return "mcp"
    return _GROUPS.get(name) or toolkit.group_for(name) or "custom"


def source_of(name: str) -> str:
    """``"builtin"`` | ``"plugin"`` | ``"mcp"`` for one tool name."""
    if name.startswith(mcp_runtime.PREFIX):
        return "mcp"
    if name in _GROUPS:
        return "builtin"
    return "plugin" if toolkit.entry(name) is not None else "builtin"


def builtin_kinds() -> dict[str, tuple[dict[str, Any], list[str]]]:
    """``name -> (schema, [kinds])`` for every built-in table in this module."""
    # v3.7 §28: ``lead`` comes last on purpose. Four of its schemas share a name with an
    # Administrator tool (``assign_task``, ``get_status_summary``, ``list_workflows``,
    # ``run_workflow``) but are worded for one project; the catalogue keeps the first
    # schema it sees per name, and the Administrator's is the canonical one to document.
    by_kind = {
        "worker": COMMON_TOOLS + WORKER_TOOLS,
        "administrator": COMMON_TOOLS + ADMIN_TOOLS,
        "concierge": CONCIERGE_TOOLS,
        "lead": COMMON_TOOLS + WORKER_TOOLS + LEAD_TOOLS,
    }
    out: dict[str, tuple[dict[str, Any], list[str]]] = {}
    for kind, schemas in by_kind.items():
        for schema in schemas:
            name = str(schema.get("name") or "")
            if not name:  # pragma: no cover - every table entry has a name
                continue
            existing = out.get(name)
            if existing is None:
                out[name] = (schema, [kind])
            elif kind not in existing[1]:
                existing[1].append(kind)
    return out


def catalogue_entry(name: str, description: str, kinds: list[str], safe: bool, source: str) -> dict[str, Any]:
    """One catalogue row, with the tile's title, icon and doc body (v3.1 §18, v3.2 §22).

    ``tooldocs`` supplies ``title``/``icon``/``doc`` from ``agentdesk/tooldocs/<name>.md``;
    a tool with no doc still gets its group's icon and a prettified title.
    """
    group = group_of(name)
    return {
        "name": name,
        "description": description,
        "group": group,
        "kinds": kinds,
        "safe": safe,
        "source": source,
        "title": tooldocs.title_for(name),
        "icon": tooldocs.icon_payload(name, group),
        "doc": tooldocs.markdown_for(name),
    }


def catalogue() -> list[dict[str, Any]]:
    """Every built-in with its group, who gets it, and whether it is safe (v3.1 §18)."""
    return [
        catalogue_entry(
            name,
            str(schema.get("description") or ""),
            kinds,
            name in approvals.NEVER_APPROVE,
            "builtin",
        )
        for name, (schema, kinds) in builtin_kinds().items()
    ]


def disabled_names(agent: dict[str, Any] | None = None) -> set[str]:
    """Tool names switched off globally, plus this agent's own off-switches (§18).

    Ordinary off-switches preserve ``finish``. Explicit user deletion removes any
    built-in, including finish (agents can still finish with a plain-text answer).
    """
    out = {str(n).strip() for n in (config.get_settings().disabled_tools or []) if str(n).strip()}
    out |= {str(n).strip() for n in ((agent or {}).get("disabled_tools") or []) if str(n).strip()}
    return (out - UNDROPPABLE) | set(config.get_settings().deleted_builtin_tools)


def tools_for(agent: dict[str, Any]) -> list[dict[str, Any]]:
    kind = agent.get("kind") or "worker"
    if kind == "concierge":
        base = list(CONCIERGE_TOOLS)
    elif kind == "administrator":
        base = COMMON_TOOLS + ADMIN_TOOLS
    elif kind == "lead":  # v3.7 §28
        base = COMMON_TOOLS + WORKER_TOOLS + LEAD_TOOLS
    else:
        base = COMMON_TOOLS + WORKER_TOOLS
    dropped = disabled_names(agent)
    return [
        schema for schema in base + extra_tools_for(agent) if str(schema.get("name") or "") not in dropped
    ]


def effective_tools(agent: dict[str, Any]) -> list[dict[str, Any]]:
    """``[{name, group, source}]`` for what this agent actually gets (§18)."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for schema in tools_for(agent):
        name = str(schema.get("name") or "")
        if not name or name in seen:
            continue
        seen.add(name)
        out.append({"name": name, "group": group_of(name), "source": source_of(name)})
    return out


# --------------------------------------------------------------------------- #
# Dispatch
# --------------------------------------------------------------------------- #


async def execute(ctx: ToolContext, name: str, arguments: dict[str, Any]) -> str:
    """Run a tool and return its result as a string (JSON for structured results)."""
    # v3.1 §18: a switched-off tool is refused by name, so the reason is unambiguous
    # even if a stale schema list is still in the model's context.
    if name in disabled_names(ctx.agent):
        return f"[error] tool '{name}' is switched off in Settings → Tools."
    allowed = {tool["name"] for tool in tools_for(ctx.agent)}
    if name not in allowed:
        return f"[error] tool '{name}' is not available to {ctx.agent['name']}."
    is_mcp = name.startswith(mcp_runtime.PREFIX)
    handler = toolkit.handler_for(name) or _HANDLERS.get(name)
    if handler is None and not is_mcp:  # pragma: no cover - schemas and handlers stay in sync
        return f"[error] tool '{name}' has no implementation."

    # --- approval gate (B3): risky calls wait for the user's decision --------
    blocked = await approvals.gate(ctx, name, arguments)
    if blocked is not None:
        return blocked

    # v5.2: the call is going to run — count it (a failing tool is still a used tool).
    # Refused, unknown, disabled and denied calls never reach this line.
    await tool_usage.record_tool_call(ctx, name)
    try:
        if is_mcp:
            return await mcp_runtime.manager.call(name, arguments or {})
        return await handler(ctx, arguments)
    except Exception as exc:
        return f"[error] {name} failed: {exc}"


# -- web -------------------------------------------------------------------- #


async def _web_search(ctx: ToolContext, args: dict[str, Any]) -> str:
    query = str(args.get("query") or "").strip()
    if not query:
        return "[error] web_search needs a query."
    limit = max(1, min(int(args.get("max_results") or 5), 10))

    def search() -> list[dict[str, Any]]:
        from ddgs import DDGS

        with DDGS() as client:
            return list(client.text(query, max_results=limit))

    results = await asyncio.to_thread(search)
    if not results:
        return f"No results for '{query}'."
    lines = []
    for index, item in enumerate(results, start=1):
        title = item.get("title") or item.get("body") or ""
        url = item.get("href") or item.get("url") or ""
        body = (item.get("body") or "").strip()
        lines.append(f"{index}. {title}\n   {url}\n   {body}")
    return "\n".join(lines)


async def _web_fetch(ctx: ToolContext, args: dict[str, Any]) -> str:
    url = str(args.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return "[error] web_fetch needs an absolute http(s) URL."
    async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
        # Streamed with a hard byte cap: the agent may be pointed at anything, and
        # ``response.text`` on a multi-gigabyte URL would read it all into memory.
        async with client.stream("GET", url, headers={"User-Agent": "GrokPot/0.1"}) as response:
            response.raise_for_status()
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                chunks.append(chunk)
                size += len(chunk)
                if size >= MAX_FETCH_BYTES:
                    break
            raw = b"".join(chunks)[:MAX_FETCH_BYTES]
            encoding = response.encoding or "utf-8"
    html = raw.decode(encoding, "replace")
    text = await asyncio.to_thread(_extract_text, html)
    return _truncate(text, MAX_FETCH_CHARS, f"page {url}")


def _extract_text(html: str) -> str:
    try:
        import trafilatura

        extracted = trafilatura.extract(html, include_comments=False, include_tables=True)
        if extracted:
            return extracted
    except Exception as exc:  # noqa: BLE001 - fall through to BeautifulSoup
        log.debug("trafilatura could not extract this page: %s", exc)
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        stripped = (line.strip() for line in soup.get_text("\n").splitlines())
        return "\n".join(line for line in stripped if line)
    except Exception as exc:  # noqa: BLE001 - last resort: hand back the raw markup
        log.debug("BeautifulSoup could not parse this page: %s", exc)
        return html


# -- workspace files -------------------------------------------------------- #


def _resolve(ctx: ToolContext, raw: str) -> Path:
    root = ctx.workspace().resolve()
    candidate = (root / (raw or ".")).resolve()
    if candidate != root and root not in candidate.parents:
        raise ValueError(f"path '{raw}' is outside the project workspace.")
    return candidate


async def _read_file(ctx: ToolContext, args: dict[str, Any]) -> str:
    path = _resolve(ctx, str(args.get("path") or ""))
    if not path.is_file():
        return f"[error] no such file: {args.get('path')}"
    content = await asyncio.to_thread(path.read_text, "utf-8", "replace")
    return _truncate(content, MAX_FILE_CHARS, f"file {path.name}")


async def _write_file(ctx: ToolContext, args: dict[str, Any]) -> str:
    path = _resolve(ctx, str(args.get("path") or ""))
    content = str(args.get("content") or "")
    path.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(path.write_text, content, "utf-8")
    return f"Wrote {len(content)} chars to {path.relative_to(ctx.workspace().resolve())}."


async def _list_files(ctx: ToolContext, args: dict[str, Any]) -> str:
    path = _resolve(ctx, str(args.get("path") or "."))
    if not path.is_dir():
        return f"[error] not a directory: {args.get('path') or '.'}"
    entries = sorted(path.iterdir(), key=lambda p: (p.is_file(), p.name))
    if not entries:
        return "(empty)"
    return "\n".join(f"{'d' if e.is_dir() else 'f'} {e.name}" for e in entries)


@dataclass
class CommandResult:
    """What one :func:`run_command` produced. ``error`` means nothing ran at all."""

    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    #: Set when the command could not be started — today only "the sandbox is not
    #: available", which the caller reports rather than pretending an exit code.
    error: str | None = None


async def run_command(
    cmd: str | list[str],
    *,
    cwd: Path | str,
    env: dict[str, str] | None = None,
    timeout: int = 60,
    workspace_for_docker: Path | str | None = None,
    stdin: str | None = None,
    task_id: int | None = None,
    docker_mounts: list[str] | None = None,
) -> CommandResult:
    """Run a command with a hard timeout and a process-group kill (v3 §7, v3.1 §19).

    Shared by ``run_shell`` and by custom *script* tools, so both get the same
    semantics: a string ``cmd`` goes through the shell, a list does not; the child gets
    its own session so the timeout (or a cancelled task) takes the whole tree with it;
    and when ``settings.shell_backend == "docker"`` and ``workspace_for_docker`` is
    given, the command runs inside a throwaway container instead of on the host.
    """
    argv: str | list[str] = cmd
    shell = isinstance(cmd, str)
    container: str | None = None
    if workspace_for_docker is not None and sandbox.docker_selected():
        available, detail = await sandbox.availability()
        if not available:
            await sandbox.warn_unavailable(detail)
            return CommandResult(error=detail)
        container = sandbox.container_name(task_id)
        argv = sandbox.docker_argv(
            cmd if isinstance(cmd, str) else shlex.join(cmd),
            workspace=workspace_for_docker,
            env=env or {},
            name=container,
            mounts=docker_mounts,
        )
        shell = False

    holder: dict[str, Any] = {}

    def run() -> CommandResult:
        # Its own process group / session, so the timeout can kill the whole tree.
        # `subprocess.run(timeout=…)` only kills the shell itself and then blocks in
        # communicate() until every grandchild closes the pipe — a background process
        # started by the command hangs the tool (and the agent) for good.
        proc = subprocess.Popen(  # noqa: S602,S603 - agent-directed shell is the point
            argv,
            shell=shell,
            cwd=str(cwd),
            stdin=subprocess.PIPE if stdin is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
        holder["proc"] = proc
        if holder.get("cancelled"):
            # Cancelled in the moment between starting this thread and the process
            # existing — the awaiting side had nothing to kill, so do it here.
            _kill_tree(proc)
        timed_out = False
        try:
            stdout, stderr = proc.communicate(input=stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(proc)
            if container:
                sandbox.kill_container(container)
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:  # pragma: no cover - the pipes are still held
                stdout, stderr = "", ""
        return CommandResult(
            exit_code=proc.returncode,
            stdout=stdout or "",
            stderr=stderr or "",
            timed_out=timed_out,
        )

    # `asyncio.to_thread` cannot be interrupted, so cancelling the task that awaits it
    # would leave the command running (v3 §4 wants Cancel to actually stop the work).
    # Kill the process group from here instead; the thread then falls out of
    # communicate() on its own and its result is discarded.
    worker = asyncio.ensure_future(asyncio.to_thread(run))
    try:
        return await worker
    except asyncio.CancelledError:
        holder["cancelled"] = True
        proc = holder.get("proc")
        if proc is not None:
            _kill_tree(proc)
        if container:
            await asyncio.to_thread(sandbox.kill_container, container)
        raise


async def _run_shell(ctx: ToolContext, args: dict[str, Any]) -> str:
    """Run a command in the project workspace, locally or in a throwaway container.

    ``settings.shell_backend`` picks the backend (v3 §7). Either way the command runs
    in its own process group so the timeout — and a cancelled task — can take the whole
    tree with it.
    """
    command = str(args.get("command") or "").strip()
    if not command:
        return "[error] run_shell needs a command."
    timeout = max(1, min(int(args.get("timeout") or 60), 600))
    workspace = ctx.workspace()

    result = await run_command(
        command,
        cwd=workspace,
        env=ctx.shell_env(),
        timeout=timeout,
        workspace_for_docker=workspace,
        task_id=ctx.task_id,
    )
    if result.error:
        return f"[error] run_shell: {result.error}"
    parts = [f"exit_code: {result.exit_code}"]
    if result.timed_out:
        parts = [f"[timeout] command exceeded {timeout}s and was killed."] + parts
    if result.stdout:
        parts.append("stdout:\n" + _truncate(result.stdout, MAX_SHELL_CHARS, "stdout"))
    if result.stderr:
        parts.append("stderr:\n" + _truncate(result.stderr, MAX_SHELL_CHARS, "stderr"))
    return "\n".join(parts)


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    """SIGKILL the whole process group started by ``run_shell`` (POSIX), else the child."""
    if os.name == "posix":
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError) as exc:
            log.warning("could not kill the process group of pid %s: %s", proc.pid, exc)
    try:
        proc.kill()
    except OSError:  # pragma: no cover - already gone
        pass


# -- skills ----------------------------------------------------------------- #


async def _effective_skills(ctx: ToolContext) -> list[dict[str, Any]]:
    return await db.run_db(store.skills_for_agent, ctx.agent)


def _skill_choices(available: list[dict[str, Any]]) -> str:
    if not available:
        return "There are no skills yet — the user can add them in Settings → Skills."
    return "Available skills: " + ", ".join(f"{s['slug']} ({s['name']})" for s in available)


async def _list_skills(ctx: ToolContext, args: dict[str, Any]) -> str:
    available = await _effective_skills(ctx)
    if not available:
        return "You have no skills available."
    lines = [f"- {s['slug']} — {s['name']} — {s['description'] or 'no description'}" for s in available]
    return (
        "Skills available to you:\n"
        + "\n".join(lines)
        + "\n\nCall use_skill(name) to load one before you rely on it."
    )


async def _use_skill(ctx: ToolContext, args: dict[str, Any]) -> str:
    wanted = str(args.get("name") or "").strip()
    available = await _effective_skills(ctx)
    if not wanted:
        return f"[error] use_skill needs a skill name. {_skill_choices(available)}"
    lowered = wanted.lower()
    match = next(
        (s for s in available if s["slug"].lower() == lowered or (s["name"] or "").lower() == lowered),
        None,
    )
    if match is None:
        return f"[error] no skill '{wanted}' is available to you. {_skill_choices(available)}"

    def load() -> tuple[str, list[str]]:
        directory = skills_runtime.resolve_skill_dir(match)
        return str(directory), skills_runtime.list_skill_files(match, skills_runtime.MAX_LISTED_FILES)

    try:
        directory, files = await asyncio.to_thread(load)
    except skills_runtime.SkillError as exc:
        return f"[error] use_skill: {exc}"

    ctx.scratch["skill_dir"] = directory
    loaded = ctx.scratch.setdefault("skills_loaded", [])
    if match["slug"] not in loaded:
        loaded.append(match["slug"])
    await tool_usage.record_skill_load(ctx, match["slug"])  # v5.2

    listing = ", ".join(files) if files else "(none)"
    return (
        f"Skill: {match['name']} ({match['slug']})\n"
        f"Description: {match['description']}\n"
        f"Directory: {directory}\n"
        f"Files ({len(files)}): {listing}\n"
        "Read a file with read_skill_file(name, path); scripts run with run_shell "
        "(the folder is on $AGENTDESK_SKILL_DIR).\n\n"
        f"--- {skills_runtime.SKILL_FILE} ---\n"
        + _truncate(match.get("body") or "", MAX_FILE_CHARS, f"skill {match['slug']}")
    )


async def _read_skill_file(ctx: ToolContext, args: dict[str, Any]) -> str:
    wanted = str(args.get("name") or "").strip()
    relative = str(args.get("path") or "").strip()
    available = await _effective_skills(ctx)
    lowered = wanted.lower()
    match = next(
        (s for s in available if s["slug"].lower() == lowered or (s["name"] or "").lower() == lowered),
        None,
    )
    if match is None:
        return f"[error] no skill '{wanted}' is available to you. {_skill_choices(available)}"
    try:
        content = await asyncio.to_thread(skills_runtime.read_skill_file, match, relative)
    except skills_runtime.SkillError as exc:
        files = await asyncio.to_thread(skills_runtime.list_skill_files, match)
        return f"[error] {exc} Files in this skill: {', '.join(files) or '(none)'}"
    await tool_usage.record_skill_load(ctx, match["slug"])  # v5.2: a file read is a use too
    return _truncate(content, MAX_FILE_CHARS, f"{match['slug']}/{relative}")


# -- agent-to-agent --------------------------------------------------------- #


async def _find_target(ctx: ToolContext, name: str) -> dict[str, Any] | None:
    return await db.run_db(store.find_agent_by_name, name, ctx.project_id)


async def _send_message_to_agent(ctx: ToolContext, args: dict[str, Any]) -> str:
    name = str(args.get("agent_name") or "")
    message = str(args.get("message") or "")
    wait = args.get("wait_for_reply")
    wait = True if wait is None else bool(wait)
    target = await _find_target(ctx, name)
    if target is None:
        return f"[error] no agent named '{name}'."
    title = f"Reply to {ctx.agent['name']}: {_first_line(message)}"
    instructions = f"{ctx.agent['name']} asks: {message}\n\nAnswer them directly and concisely."
    if not wait:
        await administrator.assign_task(target, title, instructions, sender_agent_id=ctx.agent_id)
        return f"Message sent to {target['name']} (not waiting for a reply)."
    return await request_from_agent(
        sender_agent_id=ctx.agent_id,
        sender_task_id=ctx.task_id,
        target=target,
        title=title,
        instructions=instructions,
    )


async def _delegate_task(ctx: ToolContext, args: dict[str, Any]) -> str:
    name = str(args.get("agent_name") or "")
    target = await _find_target(ctx, name)
    if target is None:
        return f"[error] no agent named '{name}'."
    return await request_from_agent(
        sender_agent_id=ctx.agent_id,
        sender_task_id=ctx.task_id,
        target=target,
        title=str(args.get("title") or f"Task from {ctx.agent['name']}"),
        instructions=str(args.get("instructions") or ""),
    )


async def _ask_administrator(ctx: ToolContext, args: dict[str, Any]) -> str:
    admin = await db.run_db(store.get_agent_by_kind, "administrator")
    if admin is None:
        return "[error] there is no Administrator agent."
    question = str(args.get("question") or "")
    return await request_from_agent(
        sender_agent_id=ctx.agent_id,
        sender_task_id=ctx.task_id,
        target=admin,
        title=f"Question from {ctx.agent['name']}",
        instructions=f"{ctx.agent['name']} asks: {question}",
    )


async def _relay_to_administrator(ctx: ToolContext, args: dict[str, Any]) -> str:
    admin = await db.run_db(store.get_agent_by_kind, "administrator")
    if admin is None:
        return "[error] there is no Administrator agent."
    request = str(args.get("request") or "")
    return await request_from_agent(
        sender_agent_id=ctx.agent_id,
        sender_task_id=ctx.task_id,
        target=admin,
        title=f"User request: {_first_line(request)}",
        instructions=request,
        channel_note="user request",
    )


async def _finish(ctx: ToolContext, args: dict[str, Any]) -> str:
    return str(args.get("result") or "")


# -- talking to the user ---------------------------------------------------- #


async def _message_user(ctx: ToolContext, args: dict[str, Any]) -> str:
    from ..channels.manager import manager

    text = str(args.get("text") or "").strip()
    if not text:
        return "[error] message_user needs some text."
    channel = str(args.get("channel") or "").strip() or None
    try:
        outcome = await manager.send_to_user(text, channel=channel, agent=ctx.agent)
    except ValueError as exc:
        return f"[error] message_user: {exc}"
    return f"Sent to the user over {outcome['channel']} ({outcome['to']})."


# -- state / administrator -------------------------------------------------- #


async def _list_projects(ctx: ToolContext, args: dict[str, Any]) -> str:
    state = await db.run_db(store.build_state)
    if not state["projects"]:
        return "There are no projects yet."
    lines = []
    for project in state["projects"]:
        agents = ", ".join(f"{a['name']} ({a['status']})" for a in project["agents"]) or "no agents yet"
        summary = project["tasks_summary"]
        lines.append(
            f"#{project['id']} {project['name']} [{project['status']}] — {agents}; "
            f"tasks: {summary['done']} done, {summary['running']} running, {summary['queued']} queued"
        )
    return "\n".join(lines)


async def _get_status_summary(ctx: ToolContext, args: dict[str, Any]) -> str:
    """Every agent's light — or, for a Project Lead, its own project's (v3.7 §28)."""
    state = await db.run_db(store.build_state)
    agents = state["agents"]
    if ctx.kind == "lead":
        project_id = ctx.project_id
        agents = [a for a in agents if a["project_id"] == project_id and a["id"] != ctx.agent_id]
    lines = []
    for agent in agents:
        where = ""
        if agent["project_id"]:
            project = next((p for p in state["projects"] if p["id"] == agent["project_id"]), None)
            where = f" on {project['name']}" if project else ""
        detail = f" — {agent['status_detail']}" if agent["status_detail"] else ""
        badge = f" — scheduled {agent['cron_badge']}" if agent.get("cron_badge") else ""
        lines.append(f"{agent['name']}{where}: {agent['status']}{detail}{badge}")
    if lines:
        return "\n".join(lines)
    return "You have no other agents on this project yet." if ctx.kind == "lead" else "No agents yet."


async def _create_project(ctx: ToolContext, args: dict[str, Any]) -> str:
    project = await administrator.create_project(
        str(args.get("name") or "New Project"),
        str(args.get("goal") or ""),
        bool(args.get("general")),
        vercel=bool(args.get("vercel")),
        cloudflare=bool(args.get("cloudflare")),
    )
    ctx.scratch["project_id"] = project["id"]
    payload = {
        "project_id": project["id"],
        "name": project["name"],
        "goal": project["goal"],
        # v3.7 §28: the reply says whether this project wants a lead next.
        "is_general": project["is_general"],
        "next": (
            "This is a general project — no Project Lead."
            if project["is_general"]
            else 'Record the plan, then create the fewest useful agents; the first agent also leads.'
        ),
    }
    # v4.0 §32: what happened to the Vercel link, when one was asked for.
    if project.get("cloudflare_note"):
        payload["cloudflare"] = project["cloudflare_note"]
    if project.get("vercel_note"):
        payload["vercel"] = project["vercel_note"]
    return json.dumps(payload)


async def _create_plan(ctx: ToolContext, args: dict[str, Any]) -> str:
    project_id = int(args.get("project_id") or ctx.scratch.get("project_id") or 0)
    if not project_id:
        return "[error] create_plan needs a project_id (call create_project first)."
    payload = args.get("json")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            payload = {"summary": payload}
    if not isinstance(payload, dict):
        payload = {}
    markdown = str(args.get("markdown") or "") or administrator.plan_markdown(payload)
    plan = await administrator.create_plan(project_id, markdown, payload)
    ctx.scratch["plan_id"] = plan["id"]
    agents = payload.get("agents") or []
    return json.dumps(
        {
            "plan_id": plan["id"],
            "project_id": project_id,
            "version": plan["version"],
            "planned_agents": [a.get("name") for a in agents if isinstance(a, dict)],
        }
    )


async def _create_agent(ctx: ToolContext, args: dict[str, Any]) -> str:
    project_id = int(args.get("project_id") or ctx.scratch.get("project_id") or 0) or None
    requested = args.get("skills")
    if isinstance(requested, str):
        requested = [part.strip() for part in requested.split(",") if part.strip()]
    kind = str(args.get("kind") or "worker").strip().lower()
    if kind not in ("worker", "lead"):
        return '[error] kind must be "worker" or "lead".'
    try:
        agent = await administrator.create_agent(
            project_id=project_id,
            name=str(args.get("name") or "Agent"),
            role=str(args.get("role") or ""),
            system_prompt=str(args.get("system_prompt") or ""),
            recommended_tier=str(args.get("recommended_tier") or "standard"),
            rationale=str(args.get("rationale") or ""),
            skills=[str(s) for s in (requested or []) if str(s).strip()],
            kind=kind,
            effort=str(args.get("effort") or ""),
            parent_agent_id=int(args["parent_agent_id"]) if args.get("parent_agent_id") is not None else None,
        )
    except ValueError as exc:  # v3.7 §28: a second lead, or a lead on a general project
        return f"[error] {exc}"
    return json.dumps(
        {
            "agent_id": agent["id"],
            "name": agent["name"],
            "kind": agent["kind"],
            "recommended_tier": agent["recommended_tier"],
            "parent_agent_id": agent.get("parent_agent_id"),
            "skills": agent["skills"],
        }
    )


async def _lead_target(ctx: ToolContext, name: str) -> tuple[dict[str, Any] | None, str]:
    """Resolve an agent name inside a Project Lead's own project (v3.7 §28).

    ``(agent, "")`` or ``(None, refusal)``: a lead may only assign to the agents of its
    project, and never to the Administrator or the Concierge — those are asked, not told.
    """
    wanted = (name or "").strip().lower()
    if not wanted:
        return None, "[error] assign_task needs an agent_name."
    if ctx.project_id is None:  # a lead always has a project; never scope to "all agents"
        return None, "[error] you are not on a project, so there is nobody to assign work to."
    for agent in await db.run_db(store.list_agents, ctx.project_id):
        if (agent["name"] or "").strip().lower() == wanted and agent["id"] != ctx.agent_id:
            return agent, ""
    core = await db.run_db(store.find_agent_by_name, name)
    if core is not None and core["kind"] in ("administrator", "concierge"):
        return None, (
            f"[error] {core['name']} is not yours to task — use `ask_administrator` to ask "
            "for people, priorities or anything outside this project."
        )
    return None, (
        f"[error] there is no agent called '{name}' on your project. You may only assign "
        "work to your own project's agents; ask the Administrator for anyone else."
    )


async def _assign_task(ctx: ToolContext, args: dict[str, Any]) -> str:
    name = str(args.get("agent_name") or "")
    if ctx.kind == "lead":  # v3.7 §28: project-scoped
        target, refusal = await _lead_target(ctx, name)
        if target is None:
            return refusal
    else:
        target = await _find_target(ctx, name)
        if target is None:
            return f"[error] no agent named '{name}'."
    parent_task_id = args.get("parent_task_id")
    if "parent_task_id" not in args and ctx.task_id is not None:
        parent = await db.run_db(store.get_task, ctx.task_id, write=False)
        if parent and parent["project_id"] == target["project_id"]:
            parent_task_id = ctx.task_id
    task = await administrator.assign_task(
        target,
        str(args.get("title") or "Task"),
        str(args.get("instructions") or ""),
        depends_on=args.get("depends_on") or [], parent_task_id=parent_task_id,
        priority=args.get("priority", 0), on_failure=args.get("on_failure", "fail"),
        budget_usd=args.get("budget_usd"), budget_tokens=args.get("budget_tokens"),
        sender_agent_id=ctx.agent_id,
    )
    return json.dumps({"task_id": task["id"], "agent": target["name"], "status": "started"})


async def _schedule_cron(ctx: ToolContext, args: dict[str, Any]) -> str:
    """v3.6 §27.3: the job is created inert and the user is asked, without blocking."""
    from . import scheduler

    name = str(args.get("agent_name") or "")
    target = await _find_target(ctx, name)
    if target is None:
        return f"[error] no agent named '{name}'."
    job = await scheduler.add_cron(
        target["id"],
        str(args.get("cron_expr") or ""),
        str(args.get("instructions") or ""),
        approved=False,
        enabled=False,
    )
    approval = await approvals.file_deferred(
        agent_id=ctx.agent_id,
        tool="schedule_cron",
        arguments={
            "cron_id": job["id"],
            "agent": target["name"],
            "cron_expr": job["cron_expr"],
            "human_freq": job["human_freq"],
            "instructions": job["instructions"],
        },
        reason="schedules recurring work",
        project_id=ctx.project_id,
        task_id=ctx.task_id,
    )
    return json.dumps(
        {
            "cron_id": job["id"],
            "agent": target["name"],
            "human_freq": job["human_freq"],
            "approval_id": approval["id"],
            "status": "awaiting your approval",
        }
    )


# -- workflows (v3.6 §27.4) -------------------------------------------------- #


def _graph_from_args(args: dict[str, Any]) -> dict[str, Any] | None:
    """``nodes``/``edges`` (or a whole ``graph``) as the engine wants it, else ``None``."""
    graph = args.get("graph")
    if isinstance(graph, str):
        try:
            graph = json.loads(graph)
        except json.JSONDecodeError:
            graph = None
    if isinstance(graph, dict) and (graph.get("nodes") or graph.get("edges")):
        return graph
    nodes = _json_list_arg(args.get("nodes"))
    edges = _json_list_arg(args.get("edges"))
    if nodes is None and edges is None:
        return None
    return {"nodes": nodes or [], "edges": edges or []}


def _json_list_arg(raw: Any) -> list[dict[str, Any]] | None:
    """A list of objects, tolerating the JSON string some providers send instead."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except json.JSONDecodeError:
            return None
    if not isinstance(raw, list):
        return None
    return [item for item in raw if isinstance(item, dict)]


def _json_object_arg(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except json.JSONDecodeError:
            return None
    return raw if isinstance(raw, dict) else None


def _workflow_reply(workflow: dict[str, Any]) -> dict[str, Any]:
    trigger = workflow.get("trigger") or {}
    payload: dict[str, Any] = {
        "workflow_id": workflow["id"],
        "name": workflow["name"],
        "status": workflow["status"],
        "version": workflow["version"],
        "trigger": trigger.get("type"),
        "steps": [n["title"] for n in (workflow["graph"].get("nodes") or []) if n.get("type") == "step"],
    }
    if trigger.get("type") == "schedule":
        payload["human_freq"] = trigger.get("human_freq") or trigger.get("cron_expr")
        payload["schedule"] = (
            "approved" if workflow["schedule_approved"] else "awaiting your approval"
        )
    return payload


async def _create_workflow(ctx: ToolContext, args: dict[str, Any]) -> str:
    project_id = int(args.get("project_id") or ctx.scratch.get("project_id") or 0)
    if not project_id:
        return "[error] create_workflow needs a project_id."
    try:
        workflow = await workflows_runtime.create(
            project_id,
            name=str(args.get("name") or "Workflow"),
            description=str(args.get("description") or ""),
            trigger=_json_object_arg(args.get("trigger")),
            graph=_graph_from_args(args),
            created_by="administrator",
        )
    except LookupError:
        return f"[error] there is no project {project_id}."
    except workflows_runtime.WorkflowError as exc:
        return json.dumps({"ok": False, "errors": exc.errors})
    return json.dumps({"ok": True, **_workflow_reply(workflow)})


async def _update_workflow(ctx: ToolContext, args: dict[str, Any]) -> str:
    workflow_id = int(args.get("workflow_id") or 0)
    if not workflow_id:
        return "[error] update_workflow needs a workflow_id."
    try:
        workflow = await workflows_runtime.update(
            workflow_id,
            name=(str(args["name"]) if args.get("name") else None),
            description=(str(args["description"]) if args.get("description") is not None else None),
            trigger=_json_object_arg(args.get("trigger")),
            graph=_graph_from_args(args),
            status=(str(args["status"]) if args.get("status") else None),
            by="administrator",
        )
    except workflows_runtime.WorkflowError as exc:
        return json.dumps({"ok": False, "errors": exc.errors})
    if workflow is None:
        return f"[error] there is no workflow {workflow_id}."
    return json.dumps({"ok": True, **_workflow_reply(workflow)})


async def _run_workflow(ctx: ToolContext, args: dict[str, Any]) -> str:
    workflow_id = int(args.get("workflow_id") or 0)
    if ctx.kind == "lead":  # v3.7 §28: its own project's pipelines only
        workflow = await db.run_db(store.get_workflow, workflow_id)
        if workflow is None:
            return f"[error] there is no workflow {workflow_id}."
        if workflow["project_id"] != ctx.project_id:
            return f"[error] workflow {workflow_id} belongs to another project."
    run = await workflows_runtime.start_run(workflow_id, "manual" if ctx.kind == "lead" else "administrator")
    if run is None:
        return f"[error] there is no workflow {workflow_id}."
    return json.dumps(
        {"ok": True, "run_id": run["id"], "workflow_id": workflow_id, "status": run["status"]}
    )


async def _list_workflows(ctx: ToolContext, args: dict[str, Any]) -> str:
    project_id = int(args.get("project_id") or ctx.scratch.get("project_id") or 0) or None
    if ctx.kind == "lead":  # v3.7 §28: always its own project, whatever it asked for
        project_id = ctx.project_id
    if project_id is None:
        rows = await db.run_db(store.list_workflows)
    else:
        rows = await workflows_runtime.list_for_project(project_id)
    if not rows:
        return "There are no workflows yet."
    return json.dumps(
        [
            {
                "workflow_id": w["id"],
                "project_id": w["project_id"],
                "name": w["name"],
                "status": w["status"],
                "trigger": (w["trigger"] or {}).get("type"),
                "schedule_approved": w["schedule_approved"],
                "runs": w["runs_count"],
                "last_run": (w.get("last_run") or {}).get("status"),
            }
            for w in rows
        ]
    )


async def _set_project_status(ctx: ToolContext, args: dict[str, Any]) -> str:
    project = await administrator.set_project_status(
        int(args.get("project_id") or 0), str(args.get("status") or "active")
    )
    if project is None:
        return "[error] no such project."
    return json.dumps({"project_id": project["id"], "status": project["status"]})


_HANDLERS: dict[str, Any] = {
    "web_search": _web_search,
    "web_fetch": _web_fetch,
    "read_file": _read_file,
    "write_file": _write_file,
    "list_files": _list_files,
    "run_shell": _run_shell,
    "send_message_to_agent": _send_message_to_agent,
    "delegate_task": _delegate_task,
    "ask_administrator": _ask_administrator,
    "message_user": _message_user,
    "list_skills": _list_skills,
    "use_skill": _use_skill,
    "read_skill_file": _read_skill_file,
    "relay_to_administrator": _relay_to_administrator,
    FINISH_TOOL: _finish,
    "list_projects": _list_projects,
    "get_status_summary": _get_status_summary,
    "create_project": _create_project,
    "create_plan": _create_plan,
    "create_agent": _create_agent,
    "assign_task": _assign_task,
    "schedule_cron": _schedule_cron,
    "set_project_status": _set_project_status,
    # v3.6 §27.4
    "create_workflow": _create_workflow,
    "update_workflow": _update_workflow,
    "run_workflow": _run_workflow,
    "list_workflows": _list_workflows,
}


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _truncate(text: str, limit: int, label: str) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n\n[…{label} truncated at {limit} chars]"


def _first_line(text: str, limit: int = 60) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


async def _wait_for_tasks(ctx: ToolContext, args: dict[str, Any]) -> str:
    from .inbox import orchestrator, set_status, publish_task
    ids = args.get("ids") or []
    if not isinstance(ids, list) or not ids or len(ids) > 100 or any(not isinstance(i, int) or isinstance(i, bool) or i <= 0 for i in ids):
        return "[error] ids must contain 1–100 positive task IDs"
    rows = [await db.run_db(store.get_task, ident, write=False) for ident in ids]
    if any(row is None or (ctx.kind != "administrator" and row["project_id"] != ctx.project_id) for row in rows):
        return "[error] tasks must exist in your project"
    if any(row["agent_id"] == ctx.agent_id and row["status"] not in {"done", "failed", "cancelled"} for row in rows):
        return "[error] an agent cannot wait for its own unfinished task"
    # A child waiting for an ancestor, or for a task depending on this caller,
    # would deadlock even though the submitted dependency graph was acyclic.
    from . import graph
    def would_wait_cycle(session):
        from ..models import Task
        pending, seen = list(ids), set()
        while pending:
            ident = pending.pop()
            if ident == ctx.task_id:
                return True
            if ident in seen:
                continue
            seen.add(ident)
            row = session.get(Task, ident)
            if row and row.status not in graph.TERMINAL:
                pending.extend(json.loads(row.depends_on_json or "[]"))
        return False
    if await db.run_db(would_wait_cycle, write=False):
        return "[error] wait would create a dependency cycle"
    timeout = max(0.0, min(float(args.get("timeout", 300)), 3600.0))
    pending = [r for r in rows if r["status"] not in graph.TERMINAL]
    if pending:
        futures = [orchestrator.future_for(r["id"]) for r in pending]
        await set_status(ctx.agent_id, "yellow", "Waiting for tasks " + ", ".join(str(r["id"]) for r in pending))
        if ctx.task_id:
            changed = await db.run_db(store.update_task, ctx.task_id, "blocked")
            if changed:
                publish_task(changed)
        orchestrator.suspend_slot(ctx.task_id)
        try:
            await asyncio.wait_for(asyncio.shield(asyncio.gather(*futures)), timeout)
        except TimeoutError:
            pass
        finally:
            await orchestrator.resume_slot(ctx.task_id)
            await set_status(ctx.agent_id, "green", "Working")
            if ctx.task_id:
                changed = await db.run_db(store.update_task, ctx.task_id, "running")
                if changed:
                    publish_task(changed)
    return json.dumps({"tasks": [await db.run_db(store.get_task, ident, write=False) for ident in ids]}, default=str)


toolkit.register(
    _schema("wait_for_tasks", "Wait for task results without blocking project concurrency slots.",
            {"ids": {"type": "array", "items": {"type": "integer"}, "maxItems": 100}, "timeout": {"type": "number", "minimum": 0, "maximum": 3600}}, ["ids"]),
    _wait_for_tasks, kinds=("lead", "administrator", "worker"), safe=True, group="agents",
)
