"""Durable memory (v3 §1): scope resolution, prompt injection and the agent tools.

Memories are short facts, preferences and lessons stored per *scope*:

* ``global`` — the user's own preferences and anything true everywhere.
* ``agent:<id>`` — what one agent learned about its own work.
* ``project:<id>`` — facts about one project, shared by every agent on it.

Importing this module registers ``remember`` / ``recall`` / ``forget`` /
``list_memories`` with :mod:`agentdesk.runtime.toolkit`; :func:`section` builds the
block that :func:`agentdesk.runtime.agent_runner._system_prompt` appends.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from .. import config, db, store
from ..events import bus
from . import prompts, toolkit

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .tools import ToolContext

log = logging.getLogger("agentdesk.memory")

MAX_CONTENT_CHARS = 2_000
DEFAULT_RECALL = 8


def enabled(settings: config.Settings | None = None) -> bool:
    return bool((settings or config.get_settings()).memory_enabled)


def scopes_for(agent: dict[str, Any], project_id: int | None = None) -> list[str]:
    """The scopes whose memories this agent may see, widest first."""
    out = [store.GLOBAL_SCOPE]
    pid = project_id if project_id is not None else agent.get("project_id")
    if pid:
        out.append(f"project:{int(pid)}")
    if agent.get("id"):
        out.append(f"agent:{int(agent['id'])}")
    return out


def resolve_scope(agent: dict[str, Any], requested: Any, project_id: int | None = None) -> str:
    """Turn a tool's ``scope`` argument into a real scope.

    ``"auto"`` (the default) means: the Concierge and Administrator speak for the user,
    so they write to ``global``; a project agent writes to its own ``agent:<id>``.
    An agent that wants a project-wide fact says ``scope="project"`` explicitly.
    """
    text = str(requested or "auto").strip().lower()
    pid = project_id if project_id is not None else agent.get("project_id")
    if text in ("", "auto"):
        if str(agent.get("kind") or "worker") in ("concierge", "administrator"):
            return store.GLOBAL_SCOPE
        return f"agent:{int(agent['id'])}" if agent.get("id") else store.GLOBAL_SCOPE
    if text in ("global", "user"):
        return store.GLOBAL_SCOPE
    if text in ("project", "project:current"):
        return f"project:{int(pid)}" if pid else store.GLOBAL_SCOPE
    if text in ("agent", "self", "me", "agent:self"):
        return f"agent:{int(agent['id'])}" if agent.get("id") else store.GLOBAL_SCOPE
    return store.normalise_scope(text)


def broadcast(scope: str) -> None:
    bus.publish("memory_changed", scope=scope)


# --------------------------------------------------------------------------- #
# Prompt injection
# --------------------------------------------------------------------------- #


async def section(agent: dict[str, Any], project_id: int | None = None) -> str | None:
    """The "Memory" block for an agent's system prompt, or ``None`` when there is none."""
    settings = config.get_settings()
    if not enabled(settings):
        return None
    limit = max(0, int(settings.memory_max_items_in_prompt or 0))
    if not limit:
        return None
    items = await db.run_db(store.prompt_memories, scopes_for(agent, project_id), limit)
    if not items:
        return prompts.memory_hint(agent)
    # Reading a memory into a prompt counts as using it, which is what keeps the
    # "most recently used" ordering meaningful instead of just "most recently edited".
    await db.run_db(store.touch_memory, [int(item["id"]) for item in items])
    return prompts.memory_section(items, agent)


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #


async def _remember(ctx: ToolContext, args: dict[str, Any]) -> str:
    content = str(args.get("content") or "").strip()
    if not content:
        return "[error] remember needs some content."
    scope = resolve_scope(ctx.agent, args.get("scope"), ctx.project_id)
    tags = args.get("tags")
    if isinstance(tags, str):
        tags = [part.strip() for part in tags.split(",") if part.strip()]
    record = await db.run_db(
        store.upsert_memory,
        scope=scope,
        key=str(args.get("key") or "").strip(),
        content=content[:MAX_CONTENT_CHARS],
        tags=[str(t) for t in tags] if isinstance(tags, list) else None,
        pinned=bool(args.get("pinned")) if args.get("pinned") is not None else None,
        source=str(ctx.agent.get("name") or "agent"),
    )
    broadcast(scope)
    label = f" as '{record['key']}'" if record["key"] else ""
    return f"Remembered{label} in {scope} (memory #{record['id']})."


async def _recall(ctx: ToolContext, args: dict[str, Any]) -> str:
    query = str(args.get("query") or "").strip()
    limit = max(1, min(int(args.get("limit") or DEFAULT_RECALL), 50))
    requested = str(args.get("scope") or "all").strip().lower()
    if requested in ("", "all"):
        scopes = scopes_for(ctx.agent, ctx.project_id)
    else:
        scopes = [resolve_scope(ctx.agent, requested, ctx.project_id)]
    records = await db.run_db(store.search_memories, query, scopes, limit)
    if not records:
        return f"Nothing remembered about '{query}'." if query else "No memories yet."
    await db.run_db(store.touch_memory, [int(r["id"]) for r in records])
    return "\n".join(_line(record) for record in records)


async def _forget(ctx: ToolContext, args: dict[str, Any]) -> str:
    raw = args.get("memory_id")
    try:
        memory_id = int(raw)
    except (TypeError, ValueError):
        return "[error] forget needs the numeric memory_id shown by recall or list_memories."
    allowed = set(scopes_for(ctx.agent, ctx.project_id))
    existing = await db.run_db(store.get_memory, memory_id)
    if existing is None:
        return f"[error] there is no memory #{memory_id}."
    if existing["scope"] not in allowed:
        return f"[error] memory #{memory_id} belongs to {existing['scope']}, which is not yours to forget."
    removed = await db.run_db(store.delete_memory, memory_id)
    if removed is None:  # pragma: no cover - re-checked above
        return f"[error] there is no memory #{memory_id}."
    broadcast(removed["scope"])
    return f"Forgot memory #{memory_id} ({removed['scope']})."


async def _list_memories(ctx: ToolContext, args: dict[str, Any]) -> str:
    requested = str(args.get("scope") or "").strip().lower()
    if requested and requested != "all":
        scopes = [resolve_scope(ctx.agent, requested, ctx.project_id)]
    else:
        scopes = scopes_for(ctx.agent, ctx.project_id)
    records = await db.run_db(store.prompt_memories, scopes, 100)
    if not records:
        return "No memories in your scopes yet. Use remember(content) to add one."
    return "\n".join(_line(record) for record in records)


def _line(record: dict[str, Any]) -> str:
    pin = "📌 " if record.get("pinned") else ""
    key = f"{record['key']}: " if record.get("key") else ""
    return f"- #{record['id']} [{record['scope']}] {pin}{key}{record['content']}"


_SCOPE_DESCRIPTION = (
    "Where to store it: 'auto' (default — your own agent scope, or global for the "
    "Concierge/Administrator), 'global' for the user's own preferences, 'project' for "
    "a fact about this project, or an explicit 'agent:<id>' / 'project:<id>'."
)

REMEMBER_SCHEMA: dict[str, Any] = {
    "name": "remember",
    "description": (
        "Store a durable fact, preference or lesson learned so future tasks can use it. "
        "Keep each entry to one or two sentences."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "content": {"type": "string", "description": "The fact, in one or two sentences."},
            "key": {"type": "string", "description": "Optional short label; re-using it replaces that entry."},
            "scope": {"type": "string", "description": _SCOPE_DESCRIPTION},
            "tags": {"type": "array", "items": {"type": "string"}},
            "pinned": {"type": "boolean", "description": "Pin it to the top of every prompt."},
        },
        "required": ["content"],
    },
}

RECALL_SCHEMA: dict[str, Any] = {
    "name": "recall",
    "description": "Search your memories for something you were told or learned earlier.",
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Words to look for."},
            "scope": {"type": "string", "description": "'all' (default), 'global', 'project' or 'agent'."},
            "limit": {"type": "integer", "description": f"How many to return (default {DEFAULT_RECALL})."},
        },
        "required": ["query"],
    },
}

FORGET_SCHEMA: dict[str, Any] = {
    "name": "forget",
    "description": "Delete one of your memories, by the id that recall or list_memories showed.",
    "parameters": {
        "type": "object",
        "properties": {"memory_id": {"type": "integer"}},
        "required": ["memory_id"],
    },
}

LIST_SCHEMA: dict[str, Any] = {
    "name": "list_memories",
    "description": "List the memories available to you (global, your project's, and your own).",
    "parameters": {
        "type": "object",
        "properties": {"scope": {"type": "string", "description": "Optional scope filter."}},
        "required": [],
    },
}


def register() -> None:
    """Register the memory tools. Called at import time; safe to call again."""
    for schema, handler in (
        (REMEMBER_SCHEMA, _remember),
        (RECALL_SCHEMA, _recall),
        (FORGET_SCHEMA, _forget),
        (LIST_SCHEMA, _list_memories),
    ):
        toolkit.register(schema, handler, kinds=toolkit.ALL_KINDS, enabled=enabled, safe=True, tags=("memory",))


register()


# --------------------------------------------------------------------------- #
# API helpers (routers/memory.py)
# --------------------------------------------------------------------------- #


async def api_upsert(payload: dict[str, Any], memory_id: int | None = None) -> dict[str, Any]:
    """Create or edit a memory from the UI (source ``user``) and broadcast the change."""
    scope = store.normalise_scope(payload.get("scope") or store.GLOBAL_SCOPE)
    record = await db.run_db(
        store.upsert_memory,
        scope=scope,
        key=str(payload.get("key") or "").strip(),
        content=str(payload.get("content") or "")[:MAX_CONTENT_CHARS],
        tags=payload.get("tags"),
        pinned=payload.get("pinned"),
        source=payload.get("source") or ("user" if memory_id is None else None),
        memory_id=memory_id,
    )
    broadcast(record["scope"])
    return record


def dumps(records: list[dict[str, Any]]) -> str:  # pragma: no cover - debugging helper
    return json.dumps(records, indent=2, default=str)
