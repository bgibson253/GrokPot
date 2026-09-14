"""Last-used tracking for tools, skills and MCP servers, and the stale-candidate query (v5.2).

Recording — every path an agent's tool call can take ends in ``tools.execute``, which
calls :func:`record_tool_call` once the approval gate has let the call through (the
ordinary provider loop, Codex dynamic tools and the Claude Code MCP bridge all dispatch
there). ``use_skill`` / ``read_skill_file`` call :func:`record_skill_load`; custom tools
keep their own ``store.touch_custom_tool`` inside ``custom_tools.run_tool``; and
``McpManager.sync`` calls :func:`track_mcp_servers` so a configured server has a
"first seen" stamp even before its first call. Every recorder swallows its own errors:
bookkeeping never fails a tool call.

Reading — :func:`stale_candidates` is a pure computation over the store rows and
``settings.mcp_servers``; it writes nothing. It is the *only* consumer any cleanup
policy needs (flag / disable / delete are all deliberately absent here).

"Idle since" is ``last_used_at`` when a use was observed, otherwise the *floor*: the
latest of the item's ``created_at``, the agent's ``created_at`` (for a per-agent
attachment) and ``usage_tracking_since`` (``db.ensure_app_meta``). The floor is what keeps
an upgraded database honest — a skill that is older than tracking is "unknown", not idle.
The exception is a custom tool's own stamp, which has been counted since v3.1, so its
floor is just ``created_at``.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import config, db, store
from ..models import Agent, CustomTool, Skill, ToolUsage, iso_utc, utcnow
from ..schemas import json_list

if TYPE_CHECKING:  # pragma: no cover
    from .tools import ToolContext

log = logging.getLogger("agentdesk.tool_usage")

#: The MCP tool-name prefix/separator, mirrored here so this module never imports
#: ``runtime.mcp`` (which imports this one from ``McpManager.sync``).
MCP_PREFIX = "mcp__"
MCP_SEPARATOR = "__"

#: ``ToolUsage.kind`` values.
KIND_TOOL = "tool"
KIND_SKILL = "skill"
KIND_MCP_SERVER = "mcp_server"
#: ``ToolUsage.agent_id`` of a roll-up row that belongs to no single agent.
ROLLUP_AGENT = 0

#: The ``kind`` of each stale-candidate entry.
ITEM_KINDS: tuple[str, ...] = (
    "skill",  # a skill row
    "custom_tool",  # a custom tool row
    "mcp_server",  # a configured MCP server
    "agent_skill",  # one agent's attachment of a skill (``agents.skills_json``)
    "agent_custom_tool",  # one agent's attachment of a custom tool (``agents.custom_tools_json``)
    "agent_mcp_server",  # one agent listed on a server's ``agents`` (never scope "all")
)


def mcp_server_of(tool_name: str) -> str | None:
    """``mcp__files__read_file`` → ``files``; ``None`` for anything else."""
    if not tool_name.startswith(MCP_PREFIX):
        return None
    server_id, separator, _ = tool_name[len(MCP_PREFIX) :].partition(MCP_SEPARATOR)
    return server_id if separator and server_id else None


# --------------------------------------------------------------------------- #
# Recording
# --------------------------------------------------------------------------- #


async def record_tool_call(ctx: ToolContext, name: str) -> None:
    """Count one call of ``name`` by ``ctx.agent`` (and its MCP server, if it is one)."""
    keys: list[store.UsageKey] = []
    try:
        agent_id = int(ctx.agent.get("id") or 0)
    except (TypeError, ValueError):
        agent_id = 0
    if agent_id > 0:
        keys.append((agent_id, KIND_TOOL, name))
    server_id = mcp_server_of(name)
    if server_id:
        keys.append((ROLLUP_AGENT, KIND_MCP_SERVER, server_id))
    if not keys:
        return
    try:
        await db.run_db(store.record_uses, keys)
    except Exception as exc:  # noqa: BLE001 - bookkeeping only
        log.debug("could not record use of %s: %s", name, exc)


async def record_skill_load(ctx: ToolContext, slug: str) -> None:
    """Count one load of ``slug`` (the skill's own stamp plus the agent's counter)."""
    try:
        agent_id = int(ctx.agent.get("id") or 0)
    except (TypeError, ValueError):
        agent_id = 0
    try:
        await db.run_db(store.record_skill_use, agent_id, slug)
    except Exception as exc:  # noqa: BLE001 - bookkeeping only
        log.debug("could not record use of skill %s: %s", slug, exc)


async def track_mcp_servers(server_ids: list[str] | set[str]) -> None:
    """Give every configured server a ``tracked_since`` (its first sight), no use counted."""
    keys: list[store.UsageKey] = [(ROLLUP_AGENT, KIND_MCP_SERVER, str(s)) for s in server_ids if s]
    if not keys:
        return
    try:
        await db.run_db(store.ensure_tracked, keys)
    except Exception as exc:  # noqa: BLE001 - bookkeeping only
        log.debug("could not track MCP servers %s: %s", sorted(server_ids), exc)


# --------------------------------------------------------------------------- #
# The stale-candidate query (read-only)
# --------------------------------------------------------------------------- #


def _floor(*stamps: datetime | None) -> datetime | None:
    known = [s for s in stamps if s is not None]
    return max(known) if known else None


def _agent_ref(agent: Agent) -> dict[str, Any]:
    return {"id": int(agent.id), "name": agent.name, "kind": agent.kind, "project_id": agent.project_id}


def _entry(
    *,
    kind: str,
    key: str,
    name: str,
    title: str,
    enabled: bool,
    last_used_at: datetime | None,
    use_count: int,
    tracked_since: datetime | None,
    now: datetime,
    agents: list[Agent] | None = None,
    all_agents: bool = False,
    agent: Agent | None = None,
) -> dict[str, Any]:
    """One candidate. ``tracked_since`` ``None`` = never seen (only an MCP server that has
    not been synced yet); it counts as "just now", so it can never look idle."""
    effective = last_used_at or tracked_since or now
    idle = max(now - effective, timedelta(0))
    out: dict[str, Any] = {
        "kind": kind,
        "key": key,
        "name": name,
        "title": title,
        "enabled": bool(enabled),
        "last_used_at": iso_utc(last_used_at),
        "use_count": int(use_count),
        "tracked": tracked_since is not None,
        "tracked_since": iso_utc(tracked_since),
        "effective_last_used_at": iso_utc(effective),
        "idle_days": int(idle.days),
        "idle_seconds": int(idle.total_seconds()),
        "_effective": effective,  # stripped before the payload leaves ``stale_candidates``
    }
    if agent is not None:
        out["agent"] = _agent_ref(agent)
    else:
        out["agents"] = [_agent_ref(a) for a in (agents or [])]
        out["all_agents"] = bool(all_agents)
    return out


def stale_candidates(session: Session, idle_days: int, now: datetime | None = None) -> dict[str, Any]:
    """Everything idle for at least ``idle_days`` days, with why — no side effects.

    ``idle_days`` 0 lists every tracked item with its age (a review UI's "show all").
    """
    now = now or utcnow()
    idle_days = max(int(idle_days), 0)
    cutoff = now - timedelta(days=idle_days)
    since = store.usage_tracking_since(session)
    agents = list(session.scalars(select(Agent).order_by(Agent.id)))
    by_id = {int(a.id): a for a in agents}
    usage: dict[tuple[int, str, str], ToolUsage] = {
        (int(row.agent_id or 0), row.kind, row.name): row for row in session.scalars(select(ToolUsage))
    }
    items: list[dict[str, Any]] = []

    # -- skills ------------------------------------------------------------ #
    attached_skills: dict[str, list[Agent]] = {}
    for agent in agents:
        for slug in json_list(agent.skills_json):
            attached_skills.setdefault(str(slug).lower(), []).append(agent)
    for skill in session.scalars(select(Skill).order_by(Skill.slug)):
        owners = attached_skills.get(skill.slug.lower(), [])
        items.append(
            _entry(
                kind="skill",
                key=skill.slug,
                name=skill.slug,
                title=skill.name or skill.slug,
                enabled=bool(skill.enabled),
                last_used_at=skill.last_used_at,
                use_count=int(skill.use_count or 0),
                tracked_since=_floor(skill.created_at, since),
                now=now,
                agents=owners,
                all_agents=skill.scope == "all",
            )
        )
        for agent in owners:
            row = usage.get((int(agent.id), KIND_SKILL, skill.slug))
            items.append(
                _entry(
                    kind="agent_skill",
                    key=f"{agent.id}:{skill.slug}",
                    name=skill.slug,
                    title=skill.name or skill.slug,
                    enabled=bool(skill.enabled),
                    last_used_at=row.last_used_at if row else None,
                    use_count=int(row.use_count or 0) if row else 0,
                    tracked_since=_floor(agent.created_at, skill.created_at, since),
                    now=now,
                    agent=agent,
                )
            )

    # -- custom tools ------------------------------------------------------ #
    attached_tools: dict[str, list[Agent]] = {}
    for agent in agents:
        for slug in json_list(agent.custom_tools_json):
            attached_tools.setdefault(str(slug).lower(), []).append(agent)
    for tool in session.scalars(select(CustomTool).order_by(CustomTool.slug)):
        owners = attached_tools.get(tool.slug.lower(), [])
        items.append(
            _entry(
                kind="custom_tool",
                key=tool.slug,
                name=tool.slug,
                title=tool.title or tool.name or tool.slug,
                enabled=bool(tool.enabled),
                last_used_at=tool.last_used_at,
                use_count=int(tool.use_count or 0),
                # Counted since the row was created (v3.1), so no tracking floor here.
                tracked_since=tool.created_at,
                now=now,
                agents=owners,
                all_agents=tool.scope == "all",
            )
        )
        for agent in owners:
            row = usage.get((int(agent.id), KIND_TOOL, tool.slug))
            items.append(
                _entry(
                    kind="agent_custom_tool",
                    key=f"{agent.id}:{tool.slug}",
                    name=tool.slug,
                    title=tool.title or tool.name or tool.slug,
                    enabled=bool(tool.enabled),
                    last_used_at=row.last_used_at if row else None,
                    use_count=int(row.use_count or 0) if row else 0,
                    tracked_since=_floor(agent.created_at, tool.created_at, since),
                    now=now,
                    agent=agent,
                )
            )

    # -- MCP servers (settings.json, no created_at: first sight is the floor) --- #
    for cfg in config.get_settings().mcp_servers:
        if not cfg.id:
            continue
        rollup = usage.get((ROLLUP_AGENT, KIND_MCP_SERVER, cfg.id))
        explicit = isinstance(cfg.agents, list)
        owners = (
            [by_id[int(a)] for a in cfg.agents if str(a).isdigit() and int(a) in by_id] if explicit else []
        )
        first_seen = rollup.tracked_since if rollup else None
        items.append(
            _entry(
                kind="mcp_server",
                key=cfg.id,
                name=cfg.id,
                title=cfg.name or cfg.id,
                enabled=bool(cfg.enabled),
                last_used_at=rollup.last_used_at if rollup else None,
                use_count=int(rollup.use_count or 0) if rollup else 0,
                tracked_since=first_seen,
                now=now,
                agents=owners,
                all_agents=not explicit,
            )
        )
        prefix = f"{MCP_PREFIX}{cfg.id}{MCP_SEPARATOR}"
        for agent in owners:
            calls = [
                row
                for (agent_id, kind, name), row in usage.items()
                if agent_id == int(agent.id) and kind == KIND_TOOL and name.startswith(prefix)
            ]
            items.append(
                _entry(
                    kind="agent_mcp_server",
                    key=f"{agent.id}:{cfg.id}",
                    name=cfg.id,
                    title=cfg.name or cfg.id,
                    enabled=bool(cfg.enabled),
                    last_used_at=_floor(*(row.last_used_at for row in calls)),
                    use_count=sum(int(row.use_count or 0) for row in calls),
                    tracked_since=_floor(agent.created_at, first_seen, since) if first_seen else None,
                    now=now,
                    agent=agent,
                )
            )

    stale = [item for item in items if item.pop("_effective") <= cutoff]
    stale.sort(key=lambda item: (-item["idle_seconds"], item["kind"], item["key"]))
    return {
        "idle_days": idle_days,
        "as_of": iso_utc(now),
        "cutoff": iso_utc(cutoff),
        "tracking_since": iso_utc(since),
        "count": len(stale),
        "items": stale,
    }
