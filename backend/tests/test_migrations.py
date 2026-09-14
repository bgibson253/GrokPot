"""Schema upgrades: an old database must boot, not crash.

``Base.metadata.create_all`` creates missing *tables* and nothing else, so every
column added after a release has to be ALTERed into existing databases by
``db._migrate``. These tests pin that down for a real v1-shaped file.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentdesk import config, db, store
from agentdesk.models import Base

#: The original v1 CREATE TABLE statements (SPEC.md §2), before `rationale`,
#: `skills_json`, traces, usage, approvals, bindings and skills existed.
V1_SCHEMA = """
CREATE TABLE projects (
    id INTEGER NOT NULL PRIMARY KEY,
    name VARCHAR(200) NOT NULL,
    goal TEXT NOT NULL,
    status VARCHAR(20) NOT NULL,
    workspace_path TEXT NOT NULL,
    created_at DATETIME NOT NULL
);
CREATE TABLE plans (
    id INTEGER NOT NULL PRIMARY KEY,
    project_id INTEGER NOT NULL,
    version INTEGER NOT NULL,
    markdown TEXT NOT NULL,
    json TEXT NOT NULL,
    created_at DATETIME NOT NULL,
    FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE
);
CREATE TABLE agents (
    id INTEGER NOT NULL PRIMARY KEY,
    project_id INTEGER,
    kind VARCHAR(20) NOT NULL,
    name VARCHAR(120) NOT NULL,
    role TEXT NOT NULL,
    system_prompt TEXT NOT NULL,
    model VARCHAR(120) NOT NULL,
    recommended_tier VARCHAR(20) NOT NULL,
    status VARCHAR(20) NOT NULL,
    status_detail TEXT NOT NULL,
    waiting_on_agent_id INTEGER,
    created_at DATETIME NOT NULL,
    FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE
);
CREATE TABLE tasks (
    id INTEGER NOT NULL PRIMARY KEY,
    project_id INTEGER,
    agent_id INTEGER NOT NULL,
    title VARCHAR(300) NOT NULL,
    instructions TEXT NOT NULL,
    status VARCHAR(20) NOT NULL,
    result TEXT NOT NULL,
    created_at DATETIME NOT NULL,
    finished_at DATETIME,
    FOREIGN KEY(agent_id) REFERENCES agents (id) ON DELETE CASCADE
);
CREATE TABLE messages (
    id INTEGER NOT NULL PRIMARY KEY,
    project_id INTEGER,
    from_agent_id INTEGER,
    to_agent_id INTEGER,
    channel VARCHAR(20) NOT NULL,
    role VARCHAR(20) NOT NULL,
    content TEXT NOT NULL,
    created_at DATETIME NOT NULL
);
CREATE TABLE cron_jobs (
    id INTEGER NOT NULL PRIMARY KEY,
    agent_id INTEGER NOT NULL,
    cron_expr VARCHAR(120) NOT NULL,
    human_freq VARCHAR(120) NOT NULL,
    instructions TEXT NOT NULL,
    enabled BOOLEAN NOT NULL,
    last_run_at DATETIME,
    next_run_at DATETIME,
    created_at DATETIME NOT NULL,
    FOREIGN KEY(agent_id) REFERENCES agents (id) ON DELETE CASCADE
);
"""

V1_ROWS = [
    (
        "INSERT INTO projects (id, name, goal, status, workspace_path, created_at) "
        "VALUES (1, 'Old Project', 'From version 1', 'active', '', '2024-01-01 00:00:00')"
    ),
    (
        "INSERT INTO agents (id, project_id, kind, name, role, system_prompt, model, "
        "recommended_tier, status, status_detail, waiting_on_agent_id, created_at) VALUES "
        "(1, NULL, 'concierge', 'Concierge', 'main', 'You are the Concierge.', 'default', "
        "'standard', 'red', 'Idle', NULL, '2024-01-01 00:00:00')"
    ),
    (
        "INSERT INTO agents (id, project_id, kind, name, role, system_prompt, model, "
        "recommended_tier, status, status_detail, waiting_on_agent_id, created_at) VALUES "
        "(2, 1, 'worker', 'Old Worker', 'legacy', 'You are Old Worker.', 'default', "
        "'standard', 'red', 'Idle', NULL, '2024-01-01 00:00:00')"
    ),
    (
        "INSERT INTO tasks (id, project_id, agent_id, title, instructions, status, result, "
        "created_at, finished_at) VALUES (1, 1, 2, 'Old task', 'do the old thing', 'done', "
        "'it was done', '2024-01-01 00:00:00', '2024-01-01 00:05:00')"
    ),
    (
        "INSERT INTO cron_jobs (id, agent_id, cron_expr, human_freq, instructions, enabled, "
        "last_run_at, next_run_at, created_at) VALUES (1, 2, '0 9 * * *', 'daily at 09:00', "
        "'check things', 1, NULL, NULL, '2024-01-01 00:00:00')"
    ),
]


@pytest.fixture()
def v1_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A data directory holding a database written by version 1 of the app."""
    root = tmp_path / "v1-data"
    root.mkdir(parents=True)
    (root / "settings.json").write_text(json.dumps({"default_model": "mock:mock"}))
    connection = sqlite3.connect(root / "agentdesk.db")
    try:
        connection.executescript(V1_SCHEMA)
        for statement in V1_ROWS:
            connection.execute(statement)
        connection.commit()
    finally:
        connection.close()
    monkeypatch.setenv("AGENTDESK_DATA_DIR", str(root))
    config.set_data_dir(root)
    db.reset()
    yield root
    db.reset()
    config.set_data_dir(None)


def _columns(table: str) -> set[str]:
    with db.engine().connect() as connection:
        return {row[1] for row in connection.exec_driver_sql(f"PRAGMA table_info({table})")}


def test_a_v1_database_boots_and_keeps_its_rows(v1_data_dir: Path) -> None:
    from agentdesk.app import create_app

    with TestClient(create_app(), base_url="http://127.0.0.1") as client:
        assert client.get("/api/health").json()["status"] == "ok"

        state = client.get("/api/state").json()
        by_name = {a["name"]: a for a in state["agents"]}
        # The v1 rows are still there, and the Administrator was added alongside them.
        assert by_name["Concierge"]["id"] == 1
        assert by_name["Old Worker"]["project_id"] == 1
        assert by_name["Administrator"]["kind"] == "administrator"
        # Columns that did not exist in v1 read as their defaults.
        assert by_name["Old Worker"]["rationale"] == ""
        assert by_name["Old Worker"]["skills"] == []

        assert [p["name"] for p in state["projects"]] == ["Old Project"]
        assert [c["human_freq"] for c in state["cron"]] == ["daily at 09:00"]
        tasks = client.get("/api/agents/2/tasks").json()
        assert [t["title"] for t in tasks] == ["Old task"]


def test_every_column_added_after_v1_is_migrated_in(v1_data_dir: Path) -> None:
    """The generic check: no mapped column may be missing from an upgraded database."""
    db.init()
    for table, model in Base.metadata.tables.items():
        expected = {column.name for column in model.columns}
        assert expected <= _columns(table), f"{table} is missing columns after migration"

    # The three that a hand-kept migration list had actually missed.
    assert {"rationale", "skills_json"} <= _columns("agents")
    assert "note" in _columns("approvals")
    assert "cached_tokens" in _columns("usage")
    # v3.7 §28/§29: the lead columns were added to an existing table; the history table
    # is new, so ``create_all`` owns it.
    assert {"is_general", "lead_agent_id"} <= _columns("projects")
    assert {"phase", "commit_sha", "repo_stash", "files_changed"} <= _columns("checkpoints")


def test_the_migrated_columns_are_writable(v1_data_dir: Path) -> None:
    db.init()
    approval = db.with_session(
        store.create_approval, agent_id=2, tool="run_shell", arguments={"command": "ls"}
    )
    decided = db.with_session(store.set_approval_status, approval["id"], "approved", "ui", "go on")
    assert decided is not None and decided["note"] == "go on"

    row = db.with_session(
        store.add_usage,
        agent_id=2,
        provider="mock",
        model="mock",
        input_tokens=10,
        output_tokens=5,
        cached_tokens=3,
    )
    assert row["cached_tokens"] == 3

    updated = db.with_session(store.update_agent, 2, rationale="because", skills_json="[]")
    assert updated is not None and updated["rationale"] == "because"

    # v3.7 §28/§29: an upgraded project can be led, checkpointed and marked general.
    lead = db.with_session(store.create_agent, name="Old Lead", kind="lead", project_id=1)
    assert db.with_session(store.get_project, 1)["lead_agent_id"] == lead["id"]
    checkpoint = db.with_session(
        store.create_checkpoint, project_id=1, commit_sha="deadbeef", phase="manual", label="migrated"
    )
    assert [row["id"] for row in db.with_session(store.list_checkpoints, 1)] == [checkpoint["id"]]
    assert db.with_session(store.set_project_general, 1, True)["is_general"] is True


def test_sqlite_runs_in_wal_with_a_busy_timeout(data_dir: Path) -> None:
    """The UI reads while agents write, so WAL + a busy timeout are not optional."""
    with db.engine().connect() as connection:
        pragmas: dict[str, Any] = {
            name: connection.exec_driver_sql(f"PRAGMA {name}").scalar()
            for name in ("journal_mode", "busy_timeout", "foreign_keys")
        }
    assert str(pragmas["journal_mode"]).lower() == "wal"
    assert int(pragmas["busy_timeout"]) >= 1000
    assert int(pragmas["foreign_keys"]) == 1
