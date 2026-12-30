"""``operate_agentdesk`` — the Administrator runs the program (v3.1 §20).

One Administrator-only tool with an action dispatch table, so "pause the research
project", "give the Writer a 9am schedule" and "how are things going" are all one tool
call away. Every action calls the same store/runtime functions the REST routers use —
nothing here re-implements router logic — and every action returns compact JSON
(``{"ok": true, …}`` or ``{"ok": false, "error": …}``) rather than raising.

Two hard rules:

* **Secrets are never readable or writable through this tool.** ``get_settings``
  returns the redacted dict; ``update_settings`` refuses any secret field and any key
  that is not a real setting.
* **Destructive actions need the user.** Everything in :data:`DESTRUCTIVE_ACTIONS` goes
  through ``approvals.gate`` (see ``approvals.reason_for``), and deciding an approval is
  not an action at all — only the user approves.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import config, db, store
from . import toolkit

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .tools import ToolContext

log = logging.getLogger("agentdesk.operate")

TOOL_NAME = "operate_agentdesk"

#: Actions that change GrokPot's own configuration or reach the outside world. In
#: ``approval_mode="risky"`` these wait for the user; ``all`` gates everything anyway
#: and ``off`` gates nothing (see :func:`agentdesk.runtime.approvals.reason_for`).
DESTRUCTIVE_ACTIONS: frozenset[str] = frozenset(
    {
        "delete_project",
        "delete_agent",
        # v3.7 §29: a rollback rewrites the project's workspace.
        "rollback",
        "delete_cron",
        "delete_workflow",
        # v3.8 §30.5: deleting a downloaded model removes gigabytes from disk.
        "local_delete_model",
        "update_settings",
        # A custom tool is a command or an HTTP call, including one aimed at this
        # app's own settings API. Creating it and running it both wait for the user.
        "create_custom_tool",
        "test_custom_tool",
        "start_channel",
        "stop_channel",
        "set_default_model",
        "set_tier_model",
        # v4.0 §32: changing what production serves on Vercel.
        "promote",
        "rollback_deployment",
    }
)

#: v3.3 §25: actions that are destructive only for certain params. ``unlink_repo`` just
#: forgets the link — unless ``delete_files`` also removes the clone from disk.
#: v4.0 §32: ``deploy`` is a free preview unless ``production`` is set.
CONDITIONAL_DESTRUCTIVE: frozenset[str] = frozenset(
    {"unlink_repo", "deploy", "deploy_cloudflare", "set_tool_enabled"}
)


def is_destructive(action: str, params: dict[str, Any] | None = None) -> bool:
    """Whether one action needs the user's approval in ``risky`` mode.

    ``approvals.reason_for`` is the only caller. Kept here so the rule lives next to the
    action table rather than in the gate.
    """
    name = str(action or "").strip().lower()
    if name in DESTRUCTIVE_ACTIONS:
        return True
    if name == "unlink_repo":
        return _flag(params or {}, "delete_files", False)
    if name in {"deploy", "deploy_cloudflare"}:
        return _flag(params or {}, "production", False)
    # Turning a custom tool on lets the next call run its command. Turning it off does not.
    if name == "set_tool_enabled":
        return _flag(params or {}, "enabled", False)
    return False


#: Settings keys that may never be written through this tool, on top of every
#: ``*_api_key`` / secret field: they are credentials by another name.
BLOCKED_SETTING_HINTS: tuple[str, ...] = ("api_key", "token", "password", "secret", "auth")

SECRETS_MESSAGE = "set secrets in Settings"

MAX_TRANSCRIPT_LINES = 10
MAX_LIST = 100


# --------------------------------------------------------------------------- #
# The catalogue
# --------------------------------------------------------------------------- #

#: ``area -> [(action, params, what it does)]``. The single source of truth for the tool
#: description, ``action="help"`` and ``POST /api/tools/operate/help``.
AREAS: list[tuple[str, list[tuple[str, str, str]]]] = [
    (
        "overview",
        [
            ("status", "", "Projects, agents with their lights, pending approvals, budget, channels."),
            ("help", "", "This catalogue."),
        ],
    ),
    (
        "settings",
        [
            ("get_settings", "", "The current settings, with every secret redacted."),
            ("update_settings", "{patch}", "Change non-secret settings. API keys are refused."),
            ("list_models", "", "Configured models and the tier mapping."),
            ("set_default_model", "{model}", "Set the default model."),
            ("set_tier_model", "{tier, model}", "Map frontier/standard/fast/local to a model."),
        ],
    ),
    (
        "local models",
        [
            ("local_status", "", "The built-in llama.cpp engine, its running servers and pool budget, models, hardware."),
            ("local_install_engine", "", "Download llama-server for this machine (progress over WS)."),
            ("local_download", "{catalog_id?, repo?, file?, url?}", "Download a GGUF model from Hugging Face."),
            ("local_start", "{model, pin?}", "Load a downloaded model (its own server; pin keeps it loaded)."),
            ("local_stop", "{model?}", "Unload one model, or every loaded model when none is given."),
            ("local_pin", "{model, pinned}", "Keep a model loaded (no idle stop, no eviction, starts with GrokPot)."),
            ("local_delete_model", "{model}", "Delete a downloaded model from disk. Destructive."),
        ],
    ),
    (
        "projects",
        [
            ("list_projects", "", "Every project with status, spend and agent count."),
            ("get_project", "{project_id}", "One project: plan, agents, tasks, spend."),
            ("create_project", "{name, goal}", "Plan a new project and create its agents."),
            ("set_project_status", "{project_id, status}", "planning|active|paused|done."),
            ("pause_project", "{project_id}", "Pause the project and every agent on it."),
            ("resume_project", "{project_id}", "Resume it and the agents it paused."),
            ("set_budget", "{project_id, budget_usd}", "Monthly spend cap; null clears it."),
            ("add_lead", "{project_id}", "Create the Project Lead for a project."),
            ("set_project_lead", "{project_id, agent_id}", "Make an existing project agent the lead, keeping its work."),
            ("set_project_general", "{project_id, general}", "General projects have no lead."),
            ("delete_project", "{project_id}", "Delete it and its agents. Destructive."),
        ],
    ),
    (
        "repos",
        [
            ("link_repo", "{project_id, repo_url, branch?}", "Link a GitHub repo and clone it."),
            ("unlink_repo", "{project_id, delete_files?}", "Forget the repo; delete_files removes the clone."),
            ("clone_repo", "{project_id}", "Clone (or re-clone) the linked repository."),
            ("repo_status", "{project_id}", "Branch, ahead/behind, dirty, last commit, open PRs."),
            ("create_repo", "{project_id, name, private?}", "Create a repo on GitHub and link it."),
        ],
    ),
    (
        "cloudflare",
        [
            ("cloudflare_status", "{project_id?}", "Cloudflare connection or project hosting status."),
            ("link_cloudflare", "{project_id,name?,create?,directory?}", "Create or link a Cloudflare Pages project."),
            ("unlink_cloudflare", "{project_id}", "Remove the local Cloudflare link; preserve the hosted site."),
            ("deploy_cloudflare", "{project_id,production?,directory?}", "Upload a built static website; preview by default."),
        ],
    ),
    (
        "vercel",
        [
            ("vercel_status", "{project_id?}", "Is Vercel connected; with project_id, that project's link and deployments."),
            ("link_vercel", "{project_id, vercel_project?, create?, name?}", "Link a Vercel project (create makes one)."),
            ("unlink_vercel", "{project_id}", "Forget the Vercel link. Nothing on Vercel is deleted."),
            ("deploy", "{project_id, production?}", "Deploy a preview; production is destructive."),
            ("list_deployments", "{project_id}", "Recent deployments with state and URL."),
            ("promote", "{project_id, deployment_id}", "Make a deployment the production one. Destructive."),
            ("rollback_deployment", "{project_id, deployment_id}", "Roll production back to it. Destructive."),
        ],
    ),
    (
        "import",
        [
            ("import_sources", "", "Which tools are installed here: Claude Code, Codex, OpenClaw, Hermes."),
            ("import_scan", "{source, path?}", "List a tool's importable projects/agents (path = a folder for 'folder')."),
            ("import_preview", "{source, candidate_id}", "What importing one candidate would create."),
            ("import_run", "{source, candidate_ids, options?}", "Rebuild the chosen candidates as projects here. Only creates."),
            ("import_describe", "{text, name?}", "Rebuild a team from a pasted description (Grok Bot)."),
        ],
    ),
    (
        "agents",
        [
            ("list_agents", "{project_id?}", "Agents with lights, model and tools."),
            ("get_agent", "{agent_id}", "One agent, its tasks, schedules and last 10 transcript lines."),
            (
                "create_agent",
                "{project_id, template_id?, name, role, system_prompt, recommended_tier, model?, skills?, custom_tools?}",
                "Add a worker agent to a project.",
            ),
            (
                "update_agent",
                "{agent_id, name?, role?, system_prompt?, model?, skills?, custom_tools?, disabled_tools?}",
                "Retask or re-equip an agent.",
            ),
            ("pause_agent", "{agent_id}", "Stop it starting new work."),
            ("resume_agent", "{agent_id}", "Let it work again and start its queue."),
            ("delete_agent", "{agent_id}", "Delete it and its work. Destructive."),
        ],
    ),
    (
        "tasks",
        [
            ("list_tasks", "{agent_id?, project_id?, status?}", "Tasks, newest first."),
            ("assign_task", "{agent_id, title, instructions}", "Queue and start a task."),
            ("cancel_task", "{task_id}", "Stop a queued or running task."),
            ("retry_task", "{task_id}", "Re-queue a failed, cancelled or finished task."),
        ],
    ),
    (
        "cron",
        [
            ("list_cron", "{agent_id?}", "Recurring instructions."),
            ("add_cron", "{agent_id, cron_expr, instructions}", "Schedule recurring work."),
            ("set_cron_enabled", "{cron_id, enabled}", "Turn a schedule on or off."),
            ("delete_cron", "{cron_id}", "Remove a schedule. Destructive."),
        ],
    ),
    (
        "workflows",
        [
            ("list_workflows", "{project_id?}", "Pipelines, their trigger, status and last run."),
            ("run_workflow", "{workflow_id}", "Start a workflow now."),
            ("pause_workflow", "{workflow_id}", "Stop it firing on its schedule."),
            ("resume_workflow", "{workflow_id}", "Let it fire again."),
            ("delete_workflow", "{workflow_id}", "Delete it and its runs. Destructive."),
        ],
    ),
    (
        "history",
        [
            ("list_checkpoints", "{project_id}", "Workspace checkpoints, newest first."),
            ("rollback", "{project_id, checkpoint_id}", "Restore that checkpoint. Destructive."),
        ],
    ),
    (
        "channels",
        [
            ("list_channels", "", "Messaging channels, their status and bindings."),
            ("start_channel", "{channel_id}", "Start a channel. Destructive."),
            ("stop_channel", "{channel_id}", "Stop a channel. Destructive."),
            ("bind_channel", "{agent_id, channel_id, thread_key}", "Pin a thread to an agent."),
            ("unbind", "{binding_id}", "Remove a binding."),
            ("send_message", "{text, channel?}", "Message the user."),
        ],
    ),
    (
        "skills",
        [
            ("list_skills", "", "Every skill and who has it."),
            ("create_skill", "{name, description, body, scope?}", "Write a new skill."),
            ("set_skill_enabled", "{slug, enabled}", "Turn a skill on or off."),
            ("attach_skill", "{agent_id, slug}", "Give an agent a skill."),
            ("detach_skill", "{agent_id, slug}", "Take a skill away."),
            ("list_skill_proposals", "", "Skills agents have proposed."),
            ("accept_skill_proposal", "{id}", "Accept a proposal and write the skill."),
            ("reject_skill_proposal", "{id}", "Reject a proposal."),
        ],
    ),
    (
        "tools",
        [
            ("list_tools", "", "Built-in, plug-in, MCP and custom tools, plus what is off."),
            (
                "create_custom_tool",
                "{name, description, kind, parameters, config, scope?, kinds?, "
                "title?, icon?, body?}",
                "Add an http or script tool (icon = one emoji, body = its TOOL.md markdown).",
            ),
            ("set_tool_enabled", "{slug, enabled}", "Turn a custom tool on or off."),
            ("test_custom_tool", "{slug, arguments}", "Run a custom tool once and show the output."),
            ("set_agent_tools", "{agent_id, custom_tools?, disabled_tools?}", "Per-agent tool switches."),
        ],
    ),
    (
        "memory",
        [
            ("list_memories", "{scope?, q?}", "Stored facts and preferences."),
            ("remember", "{scope, key?, content, pinned?}", "Store a durable fact."),
            ("forget", "{memory_id}", "Delete one memory."),
        ],
    ),
    (
        "approvals",
        [("list_approvals", "", "Pending approvals. Only the user can decide them.")],
    ),
    ("usage", [("usage_summary", "{window?}", "Spend and tokens: 24h, 7d, 30d or all.")]),
    (
        "mcp",
        [
            ("list_mcp", "", "MCP servers, their status and tool counts."),
            ("restart_mcp", "{server_id}", "Restart one MCP server."),
        ],
    ),
    (
        "system",
        [
            ("run_digest", "", "Run the daily digest now."),
            ("backup", "", "Write a zip of the data dir and return its path."),
            ("export_project", "{project_id}", "Write the project's markdown export and return its path."),
        ],
    ),
]


def catalogue() -> list[dict[str, str]]:
    """``[{area, action, params, description}]`` for every action."""
    return [
        {"area": area, "action": action, "params": params, "description": description}
        for area, actions in AREAS
        for action, params, description in actions
    ]


def action_names() -> list[str]:
    return [item["action"] for item in catalogue()]


def description() -> str:
    """The model-facing description: every action with its params, kept compact."""
    lines = [
        "Operate GrokPot: read state and change configuration. "
        "Call with action and params. Actions by area (params in braces; ? = optional):"
    ]
    for area, actions in AREAS:
        rendered = ", ".join(f"{action}{params}" for action, params, _ in actions)
        lines.append(f"- {area}: {rendered}")
    lines.append(
        'Use action="help" for action details, and '
        'action="status" first when asked how things are going. Never try to read or '
        "write API keys — tell the user to set those in Settings."
    )
    return "\n".join(lines)


SCHEMA: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": description(),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "description": "One of the actions listed above."},
            "params": {"type": "object", "description": "That action's parameters."},
        },
        "required": ["action"],
    },
}


# --------------------------------------------------------------------------- #
# Param helpers
# --------------------------------------------------------------------------- #


class ActionError(ValueError):
    """A bad or missing parameter — reported as ``{"ok": false, "error": …}``."""


def _params(raw: Any) -> dict[str, Any]:
    """Tolerate a JSON string: some providers stringify nested objects."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except json.JSONDecodeError as exc:
            raise ActionError("params must be a JSON object.") from exc
    return raw if isinstance(raw, dict) else {}


def _int(params: dict[str, Any], key: str, required: bool = True) -> int | None:
    value = params.get(key)
    if value in (None, ""):
        if required:
            raise ActionError(f"{key} is required.")
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ActionError(f"{key} must be a number.") from exc


def _text(params: dict[str, Any], key: str, required: bool = True, default: str = "") -> str:
    value = str(params.get(key) or "").strip()
    if not value:
        if required:
            raise ActionError(f"{key} is required.")
        return default
    return value


def _flag(params: dict[str, Any], key: str, default: bool | None = None) -> bool:
    value = params.get(key)
    if value is None:
        if default is None:
            raise ActionError(f"{key} is required (true or false).")
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _strings(params: dict[str, Any], key: str) -> list[str] | None:
    value = params.get(key)
    if value is None:
        return None
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    raise ActionError(f"{key} must be a list of strings.")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


# --------------------------------------------------------------------------- #
# Overview
# --------------------------------------------------------------------------- #


async def _channel_summary() -> list[dict[str, Any]]:
    from ..channels.manager import manager

    manager.build_defaults()
    try:
        channels = await manager.list_channels()
    except Exception as exc:  # noqa: BLE001 - a broken channel must not break status
        log.warning("listing channels failed: %s", exc)
        return []
    return [
        {
            "id": channel.get("id"),
            "status": channel.get("status"),
            "configured": channel.get("configured"),
            "bound_agents": [b.get("name") for b in channel.get("bound_agents") or []],
        }
        for channel in channels
    ]


async def _status(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    state = await db.run_db(store.build_state)
    return {
        "ok": True,
        "projects": [
            {
                "id": project["id"],
                "name": project["name"],
                "status": project["status"],
                "agents": [a["name"] for a in project["agents"]],
                "tasks": project["tasks_summary"],
                "spend_month_usd": project.get("spend_month_usd"),
                "budget_usd": project.get("budget_usd"),
            }
            for project in state["projects"]
        ],
        "agents": [
            {
                "id": agent["id"],
                "name": agent["name"],
                "kind": agent["kind"],
                "project_id": agent["project_id"],
                "light": agent["status"],
                "detail": agent["status_detail"],
                "paused": agent["paused"],
                "cron": agent.get("cron_badge"),
            }
            for agent in state["agents"]
        ],
        "pending_approvals": [
            {"id": a["id"], "agent_id": a["agent_id"], "tool": a["tool"], "reason": a["reason"]}
            for a in state["pending_approvals"]
        ],
        "pending_proposals": state.get("pending_proposals", 0),
        "budget": state.get("budget"),
        "usage_24h": state.get("usage_24h"),
        "channels": [c for c in await _channel_summary() if c["status"] not in ("stopped", "disabled")],
        "default_model": (state.get("settings") or {}).get("default_model"),
    }


async def _help(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "actions": catalogue()}


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #


def _blocked_setting(key: str) -> bool:
    settings = config.get_settings()
    if key in settings.secret_fields():
        return True
    lowered = key.lower()
    return any(hint in lowered for hint in BLOCKED_SETTING_HINTS)


async def _get_settings(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    settings = config.get_settings()
    return {
        "ok": True,
        "settings": settings.redacted(),
        "data_dir": str(config.data_dir()),
        "note": "Secrets are shown as '***' and can only be changed by the user in Settings.",
    }


async def _update_settings(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from ..schemas import SettingsPatch

    patch = params.get("patch")
    patch = _params(patch) if patch is not None else {k: v for k, v in params.items() if k != "patch"}
    if not patch:
        raise ActionError("update_settings needs a patch object.")
    refused = sorted(key for key in patch if _blocked_setting(key))
    if refused:
        raise ActionError(f"{SECRETS_MESSAGE} — refusing to change {', '.join(refused)}.")
    unknown = sorted(key for key in patch if key not in SettingsPatch.model_fields)
    if unknown:
        allowed = ", ".join(sorted(SettingsPatch.model_fields))
        raise ActionError(f"unknown setting(s) {', '.join(unknown)}. Settings you can change: {allowed}")
    try:
        validated = SettingsPatch.model_validate(patch).model_dump(exclude_none=True)
    except Exception as exc:  # noqa: BLE001 - pydantic message is the useful part
        raise ActionError(f"invalid settings patch: {exc}") from exc
    settings = config.update_settings(validated)
    from ..providers import catalog

    catalog.reset_cache()
    from .inbox import publish_state

    await publish_state()
    return {"ok": True, "changed": sorted(validated), "settings": settings.redacted()}


async def _list_models(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from ..providers import catalog

    payload = await catalog.models_payload()
    models: list[dict[str, Any]] = []
    for provider in payload.get("providers") or []:
        if not provider.get("configured"):
            continue
        for model in provider.get("models") or []:
            models.append(
                {
                    "spec": f"{provider['id']}:{model.get('id')}",
                    "provider": provider["id"],
                    "vision": bool(model.get("vision")),
                }
            )
    return {
        "ok": True,
        "default_model": payload.get("default_model"),
        "resolved_default": payload.get("resolved_default"),
        "tier_models": payload.get("tier_models"),
        "resolved_tier_models": payload.get("resolved_tier_models"),
        "models": models[:MAX_LIST],
        "models_total": len(models),
    }


async def _set_default_model(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from ..providers import registry
    from ..providers.base import ProviderError

    model = _text(params, "model")
    try:
        registry.resolve_spec(model)
    except ProviderError as exc:
        raise ActionError(str(exc)) from exc
    return await _update_settings(ctx, {"patch": {"default_model": model}})


async def _set_tier_model(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from ..providers import catalog, registry
    from ..providers.base import ProviderError

    tier = _text(params, "tier").lower()
    if tier not in catalog.TIERS:
        raise ActionError(f"tier must be one of {', '.join(catalog.TIERS)}.")
    model = _text(params, "model")
    try:
        registry.resolve_spec(model)
    except ProviderError as exc:
        raise ActionError(str(exc)) from exc
    merged = {**dict(config.get_settings().tier_models), tier: model}
    return await _update_settings(ctx, {"patch": {"tier_models": merged}})


# --------------------------------------------------------------------------- #
# Local models (v3.8 §30.5, v3.9 §31.5)
# --------------------------------------------------------------------------- #


def _compact_server(state: dict[str, Any]) -> dict[str, Any]:
    return {
        key: state.get(key)
        for key in (
            "status",
            "model",
            "port",
            "pid",
            "restart_needed",
            "error",
            "idle_stop_minutes",
            "active_requests",
            "pinned",
            "memory_bytes",
        )
    }


def _local_model_id(params: dict[str, Any], required: bool = True) -> str:
    """The ``model`` param with a ``local:`` prefix tolerated (agents pass specs)."""
    model = _text(params, "model", required=required)
    if model.lower().startswith("local:"):
        model = model.split(":", 1)[1].strip()
    return model


async def _local_status(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import localengine

    engine = localengine.engine_status()
    pool = localengine.pool_state()
    return {
        "ok": True,
        "engine": {
            "installed": engine["installed"],
            "source": engine["source"],
            "version": engine["version"],
            "binary": engine["binary"],
            "installing": engine["installing"],
            "error": engine["error"],
        },
        "server": _compact_server(localengine.server_state()),
        "servers": [_compact_server(s) for s in localengine.servers()],
        "pool": {
            "budget_gb": pool["budget_gb"],
            "usage_gb": pool["usage_gb"],
            "max_servers": pool["max_servers"],
            "running": pool["running"],
            "pinned": pool["pinned"],
        },
        "models": [
            {
                "id": m["id"],
                "spec": f"local:{m['id']}",
                "size": m["size_label"],
                "fit": m["fit"],
                "tags": m["tags"],
                "loaded": m["loaded"],
                "pinned": m["pinned"],
                "memory_estimate_bytes": m["memory_estimate_bytes"],
                "vision": m["vision"],
            }
            for m in localengine.list_models()
        ],
        "downloads": [
            {"id": d["id"], "file": d["file"], "status": d["status"], "progress": d["progress"], "error": d["error"]}
            for d in localengine.downloads()
            if d["status"] in ("queued", "downloading", "error")
        ],
        "hardware": localengine.hardware(),
        "catalog": [
            {"id": e["id"], "name": e["name"], "size": e["size_label"], "fit": e["fit"], "tags": e["tags"]}
            for e in localengine.catalog_payload()
            if not e["downloaded"]
        ],
        "note": (
            "Use local:<model id> as a model spec; each model gets its own server on first use, "
            "several can be loaded at once within the pool budget, and pinned ones stay loaded."
        ),
    }


async def _local_install_engine(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import localengine

    try:
        engine = await localengine.install_engine(
            url=_text(params, "url", required=False) or None,
            version=_text(params, "version", required=False) or None,
        )
    except localengine.LocalError as exc:
        raise ActionError(str(exc)) from exc
    return {
        "ok": True,
        "installing": engine["installing"],
        "asset": engine["asset"],
        "note": "The download runs in the background; call local_status to see when it is done.",
    }


async def _local_download(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import localengine

    try:
        download = localengine.start_download(
            catalog_id=_text(params, "catalog_id", required=False) or None,
            repo=_text(params, "repo", required=False) or None,
            file=_text(params, "file", required=False) or None,
            url=_text(params, "url", required=False) or None,
        )
    except localengine.LocalError as exc:
        raise ActionError(str(exc)) from exc
    return {
        "ok": True,
        "download_id": download["id"],
        "model": download["model_id"],
        "file": download["file"],
        "status": download["status"],
        "total_bytes": download["total_bytes"],
        "note": "The download runs in the background; local_status shows its progress.",
    }


async def _local_start(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    """Load a model into its own server (returning it when it already runs); ``pin`` keeps it loaded."""
    from . import localengine

    model = _local_model_id(params)
    pin = _flag(params, "pin", False) if params.get("pin") is not None else None
    try:
        state = await localengine.start_server(model, pin=pin)
    except localengine.LocalError as exc:
        raise ActionError(str(exc)) from exc
    return {"ok": True, "server": _compact_server(state)}


async def _local_stop(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    """Unload one model (``model``) or every loaded model (no params)."""
    from . import localengine

    model = _local_model_id(params, required=False) or None
    stopped = await localengine.stop_server(model)
    return {"ok": True, "stopped": stopped, "server": _compact_server(localengine.server_state())}


async def _local_pin(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    """Keep a model loaded (or stop keeping it): no idle stop, no eviction, started with GrokPot."""
    from . import localengine

    model = _local_model_id(params)
    pinned = _flag(params, "pinned")
    try:
        outcome = localengine.set_pinned(model, pinned)
    except localengine.LocalError as exc:
        raise ActionError(str(exc)) from exc
    running = outcome.get("status") in ("starting", "running")
    return {"ok": True, "model": model, "pinned": pinned, "running": running, "pinned_models": localengine.pinned_models()}


async def _local_delete_model(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    """Remove a downloaded model from disk. Destructive — the user approves it."""
    from . import localengine

    model = _local_model_id(params)
    try:
        outcome = await localengine.delete_model(model, force=_flag(params, "force", False))
    except localengine.LocalError as exc:
        raise ActionError(str(exc)) from exc
    return {"ok": True, "deleted": outcome["id"], "removed": outcome["removed"]}


# --------------------------------------------------------------------------- #
# Projects
# --------------------------------------------------------------------------- #


async def _list_projects(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    state = await db.run_db(store.build_state)
    return {
        "ok": True,
        "projects": [
            {
                "id": p["id"],
                "name": p["name"],
                "goal": p["goal"],
                "status": p["status"],
                "agents": [a["name"] for a in p["agents"]],
                "tasks": p["tasks_summary"],
                "spend_month_usd": p.get("spend_month_usd"),
                "budget_usd": p.get("budget_usd"),
            }
            for p in state["projects"]
        ],
    }


async def _require_project(project_id: int) -> dict[str, Any]:
    project = await db.run_db(store.get_project, project_id)
    if project is None:
        raise ActionError(f"there is no project {project_id}.")
    return project


async def _get_project(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from ..routers.projects import project_detail

    project_id = int(_int(params, "project_id") or 0)
    await _require_project(project_id)
    detail = await project_detail(project_id)
    if detail is None:  # pragma: no cover - just resolved above
        raise ActionError(f"there is no project {project_id}.")
    plan = detail.get("plan") or {}
    return {
        "ok": True,
        "project": {
            "id": detail["id"],
            "name": detail["name"],
            "goal": detail["goal"],
            "status": detail["status"],
            "spend_month_usd": detail.get("spend_month_usd"),
            "budget_usd": detail.get("budget_usd"),
            "workspace_path": detail.get("workspace_path"),
        },
        "plan": {"version": plan.get("version"), "markdown": plan.get("markdown")} if plan else None,
        "agents": [
            {
                "id": a["id"],
                "name": a["name"],
                "role": a["role"],
                "tier": a["recommended_tier"],
                "model": a.get("resolved_model") or a.get("model"),
                "light": a["status"],
                "paused": a["paused"],
                "skills": a["skills"],
                "custom_tools": a.get("custom_tools"),
            }
            for a in detail["agents"]
        ],
        "tasks": await db.run_db(store.list_tasks, None, project_id, MAX_LIST),
        "tasks_summary": detail.get("tasks_summary"),
    }


async def _create_project(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import administrator

    name = _text(params, "name")
    goal = _text(params, "goal", required=False)
    project = await administrator.create_project(
        name, goal, _flag(params, "general", False), vercel=_flag(params, "vercel", False), cloudflare=_flag(params, "cloudflare", False)
    )
    ctx.scratch["project_id"] = project["id"]
    payload = {
        "ok": True,
        "project_id": project["id"],
        "name": project["name"],
        "next": "Write plan v1 with create_plan, then create_agent for each planned agent.",
    }
    # v4.0 §32.3: how the Vercel link went, when one was asked for (a note, never an error).
    if project.get("cloudflare_note"):
        payload["cloudflare"] = project["cloudflare_note"]
    if project.get("vercel_note"):
        payload["vercel"] = project["vercel_note"]
    return payload


async def _set_project_status(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import administrator, control

    project_id = int(_int(params, "project_id") or 0)
    status = _text(params, "status").lower()
    if status not in ("planning", "active", "paused", "done"):
        raise ActionError("status must be planning, active, paused or done.")
    await _require_project(project_id)
    if status == "paused":
        project = await control.pause_project(project_id)
    elif status == "active":
        project = await control.resume_project(project_id)
    else:
        project = await administrator.set_project_status(project_id, status)
    return {"ok": True, "project_id": project_id, "status": (project or {}).get("status", status)}


async def _pause_project(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import control

    project_id = int(_int(params, "project_id") or 0)
    await _require_project(project_id)
    project = await control.pause_project(project_id)
    return {"ok": True, "project_id": project_id, "status": (project or {}).get("status", "paused")}


async def _resume_project(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import control

    project_id = int(_int(params, "project_id") or 0)
    await _require_project(project_id)
    project = await control.resume_project(project_id)
    return {"ok": True, "project_id": project_id, "status": (project or {}).get("status", "active")}


async def _set_budget(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from ..events import bus

    project_id = int(_int(params, "project_id") or 0)
    await _require_project(project_id)
    raw = params.get("budget_usd")
    budget: float | None = None
    if raw not in (None, "", "null"):
        try:
            budget = float(raw)
        except (TypeError, ValueError) as exc:
            raise ActionError("budget_usd must be a number, or null to clear the cap.") from exc
    project = await db.run_db(store.set_project_budget, project_id, budget)
    enriched = await db.run_db(store.project_with_spend, project_id) or project
    if enriched:
        bus.publish("project", project=enriched)
    return {"ok": True, "project_id": project_id, "budget_usd": budget}


async def _set_project_lead(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import administrator

    project_id = int(_int(params, "project_id") or 0)
    agent_id = int(_int(params, "agent_id") or 0)
    try:
        lead = await administrator.select_lead(project_id, agent_id)
    except (LookupError, ValueError) as exc:
        raise ActionError(str(exc)) from exc
    return {"ok": True, "project_id": project_id, "lead": _agent_summary(lead)}


async def _add_lead(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    """v3.7 §28: give an existing project its Project Lead."""
    from . import administrator

    project_id = int(_int(params, "project_id") or 0)
    await _require_project(project_id)
    try:
        lead = await administrator.create_lead(project_id)
    except (LookupError, ValueError) as exc:
        raise ActionError(str(exc)) from exc
    return {"ok": True, "project_id": project_id, "lead": _agent_summary(lead)}


async def _set_project_general(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    """v3.7 §28: mark a project as a general bucket (no Project Lead), or unmark it."""
    from ..events import bus
    from .inbox import publish_state

    project_id = int(_int(params, "project_id") or 0)
    await _require_project(project_id)
    general = _flag(params, "general")
    project = await db.run_db(store.set_project_general, project_id, general)
    if project is None:  # pragma: no cover - just resolved above
        raise ActionError(f"there is no project {project_id}.")
    enriched = await db.run_db(store.project_with_spend, project_id) or project
    bus.publish("project", project=enriched)
    await publish_state()
    lead = await db.run_db(store.get_lead, project_id)
    return {
        "ok": True,
        "project_id": project_id,
        "is_general": bool(project["is_general"]),
        "note": (
            f"{project['name']} still has a lead ({lead['name']}) — delete it if it should not."
            if general and lead
            else ""
        ),
    }


# --------------------------------------------------------------------------- #
# History (v3.7 §29)
# --------------------------------------------------------------------------- #


async def _list_checkpoints(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    project_id = int(_int(params, "project_id") or 0)
    await _require_project(project_id)
    rows = await db.run_db(store.list_checkpoints, project_id, MAX_LIST)
    return {
        "ok": True,
        "project_id": project_id,
        "checkpoints": [
            {
                "id": row["id"],
                "phase": row["phase"],
                "label": row["label"],
                "agent": row["agent_name"],
                "task": row["task_title"],
                "summary": row["summary"],
                "created_at": row["created_at"],
            }
            for row in rows
        ],
    }


async def _rollback(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    """Restore a project's workspace to a checkpoint. Destructive — the user approves it."""
    from . import checkpoints

    project_id = int(_int(params, "project_id") or 0)
    checkpoint_id = int(_int(params, "checkpoint_id") or 0)
    await _require_project(project_id)
    try:
        outcome = await checkpoints.rollback(
            project_id, checkpoint_id, cancel_running=_flag(params, "cancel_running", False)
        )
    except checkpoints.CheckpointError as exc:
        raise ActionError(str(exc)) from exc
    return {
        "ok": True,
        "project_id": project_id,
        "checkpoint_id": checkpoint_id,
        "restored": outcome["restored"],
        "repo": outcome["repo"],
        "external_not_undone": outcome["external_not_undone"],
        "undo_checkpoint_id": (outcome["checkpoint"] or {}).get("id"),
    }


async def _delete_project(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from ..events import bus
    from .inbox import publish_state, remove_project

    project_id = int(_int(params, "project_id") or 0)
    removed = await remove_project(project_id)
    if removed is None:
        raise ActionError(f"there is no project {project_id}.")
    for agent_id in removed["agent_ids"]:
        bus.publish("agent", agent={"id": agent_id, "deleted": True})
    bus.publish("project", project={"id": project_id, "deleted": True})
    await publish_state()
    return {"ok": True, "deleted_project": project_id, "deleted_agents": removed["agent_ids"]}


# --------------------------------------------------------------------------- #
# Repositories (v3.3 §25)
# --------------------------------------------------------------------------- #


async def _link_repo(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from ..routers import github as github_router

    project_id = int(_int(params, "project_id") or 0)
    await _require_project(project_id)
    try:
        return await github_router.link_repo(
            project_id,
            _text(params, "repo_url"),
            _text(params, "branch", required=False),
            _flag(params, "clone", True),
        )
    except (LookupError, ValueError) as exc:
        raise ActionError(str(exc)) from exc


async def _unlink_repo(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from ..routers import github as github_router

    project_id = int(_int(params, "project_id") or 0)
    await _require_project(project_id)
    try:
        return await github_router.unlink_repo(project_id, _flag(params, "delete_files", False))
    except LookupError as exc:
        raise ActionError(str(exc)) from exc


async def _clone_repo(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import gitops

    project_id = int(_int(params, "project_id") or 0)
    await _require_project(project_id)
    if await db.run_db(store.get_project_repo, project_id) is None:
        raise ActionError(f"project {project_id} has no repository linked — use link_repo first.")
    result = await gitops.clone_now_or_background(project_id)
    if result.get("pending"):
        return {"ok": True, "project_id": project_id, "cloning": True}
    if not result.get("ok"):
        return {"ok": False, "project_id": project_id, "error": result.get("error") or "the clone failed."}
    return {"ok": True, "project_id": project_id, "cloning": False, "status": result.get("status")}


async def _repo_status(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from ..routers import github as github_router

    project_id = int(_int(params, "project_id") or 0)
    await _require_project(project_id)
    detail = await github_router.repo_detail(project_id)
    if not detail.get("linked"):
        return {"ok": True, "project_id": project_id, "linked": False}
    return {"ok": True, **detail}


async def _create_repo(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from ..routers import github as github_router
    from .github import GitHubError

    project_id = int(_int(params, "project_id") or 0)
    await _require_project(project_id)
    try:
        return await github_router.create_repo_for_project(
            project_id,
            _text(params, "name", required=False),
            _flag(params, "private", True),
            _text(params, "description", required=False),
            _flag(params, "clone", True),
        )
    except (LookupError, ValueError, GitHubError) as exc:
        raise ActionError(str(exc)) from exc


# --------------------------------------------------------------------------- #
# Vercel (v4.0 §32.3)
# --------------------------------------------------------------------------- #


def _deployment_summary(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "state": row["state"],
        "target": row["target"],
        "source": row["source"],
        "url": row.get("url") or None,
        "error": row.get("error") or None,
        "triggered_by": (row.get("triggered_by") or {}).get("agent_name") or None,
        "created_at": row.get("created_at"),
    }


async def _cloudflare_status(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import cloudflare
    pid = _int(params, "project_id", required=False)
    return await cloudflare.project_status(pid) if pid else await cloudflare.connection_status()


async def _cloudflare_action(ctx: ToolContext, params: dict[str, Any], action: str) -> dict[str, Any]:
    from . import cloudflare
    result = await cloudflare.run(ctx, {**params, "action": action})
    if result.startswith("[error]"):
        raise ActionError(result)
    return json.loads(result)


async def _link_cloudflare(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    return await _cloudflare_action(ctx, params, "link")


async def _unlink_cloudflare(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    return await _cloudflare_action(ctx, params, "unlink")


async def _deploy_cloudflare(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    return await _cloudflare_action(ctx, params, "deploy")


def _vercel_summary(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "connected": state["connected"],
        "linked": state["linked"],
        "vercel_project_name": state.get("vercel_project_name"),
        "vercel_url": state.get("vercel_url"),
        "deploy_source": state.get("deploy_source"),
        "deploy_root": state.get("deploy_root"),
        "framework": state.get("framework"),
        "last_deployment": _deployment_summary(state["last_deployment"]) if state.get("last_deployment") else None,
        "production_deployment": (
            _deployment_summary(state["production_deployment"]) if state.get("production_deployment") else None
        ),
        "error": state.get("error") or None,
    }


async def _vercel_status(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from ..routers import vercel as vercel_router
    from . import vercel as vercel_runtime

    project_id = _int(params, "project_id", required=False)
    status = await vercel_router.status_payload()
    payload: dict[str, Any] = {
        "ok": True,
        "connected": bool(status["configured"]),
        "verified": bool(status["verified"]),
        "username": status["username"],
        "team_slug": status["team_slug"],
        "error": status["error"] or None,
    }
    if not status["configured"]:
        payload["note"] = "Vercel is not connected — the user pastes a token in Settings → General → Connect Vercel."
    if project_id:
        await _require_project(int(project_id))
        state = await vercel_runtime.project_vercel(int(project_id))
        payload["project_id"] = int(project_id)
        payload["project"] = _vercel_summary(state)
    return payload


async def _link_vercel(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import vercel as vercel_runtime

    project_id = int(_int(params, "project_id") or 0)
    await _require_project(project_id)
    vercel_project = _text(params, "vercel_project", required=False) or None
    try:
        state = await vercel_runtime.link_project(
            project_id,
            vercel_project=vercel_project,
            create=_flag(params, "create", not vercel_project),
            name=_text(params, "name", required=False) or None,
        )
    except (LookupError, vercel_runtime.VercelError) as exc:
        raise ActionError(vercel_runtime.scrub(exc)) from exc
    return {"ok": True, "project_id": project_id, **_vercel_summary(state)}


async def _unlink_vercel(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import vercel as vercel_runtime

    project_id = int(_int(params, "project_id") or 0)
    project = await _require_project(project_id)
    was_linked = bool(project.get("vercel_project_id"))
    state = await vercel_runtime.unlink_project(project_id)
    return {"ok": True, "project_id": project_id, "was_linked": was_linked, **_vercel_summary(state)}


async def _deploy(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    """Deploy a preview (or production — destructive, the user approves it)."""
    from . import vercel as vercel_runtime

    project_id = int(_int(params, "project_id") or 0)
    await _require_project(project_id)
    try:
        row = await vercel_runtime.deploy(
            project_id,
            production=_flag(params, "production", False),
            source=_text(params, "source", required=False, default="auto") or "auto",
            ref=_text(params, "ref", required=False) or None,
            agent_id=ctx.agent_id,
            task_id=ctx.task_id,
        )
    except (LookupError, vercel_runtime.VercelError) as exc:
        raise ActionError(vercel_runtime.scrub(exc)) from exc
    return {
        "ok": True,
        "project_id": project_id,
        "deployment": _deployment_summary(row),
        "note": "The build runs in the background; list_deployments shows its state and URL.",
    }


async def _list_deployments(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import vercel as vercel_runtime

    project_id = int(_int(params, "project_id") or 0)
    await _require_project(project_id)
    rows = await vercel_runtime.list_deployments(project_id, _int(params, "limit", required=False) or 10)
    return {"ok": True, "project_id": project_id, "deployments": [_deployment_summary(r) for r in rows]}


async def _promote(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    return await _deployment_action(params, "promote")


async def _rollback_deployment(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    return await _deployment_action(params, "rollback")


async def _deployment_action(params: dict[str, Any], verb: str) -> dict[str, Any]:
    """``promote`` / ``rollback_deployment`` — both destructive, both scoped to the project."""
    from . import vercel as vercel_runtime

    project_id = int(_int(params, "project_id") or 0)
    await _require_project(project_id)
    deployment_id = int(_int(params, "deployment_id") or 0)
    row = await db.run_db(store.get_deployment, deployment_id)
    if row is None or int(row["project_id"]) != project_id:
        raise ActionError(f"there is no deployment {deployment_id} on project {project_id}.")
    try:
        if verb == "promote":
            updated = await vercel_runtime.promote_deployment(deployment_id)
        else:
            updated = await vercel_runtime.rollback_deployment(deployment_id)
    except (LookupError, vercel_runtime.VercelError) as exc:
        raise ActionError(vercel_runtime.scrub(exc)) from exc
    project = await db.run_db(store.get_project, project_id) or {}
    return {
        "ok": True,
        "project_id": project_id,
        verb: _deployment_summary(updated),
        "vercel_url": project.get("vercel_url") or None,
    }


# --------------------------------------------------------------------------- #
# Import from other agent tools (v4.1 §33.4)
# --------------------------------------------------------------------------- #


async def _import_sources(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    import asyncio

    from . import importer

    return {"ok": True, "sources": await asyncio.to_thread(importer.sources)}


async def _import_scan(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    import asyncio

    from . import importer

    source = _text(params, "source").lower()
    path = _text(params, "path", required=False)
    try:
        importer.adapter_for(source)
        path = importer.remember_home(source, path)
        result = await asyncio.to_thread(importer.scan, source, path)
    except importer.ImporterError as exc:
        raise ActionError(str(exc)) from exc
    candidates = result.get("candidates") or []
    return {
        "ok": True,
        "source": source,
        "home": result.get("home"),
        "found": result.get("found"),
        "candidates": [
            {
                "id": c["id"],
                "name": c["name"],
                "path": c.get("path"),
                "kind": c.get("kind"),
                "updated_at": c.get("updated_at"),
                "counts": c.get("counts"),
                "already_imported": (c.get("already_imported") or {}).get("project_id"),
                "note": c.get("note") or None,
            }
            for c in candidates[:MAX_LIST]
        ],
        "candidates_total": len(candidates),
        "warnings": result.get("warnings") or [],
        "note": result.get("note") or None,
    }


async def _import_preview(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    import asyncio

    from . import importer

    source = _text(params, "source").lower()
    candidate_id = _text(params, "candidate_id", required=source != "folder")
    path = _text(params, "path", required=False)
    try:
        manifest = await asyncio.to_thread(importer.preview, source, candidate_id, path)
    except importer.ImporterError as exc:
        raise ActionError(str(exc)) from exc
    sessions = manifest.get("sessions") or []
    return {
        "ok": True,
        "manifest": {
            **{k: v for k, v in manifest.items() if k not in ("sessions", "agents", "warnings")},
            "agents": [{"name": a["name"], "role": a.get("role"), "tier": a.get("tier")} for a in manifest.get("agents") or []],
            "sessions": [{"id": s["id"], "title": s.get("title"), "messages": s.get("messages")} for s in sessions[:20]],
            "warnings": (manifest.get("warnings") or [])[:20],
        },
    }


async def _import_run(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import importer

    source = _text(params, "source").lower()
    ids = _strings(params, "candidate_ids") or []
    path = _text(params, "path", required=False)
    options = _params(params.get("options")) if params.get("options") is not None else {}
    try:
        importer.adapter_for(source)
        path = importer.remember_home(source, path)
        job_id = await importer.run(source, ids, options, path)
    except importer.ImporterError as exc:
        raise ActionError(str(exc)) from exc
    return {
        "ok": True,
        "job_id": job_id,
        "candidates": len(ids) or (1 if path else 0),
        "note": (
            "The import runs in the background; the user sees its progress in the app. "
            "Schedules wait for approval and MCP servers are added switched off."
        ),
    }


async def _import_describe(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import importer

    text = _text(params, "text")
    name = _text(params, "name", required=False)
    try:
        result = await importer.describe(text, name)
    except importer.ImporterError as exc:
        raise ActionError(str(exc)) from exc
    return {
        "ok": True,
        "project_id": result["project_id"],
        "task_id": result["task_id"],
        "name": result["name"],
        "note": "The Administrator is planning the team from the description; the plan lands on the project's Plan tab.",
    }


# --------------------------------------------------------------------------- #
# Agents
# --------------------------------------------------------------------------- #


def _agent_summary(agent: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": agent["id"],
        "name": agent["name"],
        "kind": agent["kind"],
        "project_id": agent["project_id"],
        "role": agent["role"],
        "tier": agent["recommended_tier"],
        "parent_agent_id": agent.get("parent_agent_id"),
        "model": agent.get("resolved_model") or agent.get("model"),
        "light": agent["status"],
        "detail": agent["status_detail"],
        "paused": agent["paused"],
        "skills": agent["skills"],
        "custom_tools": agent.get("custom_tools"),
        "disabled_tools": agent.get("disabled_tools"),
    }


async def _list_agents(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    project_id = _int(params, "project_id", required=False)
    agents = await db.run_db(store.list_agents, project_id)
    return {"ok": True, "agents": [_agent_summary(a) for a in agents]}


async def _require_agent(agent_id: int) -> dict[str, Any]:
    agent = await db.run_db(store.get_agent, agent_id)
    if agent is None:
        raise ActionError(f"there is no agent {agent_id}.")
    return agent


async def _get_agent(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    agent_id = int(_int(params, "agent_id") or 0)
    agent = await _require_agent(agent_id)
    traces = await db.run_db(store.list_traces, agent_id, None, MAX_TRANSCRIPT_LINES)
    return {
        "ok": True,
        "agent": _agent_summary(agent),
        "effective_tools": [t["name"] for t in agent.get("effective_tools") or []],
        "tasks": await db.run_db(store.list_tasks, agent_id, None, 20),
        "cron": await db.run_db(store.list_cron, agent_id),
        "transcript_tail": [
            {"kind": t["kind"], "content": _short(t["content"], 400), "created_at": t["created_at"]}
            for t in traces
        ],
    }


async def _create_agent(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import administrator

    project_id = _int(params, "project_id", required=False) or ctx.scratch.get("project_id")
    if not project_id:
        raise ActionError("project_id is required (an agent needs a project).")
    await _require_project(int(project_id))
    agent = await administrator.create_agent(
        project_id=int(project_id),
        name=_text(params, "name"),
        role=_text(params, "role", required=False),
        system_prompt=_text(params, "system_prompt", required=False),
        recommended_tier=_text(params, "recommended_tier", required=False),
        rationale=_text(params, "rationale", required=False),
        skills=_strings(params, "skills"),
        template_id=_text(params, "template_id", required=False) or None,
        responsibilities=_strings(params, "responsibilities"),
        model=_text(params, "model", required=False, default="auto") or "auto",
        parent_agent_id=_int(params, "parent_agent_id", required=False),
    )
    custom = _strings(params, "custom_tools")
    if custom is not None:
        agent = await db.run_db(store.set_agent_tools, int(agent["id"]), custom, None) or agent
    return {"ok": True, "agent": _agent_summary(agent)}


async def _update_agent(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from ..events import bus
    from .inbox import publish_state

    agent_id = int(_int(params, "agent_id") or 0)
    await _require_agent(agent_id)
    fields = {
        key: params[key]
        for key in ("name", "role", "system_prompt", "model", "recommended_tier", "rationale")
        if params.get(key) not in (None, "")
    }
    if "parent_agent_id" in params:
        fields["parent_agent_id"] = _int(params, "parent_agent_id", required=False)
    agent = await db.run_db(store.update_agent, agent_id, **fields) if fields else None
    skills = _strings(params, "skills")
    if skills is not None:
        agent = await db.run_db(store.set_agent_skills, agent_id, skills)
    custom = _strings(params, "custom_tools")
    disabled = _strings(params, "disabled_tools")
    if custom is not None or disabled is not None:
        agent = await db.run_db(store.set_agent_tools, agent_id, custom, disabled)
    agent = agent or await _require_agent(agent_id)
    bus.publish("agent", agent=agent)
    await publish_state()
    return {"ok": True, "agent": _agent_summary(agent), "changed": sorted({*fields, *_changed(params)})}


def _changed(params: dict[str, Any]) -> list[str]:
    return [key for key in ("skills", "custom_tools", "disabled_tools") if params.get(key) is not None]


async def _pause_agent(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import control

    agent_id = int(_int(params, "agent_id") or 0)
    await _require_agent(agent_id)
    agent = await control.pause_agent(agent_id)
    return {"ok": True, "agent_id": agent_id, "paused": bool((agent or {}).get("paused"))}


async def _resume_agent(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import control

    agent_id = int(_int(params, "agent_id") or 0)
    await _require_agent(agent_id)
    agent = await control.resume_agent(agent_id)
    return {"ok": True, "agent_id": agent_id, "paused": bool((agent or {}).get("paused"))}


async def _delete_agent(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from ..events import bus
    from .inbox import publish_state, remove_agent

    agent_id = int(_int(params, "agent_id") or 0)
    agent = await _require_agent(agent_id)
    if agent["kind"] in ("concierge", "administrator"):
        raise ActionError("the Concierge and Administrator cannot be deleted.")
    removed = await remove_agent(agent_id)
    if removed is None:  # pragma: no cover - re-checked above
        raise ActionError(f"there is no agent {agent_id}.")
    bus.publish("agent", agent={"id": agent_id, "deleted": True})
    await publish_state()
    return {"ok": True, "deleted_agent": agent_id, "cancelled_tasks": removed["task_ids"]}


# --------------------------------------------------------------------------- #
# Tasks
# --------------------------------------------------------------------------- #


async def _list_tasks(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    agent_id = _int(params, "agent_id", required=False)
    project_id = _int(params, "project_id", required=False)
    status = _text(params, "status", required=False).lower()
    tasks = await db.run_db(store.list_tasks, agent_id, project_id, MAX_LIST)
    if status:
        tasks = [t for t in tasks if t["status"] == status]
    return {
        "ok": True,
        "tasks": [
            {
                "id": t["id"],
                "agent_id": t["agent_id"],
                "project_id": t["project_id"],
                "title": t["title"],
                "status": t["status"],
                "result": _short(t["result"], 300),
            }
            for t in tasks
        ],
    }


async def _assign_task(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import agent_runner

    agent_id = int(_int(params, "agent_id") or 0)
    agent = await _require_agent(agent_id)
    title = _text(params, "title")
    task = await agent_runner.start_task(
        agent_id, title, _text(params, "instructions", required=False) or title, agent["project_id"],
        sender_agent_id=ctx.agent_id,
    )
    return {"ok": True, "task_id": task["id"], "agent": agent["name"], "status": task["status"]}


async def _cancel_task(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import control

    task_id = int(_int(params, "task_id") or 0)
    task = await control.cancel_task(task_id)
    if task is None:
        raise ActionError(f"there is no task {task_id}.")
    return {"ok": True, "task_id": task_id, "status": task["status"]}


async def _retry_task(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import control

    task_id = int(_int(params, "task_id") or 0)
    existing = await db.run_db(store.get_task, task_id)
    if existing is None:
        raise ActionError(f"there is no task {task_id}.")
    clone = await control.retry_task(task_id)
    if clone is None:
        raise ActionError(
            f"a {existing['status']} task cannot be retried — only failed, cancelled or finished ones can."
        )
    return {"ok": True, "task_id": clone["id"], "retry_of": task_id, "status": clone["status"]}


# --------------------------------------------------------------------------- #
# Cron
# --------------------------------------------------------------------------- #


async def _list_cron(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    agent_id = _int(params, "agent_id", required=False)
    jobs = await db.run_db(store.list_cron, agent_id)
    return {
        "ok": True,
        "cron": [
            {
                "id": j["id"],
                "agent_id": j["agent_id"],
                "cron_expr": j["cron_expr"],
                "human_freq": j["human_freq"],
                "enabled": j["enabled"],
                # v3.6 §27.3: false while the user has not allowed this schedule yet.
                "approved": j["approved"],
                "instructions": _short(j["instructions"], 200),
                "next_run_at": j["next_run_at"],
            }
            for j in jobs
        ],
    }


async def _add_cron(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    """v3.6 §27.3: like ``schedule_cron``, the job waits for the user's approval."""
    from . import approvals, scheduler
    from .inbox import publish_state

    agent_id = int(_int(params, "agent_id") or 0)
    agent = await _require_agent(agent_id)
    try:
        job = await scheduler.add_cron(
            agent_id,
            _text(params, "cron_expr"),
            _text(params, "instructions", required=False),
            approved=False,
            enabled=False,
        )
    except ValueError as exc:
        raise ActionError(str(exc)) from exc
    approval = await approvals.file_deferred(
        agent_id=ctx.agent_id,
        tool="schedule_cron",
        arguments={
            "cron_id": job["id"],
            "agent": agent["name"],
            "cron_expr": job["cron_expr"],
            "human_freq": job["human_freq"],
            "instructions": job["instructions"],
        },
        reason="schedules recurring work",
        project_id=ctx.project_id,
        task_id=ctx.task_id,
    )
    await publish_state()
    return {
        "ok": True,
        "cron_id": job["id"],
        "human_freq": job["human_freq"],
        "next_run_at": job["next_run_at"],
        "approval_id": approval["id"],
        "status": "awaiting your approval",
    }


async def _set_cron_enabled(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import scheduler
    from .inbox import publish_state

    cron_id = int(_int(params, "cron_id") or 0)
    job = await scheduler.update_cron(cron_id, enabled=_flag(params, "enabled"))
    if job is None:
        raise ActionError(f"there is no cron job {cron_id}.")
    await publish_state()
    return {"ok": True, "cron_id": cron_id, "enabled": job["enabled"]}


async def _delete_cron(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import scheduler
    from .inbox import publish_state

    cron_id = int(_int(params, "cron_id") or 0)
    if not await scheduler.remove_cron(cron_id):
        raise ActionError(f"there is no cron job {cron_id}.")
    await publish_state()
    return {"ok": True, "deleted_cron": cron_id}


# --------------------------------------------------------------------------- #
# Workflows (v3.6 §27.4)
# --------------------------------------------------------------------------- #


def _workflow_row(workflow: dict[str, Any]) -> dict[str, Any]:
    trigger = workflow.get("trigger") or {}
    return {
        "id": workflow["id"],
        "project_id": workflow["project_id"],
        "name": workflow["name"],
        "status": workflow["status"],
        "trigger": trigger.get("type"),
        "human_freq": trigger.get("human_freq") or "",
        "schedule_approved": workflow["schedule_approved"],
        "runs": workflow["runs_count"],
        "last_run": (workflow.get("last_run") or {}).get("status"),
        "last_run_at": workflow["last_run_at"],
    }


async def _list_workflows(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    project_id = _int(params, "project_id", required=False)
    rows = await db.run_db(store.list_workflows, project_id)
    return {"ok": True, "workflows": [_workflow_row(w) for w in rows[:MAX_LIST]]}


async def _require_workflow(workflow_id: int) -> dict[str, Any]:
    workflow = await db.run_db(store.workflow_detail, workflow_id)
    if workflow is None:
        raise ActionError(f"there is no workflow {workflow_id}.")
    return workflow


async def _run_workflow(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import workflows

    workflow_id = int(_int(params, "workflow_id") or 0)
    await _require_workflow(workflow_id)
    run = await workflows.start_run(workflow_id, "administrator")
    if run is None:  # pragma: no cover - it existed a line ago
        raise ActionError(f"there is no workflow {workflow_id}.")
    return {"ok": True, "workflow_id": workflow_id, "run_id": run["id"], "status": run["status"]}


async def _pause_workflow(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    return await _set_workflow_status(params, "paused")


async def _resume_workflow(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    return await _set_workflow_status(params, "active")


async def _set_workflow_status(params: dict[str, Any], status: str) -> dict[str, Any]:
    from . import workflows

    workflow_id = int(_int(params, "workflow_id") or 0)
    await _require_workflow(workflow_id)
    workflow = await workflows.set_status(workflow_id, status)
    if workflow is None:  # pragma: no cover - it existed a line ago
        raise ActionError(f"there is no workflow {workflow_id}.")
    return {"ok": True, **_workflow_row(workflow)}


async def _delete_workflow(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import workflows

    workflow_id = int(_int(params, "workflow_id") or 0)
    workflow = await _require_workflow(workflow_id)
    if not await workflows.remove(workflow_id):  # pragma: no cover - it existed a line ago
        raise ActionError(f"there is no workflow {workflow_id}.")
    return {"ok": True, "deleted_workflow": workflow_id, "name": workflow["name"]}


# --------------------------------------------------------------------------- #
# Channels
# --------------------------------------------------------------------------- #


async def _list_channels(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "channels": await _channel_summary()}


async def _channel_lifecycle(action: str, params: dict[str, Any]) -> dict[str, Any]:
    from ..channels.manager import manager

    channel_id = _text(params, "channel_id")
    manager.build_defaults()
    try:
        payload = await (manager.start(channel_id) if action == "start" else manager.stop(channel_id))
    except KeyError as exc:
        raise ActionError(f"there is no channel '{channel_id}'.") from exc
    return {
        "ok": payload.get("status") != "error",
        "channel_id": channel_id,
        "status": payload.get("status"),
        "error": payload.get("last_error"),
    }


async def _start_channel(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    return await _channel_lifecycle("start", params)


async def _stop_channel(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    return await _channel_lifecycle("stop", params)


async def _bind_channel(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from ..channels.manager import manager
    from .inbox import publish_state

    agent_id = int(_int(params, "agent_id") or 0)
    await _require_agent(agent_id)
    channel_id = _text(params, "channel_id")
    thread_key = _text(params, "thread_key")
    manager.build_defaults()
    if manager.get(channel_id) is None and channel_id not in ("chat", "voice"):
        raise ActionError(f"there is no channel '{channel_id}'.")
    binding = await db.run_db(store.upsert_binding, channel_id, thread_key, agent_id)
    await publish_state()
    return {"ok": True, "binding_id": binding["id"], "channel_id": channel_id, "agent_id": agent_id}


async def _unbind(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from .inbox import publish_state

    binding_id = int(_int(params, "binding_id") or 0)
    binding = await db.run_db(store.delete_binding, binding_id)
    if binding is None:
        raise ActionError(f"there is no binding {binding_id}.")
    await publish_state()
    return {"ok": True, "deleted_binding": binding_id}


async def _send_message(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from ..channels.manager import manager

    text = _text(params, "text")
    channel = _text(params, "channel", required=False) or None
    try:
        outcome = await manager.send_to_user(text, channel=channel, agent=ctx.agent)
    except ValueError as exc:
        raise ActionError(str(exc)) from exc
    return {"ok": True, "channel": outcome["channel"], "to": outcome["to"]}


# --------------------------------------------------------------------------- #
# Skills
# --------------------------------------------------------------------------- #


async def _list_skills(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    rows = await db.run_db(store.skills_with_usage)
    return {
        "ok": True,
        "skills": [
            {
                "slug": s["slug"],
                "name": s["name"],
                "description": _short(s["description"], 200),
                "enabled": s["enabled"],
                "scope": s["scope"],
                "used_by": s["used_by"],
            }
            for s in rows
        ],
    }


async def _create_skill(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    import asyncio

    from . import skills as skills_runtime

    name = _text(params, "name")
    try:
        record = await asyncio.to_thread(
            skills_runtime.create_skill,
            name=name,
            description=_text(params, "description", required=False),
            body=_text(params, "body", required=False),
            scope="all" if _text(params, "scope", required=False).lower() == "all" else "assigned",
        )
    except skills_runtime.SkillError as exc:
        raise ActionError(str(exc)) from exc
    await _skills_changed()
    return {"ok": True, "slug": record["slug"], "name": record["name"]}


async def _set_skill_enabled(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    import asyncio

    from . import skills as skills_runtime

    slug = _text(params, "slug")
    try:
        updated = await asyncio.to_thread(
            skills_runtime.update_skill, slug, enabled=_flag(params, "enabled")
        )
    except skills_runtime.SkillError as exc:
        raise ActionError(str(exc)) from exc
    if updated is None:
        raise ActionError(f"there is no skill '{slug}'.")
    await _skills_changed()
    return {"ok": True, "slug": updated["slug"], "enabled": updated["enabled"]}


async def _attach_skill(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    return await _change_skills(params, attach=True)


async def _detach_skill(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    return await _change_skills(params, attach=False)


async def _change_skills(params: dict[str, Any], attach: bool) -> dict[str, Any]:
    from ..events import bus

    agent_id = int(_int(params, "agent_id") or 0)
    agent = await _require_agent(agent_id)
    slug = _text(params, "slug")
    if await db.run_db(store.get_skill, slug) is None:
        raise ActionError(f"there is no skill '{slug}'.")
    current = list(agent["skills"])
    if attach and slug not in current:
        current.append(slug)
    if not attach:
        current = [s for s in current if s.lower() != slug.lower()]
    updated = await db.run_db(store.set_agent_skills, agent_id, current)
    if updated is None:  # pragma: no cover - just resolved
        raise ActionError(f"there is no agent {agent_id}.")
    bus.publish("agent", agent=updated)
    await _skills_changed()
    return {"ok": True, "agent_id": agent_id, "skills": updated["skills"]}


async def _skills_changed() -> None:
    from ..events import bus
    from .inbox import publish_state

    bus.publish("skills_changed", skills=await db.run_db(store.skills_with_usage))
    await publish_state()


async def _list_skill_proposals(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    rows = await db.run_db(store.list_proposals, _text(params, "status", required=False) or "pending")
    return {
        "ok": True,
        "proposals": [
            {
                "id": p["id"],
                "slug": p["slug"],
                "name": p["name"],
                "rationale": _short(p["rationale"], 300),
                "proposed_by_agent_id": p["proposed_by_agent_id"],
                "status": p["status"],
            }
            for p in rows
        ],
    }


async def _accept_skill_proposal(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    import asyncio

    from . import skills as skills_runtime

    proposal_id = int(_int(params, "id") or _int(params, "proposal_id", required=False) or 0)
    existing = await db.run_db(store.get_proposal, proposal_id)
    if existing is None:
        raise ActionError(f"there is no skill proposal {proposal_id}.")
    if existing["status"] != "pending":
        raise ActionError(f"skill proposal {proposal_id} is already {existing['status']}.")
    try:
        outcome = await asyncio.to_thread(skills_runtime.accept_proposal, proposal_id, {})
    except skills_runtime.SkillError as exc:
        raise ActionError(str(exc)) from exc
    if outcome is None:  # pragma: no cover - just resolved above
        raise ActionError(f"there is no skill proposal {proposal_id}.")
    await _skills_changed()
    return {"ok": True, "proposal_id": proposal_id, "skill": (outcome.get("skill") or {}).get("slug")}


async def _reject_skill_proposal(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    import asyncio

    from . import skills as skills_runtime

    proposal_id = int(_int(params, "id") or _int(params, "proposal_id", required=False) or 0)
    existing = await db.run_db(store.get_proposal, proposal_id)
    if existing is None:
        raise ActionError(f"there is no skill proposal {proposal_id}.")
    if existing["status"] != "pending":
        raise ActionError(f"skill proposal {proposal_id} is already {existing['status']}.")
    decided = await asyncio.to_thread(skills_runtime.reject_proposal, proposal_id)
    if decided is None:  # pragma: no cover - just resolved above
        raise ActionError(f"there is no skill proposal {proposal_id}.")
    return {"ok": True, "proposal_id": proposal_id, "status": decided["status"]}


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #


async def _list_tools(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from ..routers.tools import build_catalogue

    payload = await build_catalogue()
    return {
        "ok": True,
        "builtin": [
            {
                "name": t["name"],
                "title": t.get("title") or t["name"],
                "group": t["group"],
                "source": t["source"],
                "safe": t["safe"],
            }
            for t in payload["builtin"]
        ],
        "custom": [
            {
                "slug": t["slug"],
                "name": t["name"],
                "title": t.get("title") or t["name"],
                "kind": t["kind"],
                "enabled": t["enabled"],
                "scope": t["scope"],
                "requires_approval": t["requires_approval"],
            }
            for t in payload["custom"]
        ],
        "disabled": payload["disabled"],
    }


async def _create_custom_tool(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    import asyncio

    from . import custom_tools

    name = _text(params, "name")
    kind = _text(params, "kind", required=False, default="http").lower()
    if kind not in ("http", "script"):
        raise ActionError("kind must be 'http' or 'script'.")
    try:
        slug = custom_tools.slugify(_text(params, "slug", required=False) or name)
    except custom_tools.ToolError as exc:
        raise ActionError(str(exc)) from exc
    if custom_tools.collides_with_builtin(slug):
        raise ActionError(f"'{slug}' is already the name of a built-in tool — pick another name.")
    record = await db.run_db(
        store.upsert_custom_tool,
        slug=slug,
        name=name,
        # v3.2 §22: the tile's label, its emoji and the TOOL.md body.
        title=_text(params, "title", required=False) or name,
        icon=_text(params, "icon", required=False),
        body=_text(params, "body", required=False) or custom_tools.starter_body(name),
        description=_text(params, "description", required=False),
        kind=kind,
        parameters=_params(params.get("parameters")),
        config=_params(params.get("config")),
        scope=_text(params, "scope", required=False, default="assigned"),
        kinds=params.get("kinds"),
        enabled=_flag(params, "enabled", True),
        # A tool the model just invented runs code or calls a URL, and a model cannot
        # waive approval for the thing it is creating, so a requires_approval flag in
        # the call is ignored. Only the user can turn asks off later, in Settings.
        requires_approval=True,
        timeout_seconds=_int(params, "timeout_seconds", required=False),
    )
    await asyncio.to_thread(custom_tools.write_file, record)
    custom_tools.reload()
    await custom_tools.broadcast()
    return {"ok": True, "slug": record["slug"], "enabled": record["enabled"], "path": record["path"]}


async def _set_tool_enabled(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    import asyncio

    from . import custom_tools

    slug = _text(params, "slug")
    if await db.run_db(store.get_custom_tool, slug) is None:
        raise ActionError(f"there is no custom tool '{slug}'.")
    record = await db.run_db(store.upsert_custom_tool, slug=slug, enabled=_flag(params, "enabled"))
    await asyncio.to_thread(custom_tools.write_file, record)
    custom_tools.reload()
    await custom_tools.broadcast()
    return {"ok": True, "slug": record["slug"], "enabled": record["enabled"]}


async def _test_custom_tool(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import custom_tools

    slug = _text(params, "slug")
    outcome = await custom_tools.test_tool(slug, _params(params.get("arguments")))
    return {"ok": outcome["ok"], "slug": slug, **{k: v for k, v in outcome.items() if k != "ok"}}


async def _set_agent_tools(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from ..events import bus
    from .inbox import publish_state

    agent_id = int(_int(params, "agent_id") or 0)
    await _require_agent(agent_id)
    custom = _strings(params, "custom_tools")
    disabled = _strings(params, "disabled_tools")
    if custom is None and disabled is None:
        raise ActionError("pass custom_tools and/or disabled_tools.")
    agent = await db.run_db(store.set_agent_tools, agent_id, custom, disabled)
    if agent is None:  # pragma: no cover - just resolved
        raise ActionError(f"there is no agent {agent_id}.")
    bus.publish("agent", agent=agent)
    await publish_state()
    return {
        "ok": True,
        "agent_id": agent_id,
        "custom_tools": agent["custom_tools"],
        "disabled_tools": agent["disabled_tools"],
        "effective_tools": [t["name"] for t in agent.get("effective_tools") or []],
    }


# --------------------------------------------------------------------------- #
# Memory
# --------------------------------------------------------------------------- #


async def _list_memories(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    scope = _text(params, "scope", required=False) or None
    query = _text(params, "q", required=False) or None
    rows = await db.run_db(store.list_memories, scope, MAX_LIST, query)
    return {
        "ok": True,
        "memories": [
            {
                "id": m["id"],
                "scope": m["scope"],
                "key": m["key"],
                "content": m["content"],
                "pinned": m["pinned"],
            }
            for m in rows
        ],
    }


async def _remember(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import memory as memory_runtime

    content = _text(params, "content")
    scope = memory_runtime.resolve_scope(ctx.agent, params.get("scope"), ctx.project_id)
    record = await memory_runtime.api_upsert(
        {
            "scope": scope,
            "key": _text(params, "key", required=False),
            "content": content,
            "pinned": params.get("pinned"),
            "source": str(ctx.agent.get("name") or "Administrator"),
        }
    )
    return {"ok": True, "memory_id": record["id"], "scope": record["scope"], "key": record["key"]}


async def _forget(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import memory as memory_runtime

    memory_id = int(_int(params, "memory_id") or 0)
    removed = await db.run_db(store.delete_memory, memory_id)
    if removed is None:
        raise ActionError(f"there is no memory {memory_id}.")
    memory_runtime.broadcast(removed["scope"])
    return {"ok": True, "forgot": memory_id, "scope": removed["scope"]}


# --------------------------------------------------------------------------- #
# Approvals, usage, MCP, system
# --------------------------------------------------------------------------- #


async def _list_approvals(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    rows = await db.run_db(store.list_approvals, "pending")
    return {
        "ok": True,
        "approvals": [
            {
                "id": a["id"],
                "agent_id": a["agent_id"],
                "tool": a["tool"],
                "reason": a["reason"],
                "created_at": a["created_at"],
            }
            for a in rows
        ],
        "note": "Only the user can approve or deny — tell them what is waiting.",
    }


async def _usage_summary(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    window = _text(params, "window", required=False, default="24h") or "24h"
    summary = await db.run_db(store.usage_summary, window)
    return {
        "ok": True,
        "window": window,
        "total": summary.get("total"),
        "by_project": summary.get("by_project"),
        "by_model": summary.get("by_model"),
    }


async def _list_mcp(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from .mcp import manager as mcp_manager

    return {
        "ok": True,
        "servers": [
            {
                "id": s["id"],
                "name": s["name"],
                "enabled": s["enabled"],
                "status": s["status"],
                "tools_count": s["tools_count"],
                "last_error": s["last_error"],
            }
            for s in mcp_manager.payload()
        ],
    }


async def _restart_mcp(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from .mcp import manager as mcp_manager

    server_id = _text(params, "server_id")
    payload = await mcp_manager.restart(server_id)
    if payload is None:
        raise ActionError(f"there is no MCP server '{server_id}'.")
    return {
        "ok": payload.get("status") != "error",
        "server_id": server_id,
        "status": payload.get("status"),
        "tools_count": payload.get("tools_count"),
        "error": payload.get("last_error"),
    }


async def _run_digest(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from . import digest

    try:
        return await digest.run_now(_text(params, "channel", required=False) or None)
    except RuntimeError as exc:
        raise ActionError(str(exc)) from exc


def backups_dir() -> Path:
    path = config.data_dir() / "backups"
    path.mkdir(parents=True, exist_ok=True)
    return path


async def _backup(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    import asyncio

    from ..routers.system import write_backup

    target = backups_dir() / f"agentdesk-backup-{_stamp()}.zip"
    workspaces = _flag(params, "workspaces", False)

    def build() -> tuple[str, int]:
        written = write_backup(config.data_dir(), workspaces, target)
        return str(written), written.stat().st_size

    path, size = await asyncio.to_thread(build)
    return {"ok": True, "path": path, "bytes": size}


def exports_dir() -> Path:
    path = config.data_dir() / "exports"
    path.mkdir(parents=True, exist_ok=True)
    return path


async def _export_project(ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    import asyncio

    from ..routers.export import _gather, render_markdown

    project_id = int(_int(params, "project_id") or 0)
    project = await _require_project(project_id)
    data = await _gather(project_id)
    target = exports_dir() / f"project-{project_id}-{_stamp()}.md"
    body = render_markdown(data)
    await asyncio.to_thread(target.write_text, body, "utf-8")
    return {"ok": True, "path": str(target), "project": project["name"], "chars": len(body)}


# --------------------------------------------------------------------------- #
# Dispatch
# --------------------------------------------------------------------------- #

ACTIONS: dict[str, Any] = {
    "status": _status,
    "help": _help,
    "get_settings": _get_settings,
    "update_settings": _update_settings,
    "list_models": _list_models,
    "set_default_model": _set_default_model,
    "set_tier_model": _set_tier_model,
    "local_status": _local_status,
    "local_install_engine": _local_install_engine,
    "local_download": _local_download,
    "local_start": _local_start,
    "local_stop": _local_stop,
    "local_pin": _local_pin,
    "local_delete_model": _local_delete_model,
    "list_projects": _list_projects,
    "get_project": _get_project,
    "create_project": _create_project,
    "set_project_status": _set_project_status,
    "pause_project": _pause_project,
    "resume_project": _resume_project,
    "set_budget": _set_budget,
    "add_lead": _add_lead,
    "set_project_lead": _set_project_lead,
    "set_project_general": _set_project_general,
    "list_checkpoints": _list_checkpoints,
    "rollback": _rollback,
    "delete_project": _delete_project,
    "link_repo": _link_repo,
    "unlink_repo": _unlink_repo,
    "clone_repo": _clone_repo,
    "repo_status": _repo_status,
    "create_repo": _create_repo,
    "cloudflare_status": _cloudflare_status,
    "link_cloudflare": _link_cloudflare,
    "unlink_cloudflare": _unlink_cloudflare,
    "deploy_cloudflare": _deploy_cloudflare,
    "vercel_status": _vercel_status,
    "link_vercel": _link_vercel,
    "unlink_vercel": _unlink_vercel,
    "deploy": _deploy,
    "list_deployments": _list_deployments,
    "promote": _promote,
    "rollback_deployment": _rollback_deployment,
    "import_sources": _import_sources,
    "import_scan": _import_scan,
    "import_preview": _import_preview,
    "import_run": _import_run,
    "import_describe": _import_describe,
    "list_agents": _list_agents,
    "get_agent": _get_agent,
    "create_agent": _create_agent,
    "update_agent": _update_agent,
    "pause_agent": _pause_agent,
    "resume_agent": _resume_agent,
    "delete_agent": _delete_agent,
    "list_tasks": _list_tasks,
    "assign_task": _assign_task,
    "cancel_task": _cancel_task,
    "retry_task": _retry_task,
    "list_cron": _list_cron,
    "add_cron": _add_cron,
    "set_cron_enabled": _set_cron_enabled,
    "delete_cron": _delete_cron,
    "list_workflows": _list_workflows,
    "run_workflow": _run_workflow,
    "pause_workflow": _pause_workflow,
    "resume_workflow": _resume_workflow,
    "delete_workflow": _delete_workflow,
    "list_channels": _list_channels,
    "start_channel": _start_channel,
    "stop_channel": _stop_channel,
    "bind_channel": _bind_channel,
    "unbind": _unbind,
    "send_message": _send_message,
    "list_skills": _list_skills,
    "create_skill": _create_skill,
    "set_skill_enabled": _set_skill_enabled,
    "attach_skill": _attach_skill,
    "detach_skill": _detach_skill,
    "list_skill_proposals": _list_skill_proposals,
    "accept_skill_proposal": _accept_skill_proposal,
    "reject_skill_proposal": _reject_skill_proposal,
    "list_tools": _list_tools,
    "create_custom_tool": _create_custom_tool,
    "set_tool_enabled": _set_tool_enabled,
    "test_custom_tool": _test_custom_tool,
    "set_agent_tools": _set_agent_tools,
    "list_memories": _list_memories,
    "remember": _remember,
    "forget": _forget,
    "list_approvals": _list_approvals,
    "usage_summary": _usage_summary,
    "list_mcp": _list_mcp,
    "restart_mcp": _restart_mcp,
    "run_digest": _run_digest,
    "backup": _backup,
    "export_project": _export_project,
}


async def run(ctx: ToolContext, args: dict[str, Any]) -> str:
    """The tool handler: dispatch one action and return compact JSON, never raising."""
    action = str((args or {}).get("action") or "").strip().lower()
    handler = ACTIONS.get(action)
    if handler is None:
        return _dumps(
            {
                "ok": False,
                "error": f"unknown action '{action}'." if action else "action is required.",
                "actions": action_names(),
            }
        )
    try:
        params = _params((args or {}).get("params"))
        payload = await handler(ctx, params)
    except ActionError as exc:
        return _dumps({"ok": False, "action": action, "error": str(exc)})
    except Exception as exc:  # noqa: BLE001 - an action must never break the agent loop
        log.warning("operate_agentdesk %s failed: %s", action, exc)
        return _dumps({"ok": False, "action": action, "error": f"{type(exc).__name__}: {exc}"})
    return _dumps({"action": action, **payload})


def _dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, default=str)


def _short(text: Any, limit: int = 200) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


#: Administrator only, ``group="control"``, and **not** safe: it reconfigures GrokPot,
#: so the destructive actions go through the approval gate (v3.1 §20).
toolkit.register(
    SCHEMA,
    run,
    kinds=("administrator",),
    safe=False,
    tags=("control",),
    group="control",
)
