"""Scheduled work: what fires, what does not, and what survives a restart."""

from __future__ import annotations

import asyncio
import sqlite3
import time as time_module
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from agentdesk import config, db, store
from agentdesk.runtime import approvals, scheduler


@pytest.fixture()
async def scheduled(data_dir: Path) -> AsyncIterator[dict[str, Any]]:
    def build(session: Any) -> dict[str, Any]:
        store.ensure_core_agents(session)
        project = store.create_project(session, "Nightly", "Run every day.")
        agent = store.create_agent(session, name="Nightly Worker", project_id=project["id"])
        job = store.create_cron(session, agent["id"], "0 9 * * *", "check things", "daily at 09:00")
        return {"project": project, "agent": agent, "job": job}

    built = db.with_session(build)
    scheduler.service.start()
    scheduler.service.register(built["job"])
    try:
        yield built
    finally:
        await scheduler.service.shutdown()


def _job_registered(cron_id: int) -> bool:
    assert scheduler.service._scheduler is not None
    return scheduler.service._scheduler.get_job(f"cron-{cron_id}") is not None


async def test_firing_queues_a_task_and_moves_the_schedule_on(scheduled: dict[str, Any]) -> None:
    await scheduler.fire(scheduled["job"]["id"])

    tasks = db.with_session(store.list_tasks, scheduled["agent"]["id"])
    assert [t["title"] for t in tasks] == ["Scheduled: daily at 09:00"]
    job = db.with_session(store.get_cron, scheduled["job"]["id"])
    assert job is not None and job["last_run_at"] is not None and job["next_run_at"] is not None


async def test_a_paused_project_does_not_get_scheduled_work(scheduled: dict[str, Any]) -> None:
    """Pausing a project has to stop its recurring work, not just its label."""
    db.with_session(store.update_project, scheduled["project"]["id"], status="paused")

    await scheduler.fire(scheduled["job"]["id"])

    assert db.with_session(store.list_tasks, scheduled["agent"]["id"]) == []
    job = db.with_session(store.get_cron, scheduled["job"]["id"])
    assert job is not None and job["last_run_at"] is not None  # the schedule still advances

    # Resuming the project starts the work again.
    db.with_session(store.update_project, scheduled["project"]["id"], status="active")
    await scheduler.fire(scheduled["job"]["id"])
    assert len(db.with_session(store.list_tasks, scheduled["agent"]["id"])) == 1


async def test_a_paused_agent_does_not_get_scheduled_work(scheduled: dict[str, Any]) -> None:
    """Pausing one agent holds its cron work without touching the rest of the project."""
    db.with_session(store.update_agent, scheduled["agent"]["id"], paused=True)

    await scheduler.fire(scheduled["job"]["id"])

    assert db.with_session(store.list_tasks, scheduled["agent"]["id"]) == []
    job = db.with_session(store.get_cron, scheduled["job"]["id"])
    assert job is not None and job["last_run_at"] is not None

    db.with_session(store.update_agent, scheduled["agent"]["id"], paused=False)
    await scheduler.fire(scheduled["job"]["id"])
    assert len(db.with_session(store.list_tasks, scheduled["agent"]["id"])) == 1


async def test_firing_a_job_whose_agent_is_gone_unregisters_it(scheduled: dict[str, Any]) -> None:
    cron_id = scheduled["job"]["id"]
    db.with_session(store.delete_agent, scheduled["agent"]["id"])
    assert _job_registered(cron_id)

    await scheduler.fire(cron_id)

    assert not _job_registered(cron_id)
    assert db.with_session(store.list_tasks) == []


async def test_an_orphaned_job_from_an_older_database_is_cleaned_up(data_dir: Path) -> None:
    """Databases written before deletes cascaded can hold jobs with no agent."""
    scheduler.service.start()
    raw = sqlite3.connect(config.db_path())  # sqlite3 leaves foreign keys off
    try:
        raw.execute(
            "INSERT INTO cron_jobs (id, agent_id, cron_expr, human_freq, instructions, enabled,"
            " last_run_at, next_run_at, created_at) VALUES"
            " (77, 4242, '*/5 * * * *', 'every 5 min', 'haunt', 1, NULL, NULL, '2024-01-01 00:00:00')"
        )
        raw.commit()
    finally:
        raw.close()
    assert db.with_session(store.get_cron, 77) is not None

    await scheduler.fire(77)

    assert db.with_session(store.get_cron, 77) is None
    assert not _job_registered(77)


async def test_sync_all_reregisters_jobs_after_a_restart(scheduled: dict[str, Any]) -> None:
    """Schedules live in the database; a restart has to put the timers back."""
    scheduler.service.unregister(scheduled["job"]["id"])
    assert not _job_registered(scheduled["job"]["id"])

    disabled = db.with_session(store.create_cron, scheduled["agent"]["id"], "*/5 * * * *", "x", "every 5 min")
    db.with_session(store.update_cron, disabled["id"], enabled=False)

    scheduler.service.sync_all()

    assert _job_registered(scheduled["job"]["id"])
    assert not _job_registered(disabled["id"])


# --------------------------------------------------------------------------- #
# v3.6 §27.3: a schedule the Administrator asked for waits for the user
# --------------------------------------------------------------------------- #


async def test_an_unapproved_job_gets_no_timer_and_no_fires(scheduled: dict[str, Any]) -> None:
    """`schedule_cron` writes the row inert: no timer, and firing it does nothing."""
    job = await scheduler.add_cron(
        scheduled["agent"]["id"], "0 7 * * *", "wake up early", approved=False, enabled=False
    )
    assert (job["approved"], job["enabled"]) == (False, False)
    assert not _job_registered(job["id"])

    scheduler.service.register(job)  # even asked directly, it stays unregistered
    assert not _job_registered(job["id"])
    scheduler.service.sync_all()
    assert not _job_registered(job["id"])

    await scheduler.fire(job["id"])
    assert [t["title"] for t in db.with_session(store.list_tasks, scheduled["agent"]["id"])] == []

    # The user's own schedules are approved and running from the start.
    mine = await scheduler.add_cron(scheduled["agent"]["id"], "0 8 * * *", "mine")
    assert (mine["approved"], mine["enabled"]) == (True, True)
    assert _job_registered(mine["id"])


async def test_approving_a_schedule_enables_and_registers_it(scheduled: dict[str, Any]) -> None:
    job = await scheduler.add_cron(
        scheduled["agent"]["id"], "0 9 * * 1", "Monday summary", approved=False, enabled=False
    )
    approval = await approvals.file_deferred(
        agent_id=scheduled["agent"]["id"],
        tool="schedule_cron",
        arguments={"cron_id": job["id"], "agent": "Nightly Worker", "human_freq": job["human_freq"]},
        reason="schedules recurring work",
    )
    assert approvals.reason_for("schedule_cron", approval["arguments"]) is None

    await approvals.decide(int(approval["id"]), "approved")

    stored = db.with_session(store.get_cron, job["id"])
    assert stored is not None
    assert (stored["approved"], stored["enabled"]) == (True, True)
    assert _job_registered(job["id"])
    await scheduler.fire(job["id"])
    assert len(db.with_session(store.list_tasks, scheduled["agent"]["id"])) == 1


async def test_denying_a_schedule_removes_the_job(scheduled: dict[str, Any]) -> None:
    job = await scheduler.add_cron(
        scheduled["agent"]["id"], "*/5 * * * *", "too often", approved=False, enabled=False
    )
    approval = await approvals.file_deferred(
        agent_id=scheduled["agent"]["id"],
        tool="schedule_cron",
        arguments={"cron_id": job["id"], "agent": "Nightly Worker", "human_freq": job["human_freq"]},
        reason="schedules recurring work",
    )

    await approvals.decide(int(approval["id"]), "denied")

    assert db.with_session(store.get_cron, job["id"]) is None
    assert not _job_registered(job["id"])


async def test_an_unanswered_schedule_expires_and_is_dropped(scheduled: dict[str, Any]) -> None:
    """Nobody answered: the expiry sweep is a decision too, and the job goes."""
    config.update_settings({"approval_timeout_seconds": 1})
    job = await scheduler.add_cron(
        scheduled["agent"]["id"], "0 3 * * *", "small hours", approved=False, enabled=False
    )
    await approvals.file_deferred(
        agent_id=scheduled["agent"]["id"],
        tool="schedule_cron",
        arguments={"cron_id": job["id"], "agent": "Nightly Worker"},
        reason="schedules recurring work",
    )
    await asyncio.sleep(1.1)

    expired = await approvals.expire_stale()

    assert [a["tool"] for a in expired] == ["schedule_cron"]
    assert db.with_session(store.get_cron, job["id"]) is None


@pytest.mark.skipif(not hasattr(time_module, "tzset"), reason="needs a POSIX timezone")
def test_next_run_at_is_stored_as_utc(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cron is read in local time, but every timestamp in the database is naive UTC."""
    monkeypatch.setenv("TZ", "Asia/Tokyo")  # UTC+9 all year
    time_module.tzset()
    try:
        value = scheduler.next_run_at("0 9 * * *")
        assert value is not None and value.tzinfo is None
        assert (value.hour, value.minute) == (0, 0)  # 09:00 in Tokyo is midnight UTC
        assert abs((value - datetime.now(timezone.utc).replace(tzinfo=None)).days) <= 1
    finally:
        monkeypatch.undo()
        time_module.tzset()


def test_invalid_expressions_are_refused() -> None:
    assert scheduler.next_run_at("not a cron") is None
    assert scheduler.validate("*/5 * * * *") is True
    assert scheduler.validate("nope") is False


async def test_custom_time_edit_replaces_timer_and_preserves_disabled_state(scheduled: dict[str, Any]) -> None:
    job = await scheduler.add_cron(scheduled["agent"]["id"], "45 23 * * fri", "Friday check")
    assert _job_registered(job["id"])
    timer = scheduler.service._scheduler.get_job(f"cron-{job['id']}")
    assert timer.next_run_time.weekday() == 4
    assert (timer.next_run_time.hour, timer.next_run_time.minute) == (23, 45)

    updated = await scheduler.update_cron(job["id"], cron_expr="7 0 * * *", instructions="Midnight check")
    assert updated["cron_expr"] == "7 0 * * *"
    assert updated["instructions"] == "Midnight check"
    timer = scheduler.service._scheduler.get_job(f"cron-{job['id']}")
    assert (timer.next_run_time.hour, timer.next_run_time.minute) == (0, 7)

    await scheduler.update_cron(job["id"], enabled=False)
    updated = await scheduler.update_cron(job["id"], cron_expr="30 14 * * *")
    assert updated["enabled"] is False
    assert not _job_registered(job["id"])
