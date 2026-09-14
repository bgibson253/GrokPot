"""Cron scheduling (APScheduler) → recurring agent tasks → purple badge."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from datetime import timezone as dt_timezone
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from croniter import croniter

from .. import db, store
from ..events import bus
from . import approvals
from .inbox import orchestrator, publish_state, publish_task

log = logging.getLogger("agentdesk.scheduler")

_DOW_NAMES = {0: "Sun", 1: "Mon", 2: "Tue", 3: "Wed", 4: "Thu", 5: "Fri", 6: "Sat", 7: "Sun"}
_STEP_RE = re.compile(r"^\*/(\d+)$")


# --------------------------------------------------------------------------- #
# Cron expression helpers
# --------------------------------------------------------------------------- #


def human_freq(cron_expr: str) -> str:
    """Human-readable frequency, e.g. ``every 15 min``, ``daily at 09:00``."""
    parts = (cron_expr or "").split()
    if len(parts) != 5:
        return cron_expr
    minute, hour, dom, month, dow = parts

    if dom == "*" and month == "*" and dow == "*":
        every_min = _STEP_RE.match(minute)
        if every_min and hour == "*":
            return f"every {int(every_min.group(1))} min"
        every_hour = _STEP_RE.match(hour)
        if every_hour and minute.isdigit():
            step = int(every_hour.group(1))
            return f"every {step} hours" if step != 1 else "hourly"
        if hour == "*" and minute.isdigit():
            return "hourly"
        if minute.isdigit() and hour.isdigit():
            return f"daily at {int(hour):02d}:{int(minute):02d}"

    if dom == "*" and month == "*" and dow != "*" and minute.isdigit() and hour.isdigit():
        names = []
        for token in dow.split(","):
            if token.isdigit() and int(token) in _DOW_NAMES:
                names.append(_DOW_NAMES[int(token)])
            else:
                names = []
                break
        if names:
            return f"weekly {','.join(names)} {int(hour):02d}:{int(minute):02d}"

    return cron_expr


def next_run_at(cron_expr: str, base: datetime | None = None) -> datetime | None:
    """Next fire time as a naive **UTC** timestamp.

    Cron expressions are interpreted in local time (that is what APScheduler does, so
    "daily at 09:00" means 09:00 where the user is), but every timestamp in the
    database is naive UTC — mixing the two made ``next_run_at`` disagree with
    ``last_run_at`` by the machine's UTC offset.
    """
    try:
        anchor = base if base is not None else datetime.now(dt_timezone.utc)
        if anchor.tzinfo is None:  # a naive base is a UTC timestamp from the database
            anchor = anchor.replace(tzinfo=dt_timezone.utc)
        iterator = croniter(cron_expr, anchor.astimezone())
        value = iterator.get_next(datetime)
    except (ValueError, KeyError, OverflowError):
        return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:  # pragma: no cover - croniter keeps the base's tzinfo
        return value
    return value.astimezone(dt_timezone.utc).replace(tzinfo=None)


def validate(cron_expr: str) -> bool:
    return croniter.is_valid(cron_expr)


# --------------------------------------------------------------------------- #
# Scheduler
# --------------------------------------------------------------------------- #


class CronService:
    def __init__(self) -> None:
        self._scheduler: AsyncIOScheduler | None = None

    @property
    def running(self) -> bool:
        return self._scheduler is not None and self._scheduler.running

    def _bound_to_a_live_loop(self) -> bool:
        """False when the scheduler belongs to an event loop that is gone.

        APScheduler wakes itself through the loop it was started on, so a scheduler
        left over from a previous run raises "Event loop is closed" on the next
        ``add_job``. Rebuild instead of handing that to the caller as a 500.
        """
        loop = getattr(self._scheduler, "_eventloop", None)
        if loop is None:
            return True
        if loop.is_closed():
            return False
        try:
            return loop is asyncio.get_running_loop()
        except RuntimeError:  # called from a thread with no loop — trust the scheduler
            return True

    def start(self) -> None:
        if self._scheduler is not None and not self._bound_to_a_live_loop():
            self._scheduler = None
        if self._scheduler is None:
            try:
                self._scheduler = AsyncIOScheduler()
            except Exception:  # no local timezone database available
                log.warning("Local timezone unavailable — scheduling in UTC.")
                self._scheduler = AsyncIOScheduler(timezone=dt_timezone.utc)
        if not self._scheduler.running:
            self._scheduler.start()

    async def shutdown(self) -> None:
        if self._scheduler is not None and self._scheduler.running:
            self._scheduler.shutdown(wait=False)
        self._scheduler = None

    def sync_all(self) -> None:
        """(Re)register every enabled cron job from the database, so schedules survive
        a restart. Jobs whose agent has gone are deleted rather than registered."""
        jobs = db.with_session(store.list_cron, None, True)
        for job in jobs:
            if db.with_session(store.get_agent, job["agent_id"]) is None:
                log.info("dropping cron job %s: agent %s no longer exists", job["id"], job["agent_id"])
                db.with_session(store.delete_cron, job["id"])
                continue
            self.register(job)

    def register(self, job: dict[str, Any]) -> None:
        # v3.6 §27.3: a job the user has not approved yet has no timer, whatever its
        # ``enabled`` column says — the approval's handler registers it.
        if self._scheduler is None or not job.get("enabled") or not job.get("approved", True):
            return
        job_id = _job_id(int(job["id"]))
        self.unregister(int(job["id"]))
        try:
            trigger = CronTrigger.from_crontab(job["cron_expr"])
        except ValueError:
            log.warning("Ignoring invalid cron expression %r", job["cron_expr"])
            return
        self._scheduler.add_job(
            fire,
            trigger=trigger,
            id=job_id,
            args=[int(job["id"])],
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=300,
        )

    def unregister(self, cron_id: int) -> None:
        if self._scheduler is None:
            return
        try:
            self._scheduler.remove_job(_job_id(cron_id))
        except Exception as exc:  # noqa: BLE001 - the job was simply not registered
            log.debug("cron job %s was not registered: %s", cron_id, exc)

    # -- named jobs (v3 §13: the daily digest) ----------------------------- #

    def register_named(self, job_id: str, cron_expr: str, func: Any, *args: Any) -> bool:
        """Register (or replace) a singleton job that has no cron row behind it."""
        if self._scheduler is None:
            return False
        try:
            trigger = CronTrigger.from_crontab(cron_expr)
        except ValueError:
            log.warning("Ignoring invalid cron expression %r for %s", cron_expr, job_id)
            return False
        self._scheduler.add_job(
            func,
            trigger=trigger,
            id=job_id,
            args=list(args),
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=3600,
        )
        return True

    def unregister_named(self, job_id: str) -> None:
        if self._scheduler is None:
            return
        try:
            self._scheduler.remove_job(job_id)
        except Exception as exc:  # noqa: BLE001 - the job was simply not registered
            log.debug("job %s was not registered: %s", job_id, exc)

    def has_named(self, job_id: str) -> bool:
        if self._scheduler is None:
            return False
        try:
            return self._scheduler.get_job(job_id) is not None
        except Exception:  # noqa: BLE001 - a scheduler that is shutting down
            return False


def _job_id(cron_id: int) -> str:
    return f"cron-{cron_id}"


def workflow_job_id(workflow_id: int) -> str:
    """The APScheduler id of a workflow's schedule (v3.6 §27.2)."""
    return f"wf-{int(workflow_id)}"


service = CronService()


# --------------------------------------------------------------------------- #
# Workflow schedules (v3.6 §27.2)
# --------------------------------------------------------------------------- #


def register_workflow(workflow: dict[str, Any]) -> bool:
    """(Re)register ``wf-<id>`` for a workflow with an approved schedule trigger.

    Returns False — and removes any timer it had — when the workflow is not a schedule,
    is still waiting for the user's approval, or its cron expression is unusable. Paused
    workflows keep their timer: the fire itself skips them (see
    :func:`agentdesk.runtime.workflows.fire_schedule`) so the log stays honest.
    """
    workflow_id = int(workflow.get("id") or 0)
    if not workflow_id:
        return False
    trigger = workflow.get("trigger") or {}
    expression = str(trigger.get("cron_expr") or "").strip()
    if str(trigger.get("type") or "") != "schedule" or not workflow.get("schedule_approved"):
        unregister_workflow(workflow_id)
        return False
    if not validate(expression):
        log.warning("workflow %s has an unusable cron expression %r", workflow_id, expression)
        unregister_workflow(workflow_id)
        return False
    return service.register_named(workflow_job_id(workflow_id), expression, fire_workflow, workflow_id)


def unregister_workflow(workflow_id: int) -> None:
    service.unregister_named(workflow_job_id(workflow_id))


async def fire_workflow(workflow_id: int) -> None:
    """Scheduler callback: start a run of one workflow (imported late — cycles)."""
    from . import workflows

    await workflows.fire_schedule(int(workflow_id))


#: Project states in which scheduled work is skipped (the run is still recorded so
#: ``next_run_at`` keeps moving and the badge stays honest).
SKIP_PROJECT_STATUSES = frozenset({"paused"})


async def fire(cron_id: int) -> None:
    """Run one cron job: create a task for its agent and start it."""
    job = await db.run_db(store.get_cron, cron_id)
    if job is None:
        # The row is gone (its agent was deleted while we were not looking) — make
        # sure the timer goes with it instead of firing every interval forever.
        service.unregister(cron_id)
        return
    if not job["enabled"]:
        service.unregister(cron_id)
        return
    agent = await db.run_db(store.get_agent, job["agent_id"])
    if agent is None:
        log.info("cron job %s has no agent any more — removing it", cron_id)
        await db.run_db(store.delete_cron, cron_id)
        service.unregister(cron_id)
        return
    if agent.get("paused"):
        log.info("cron job %s skipped: agent %s is paused", cron_id, agent["id"])
        await db.run_db(store.mark_cron_run, cron_id, next_run_at(job["cron_expr"]))
        await broadcast_agent_cron(agent["id"])
        return
    if agent["project_id"]:
        project = await db.run_db(store.get_project, agent["project_id"])
        if project is not None and project["status"] in SKIP_PROJECT_STATUSES:
            log.info(
                "cron job %s skipped: project %s is %s", cron_id, project["id"], project["status"]
            )
            await db.run_db(store.mark_cron_run, cron_id, next_run_at(job["cron_expr"]))
            await broadcast_agent_cron(agent["id"])
            return
    from ..providers import failover
    from .agent_runner import trace
    delay, reason = failover.blocked_for(agent.get("model"), agent)
    if delay > 0:
        await trace(agent["id"], "error", f"Scheduled run skipped: {reason}", project_id=agent["project_id"],
                    meta={"cron_id": cron_id, "skipped": True})
        await db.run_db(store.mark_cron_run, cron_id, next_run_at(job["cron_expr"]))
        await broadcast_agent_cron(agent["id"])
        return
    task = await db.run_db(
        store.create_cron_task,
        cron_id,
        agent["id"],
        f"Scheduled: {job['human_freq']}",
        job["instructions"],
        agent["project_id"],
    )
    if task is None:
        await trace(agent["id"], "error", "Scheduled run skipped: the previous run is still queued or working.",
                    project_id=agent["project_id"], meta={"cron_id": cron_id, "skipped": True})
    else:
        publish_task(task)
    await db.run_db(store.mark_cron_run, cron_id, next_run_at(job["cron_expr"]))
    await broadcast_agent_cron(agent["id"])
    if task is not None:
        orchestrator.submit(task["id"], agent["id"])


async def broadcast_agent_cron(agent_id: int) -> None:
    jobs = await db.run_db(store.list_cron, agent_id)
    bus.publish("agent_cron", agent_id=agent_id, cron=jobs)


async def add_cron(
    agent_id: int,
    cron_expr: str,
    instructions: str,
    approved: bool = True,
    enabled: bool = True,
) -> dict[str, Any]:
    """Create + register a cron job. Raises ValueError on a bad expression.

    v3.6 §27.3: the user's own schedules keep the defaults (approved, enabled, running).
    ``schedule_cron`` passes ``approved=False, enabled=False`` and files an approval; the
    job stays inert until :func:`approve_cron` runs.
    """
    expr = (cron_expr or "").strip()
    if not validate(expr):
        raise ValueError(f"'{expr}' is not a valid 5-field cron expression.")
    job = await db.run_db(
        store.create_cron,
        agent_id,
        expr,
        instructions,
        human_freq(expr),
        next_run_at(expr),
        enabled=bool(enabled),
        approved=bool(approved),
    )
    service.register(job)
    await broadcast_agent_cron(agent_id)
    return job


async def update_cron(cron_id: int, **fields: Any) -> dict[str, Any] | None:
    if fields.get("cron_expr"):
        expr = str(fields["cron_expr"]).strip()
        if not validate(expr):
            raise ValueError(f"'{expr}' is not a valid 5-field cron expression.")
        fields["cron_expr"] = expr
        fields["human_freq"] = human_freq(expr)
        fields["next_run_at"] = next_run_at(expr)
    job = await db.run_db(store.update_cron, cron_id, **fields)
    if job is None:
        return None
    if job["enabled"]:
        service.register(job)
    else:
        service.unregister(cron_id)
    await broadcast_agent_cron(job["agent_id"])
    return job


async def remove_cron(cron_id: int) -> bool:
    agent_id = await db.run_db(store.delete_cron, cron_id)
    if agent_id is None:
        return False
    service.unregister(cron_id)
    await broadcast_agent_cron(agent_id)
    return True


# --------------------------------------------------------------------------- #
# Cron approval (v3.6 §27.3)
# --------------------------------------------------------------------------- #


async def approve_cron(cron_id: int) -> dict[str, Any] | None:
    """The user said yes: mark the job approved, enable it, give it its timer."""
    job = await db.run_db(store.update_cron, cron_id, approved=True, enabled=True)
    if job is None:
        return None
    service.register(job)
    await broadcast_agent_cron(int(job["agent_id"]))
    await publish_state()
    log.info("cron job %s approved — %s", cron_id, job["human_freq"])
    return job


async def reject_cron(cron_id: int) -> bool:
    """The user said no (or never answered): the proposed schedule goes away."""
    if not await remove_cron(cron_id):
        return False
    await publish_state()
    log.info("cron job %s was not approved — removed", cron_id)
    return True


async def _on_cron_decision(approval: dict[str, Any], status: str) -> None:
    """``schedule_cron`` decision handler, registered with :mod:`.approvals`."""
    cron_id = int((approval.get("arguments") or {}).get("cron_id") or 0)
    if not cron_id:
        return
    if status == "approved":
        await approve_cron(cron_id)
    else:
        await reject_cron(cron_id)


approvals.register_decision_handler("schedule_cron", _on_cron_decision)
