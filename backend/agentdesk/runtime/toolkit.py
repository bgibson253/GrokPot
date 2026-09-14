"""Plug-in registry for agent tools.

Feature modules register tools here at import time instead of editing
``runtime/tools.py``::

    from agentdesk.runtime import toolkit

    async def _handler(ctx, args): ...
    toolkit.register(
        {"name": "view_image", "description": "...", "parameters": {...}},
        _handler,
        kinds=("worker", "lead", "administrator"),          # who gets it
        enabled=lambda settings: settings.browser_enabled, # optional gate
        group="vision",                                    # tools workbench section
        agent_filter=lambda agent: ...,                    # optional per-agent gate
    )

``tools.tools_for`` appends ``schemas_for(agent)`` and ``tools.execute`` consults
``handler_for(name)`` before the built-in handler table. Registration order is
preserved; re-registering a name replaces the earlier entry.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .. import config

if TYPE_CHECKING:  # pragma: no cover
    from .tools import ToolContext

log = logging.getLogger("agentdesk.toolkit")

Handler = Callable[["ToolContext", dict[str, Any]], Awaitable[str]]
#: v3.7 §28: a Project Lead is a worker with coordination tools, so it is in every
#: registration a worker is in.
ALL_KINDS: tuple[str, ...] = ("worker", "lead", "administrator", "concierge")


#: The catalogue group a plug-in lands in when ``register`` is not told one and its
#: first tag is not itself a group (v3.1 §18).
DEFAULT_GROUP = "custom"

#: Every group the tools workbench renders. ``tools.py`` maps the built-ins onto the
#: same set, so one vocabulary covers built-ins, plug-ins, MCP and custom tools.
GROUPS: tuple[str, ...] = (
    "web",
    "files",
    "shell",
    "agents",
    "planning",
    "skills",
    "memory",
    "vision",
    "browser",
    "messaging",
    "control",
    #: v3.3 §25: the ``github`` and ``git`` tools.
    "github",
    #: v4.0 §32: the ``vercel`` tool.
    "deploy",
    "mcp",
    "custom",
)


@dataclass
class ToolEntry:
    schema: dict[str, Any]
    handler: Handler
    kinds: tuple[str, ...] = ALL_KINDS
    enabled: Callable[[config.Settings], bool] | None = None
    #: Never needs approval (orchestration / read-only). Risky tools leave this False.
    safe: bool = False
    replay_safe: bool = False
    tags: tuple[str, ...] = field(default_factory=tuple)
    #: Which section of the tools workbench this belongs to (v3.1 §18).
    group: str = DEFAULT_GROUP
    #: Optional per-agent gate, on top of ``kinds``: custom tools with scope
    #: ``assigned`` are only offered to the agents they are attached to (v3.1 §19).
    agent_filter: Callable[[dict[str, Any]], bool] | None = None


_REGISTRY: dict[str, ToolEntry] = {}


def _group_for(group: str | None, tags: tuple[str, ...]) -> str:
    """Explicit group wins; otherwise a tag that names a group (``("memory",)`` …)."""
    if group:
        return str(group)
    for tag in tags:
        if tag in GROUPS:
            return tag
    return DEFAULT_GROUP


def register(
    schema: dict[str, Any],
    handler: Handler,
    *,
    kinds: tuple[str, ...] = ALL_KINDS,
    enabled: Callable[[config.Settings], bool] | None = None,
    safe: bool = False,
    replay_safe: bool = False,
    tags: tuple[str, ...] = (),
    group: str | None = None,
    agent_filter: Callable[[dict[str, Any]], bool] | None = None,
) -> None:
    name = str(schema.get("name") or "").strip()
    if not name:
        raise ValueError("tool schema needs a name")
    _REGISTRY[name] = ToolEntry(
        schema=schema,
        handler=handler,
        kinds=tuple(kinds),
        enabled=enabled,
        safe=safe,
        replay_safe=replay_safe,
        tags=tuple(tags),
        group=_group_for(group, tuple(tags)),
        agent_filter=agent_filter,
    )


def unregister(name: str) -> None:
    _REGISTRY.pop(name, None)


def names() -> list[str]:
    return list(_REGISTRY)


def entry(name: str) -> ToolEntry | None:
    return _REGISTRY.get(name)


def entries() -> list[tuple[str, ToolEntry]]:
    """Every registration, in registration order (the tools catalogue reads this)."""
    return list(_REGISTRY.items())


def schemas_for(agent: dict[str, Any]) -> list[dict[str, Any]]:
    kind = str(agent.get("kind") or "worker")
    settings = config.get_settings()
    out: list[dict[str, Any]] = []
    for item in _REGISTRY.values():
        if kind not in item.kinds:
            continue
        if item.enabled is not None:
            try:
                if not item.enabled(settings):
                    continue
            except Exception as exc:  # noqa: BLE001
                log.warning("tool gate for %s failed: %s", item.schema.get("name"), exc)
                continue
        if item.agent_filter is not None:
            try:
                if not item.agent_filter(agent):
                    continue
            except Exception as exc:  # noqa: BLE001 - a bad filter hides the tool, never crashes
                log.warning("agent filter for %s failed: %s", item.schema.get("name"), exc)
                continue
        out.append(item.schema)
    return out


def group_for(name: str) -> str | None:
    item = _REGISTRY.get(name)
    return item.group if item else None


def handler_for(name: str) -> Handler | None:
    item = _REGISTRY.get(name)
    return item.handler if item else None


def safe_names() -> set[str]:
    return {name for name, item in _REGISTRY.items() if item.safe}
