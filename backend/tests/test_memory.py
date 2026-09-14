"""Durable memory (SPEC-v3 §1): the store, the API, the tools and the prompt block."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from agentdesk import config, db, store
from agentdesk.runtime import memory as memory_runtime


def test_upsert_replaces_the_entry_with_the_same_key_in_a_scope(data_dir: Path) -> None:
    first = db.with_session(
        store.upsert_memory, scope="global", key="timezone", content="The user is in Berlin."
    )
    second = db.with_session(
        store.upsert_memory, scope="global", key="Timezone", content="The user moved to Lisbon."
    )
    assert second["id"] == first["id"], "the same key in the same scope must not duplicate"
    assert second["content"] == "The user moved to Lisbon."

    # ...but the same key in another scope is a different memory.
    other = db.with_session(
        store.upsert_memory, scope="project:1", key="timezone", content="This project runs on UTC."
    )
    assert other["id"] != first["id"]
    assert len(db.with_session(store.list_memories)) == 2


def test_an_empty_key_may_repeat(data_dir: Path) -> None:
    """"Unique within scope" must not stop an agent jotting down several loose facts."""
    one = db.with_session(store.upsert_memory, scope="global", content="Ships on Fridays.")
    two = db.with_session(store.upsert_memory, scope="global", content="Hates surprise meetings.")
    assert one["id"] != two["id"]


def test_listing_puts_pinned_first_then_most_recently_used(data_dir: Path) -> None:
    old = db.with_session(store.upsert_memory, scope="global", key="a", content="Oldest fact.")
    db.with_session(store.upsert_memory, scope="global", key="b", content="Middle fact.")
    pinned = db.with_session(
        store.upsert_memory, scope="global", key="c", content="Pinned fact.", pinned=True
    )
    db.with_session(store.touch_memory, old["id"])

    listing = db.with_session(store.list_memories)
    assert listing[0]["id"] == pinned["id"]
    assert listing[1]["id"] == old["id"], "the just-used memory should outrank the untouched one"


def test_search_finds_a_memory_and_survives_editing_and_deleting(data_dir: Path) -> None:
    record = db.with_session(
        store.upsert_memory,
        scope="global",
        key="deploys",
        content="Deployments go out through the Bristol pipeline.",
    )
    assert [m["id"] for m in db.with_session(store.search_memories, "bristol", None, 5)] == [record["id"]]

    db.with_session(
        store.upsert_memory, memory_id=record["id"], scope="global", content="Deployments go via Cardiff."
    )
    assert db.with_session(store.search_memories, "bristol", None, 5) == []
    assert [m["id"] for m in db.with_session(store.search_memories, "cardiff", None, 5)] == [record["id"]]

    db.with_session(store.delete_memory, record["id"])
    assert db.with_session(store.search_memories, "cardiff", None, 5) == []


def test_search_can_be_narrowed_to_scopes(data_dir: Path) -> None:
    db.with_session(store.upsert_memory, scope="global", content="The rota rotates weekly.")
    db.with_session(store.upsert_memory, scope="agent:7", content="The rota is Ana then Bo.")
    hits = db.with_session(store.search_memories, "rota", ["agent:7"], 10)
    assert [h["scope"] for h in hits] == ["agent:7"]


def test_scopes_are_listed_with_labels_and_counts(data_dir: Path) -> None:
    project = db.with_session(store.create_project, "Apollo", "Land it")
    agent = db.with_session(store.create_agent, name="Buzz", project_id=project["id"])
    db.with_session(store.upsert_memory, scope="global", content="Prefers short reports.")
    db.with_session(store.upsert_memory, scope=f"project:{project['id']}", content="Launch is in June.")
    db.with_session(store.upsert_memory, scope=f"agent:{agent['id']}", content="Owns the checklist.")

    scopes = {row["scope"]: row for row in db.with_session(store.memory_scopes)}
    assert scopes["global"]["count"] == 1
    assert scopes[f"project:{project['id']}"]["label"] == "Project: Apollo"
    assert scopes[f"agent:{agent['id']}"]["label"] == "Agent: Buzz"


def test_deleting_an_agent_or_project_takes_its_memories(data_dir: Path) -> None:
    project = db.with_session(store.create_project, "Gone", "")
    agent = db.with_session(store.create_agent, name="Doomed", project_id=project["id"])
    db.with_session(store.upsert_memory, scope=f"agent:{agent['id']}", content="Agent-only fact.")
    db.with_session(store.upsert_memory, scope=f"project:{project['id']}", content="Project-only fact.")
    db.with_session(store.upsert_memory, scope="global", content="Survives.")

    db.with_session(store.delete_project, project["id"])
    remaining = db.with_session(store.list_memories)
    assert [m["scope"] for m in remaining] == ["global"]


# --------------------------------------------------------------------------- #
# Scope resolution and the prompt block
# --------------------------------------------------------------------------- #


def test_auto_scope_depends_on_who_is_remembering(data_dir: Path) -> None:
    worker = {"id": 5, "kind": "worker", "project_id": 3}
    concierge = {"id": 1, "kind": "concierge", "project_id": None}
    assert memory_runtime.resolve_scope(worker, "auto") == "agent:5"
    assert memory_runtime.resolve_scope(concierge, "auto") == "global"
    assert memory_runtime.resolve_scope(worker, "project") == "project:3"
    assert memory_runtime.resolve_scope(worker, "global") == "global"
    assert memory_runtime.resolve_scope(worker, "project:9") == "project:9"


async def test_the_system_prompt_carries_the_memory_block(data_dir: Path) -> None:
    from agentdesk.runtime import agent_runner

    project = db.with_session(store.create_project, "Apollo", "Land it")
    agent = db.with_session(store.create_agent, name="Buzz", project_id=project["id"])
    db.with_session(store.upsert_memory, scope="global", key="tone", content="Keep reports terse.")
    db.with_session(
        store.upsert_memory, scope=f"project:{project['id']}", content="The launch window is June."
    )
    db.with_session(store.upsert_memory, scope="agent:99999", content="Belongs to another agent.")

    prompt = await agent_runner._system_prompt(agent, {"project_id": project["id"], "title": "t"})
    assert "[global] tone: Keep reports terse." in prompt
    assert f"[project:{project['id']}] The launch window is June." in prompt
    assert "Belongs to another agent." not in prompt
    assert "Use `remember`" in prompt


async def test_memory_can_be_switched_off(data_dir: Path) -> None:
    from agentdesk.runtime import agent_runner

    agent = db.with_session(store.create_agent, name="Quiet")
    db.with_session(store.upsert_memory, scope="global", content="Should not appear.")
    config.update_settings({"memory_enabled": False})
    try:
        prompt = await agent_runner._system_prompt(agent, {"title": "t"})
        assert "Should not appear." not in prompt
        assert "remember" not in prompt
    finally:
        config.update_settings({"memory_enabled": True})


async def test_reading_memories_into_a_prompt_marks_them_used(data_dir: Path) -> None:
    agent = db.with_session(store.create_agent, name="Reader")
    record = db.with_session(store.upsert_memory, scope="global", content="Something to recall.")
    assert record["last_used_at"] is None
    await memory_runtime.section(agent, None)
    assert db.with_session(store.get_memory, record["id"])["last_used_at"] is not None


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #


def _context(agent: dict[str, Any]) -> Any:
    from agentdesk.runtime.tools import ToolContext

    return ToolContext(agent=agent, task_id=None, scratch={})


async def test_the_memory_tools_round_trip(data_dir: Path) -> None:
    from agentdesk.runtime import tools

    agent = db.with_session(store.create_agent, name="Rememberer")
    ctx = _context(agent)

    assert "remember" in {t["name"] for t in tools.tools_for(agent)}
    stored = await tools.execute(ctx, "remember", {"content": "The API key lives in 1Password.", "key": "keys"})
    assert "Remembered" in stored

    found = await tools.execute(ctx, "recall", {"query": "1Password"})
    assert "1Password" in found

    listed = await tools.execute(ctx, "list_memories", {})
    assert "keys: The API key lives in 1Password." in listed

    memory_id = db.with_session(store.list_memories)[0]["id"]
    assert "Forgot" in await tools.execute(ctx, "forget", {"memory_id": memory_id})
    assert db.with_session(store.list_memories) == []


async def test_an_agent_cannot_forget_another_agents_memory(data_dir: Path) -> None:
    from agentdesk.runtime import tools

    mine = db.with_session(store.create_agent, name="Mine")
    theirs = db.with_session(store.create_agent, name="Theirs")
    record = db.with_session(
        store.upsert_memory, scope=f"agent:{theirs['id']}", content="Private to Theirs."
    )
    outcome = await tools.execute(_context(mine), "forget", {"memory_id": record["id"]})
    assert "not yours to forget" in outcome
    assert db.with_session(store.get_memory, record["id"]) is not None


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #


def test_the_memory_endpoints(client: TestClient) -> None:
    created = client.post(
        "/api/memory",
        json={"scope": "global", "key": "tone", "content": "Short answers.", "tags": ["style"]},
    )
    assert created.status_code == 200
    record = created.json()
    assert record["scope"] == "global" and record["tags"] == ["style"]

    assert [m["id"] for m in client.get("/api/memory").json()] == [record["id"]]
    assert client.get("/api/memory?q=short").json()[0]["id"] == record["id"]
    assert client.get("/api/memory?q=nothing-like-this").json() == []

    updated = client.put(f"/api/memory/{record['id']}", json={"pinned": True, "content": "Very short."})
    assert updated.status_code == 200
    assert updated.json()["pinned"] is True and updated.json()["content"] == "Very short."
    assert updated.json()["key"] == "tone", "an unset field must be left alone"

    scopes = client.get("/api/memory/scopes").json()
    assert {"scope": "global", "label": "Global", "count": 1} in scopes

    assert client.delete(f"/api/memory/{record['id']}").status_code == 200
    assert client.get("/api/memory").json() == []
    assert client.put(f"/api/memory/{record['id']}", json={"content": "gone"}).status_code == 404


def test_a_memory_change_is_broadcast(client: TestClient) -> None:
    with client.websocket_connect("/ws") as socket:
        assert socket.receive_json()["type"] == "state_snapshot"
        client.post("/api/memory", json={"scope": "global", "content": "Broadcast me."})
        for _ in range(20):
            event = socket.receive_json()
            if event["type"] == "memory_changed":
                assert event["scope"] == "global"
                break
        else:  # pragma: no cover - would mean the event never arrived
            raise AssertionError("no memory_changed event")
