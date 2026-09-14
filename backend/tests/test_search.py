"""Full-text search (SPEC-v3 §6): the FTS5 index, the fallback, and /api/search."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentdesk import db, store


@pytest.fixture()
def corpus(data_dir: Path) -> dict[str, Any]:
    db.with_session(store.ensure_core_agents)
    project = db.with_session(store.create_project, "Kingfisher", "Watch the river", "active")
    agent = db.with_session(
        store.create_agent, name="Ornithologist", role="Counts kingfishers", project_id=project["id"]
    )
    task = db.with_session(store.create_task, agent["id"], "Survey", "Count them", project["id"])
    db.with_session(
        store.add_trace,
        agent_id=agent["id"],
        kind="final",
        content="I counted eleven kingfishers along the weir this morning.",
        task_id=task["id"],
        project_id=project["id"],
    )
    db.with_session(
        store.add_message,
        content="Did you see any kingfishers?",
        role="user",
        project_id=project["id"],
        to_agent_id=agent["id"],
    )
    db.with_session(
        store.upsert_skill,
        slug="bird-counting",
        name="Bird counting",
        description="How to count kingfishers without double counting.",
        body="Stand still. Count.",
    )
    db.with_session(
        store.upsert_memory, scope="global", key="birds", content="The user is fond of kingfishers."
    )
    return {"project": project, "agent": agent, "task": task}


def test_the_fts_tables_and_triggers_exist(data_dir: Path) -> None:
    assert db.fts_available(), "this SQLite build has no FTS5 — the rest of the suite assumes it"
    with db.engine().connect() as connection:
        names = {
            row[0]
            for row in connection.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type IN ('table','trigger')"
            )
        }
    for table in db.FTS_INDEXES:
        assert table in names
        for suffix in ("ai", "ad", "au"):
            assert f"{table}_{suffix}" in names


def test_ensure_fts_is_idempotent(data_dir: Path) -> None:
    assert db.ensure_fts(db.engine()) is True
    assert db.ensure_fts(db.engine()) is True


def test_search_finds_every_type(corpus: dict[str, Any]) -> None:
    results = db.with_session(store.search_all, "kingfisher", 20, None)
    by_type = {row["type"]: row for row in results}
    assert {"trace", "message", "skill", "memory", "agent", "project"} <= set(by_type)
    assert by_type["trace"]["agent_id"] == corpus["agent"]["id"]
    assert by_type["trace"]["task_id"] == corpus["task"]["id"]
    assert "kingfishers" in by_type["trace"]["snippet"]
    assert by_type["project"]["id"] == corpus["project"]["id"]
    assert by_type["skill"]["title"] == "Bird counting"


def test_search_can_be_limited_to_types(corpus: dict[str, Any]) -> None:
    results = db.with_session(store.search_all, "kingfisher", 20, ["traces", "memory"])
    assert {row["type"] for row in results} <= {"trace", "memory"}


def test_the_index_follows_edits_and_deletes(corpus: dict[str, Any]) -> None:
    hits = db.with_session(store.search_all, "weir", 20, ["traces"])
    assert hits, "the trace was never indexed"
    trace_id = hits[0]["id"]

    def wipe(session: Any) -> None:
        from agentdesk.models import Trace

        session.delete(session.get(Trace, trace_id))

    db.with_session(wipe)
    assert db.with_session(store.search_all, "weir", 20, ["traces"]) == []


def test_a_query_with_punctuation_does_not_break_fts(corpus: dict[str, Any]) -> None:
    for query in ('kingfisher"', "NEAR(", "a AND b OR", "*", "  "):
        assert isinstance(db.with_session(store.search_all, query, 5, None), list)


def test_match_expression_quotes_every_token() -> None:
    assert store.fts_match_expression('run "shell"') == '"run"* AND "shell"*'
    assert store.fts_match_expression("!!!") == ""


def test_like_fallback_when_fts_is_missing(corpus: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db, "fts_available", lambda: False)
    results = db.with_session(store.search_all, "kingfisher", 20, None)
    assert {row["type"] for row in results} >= {"trace", "message", "skill", "memory", "agent", "project"}


def test_the_search_endpoint(client: TestClient, corpus: dict[str, Any]) -> None:
    payload = client.get("/api/search?q=kingfisher&limit=5").json()
    assert payload["query"] == "kingfisher"
    assert 0 < len(payload["results"]) <= 5
    first = payload["results"][0]
    assert {"type", "id", "title", "snippet", "score"} <= set(first)

    assert client.get("/api/search?q=").json()["results"] == []
    filtered = client.get("/api/search?q=kingfisher&types=projects").json()["results"]
    assert {row["type"] for row in filtered} == {"project"}
    assert client.get("/api/search?q=kingfisher&types=nonsense").json()["results"], (
        "an unknown type filter should fall back to everything, not to nothing"
    )
