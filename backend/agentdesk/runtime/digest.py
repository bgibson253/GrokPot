"""Daily digest (v3 §13): the Administrator reviews everything and messages you.

A single scheduler job (``__digest__``) on ``settings.digest_cron``. When it fires it
runs one Administrator task that reads the state with its own tools and sends the
summary over ``settings.digest_channel`` with ``message_user``.

``last_run_at`` lives in ``<data_dir>/digest.json`` rather than the database: the ORM
belongs to another stream, and a one-key file is the right size for one timestamp.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import config, db, store
from ..events import bus
from . import scheduler

log = logging.getLogger("agentdesk.digest")

JOB_ID = "__digest__"
TITLE = "Daily digest"

#: The digest runs many tool calls (one per project) before it reports.
RUN_TIMEOUT = 900.0

INSTRUCTIONS = """Write the user's daily digest.

Review every project: its status, what finished since yesterday, what is blocked or \
waiting on the user, and spend against budget. Use your own tools to read the real \
state — `list_projects`, `get_status_summary` — and never invent progress.

Then send the summary to the user by calling `message_user` with channel \
"{channel}". Keep it short enough to read on a phone: one line per project, then \
"Needs you:" with anything waiting on a human, then "Next three actions:" with the \
three things you would do next and who would do them. If there are no projects, say \
so in one sentence and suggest starting one.

Finish by replying with the same summary you sent."""


def state_path() -> Path:
    return config.data_dir() / "digest.json"


def _read_state() -> dict[str, Any]:
    try:
        raw = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _write_state(data: dict[str, Any]) -> None:
    path = state_path()
    try:
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
        temporary.replace(path)
    except OSError as exc:  # pragma: no cover - read-only data dir
        log.warning("could not record the digest run: %s", exc)


def last_run_at() -> str | None:
    value = _read_state().get("last_run_at")
    return str(value) if value else None


def next_run_at() -> str | None:
    settings = config.get_settings()
    if not settings.digest_enabled:
        return None
    upcoming = scheduler.next_run_at(settings.digest_cron)
    return upcoming.isoformat() if upcoming else None


def info() -> dict[str, Any]:
    """``GET /api/digest``."""
    settings = config.get_settings()
    return {
        "enabled": bool(settings.digest_enabled),
        "cron": settings.digest_cron,
        "channel": settings.digest_channel or "chat",
        "last_run_at": last_run_at(),
        "next_run_at": next_run_at(),
        "scheduled": scheduler.service.has_named(JOB_ID),
        "human_freq": scheduler.human_freq(settings.digest_cron),
    }


def _publish() -> None:
    payload = info()
    bus.publish(
        "digest",
        last_run_at=payload["last_run_at"],
        next_run_at=payload["next_run_at"],
        enabled=payload["enabled"],
    )


# --------------------------------------------------------------------------- #
# Scheduling
# --------------------------------------------------------------------------- #


def sync() -> dict[str, Any]:
    """Add, move or remove the ``__digest__`` job to match settings.

    Called at startup and by ``POST /api/digest/sync`` after the settings are saved.
    """
    settings = config.get_settings()
    if not settings.digest_enabled:
        scheduler.service.unregister_named(JOB_ID)
        log.debug("daily digest is off")
        return info()
    if not scheduler.validate(settings.digest_cron):
        scheduler.service.unregister_named(JOB_ID)
        log.warning("digest_cron %r is not a valid cron expression — digest disabled", settings.digest_cron)
        return {**info(), "error": f"'{settings.digest_cron}' is not a valid 5-field cron expression."}
    registered = scheduler.service.register_named(JOB_ID, settings.digest_cron, fire)
    if registered:
        log.info("daily digest scheduled: %s", scheduler.human_freq(settings.digest_cron))
    _publish()
    return info()


async def fire() -> None:
    """Scheduler callback."""
    try:
        await run_now()
    except Exception as exc:  # noqa: BLE001 - a failed digest must not kill the job
        log.warning("the daily digest failed: %s", exc)


# --------------------------------------------------------------------------- #
# Running
# --------------------------------------------------------------------------- #


async def run_now(channel: str | None = None) -> dict[str, Any]:
    """Run the digest immediately and return ``{ok, result, task_id, …}``."""
    from .agent_runner import run_task_now  # imported late: it pulls in the whole runtime

    settings = config.get_settings()
    target = (channel or settings.digest_channel or "chat").strip() or "chat"
    administrator = await db.run_db(store.find_agent_by_name, "Administrator")
    if administrator is None:
        agents = await db.run_db(store.list_agents, None, "administrator")
        administrator = agents[0] if agents else None
    if administrator is None:
        raise RuntimeError("There is no Administrator agent to run the digest.")

    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    task, result = await run_task_now(
        int(administrator["id"]),
        TITLE,
        INSTRUCTIONS.format(channel=target),
        administrator.get("project_id"),
        timeout=RUN_TIMEOUT,
        origin="system",
    )
    _write_state({**_read_state(), "last_run_at": stamp})
    _publish()
    return {
        "ok": not str(result).startswith(("[failed]", "[timeout]")),
        "task_id": task["id"],
        "result": result,
        "channel": target,
        **info(),
    }


async def sync_async() -> dict[str, Any]:
    """``sync()`` off the event loop — it touches the scheduler and the settings file."""
    return await asyncio.to_thread(sync)
