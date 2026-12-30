"""Approval gates: pause a risky tool call until the user says yes.

``gate()`` is called from the top of :func:`agentdesk.runtime.tools.execute`. When
approval is required it creates an :class:`~agentdesk.models.Approval` row, turns
the agent 🟡 *Waiting for your approval*, notifies the user through
``settings.approval_notify_channel``, and awaits the decision. The user answers
from the UI (``POST /api/approvals/{id}/approve``) or by replying ``approve 12``
on any messaging channel.

``gate()`` is the thin wrapper; :func:`gate_raw` is the same thing addressed by ids
rather than by a :class:`~agentdesk.runtime.tools.ToolContext` — v5.0 §34.2 needs it,
because a Codex approval request arrives from the app-server, mid-turn, with no tool
context anywhere near it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from .. import config, db, store
from ..events import bus
from . import toolkit
from .inbox import set_status

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .tools import ToolContext

log = logging.getLogger("agentdesk.approvals")

#: v3.6 §27.3: what a deferred approval's decision handler looks like.
DecisionHandler = Callable[[dict[str, Any], str], Awaitable[None]]

DENIED = "[denied by user]"
TIMED_OUT = "[approval timed out]"
WAITING_DETAIL = "Waiting for your approval"

#: Tools that always run, even in ``approval_mode="all"``: they only orchestrate
#: agents/plans inside GrokPot or read state, and never touch the outside world.
NEVER_APPROVE = frozenset(
    {
        "finish",
        "list_files",
        "read_file",
        "list_skills",
        "use_skill",
        "read_skill_file",
        "list_projects",
        "get_status_summary",
        "send_message_to_agent",
        "delegate_task",
        "ask_administrator",
        "relay_to_administrator",
        "create_project",
        "create_plan",
        "create_agent",
        "assign_task",
        "schedule_cron",
        "set_project_status",
        # v3.6 §27.4: defining and running a workflow only orchestrates agents inside
        # GrokPot; a schedule on one, and every gate in it, ask the user separately.
        "create_workflow",
        "update_workflow",
        "run_workflow",
        "list_workflows",
    }
)

#: Tools that are risky by nature (``approval_mode="risky"``). ``write_file`` is
#: confined to the project workspace, but that workspace is often a folder the user
#: already had, and a file such as ``.claude/settings.json`` can start a command
#: the next time Claude Code runs. It asks the same way Claude's own Write does.
RISKY_TOOLS = frozenset(
    {"write_file", "run_shell", "cli_status", "search_files", "query_json", "media_info"}
)

#: The Administrator's control tool (v3.1 §20). Only its destructive actions are gated,
#: so ``status`` and the other read-only actions stay a plain tool call.
OPERATE_TOOL = "operate_agentdesk"

#: v3.3 §25: the repo tools are safe apart from the two calls that change something
#: outside the working copy. ``tool -> {action: why}``, checked in ``risky`` mode.
#: v4.0 §32: the ``vercel`` tool joins them — ``{project}`` is the project's name.
GATED_REPO_ACTIONS: dict[str, dict[str, str]] = {
    "cloudflare": {"add_domain": "adds a custom domain to {project}"},
    "git": {"push": "pushes commits to the remote"},
    "github": {"merge_pr": "merges a pull request"},
    "vercel": {
        "promote": "promotes a deployment of {project} to production",
        "rollback": "rolls {project}'s production back to an earlier deployment",
        "env_set": "sets the environment variable {key} on {project}'s Vercel project",
    },
}

#: v4.0 §32: actions gated only for certain arguments — ``tool -> {action: (flag, why)}``,
#: the same conditional pattern as ``operate_agentdesk unlink_repo``. ``vercel deploy``
#: is free for a preview and asks the user for production.
CONDITIONAL_REPO_ACTIONS: dict[str, dict[str, tuple[str, str]]] = {
    "cloudflare": {"deploy": ("production", "deploys {project} to production on Cloudflare")},
    "vercel": {"deploy": ("production", "deploys {project} to production")},
}

#: v5.0 §34.2: an agent on a ``chatgpt:`` model does its work through Codex's own shell
#: and file tools, so the thing asking for permission is Codex, not a GrokPot tool.
#: The app-server asks before each one (``*/requestApproval``) and the provider's bridge
#: turns the question into a normal approval row under this pseudo-tool.
CODEX_TOOL = "codex"
#: v5.1: the same for an agent on a ``claude:`` model — Claude Code's Bash/Edit/Write.
CLAUDE_TOOL = "claude"

#: What Codex may ask for, and how the approval reads. Gated in ``risky`` *and* ``all``
#: (running a command and writing a file are exactly what the modes are about); in
#: ``off`` nothing here is ever asked, the same as every other tool.
GATED_CODEX_ACTIONS: dict[str, str] = {
    "run": "wants to run `{what}`",
    "write": "wants to change `{what}`",
}

#: Connected social accounts: ``post``, ``reply`` and ``delete_post`` are public and
#: irreversible, so they ask in *every* approval mode — ``off`` included; nothing else
#: overrides ``off``. The reads (``list_accounts``, ``read_timeline``, ``read_mentions``)
#: follow the ordinary rules. ``{account}`` is "@handle (Bluesky)" from the vault.
SOCIAL_TOOL = "social_account"
GATED_SOCIAL_ACTIONS: dict[str, str] = {
    "post": "publishes a public post as {account}",
    "reply": "publishes a public reply as {account}",
    "delete_post": "permanently deletes a post from {account}",
}

EXPIRY_INTERVAL = 30.0

#: v3.6 §27.3: approvals that are *filed* rather than *awaited* — the tool returns
#: straight away and a decision handler does the work later. They are never a reason to
#: gate a tool call (:func:`reason_for` returns ``None`` for them), which matters for
#: ``workflow_gate``: the workflow engine files it itself and waits on its own future.
DEFERRED_TOOLS = frozenset({"schedule_cron", "workflow_schedule", "workflow_gate"})

#: approval id -> future resolved with the final status.
_waiters: dict[int, asyncio.Future[str]] = {}

#: tool name -> what to run once the user has decided one of its approvals (v3.6 §27.3).
_DECISION_HANDLERS: dict[str, DecisionHandler] = {}


# --------------------------------------------------------------------------- #
# Decision
# --------------------------------------------------------------------------- #


def _publish(approval: dict[str, Any]) -> None:
    bus.publish("approval", approval=approval)


def register_decision_handler(tool_name: str, handler: DecisionHandler) -> DecisionHandler:
    """Run ``handler(approval, status)`` after one of ``tool_name``'s approvals is decided.

    This is how a *deferred* approval does its work: ``schedule_cron`` enables and
    registers the cron job, ``workflow_schedule`` registers the workflow's timer (or
    reverts the trigger to manual), ``workflow_gate`` wakes the waiting run. Registered
    at import time by the module that owns the tool.
    """
    _DECISION_HANDLERS[str(tool_name)] = handler
    return handler


def decision_handler_for(tool_name: str) -> DecisionHandler | None:
    return _DECISION_HANDLERS.get(str(tool_name))


async def _fire_decision_handler(approval: dict[str, Any], status: str) -> None:
    """Invoke the handler for this approval's tool. Never raises."""
    handler = _DECISION_HANDLERS.get(str(approval.get("tool") or ""))
    if handler is None:
        return
    try:
        await handler(approval, status)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - a bad handler must not break the decision
        log.warning(
            "decision handler for %s (approval %s) failed: %s",
            approval.get("tool"),
            approval.get("id"),
            exc,
        )


async def decide(
    approval_id: int, status: str, decided_via: str = "ui", note: str = ""
) -> dict[str, Any] | None:
    """Approve, deny or expire an approval and wake the waiting tool call."""
    approval = await db.run_db(store.set_approval_status, approval_id, status, decided_via, note)
    if approval is None:
        return await db.run_db(store.get_approval, approval_id)
    _publish(approval)
    future = _waiters.get(approval_id)
    if future is not None and not future.done():
        future.set_result(status)
    # v3.6 §27.3: after the row is written, so a handler that reads it sees the decision.
    await _fire_decision_handler(approval, status)
    return approval


async def expire_stale() -> list[dict[str, Any]]:
    """Mark timed-out approvals expired (also used by the periodic loop)."""
    timeout = int(config.get_settings().approval_timeout_seconds or 900)
    expired = await db.run_db(store.expire_stale_approvals, timeout)
    for approval in expired:
        _publish(approval)
        future = _waiters.get(approval["id"])
        if future is not None and not future.done():
            future.set_result("expired")
        # A deferred approval nobody answered is a decision too: the cron job is
        # dropped, the workflow's gate cancels its run.
        await _fire_decision_handler(approval, "expired")
    return expired


async def expiry_loop(interval: float = EXPIRY_INTERVAL) -> None:
    """Background task started from the app lifespan."""
    while True:
        await asyncio.sleep(interval)
        try:
            await expire_stale()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - never kill the loop
            log.warning("approval expiry failed: %s", exc)


# --------------------------------------------------------------------------- #
# The guard
# --------------------------------------------------------------------------- #


def reason_for(
    tool: str, arguments: dict[str, Any] | None = None, project_name: str = ""
) -> str | None:
    """Why this call needs approval, or ``None`` when it may just run.

    ``project_name`` (v4.0 §32) lets the ``vercel`` reasons read "deploys Widget to
    production" — :func:`gate` resolves it from the calling agent's project.
    """
    settings = config.get_settings()
    mode = (settings.approval_mode or "risky").lower()
    # Publishing or deleting through a connected social account is customer-facing and
    # cannot be undone: it asks even when approvals are otherwise switched off.
    social_reason = _social_reason(tool, arguments)
    if social_reason is not None:
        return social_reason
    if mode == "off" or tool in NEVER_APPROVE or tool in DEFERRED_TOOLS or tool in toolkit.safe_names():
        return None
    # v5.0 §34.2: Codex asks before every command and every file change, so the reason
    # can name what it wants — in ``all`` as much as in ``risky``.
    if tool in (CODEX_TOOL, CLAUDE_TOOL):
        return _codex_reason(arguments, project_name)
    if tool == "write_file":
        path = _short(str((arguments or {}).get("path") or "a file"), 200)
        return f"write_file wants to change `{path}`."
    # Destructive Administrator actions name what will run. In ``all`` the same
    # detail is more useful than "every tool call is confirmed".
    if tool == OPERATE_TOOL:
        action = _operate_action(arguments)
        params = _operate_params(arguments)
        if action and _destructive(action, params):
            return _operate_approval_detail(action, params) or (
                f"changes GrokPot's configuration ({action})."
            )
    if mode == "all":
        return "approval_mode is 'all' — every tool call is confirmed."
    if tool in RISKY_TOOLS:
        return f"{tool} can change files or run commands on your machine."
    # v3.3 §25: `git push` and `github merge_pr` — everything else about a repo is safe.
    # v4.0 §32: `vercel` production deploys, promote, rollback and env_set.
    repo_reason = _repo_reason(tool, arguments, project_name)
    if repo_reason is not None:
        return repo_reason
    # v3.1 §19: a custom tool its author marked as needing a look first.
    if _custom_requires_approval(tool):
        return f"{tool} is a custom tool marked as requiring approval."
    if tool == "message_user":
        channel = str((arguments or {}).get("channel") or settings.preferred_channel or "chat")
        if channel not in ("chat", "voice"):
            return f"sends a message to you over {channel}."
    if tool.startswith("mcp__") and _mcp_requires_approval(tool):
        return f"{tool} belongs to an MCP server marked 'requires approval'."
    blob = json.dumps(arguments or {}, default=str).lower()
    for keyword in settings.approval_keywords:
        if keyword and keyword.lower() in blob:
            return f"the arguments contain '{keyword.strip()}'."
    return None


def _operate_action(arguments: dict[str, Any] | None) -> str:
    return str((arguments or {}).get("action") or "").strip().lower()


def _operate_approval_detail(action: str, params: dict[str, Any]) -> str | None:
    """The sentence on the approval card for a custom tool the Administrator wants to add or run.

    The generic "changes GrokPot's configuration" line hides the command, URL and body,
    which is exactly what the user has to judge.
    """
    if action == "create_custom_tool":
        name = str(params.get("name") or "a tool").strip() or "a tool"
        kind = str(params.get("kind") or "http").strip().lower()
        cfg = _mapping(params.get("config"))
        # Approving the create is also agreeing to how the tool runs later: it asks
        # every time, because the model cannot waive its own approval.
        if kind == "script":
            command = _command_text(cfg.get("command")) or "(no command)"
            return (
                f"create_custom_tool wants to add script tool `{_short(name, 80)}` "
                f"that runs `{_short(command, 500)}`. "
                "GrokPot will ask before each use of this tool."
            )
        return _http_tool_sentence("create_custom_tool wants to add", name, cfg) + (
            " GrokPot will ask before each use of this tool."
        )
    if action == "test_custom_tool":
        slug = str(params.get("slug") or "").strip() or "a tool"
        record = _custom_tool_record(slug)
        cfg = _mapping((record or {}).get("config"))
        kind = str((record or {}).get("kind") or "").strip().lower()
        if kind == "script" or (not kind and cfg.get("command")):
            command = _command_text(cfg.get("command")) or "(no command)"
            return (
                f"test_custom_tool wants to run script tool `{_short(slug, 80)}`: "
                f"`{_short(command, 500)}`." + _never_ask_note(record)
            )
        if kind == "http" or cfg.get("url"):
            return _http_tool_sentence("test_custom_tool wants to run", slug, cfg) + _never_ask_note(
                record
            )
        return f"test_custom_tool wants to run `{_short(slug, 80)}`." + _never_ask_note(record)
    if action == "set_tool_enabled":
        slug = str(params.get("slug") or "a tool").strip() or "a tool"
        record = _custom_tool_record(slug)
        cfg = _mapping((record or {}).get("config"))
        kind = str((record or {}).get("kind") or "").strip().lower()
        if kind == "script" or (not kind and cfg.get("command")):
            command = _command_text(cfg.get("command")) or "(no command)"
            return (
                f"set_tool_enabled wants to enable script tool `{_short(slug, 80)}` "
                f"that runs `{_short(command, 500)}`." + _never_ask_note(record)
            )
        if kind == "http" or cfg.get("url"):
            return _http_tool_sentence("set_tool_enabled wants to enable", slug, cfg) + _never_ask_note(
                record
            )
        return f"set_tool_enabled wants to enable custom tool `{_short(slug, 80)}`." + _never_ask_note(
            record
        )
    return None


def _http_tool_sentence(verb: str, name: str, cfg: dict[str, Any]) -> str:
    method = str(cfg.get("method") or "GET").strip().upper() or "GET"
    url = str(cfg.get("url") or "").strip() or "(no url)"
    body = cfg.get("body")
    body_text = ""
    if body not in (None, "", {}, []):
        rendered = body if isinstance(body, str) else json.dumps(body, default=str)
        body_text = f" with body `{_short(rendered, 500)}`"
    return f"{verb} HTTP tool `{_short(name, 80)}` that sends {method} {_short(url, 300)}{body_text}."


def _mapping(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except json.JSONDecodeError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _command_text(command: Any) -> str:
    if isinstance(command, list):
        return " ".join(str(part) for part in command if str(part).strip())
    return str(command or "").strip()


def _custom_tool_record(slug: str) -> dict[str, Any] | None:
    if not slug or slug == "a tool":
        return None
    try:
        record = db.with_session(store.get_custom_tool, slug)
    except Exception:  # noqa: BLE001 - a missing table must not hide the approval
        return None
    return record if isinstance(record, dict) else None


def _never_ask_note(record: dict[str, Any] | None) -> str:
    """Disclosed when a stored tool is set to skip its per-use approval."""
    if record is None or record.get("requires_approval"):
        return ""
    return " This tool is set to run without asking — requires_approval is off in Settings."


def _operate_params(arguments: dict[str, Any] | None) -> dict[str, Any]:
    """``params`` of an ``operate_agentdesk`` call, tolerating a stringified object."""
    raw = (arguments or {}).get("params")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except json.JSONDecodeError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _destructive(action: str, params: dict[str, Any] | None = None) -> bool:
    """Whether one ``operate_agentdesk`` action changes GrokPot's configuration.

    Imported lazily: :mod:`agentdesk.runtime.operate` reaches into most of the runtime,
    and this module is imported by ``tools.py`` before any of that exists.
    """
    from . import operate

    return operate.is_destructive(action, params)


def _repo_reason(tool: str, arguments: dict[str, Any] | None, project_name: str = "") -> str | None:
    """Why one ``git`` / ``github`` / ``vercel`` action needs the user (§25, §32), else ``None``."""
    actions = GATED_REPO_ACTIONS.get(tool) or {}
    conditional = CONDITIONAL_REPO_ACTIONS.get(tool) or {}
    if not actions and not conditional:
        return None
    args = arguments or {}
    action = str(args.get("action") or "").strip().lower()
    why = actions.get(action)
    if why is None and action in conditional:
        flag, text = conditional[action]
        if _truthy(args.get(flag)):
            why = text
    if why is None:
        return None
    fields = {
        "project": str(project_name or "").strip() or "the project",
        "key": str(args.get("key") or "").strip() or "a variable",
    }
    return f"{tool} {action} {why.format(**fields)}."


def _social_reason(tool: str, arguments: dict[str, Any] | None) -> str | None:
    """Why one ``social_account`` action needs the user, else ``None``."""
    if tool != SOCIAL_TOOL:
        return None
    args = arguments or {}
    action = str(args.get("action") or "").strip().lower()
    why = GATED_SOCIAL_ACTIONS.get(action)
    if why is None:
        return None
    from .. import social_vault  # lazy: this module is imported before the vault

    account = social_vault.label(str(args.get("account_id") or ""))
    return f"{tool} {action} {why.format(account=account)}."


def _codex_reason(arguments: dict[str, Any] | None, project_name: str = "") -> str | None:
    """Why Codex needs the user for this one (v5.0 §34.2), else ``None``.

    Reads "Codex wants to run `npm test` in Newsletter Bot" — the agent's project is
    the context the user needs, because the command runs in *that* workspace.
    """
    args = arguments or {}
    action = str(args.get("action") or "").strip().lower()
    template = GATED_CODEX_ACTIONS.get(action)
    if template is None:
        return None
    what = _short(str(_first_of(args, "command", "path", "detail") or "something"), 200)
    where = f" in {project_name.strip()}" if str(project_name or "").strip() else ""
    return f"Codex {template.format(what=what)}{where}."


def _first_of(arguments: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if arguments.get(key):
            return arguments[key]
    return None


def _truthy(value: Any) -> bool:
    """``production: "true"`` counts as much as ``production: true`` (the model's choice)."""
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _names_project(tool: str) -> bool:
    """Whether any of this tool's gate reasons mentions the project."""
    if tool in (CODEX_TOOL, CLAUDE_TOOL):  # v5.0 §34.2: "… in Newsletter Bot"
        return True
    texts = list((GATED_REPO_ACTIONS.get(tool) or {}).values())
    texts += [why for _flag, why in (CONDITIONAL_REPO_ACTIONS.get(tool) or {}).values()]
    return any("{project}" in text for text in texts)


async def _project_label(ctx: ToolContext, tool: str, arguments: dict[str, Any] | None) -> str:
    """The project's name for a ``vercel`` reason (v4.0 §32); ``""`` for everything else."""
    if not _names_project(tool):
        return ""
    raw = (arguments or {}).get("project_id")
    project_id: int | None
    try:
        project_id = int(raw) if raw not in (None, "") else ctx.project_id
    except (TypeError, ValueError):
        project_id = ctx.project_id
    if not project_id:
        return ""
    project = await db.run_db(store.get_project, int(project_id))
    return str(project.get("name") or "") if project else ""


def _custom_requires_approval(tool: str) -> bool:
    from . import custom_tools

    return custom_tools.requires_approval(tool)


def _mcp_requires_approval(tool: str) -> bool:
    from . import mcp as mcp_runtime

    server_id = mcp_runtime.server_id_for(tool)
    if not server_id:
        return False
    for server in config.get_settings().mcp_servers:
        if server.id == server_id:
            return bool(server.requires_approval)
    return False


async def gate(ctx: ToolContext, tool: str, arguments: dict[str, Any] | None = None) -> str | None:
    """``None`` → run the tool. A string → return that string instead of running it."""
    reason = reason_for(tool, arguments, await _project_label(ctx, tool, arguments))
    if reason is None:
        return None
    return await gate_raw(
        agent_id=ctx.agent_id,
        agent_name=str(ctx.agent.get("name") or ""),
        project_id=ctx.project_id,
        task_id=ctx.task_id,
        tool=tool,
        arguments=arguments,
        reason=reason,
    )


async def gate_raw(
    *,
    agent_id: int,
    agent_name: str = "",
    project_id: int | None = None,
    task_id: int | None = None,
    tool: str,
    arguments: dict[str, Any] | None = None,
    reason: str = "",
) -> str | None:
    """Everything :func:`gate` does, without a :class:`ToolContext` (v5.0 §34.2).

    The Codex approval bridge has ids, not a tool context: the thing asking is the
    app-server, mid-turn, and there is no ``ToolContext`` anywhere near it. ``reason``
    is the decision *and* the wording — an empty one means "no approval needed", so a
    caller that wants the default rules asks :func:`reason_for` first (as :func:`gate`
    does). Returns ``None`` when the call may proceed.
    """
    if not reason:
        return None
    agent = await db.run_db(store.get_agent, int(agent_id)) or {
        "id": int(agent_id),
        "name": agent_name,
    }
    # v4.0 §32: the row the user sees (and the bell renders) never carries a secret
    # value — ``vercel env_set`` stores ``value: "[redacted]"``. Lazy import: tools.py
    # imports this module.
    from . import tools as tools_runtime

    approval = await db.run_db(
        store.create_approval,
        agent_id=int(agent_id),
        tool=tool,
        arguments=tools_runtime.redact_arguments(tool, arguments or {}),
        reason=reason,
        project_id=project_id,
        task_id=task_id,
    )
    approval_id = int(approval["id"])
    loop = asyncio.get_running_loop()
    future: asyncio.Future[str] = loop.create_future()
    _waiters[approval_id] = future

    _publish({**approval, "agent_name": agent_name or agent.get("name") or ""})
    await set_status(int(agent_id), "yellow", WAITING_DETAIL, None)
    await notify(agent, approval)
    # v3 §8: the in-app notification bus, after the channel message so the light and
    # the chat note are already in place when the toast appears.
    from . import notify as notify_bus

    await notify_bus.notify(
        f"{agent_name or agent.get('name') or 'An agent'} needs your approval",
        _describe(approval),
        "warning",
        {"type": "approval", "id": approval_id},
        agent=agent,
    )

    timeout = max(5, int(config.get_settings().approval_timeout_seconds or 900))
    try:
        status = await asyncio.wait_for(asyncio.shield(future), timeout)
    except (asyncio.TimeoutError, TimeoutError):
        # A decision may have committed just as the timer fired. Use the winning
        # stored result; never overwrite it or report the opposite outcome.
        decided = await decide(approval_id, "expired", "timeout")
        status = decided["status"] if decided else "expired"
    finally:
        _waiters.pop(approval_id, None)
        await set_status(int(agent_id), "green", await _resume_detail(task_id), None)

    if status == "approved":
        return None
    return DENIED if status == "denied" else TIMED_OUT


# --------------------------------------------------------------------------- #
# Deferred approvals (v3.6 §27.3)
# --------------------------------------------------------------------------- #


async def file_deferred(
    agent_id: int,
    tool: str,
    arguments: dict[str, Any] | None = None,
    reason: str = "",
    project_id: int | None = None,
    task_id: int | None = None,
) -> dict[str, Any]:
    """Create an approval, tell the user about it, and return immediately.

    The opposite of :func:`gate`: nothing waits here. The caller has already done
    whatever it can do without the user (created the cron row disabled, saved the
    workflow with its schedule inert) and the decision handler registered for ``tool``
    finishes the job when the user answers.
    """
    approval = await db.run_db(
        store.create_approval,
        agent_id=int(agent_id),
        tool=tool,
        arguments=arguments or {},
        reason=reason,
        project_id=project_id,
        task_id=task_id,
    )
    agent = await db.run_db(store.get_agent, int(agent_id)) or {"id": agent_id, "name": ""}
    _publish({**approval, "agent_name": agent.get("name") or ""})
    await notify(agent, approval)
    from . import notify as notify_bus

    await notify_bus.notify(
        f"{agent.get('name') or 'An agent'} needs your approval",
        _describe(approval),
        "warning",
        {"type": "approval", "id": approval["id"]},
        agent=agent,
    )
    log.info("filed a deferred %s approval (#%s)", tool, approval["id"])
    return approval


async def _resume_detail(task_id: int | None) -> str:
    """Back to the task title the agent was showing before it asked."""
    if task_id is not None:
        task = await db.run_db(store.get_task, int(task_id))
        if task and task.get("title"):
            return str(task["title"])
    return "Working"


# --------------------------------------------------------------------------- #
# Notification
# --------------------------------------------------------------------------- #


def notification_text(agent: dict[str, Any], approval: dict[str, Any]) -> str:
    what = _describe(approval)
    # v3.6 §27.3: a deferred approval is not a tool call waiting to run — it is a
    # schedule or a gate — so it gets the wording that actually fits.
    verb = "asks you to allow" if str(approval.get("tool")) in DEFERRED_TOOLS else "wants to run"
    return (
        f"{agent.get('name') or 'An agent'} {verb}: {what}. "
        f"Reply `approve {approval['id']}` or `deny {approval['id']}`."
    )


def _describe(approval: dict[str, Any]) -> str:
    arguments = approval.get("arguments") or {}
    tool = str(approval.get("tool") or "")
    friendly = _describe_deferred(tool, arguments)
    if friendly:
        return friendly
    if tool == "write_file":
        path = _short(str(arguments.get("path") or "a file"), 200)
        return f"write_file — change `{path}`"
    if tool == OPERATE_TOOL:
        action = _operate_action(arguments)
        detail = _operate_approval_detail(action, _operate_params(arguments))
        if detail:
            return detail
    for key in ("command", "path", "text", "url", "query"):
        value = arguments.get(key)
        if value:
            return f"{approval['tool']} — {_short(str(value), 200)}"
    if arguments:
        return f"{approval['tool']} {_short(json.dumps(arguments, default=str), 200)}"
    return str(approval["tool"])


def _describe_deferred(tool: str, arguments: dict[str, Any]) -> str:
    """v3.6 §27.3: the three deferred approvals read as sentences, not as JSON.

    "Schedule for Researcher — every day at 09:00", "Schedule for the workflow
    Newsletter — weekly Mon 09:00", "Gate: Publish newsletter?".
    """
    if tool not in DEFERRED_TOOLS:
        return ""
    when = str(arguments.get("human_freq") or arguments.get("cron_expr") or "").strip()
    if tool == "schedule_cron":
        who = str(arguments.get("agent") or "an agent").strip()
        what = _short(str(arguments.get("instructions") or ""), 120)
        return f"Schedule for {who} — {when or 'on a schedule'}" + (f": {what}" if what else "")
    if tool == "workflow_schedule":
        name = str(arguments.get("name") or "a workflow").strip()
        return f"Schedule for the workflow {name} — {when or 'on a schedule'}"
    title = str(arguments.get("title") or "").strip()
    name = str(arguments.get("workflow") or "").strip()
    label = f"Gate: {title or 'continue?'}"
    return f"{label} ({name})" if name else label


async def notify(agent: dict[str, Any], approval: dict[str, Any]) -> None:
    """Tell the user, through ``approval_notify_channel`` (``"chat"`` = in-app)."""
    from ..channels.manager import manager

    text = notification_text(agent, approval)
    channel = (config.get_settings().approval_notify_channel or "chat").strip() or "chat"
    try:
        await manager.send_to_user(text, channel=channel, agent=agent)
    except Exception as exc:  # noqa: BLE001 - fall back to the in-app chat
        log.warning("approval notification over '%s' failed: %s", channel, exc)
        if channel != "chat":
            try:
                await manager.send_to_user(text, channel="chat", agent=agent)
            except Exception as inner:  # noqa: BLE001 - defensive
                log.warning("approval notification fallback failed: %s", inner)


def _short(text: str, limit: int) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


async def list_pending() -> list[dict[str, Any]]:
    return await db.run_db(store.list_approvals, "pending")
