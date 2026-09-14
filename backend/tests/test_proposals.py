"""Self-improving skills with a review gate (SPEC-v3 §2)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from agentdesk import config, db, store
from agentdesk.runtime import skills as skills_runtime

BODY = """## When to use this

Releasing the weekly build.

## How to do it

1. Tag the commit.
2. Run the smoke suite.
3. Publish the notes.
"""


def _context(agent: dict[str, Any], project_id: int | None = None) -> Any:
    from agentdesk.runtime.tools import ToolContext

    return ToolContext(agent=agent, task_id=None, scratch={"project_id": project_id} if project_id else {})


async def test_proposing_a_skill_stores_it_pending(data_dir: Path) -> None:
    from agentdesk.runtime import tools

    agent = db.with_session(store.create_agent, name="Proposer")
    assert "propose_skill" in {t["name"] for t in tools.tools_for(agent)}

    outcome = await tools.execute(
        _context(agent),
        "propose_skill",
        {
            "name": "Release checklist",
            "description": "How to ship the weekly build.",
            "body": BODY,
            "rationale": "I had to work this out from three different docs.",
        },
    )
    assert "Proposed a new skill" in outcome

    pending = db.with_session(store.list_proposals, "pending")
    assert len(pending) == 1
    proposal = pending[0]
    assert proposal["slug"] == "release-checklist"
    assert proposal["proposed_by_agent_id"] == agent["id"]
    assert proposal["proposed_by"] == "Proposer"
    assert proposal["existing_slug"] is None
    assert db.with_session(store.get_skill, "release-checklist") is None, (
        "a pending proposal must not create the skill yet"
    )


async def test_a_proposal_for_an_existing_skill_is_marked_as_an_update(data_dir: Path) -> None:
    from agentdesk.runtime import tools

    skills_runtime.create_skill(name="Release checklist", description="Old", body="Old body.")
    agent = db.with_session(store.create_agent, name="Improver")
    await tools.execute(
        _context(agent),
        "propose_skill",
        {"name": "Release checklist", "description": "Better", "body": BODY},
    )
    proposal = db.with_session(store.list_proposals, "pending")[0]
    assert proposal["existing_slug"] == "release-checklist"


async def test_auto_accept_writes_the_skill_straight_away(data_dir: Path) -> None:
    from agentdesk.runtime import tools

    config.update_settings({"auto_accept_skill_proposals": True})
    try:
        agent = db.with_session(store.create_agent, name="Trusted")
        outcome = await tools.execute(
            _context(agent),
            "propose_skill",
            {"name": "Release checklist", "description": "Ship it.", "body": BODY},
        )
        assert "Added the skill" in outcome
        stored = db.with_session(store.get_skill, "release-checklist")
        assert stored is not None and "Tag the commit" in stored["body"]
        assert db.with_session(store.list_proposals, "pending") == []
        assert db.with_session(store.list_proposals, "accepted")[0]["slug"] == "release-checklist"
    finally:
        config.update_settings({"auto_accept_skill_proposals": False})


async def test_the_tool_disappears_when_proposals_are_off(data_dir: Path) -> None:
    from agentdesk.runtime import tools

    config.update_settings({"skill_proposals_enabled": False})
    try:
        agent = db.with_session(store.create_agent, name="Quiet")
        assert "propose_skill" not in {t["name"] for t in tools.tools_for(agent)}
    finally:
        config.update_settings({"skill_proposals_enabled": True})


async def test_the_prompt_asks_for_proposals(data_dir: Path) -> None:
    from agentdesk.runtime import agent_runner

    worker = db.with_session(store.create_agent, name="Worker")
    prompt = await agent_runner._system_prompt(worker, {"title": "t"})
    assert "propose_skill" in prompt

    concierge = db.with_session(store.get_agent_by_kind, "concierge") or db.with_session(
        store.ensure_core_agents
    )["concierge"]
    concierge_prompt = await agent_runner._system_prompt(concierge, {"title": "t"})
    assert "propose_skill" not in concierge_prompt, "the Concierge does not do project work"


# --------------------------------------------------------------------------- #
# Review endpoints
# --------------------------------------------------------------------------- #


def _propose(agent_id: int | None = None, name: str = "Release checklist") -> dict[str, Any]:
    return db.with_session(
        store.create_proposal,
        slug=skills_runtime.slugify(name),
        name=name,
        description="How to ship the weekly build.",
        body=BODY,
        rationale="Worked it out the hard way.",
        proposed_by_agent_id=agent_id,
    )


def test_accepting_a_proposal_creates_the_skill(client: TestClient) -> None:
    agent = db.with_session(store.create_agent, name="Proposer")
    proposal = _propose(agent["id"])

    listed = client.get("/api/skills/proposals?status=pending").json()
    assert [p["id"] for p in listed] == [proposal["id"]]
    assert listed[0]["proposed_by"] == "Proposer"

    accepted = client.post(f"/api/skills/proposals/{proposal['id']}/accept")
    assert accepted.status_code == 200
    payload = accepted.json()
    assert payload["proposal"]["status"] == "accepted"
    assert payload["skill"]["slug"] == "release-checklist"

    stored = client.get("/api/skills/release-checklist").json()
    assert "Tag the commit" in stored["body"]
    assert Path(stored["path"], "SKILL.md").is_file(), "the folder on disk is the source of truth"

    assert client.get("/api/skills/proposals?status=pending").json() == []
    assert client.post(f"/api/skills/proposals/{proposal['id']}/accept").status_code == 409


def test_accepting_with_edits(client: TestClient) -> None:
    proposal = _propose()
    accepted = client.post(
        f"/api/skills/proposals/{proposal['id']}/accept",
        json={"edits": {"name": "Weekly release", "description": "Edited.", "body": "# Edited body"}},
    )
    assert accepted.status_code == 200
    skill = accepted.json()["skill"]
    assert skill["name"] == "Weekly release"
    assert skill["description"] == "Edited."
    assert skill["body"] == "# Edited body"


def test_accepting_an_update_proposal_rewrites_the_existing_skill(client: TestClient) -> None:
    skills_runtime.create_skill(name="Release checklist", description="Old", body="Old body.", scope="all")
    proposal = db.with_session(
        store.create_proposal,
        slug="release-checklist",
        name="Release checklist",
        description="New description",
        body=BODY,
        existing_slug="release-checklist",
    )
    accepted = client.post(f"/api/skills/proposals/{proposal['id']}/accept").json()
    assert accepted["skill"]["description"] == "New description"
    assert accepted["skill"]["scope"] == "all", "an update keeps the skill's own settings"
    matching = [s for s in client.get("/api/skills").json() if s["slug"] == "release-checklist"]
    assert len(matching) == 1, "an update must not fork a second copy of the skill"


def test_rejecting_a_proposal_leaves_no_skill(client: TestClient) -> None:
    proposal = _propose()
    rejected = client.post(f"/api/skills/proposals/{proposal['id']}/reject")
    assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
    assert db.with_session(store.get_skill, "release-checklist") is None
    assert client.post(f"/api/skills/proposals/{proposal['id']}/reject").status_code == 409
    assert client.post("/api/skills/proposals/9999/reject").status_code == 404


def test_state_counts_pending_proposals(client: TestClient) -> None:
    assert client.get("/api/state").json()["pending_proposals"] == 0
    _propose()
    _propose(name="Second thing")
    assert client.get("/api/state").json()["pending_proposals"] == 2


def test_a_proposal_is_broadcast(client: TestClient) -> None:
    import asyncio

    from agentdesk.events import bus

    agent = db.with_session(store.create_agent, name="Broadcaster")
    with client.websocket_connect("/ws") as socket:
        assert socket.receive_json()["type"] == "state_snapshot"

        async def make() -> None:
            bus.bind_loop(asyncio.get_running_loop())
            await skills_runtime.propose(
                name="Release checklist", description="d", body=BODY, agent=agent
            )

        asyncio.run(make())
        seen = {"skill_proposal": False, "notify": False}
        for _ in range(20):
            event = socket.receive_json()
            if event["type"] in seen:
                seen[event["type"]] = True
            if all(seen.values()):
                break
        assert seen["skill_proposal"], "no skill_proposal event"
        assert seen["notify"], "no notify event"
