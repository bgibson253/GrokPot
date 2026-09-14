"""The notification bus (v3 §8).

One place that turns "the user should know about this" into a ``notify`` websocket
event and, for anything at ``warning`` or above, a message on the user's preferred
messaging channel. Every call is best-effort: a notification must never be the thing
that breaks an agent loop, a budget check or a router.

Sources today: approvals waiting for a decision, tasks that failed or were cancelled,
budget thresholds, skill proposals, project completion and sandbox problems.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from typing import Any

from .. import config
from ..events import bus
from ..models import iso_utc, utcnow

log = logging.getLogger("agentdesk.notify")

LEVELS: tuple[str, ...] = ("info", "warning", "error")

#: Levels that are also pushed to the user's messaging channel.
CHANNEL_LEVELS: frozenset[str] = frozenset({"warning", "error"})

#: Notifications are transient (the UI keeps them in a toast stack), so the id only
#: has to be unique within this process run.
_ids = itertools.count(1)


def _link(link: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(link, dict):
        return None
    kind = str(link.get("type") or "").strip()
    if not kind:
        return None
    out: dict[str, Any] = {"type": kind}
    if link.get("id") is not None:
        out["id"] = link["id"]
    if link.get("tab"):
        out["tab"] = str(link["tab"])
    # v4.0 §32: a deployment notification opens the site itself (the UI opens the URL in
    # the browser and still knows which project it belongs to).
    if link.get("url"):
        out["url"] = str(link["url"])
    return out


def build(title: str, body: str = "", level: str = "info", link: dict[str, Any] | None = None) -> dict[str, Any]:
    """The event payload, without publishing it (handy in tests)."""
    return {
        "id": next(_ids),
        "title": str(title or "").strip() or "GrokPot",
        "body": str(body or "").strip(),
        "level": level if level in LEVELS else "info",
        "link": _link(link),
        "created_at": iso_utc(utcnow()),
    }


async def notify(
    title: str,
    body: str = "",
    level: str = "info",
    link: dict[str, Any] | None = None,
    *,
    agent: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Publish a ``notify`` event; also message the user when it is a warning or error.

    Returns the payload, or ``None`` when notifications are switched off.
    """
    if not config.get_settings().notifications_enabled:
        return None
    payload = build(title, body, level, link)
    bus.publish("notify", **payload)
    if payload["level"] in CHANNEL_LEVELS:
        await _to_channel(payload, agent)
    return payload


async def _to_channel(payload: dict[str, Any], agent: dict[str, Any] | None) -> None:
    """Send through the channel manager when the user is not living in the app chat."""
    settings = config.get_settings()
    channel = (settings.preferred_channel or "chat").strip() or "chat"
    if channel in ("chat", "voice"):
        # The toast *is* the in-app notification; a second chat message would double up.
        return
    from ..channels.manager import manager  # lazy: channels import the runtime back

    text = payload["title"] if not payload["body"] else f"{payload['title']} — {payload['body']}"
    try:
        await manager.send_to_user(text, channel=channel, agent=agent)
    except Exception as exc:  # noqa: BLE001 - a dead channel must not swallow the event
        log.warning("could not send a %s notification over '%s': %s", payload["level"], channel, exc)


def notify_soon(
    title: str,
    body: str = "",
    level: str = "info",
    link: dict[str, Any] | None = None,
    *,
    agent: dict[str, Any] | None = None,
) -> None:
    """Fire-and-forget :func:`notify` from synchronous code (or another thread).

    Schedules the coroutine on the running loop when there is one, otherwise on the
    loop the event bus is bound to. With neither, the notification is dropped — there
    is nothing listening anyway.
    """

    async def _run() -> None:
        try:
            await notify(title, body, level, link, agent=agent)
        except Exception as exc:  # noqa: BLE001 - fire and forget
            log.warning("notification '%s' failed: %s", title, exc)

    def _spawn() -> None:
        task = asyncio.get_event_loop().create_task(_run())
        _pending.add(task)
        task.add_done_callback(_pending.discard)

    try:
        loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        _spawn()
        return
    target = getattr(bus, "_loop", None)
    if target is None or target.is_closed():
        log.debug("dropping notification '%s': no event loop to run it on", title)
        return
    try:
        target.call_soon_threadsafe(_spawn)
    except RuntimeError as exc:  # pragma: no cover - loop closed between the two checks
        log.debug("dropping notification '%s': %s", title, exc)


#: Strong references to in-flight fire-and-forget tasks (the loop only keeps weak ones).
_pending: set[asyncio.Task[None]] = set()
