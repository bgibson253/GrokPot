"""Cross-component regressions for task attribution, scheduling and schema upgrades."""
import sqlite3

import pytest

from agentdesk import db, migrations, store
from agentdesk.runtime import administrator, control
from agentdesk.runtime.inbox import orchestrator


def test_schema2_upgrade_keeps_rows_and_adds_hierarchy_and_task_origin(data_dir):
    worker = db.with_session(store.create_agent, name="Legacy worker")
    task = db.with_session(store.create_task, worker["id"], "Preserved task")
    with db.engine().begin() as connection:
        connection.exec_driver_sql("ALTER TABLE agents DROP COLUMN parent_agent_id")
        connection.exec_driver_sql("ALTER TABLE tasks DROP COLUMN origin_json")
        connection.exec_driver_sql("PRAGMA user_version=2")
    db.reset()
    db.init()
    assert db.schema_status()["version"] == migrations.SCHEMA_VERSION
    assert db.with_session(store.get_agent, worker["id"])["parent_agent_id"] is None
    restored = db.with_session(store.get_task, task["id"])
    assert restored["title"] == "Preserved task"
    assert restored["origin"] == {}
    backup = next(data_dir.glob("agentdesk.db.bak-2*"))
    with sqlite3.connect(backup) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
        assert "parent_agent_id" not in {r[1] for r in connection.execute("PRAGMA table_info(agents)")}


@pytest.mark.asyncio
async def test_retry_keeps_attribution_with_dependency_and_budget(data_dir, monkeypatch):
    project = db.with_session(store.create_project, "Combined", "", "paused", is_general=True)
    parent = db.with_session(store.create_agent, name="Coder", project_id=project["id"])
    child = db.with_session(store.create_agent, name="Helper", project_id=project["id"], parent_agent_id=parent["id"])
    dependency = db.with_session(store.create_task, parent["id"], "Dependency", project_id=project["id"])
    submitted = []
    monkeypatch.setattr(orchestrator, "submit", lambda *args: submitted.append(args))
    task = await administrator.assign_task(
        child, "Combined task", "Work", start=False, sender_agent_id=parent["id"],
        depends_on=[dependency["id"]], parent_task_id=dependency["id"],
        priority=3, on_failure="continue", budget_tokens=100, budget_usd=0.5,
    )
    db.with_session(store.update_task, task["id"], "failed", "Retry needed", finished=True)
    retry = await control.retry_task(task["id"])
    assert retry["origin"] == task["origin"]
    assert retry["origin"]["sender_agent_id"] == parent["id"]
    assert retry["origin"]["recipient_agent_id"] == child["id"]
    for key in ("depends_on", "parent_task_id", "priority", "on_failure", "budget_tokens", "budget_usd"):
        assert retry[key] == task[key]
    assert submitted == [(retry["id"], child["id"])]


def test_detaching_helper_can_clear_budgets_without_losing_other_fields(data_dir):
    project = db.with_session(store.create_project, "Combined", "", "paused", is_general=True)
    parent = db.with_session(store.create_agent, name="Coder", project_id=project["id"])
    child = db.with_session(store.create_agent, name="Helper", project_id=project["id"], parent_agent_id=parent["id"])
    db.with_session(store.update_agent, child["id"], per_task_budget_usd=0.5, per_task_budget_tokens=100)
    updated = db.with_session(store.update_agent, child["id"], parent_agent_id=None,
                             per_task_budget_usd=None, per_task_budget_tokens=None)
    assert updated["parent_agent_id"] is None
    assert updated["per_task_budget_usd"] is None
    assert updated["per_task_budget_tokens"] is None
    assert updated["name"] == "Helper"
