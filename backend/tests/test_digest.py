"""Daily digest (SPEC-v3 §13): the job, the endpoints, and the run itself."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from agentdesk import config, db, store
from agentdesk.events import bus
from agentdesk.runtime import digest, scheduler


@pytest.fixture()
def core(data_dir: Path) -> dict[str, Any]:
    config.update_settings({"default_model": "mock:mock", "approval_mode": "off"})
    return db.with_session(store.ensure_core_agents)


# --------------------------------------------------------------------------- #
# Scheduling
# --------------------------------------------------------------------------- #


async def test_sync_adds_and_removes_the_job(core: dict[str, Any]) -> None:
    scheduler.service.start()
    try:
        config.update_settings({"digest_enabled": True, "digest_cron": "0 9 * * *"})
        info = digest.sync()
        assert info["enabled"] is True
        assert info["scheduled"] is True
        assert info["next_run_at"]
        assert info["human_freq"] == "daily at 09:00"
        assert scheduler.service.has_named(digest.JOB_ID)

        config.update_settings({"digest_enabled": False})
        off = digest.sync()
        assert off["enabled"] is False
        assert off["scheduled"] is False
        assert off["next_run_at"] is None
        assert not scheduler.service.has_named(digest.JOB_ID)
    finally:
        await scheduler.service.shutdown()


async def test_an_invalid_cron_disables_the_job_instead_of_raising(core: dict[str, Any]) -> None:
    scheduler.service.start()
    try:
        config.update_settings({"digest_enabled": True, "digest_cron": "not a cron"})
        info = digest.sync()
        assert not scheduler.service.has_named(digest.JOB_ID)
        assert "not a valid" in info["error"]
    finally:
        config.update_settings({"digest_enabled": False, "digest_cron": "0 9 * * *"})
        await scheduler.service.shutdown()


async def test_sync_publishes_the_digest_event(core: dict[str, Any]) -> None:
    bus.bind_loop(asyncio.get_running_loop())
    queue = bus.subscribe()
    scheduler.service.start()
    try:
        config.update_settings({"digest_enabled": True, "digest_cron": "30 7 * * *"})
        digest.sync()
        event = await asyncio.wait_for(queue.get(), timeout=2)
        assert event["type"] == "digest"
        assert event["enabled"] is True
        assert event["next_run_at"]
    finally:
        bus.unsubscribe(queue)
        config.update_settings({"digest_enabled": False})
        await scheduler.service.shutdown()


# --------------------------------------------------------------------------- #
# Running it
# --------------------------------------------------------------------------- #


async def test_run_now_runs_an_administrator_task_and_records_the_time(core: dict[str, Any]) -> None:
    config.update_settings({"digest_channel": "chat"})
    assert digest.last_run_at() is None

    result = await digest.run_now()
    assert result["ok"] is True
    assert result["channel"] == "chat"
    assert result["last_run_at"]
    assert digest.last_run_at() == result["last_run_at"]

    task = db.with_session(store.get_task, result["task_id"])
    assert task["title"] == digest.TITLE
    assert task["agent_id"] == core["administrator"]["id"]
    assert "message_user" in task["instructions"]
    assert '"chat"' in task["instructions"]


async def test_run_now_without_an_administrator_is_a_clear_error(data_dir: Path) -> None:
    config.update_settings({"default_model": "mock:mock"})
    with pytest.raises(RuntimeError, match="Administrator"):
        await digest.run_now()


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #


def test_digest_endpoints(client: Any) -> None:
    info = client.get("/api/digest").json()
    assert info["enabled"] is False
    assert info["cron"] == "0 9 * * *"
    assert info["channel"] == "chat"
    assert info["last_run_at"] is None

    client.put("/api/settings", json={"digest_enabled": True, "digest_cron": "15 6 * * 1"})
    synced = client.post("/api/digest/sync").json()
    assert synced["enabled"] is True
    assert synced["scheduled"] is True
    assert synced["cron"] == "15 6 * * 1"

    ran = client.post("/api/digest/run", json={"channel": "chat"}).json()
    assert ran["ok"] is True
    assert ran["last_run_at"]
    assert client.get("/api/digest").json()["last_run_at"] == ran["last_run_at"]

    client.put("/api/settings", json={"digest_enabled": False})
    assert client.post("/api/digest/sync").json()["scheduled"] is False
