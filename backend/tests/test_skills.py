"""Skills (v2.1): folder + database, the API, the tools, and the import paths."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentdesk import db, store
from agentdesk.runtime import skills as skills_runtime
from agentdesk.runtime import tools

STARTERS = {"web-research", "code-review", "writing-style", "project-brief"}


def _slugs(rows: list[dict[str, Any]]) -> set[str]:
    return {row["slug"] for row in rows}


# --------------------------------------------------------------------------- #
# Data + migration
# --------------------------------------------------------------------------- #


def test_migration_adds_skills_json_to_an_older_database(data_dir: Path, tmp_path: Path) -> None:
    from sqlalchemy import create_engine

    legacy = tmp_path / "legacy.db"
    engine = create_engine(f"sqlite:///{legacy}")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE agents (id INTEGER PRIMARY KEY, name TEXT, kind TEXT)")
        conn.exec_driver_sql("INSERT INTO agents (name, kind) VALUES ('Old', 'worker')")
    engine.dispose()

    db.reset()
    db.init(f"sqlite:///{legacy}")
    with db.engine().begin() as conn:
        columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(agents)")}
        stored = conn.exec_driver_sql("SELECT skills_json FROM agents").scalar()
    assert "skills_json" in columns
    assert stored == "[]"  # the default backfills existing rows

    db.reset()
    db.init()


def test_starter_skills_are_seeded_once(client: TestClient) -> None:
    listing = client.get("/api/skills").json()
    assert STARTERS <= _slugs(listing)
    for row in listing:
        assert row["description"].strip()
        assert row["scope"] == "assigned"
        assert row["source"] == "local"
        assert row["enabled"] is True
        expected = {"writing-style": ["Concierge", "Administrator"], "project-brief": ["Administrator"], "web-research": ["Administrator"], "code-review": ["Administrator"]}
        assert row["used_by"] == expected.get(row["slug"], [])
        assert len(row["body"].splitlines()) <= 40, f"{row['slug']} is longer than 40 lines"

    # Seeding is first-run only: with rows in the DB nothing is written again.
    assert skills_runtime.seed_starter_skills() == []
    again = client.get("/api/skills").json()
    assert _slugs(again) == _slugs(listing)


# --------------------------------------------------------------------------- #
# API: create / list / update / delete
# --------------------------------------------------------------------------- #


def test_create_list_update_and_delete_through_the_api(client: TestClient) -> None:
    created = client.post(
        "/api/skills",
        json={
            "name": "Invoice Audit",
            "description": "Check an invoice against the contract.",
            "body": "## Steps\n\n1. Compare the line items.\n",
            "tags": ["finance", "review"],
            "scope": "assigned",
        },
    )
    assert created.status_code == 200, created.text
    skill = created.json()
    assert skill["slug"] == "invoice-audit"
    assert skill["tags"] == ["finance", "review"]
    assert skill["source"] == "local"
    assert Path(skill["path"]).is_dir()

    listing = client.get("/api/skills").json()
    assert "invoice-audit" in _slugs(listing)

    detail = client.get("/api/skills/invoice-audit").json()
    assert detail["files"] == ["SKILL.md"]
    assert "Compare the line items" in detail["body"]

    served = client.get("/api/skills/invoice-audit/files/SKILL.md")
    assert served.status_code == 200
    assert "name: Invoice Audit" in served.text
    assert client.get("/api/skills/invoice-audit/files/nope.md").status_code == 404

    updated = client.put(
        "/api/skills/invoice-audit",
        json={"description": "Audit an invoice line by line.", "scope": "all", "enabled": False},
    )
    assert updated.status_code == 200
    assert updated.json()["description"] == "Audit an invoice line by line."
    assert updated.json()["scope"] == "all" and updated.json()["enabled"] is False
    on_disk = (Path(skill["path"]) / "SKILL.md").read_text()
    assert "description: Audit an invoice line by line." in on_disk

    deleted = client.delete("/api/skills/invoice-audit")
    assert deleted.status_code == 200 and deleted.json()["deleted"] == "invoice-audit"
    assert "invoice-audit" not in _slugs(client.get("/api/skills").json())
    assert not Path(skill["path"]).exists()  # the folder goes too, so a rescan cannot revive it

    missing = client.get("/api/skills/invoice-audit")
    assert missing.status_code == 404
    assert "web-research" in missing.json()["detail"]  # a helpful error lists what is available
    assert client.put("/api/skills/nope", json={"name": "x"}).status_code == 404
    assert client.delete("/api/skills/nope").status_code == 404
    assert client.post("/api/skills", json={"name": "!!!"}).status_code == 400
    # An existing slug is a conflict, never a silent overwrite of someone's skill.
    clash = client.post("/api/skills", json={"name": "Web Research", "body": "junk"})
    assert clash.status_code == 409
    assert "Cross-check every number" in client.get("/api/skills/web-research").json()["body"]


def test_open_folder_endpoint_reports_the_path(client: TestClient) -> None:
    body = client.post("/api/skills/web-research/open").json()
    assert body["path"].endswith("/web-research")  # ok depends on the desktop, the path does not


# --------------------------------------------------------------------------- #
# Files on disk
# --------------------------------------------------------------------------- #


def test_front_matter_round_trip_on_disk(client: TestClient) -> None:
    created = client.post(
        "/api/skills",
        json={
            "name": "Deploy Notes",
            "description": "Ship it: checks before and after a release.",
            "body": "## Before\n\n- Tag the release.\n",
            "tags": ["ops", "release"],
            "version": "2",
        },
    ).json()

    text = (Path(created["path"]) / "SKILL.md").read_text()
    assert text.startswith("---\n")
    meta, body = skills_runtime.parse_skill_md(text)
    assert meta["name"] == "Deploy Notes"
    assert meta["description"] == "Ship it: checks before and after a release."  # a colon survives
    assert meta["tags"] == ["ops", "release"]
    assert meta["version"] == "2"
    assert body.startswith("## Before")

    parsed = skills_runtime.skill_from_text(text)
    assert (parsed["slug"], parsed["name"], parsed["version"]) == ("deploy-notes", "Deploy Notes", "2")
    # The folder name wins over the name in the front-matter, so scan() and the
    # folder on disk can never disagree about a skill's slug.
    assert skills_runtime.skill_from_text(text, "deploy-notes-v2")["slug"] == "deploy-notes-v2"


def test_a_skill_md_without_front_matter_is_tolerated(data_dir: Path) -> None:
    parsed = skills_runtime.skill_from_text(
        "# Heading only\n\n> quoted\n\nPick the cheapest option that works.\n\n- step\n",
        "bare-bones",
    )
    assert parsed["slug"] == "bare-bones"
    assert parsed["name"] == "Bare Bones"  # falls back to the folder name
    assert parsed["description"] == "Pick the cheapest option that works."  # first non-heading line
    assert parsed["tags"] == [] and parsed["version"] == "1"
    assert parsed["body"].startswith("# Heading only")


def test_rescan_picks_up_a_folder_dropped_into_skills_root(client: TestClient) -> None:
    root = skills_runtime.skills_root()
    dropped = root / "meeting-notes"
    (dropped / "references").mkdir(parents=True)
    (dropped / "SKILL.md").write_text(
        "---\nname: Meeting Notes\ndescription: Turn a transcript into decisions and owners.\n"
        "tags: [writing]\n---\n\n## How\n\nList decisions first.\n"
    )
    (dropped / "references" / "template.md").write_text("# Template\n")

    result = client.post("/api/skills/rescan").json()
    assert (result["added"], result["removed"]) == (1, 0)

    record = client.get("/api/skills/meeting-notes").json()
    assert record["name"] == "Meeting Notes"
    assert record["source"] == "folder"
    assert record["tags"] == ["writing"]
    assert record["files"] == ["SKILL.md", "references/template.md"]

    # Editing the file on disk and rescanning updates the row.
    (dropped / "SKILL.md").write_text(
        "---\nname: Meeting Notes\ndescription: Decisions, owners, dates.\n---\n\n## How\n\nDecisions first.\n"
    )
    second = client.post("/api/skills/rescan").json()
    assert (second["added"], second["updated"], second["removed"]) == (0, 1, 0)
    assert client.get("/api/skills/meeting-notes").json()["description"] == "Decisions, owners, dates."

    # A folder that disappears takes its (source "folder") row with it.
    import shutil

    shutil.rmtree(dropped)
    third = client.post("/api/skills/rescan").json()
    assert third["removed"] == 1
    assert "meeting-notes" not in _slugs(client.get("/api/skills").json())
    # The app-created starters are untouched by the scan.
    assert STARTERS <= _slugs(client.get("/api/skills").json())


# --------------------------------------------------------------------------- #
# Path traversal
# --------------------------------------------------------------------------- #


def test_path_traversal_is_rejected_everywhere(client: TestClient, data_dir: Path) -> None:
    secret = data_dir / "settings.json"
    assert secret.is_file()

    record = db.with_session(store.get_skill, "web-research")
    assert record is not None
    for attempt in ("../../settings.json", "sub/../../../settings.json", "", "./"):
        with pytest.raises(skills_runtime.SkillPathError):
            skills_runtime.read_skill_file(record, attempt)

    for bad_slug in ("../evil", "..", "web research", "/etc", "Web-Research!"):
        with pytest.raises(skills_runtime.SkillPathError):
            skills_runtime.skill_dir(bad_slug)

    # A skill row whose path was tampered with falls back to the slug folder.
    tampered = {**record, "path": "/etc"}
    assert skills_runtime.resolve_skill_dir(tampered) == skills_runtime.skills_root() / "web-research"

    # Over HTTP, percent-encoded dot segments are refused too.
    response = client.get("/api/skills/web-research/files/%2e%2e%2f%2e%2e%2fsettings.json")
    assert response.status_code == 400
    assert "outside" in response.json()["detail"]


# --------------------------------------------------------------------------- #
# Agents: attached + scope "all"
# --------------------------------------------------------------------------- #


def test_patch_agent_skills_and_effective_skills(client: TestClient) -> None:
    agent = db.with_session(store.create_agent, name="Skilly", role="Does things")
    assert agent["skills"] == [] and agent["effective_skills"] == []

    patched = client.patch(f"/api/agents/{agent['id']}", json={"skills": ["web-research", "nope"]})
    assert patched.status_code == 200
    assert patched.json()["skills"] == ["web-research"]  # unknown slugs are dropped
    assert [s["slug"] for s in patched.json()["effective_skills"]] == ["web-research"]

    # A scope="all" skill reaches every agent without being attached.
    client.put("/api/skills/writing-style", json={"scope": "all"})
    fetched = client.get(f"/api/agents/{agent['id']}").json()
    assert fetched["skills"] == ["web-research"]
    assert {s["slug"] for s in fetched["effective_skills"]} == {"web-research", "writing-style"}
    other = next(a for a in client.get("/api/agents").json() if a["kind"] == "concierge")
    assert [s["slug"] for s in other["effective_skills"]] == ["writing-style"]

    # used_by: attached agents by name, "all agents" for a scope="all" skill.
    listing = {row["slug"]: row["used_by"] for row in client.get("/api/skills").json()}
    assert listing["web-research"] == ["Administrator", "Skilly"]
    assert listing["writing-style"] == ["all agents"]

    # A disabled skill drops out of the effective set.
    client.put("/api/skills/writing-style", json={"enabled": False})
    assert [s["slug"] for s in client.get(f"/api/agents/{agent['id']}").json()["effective_skills"]] == [
        "web-research"
    ]

    # Deleting a skill detaches it from the agents that had it.
    client.delete("/api/skills/web-research")
    assert client.get(f"/api/agents/{agent['id']}").json()["skills"] == []

    assert client.patch("/api/agents/99999", json={"skills": []}).status_code == 404


def test_create_agent_accepts_skills_and_the_prompt_lists_them(client: TestClient) -> None:
    project = db.with_session(store.create_project, "Skilled", "Use skills")
    agent = db.with_session(
        store.create_agent,
        name="Researcher",
        role="Research",
        project_id=project["id"],
        skills=["web-research", "unknown-skill"],
    )
    assert agent["skills"] == ["web-research"]

    effective = db.with_session(store.skills_for_agent, agent)
    assert [s["slug"] for s in effective] == ["web-research"]

    from agentdesk.runtime import prompts

    section = prompts.skills_section(effective)
    assert "Web research — How to search" in section
    assert "use_skill" in section

    assignable = prompts.assignable_skills_section(db.with_session(store.list_skills, True))
    assert "web-research —" in assignable
    assert 'Pass `skills: ["slug", …]`' in assignable


async def test_system_prompt_gains_a_skills_section(data_dir: Path) -> None:
    from agentdesk.runtime import agent_runner

    skills_runtime.startup()
    agent = db.with_session(store.create_agent, name="Prompted", role="Work", skills=["code-review"])
    prompt = await agent_runner._system_prompt(agent, {"project_id": None})
    assert "Skills:" in prompt
    assert "Code review —" in prompt
    assert "Call `use_skill(name)`" in prompt

    admin = db.with_session(store.get_agent_by_kind, "administrator") or db.with_session(
        store.create_agent, name="Administrator", role="Plans", kind="administrator"
    )
    admin_prompt = await agent_runner._system_prompt(admin, {"project_id": None})
    assert "Skills you can assign to agents" in admin_prompt
    assert "project-brief —" in admin_prompt


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #


def test_a_worker_loads_a_skill_with_the_use_skill_tool(client: TestClient) -> None:
    agent = db.with_session(
        store.create_agent,
        name="Skilly",
        role="Research",
        system_prompt="You are Skilly. use skill `web-research`, then report what it told you.",
        skills=["web-research"],
    )

    reply = client.post(f"/api/agents/{agent['id']}/chat", json={"text": "Check a claim for me."})
    assert reply.status_code == 200, reply.text
    assert reply.json()["queued"] is False
    assert "web-research" in reply.json()["reply"]

    traces = client.get(f"/api/agents/{agent['id']}/transcript").json()["traces"]
    calls = [t for t in traces if t["kind"] == "tool_call"]
    assert [c["meta"]["tool"] for c in calls][0] == "use_skill"
    assert calls[0]["meta"]["arguments"] == {"name": "web-research"}

    result = next(t for t in traces if t["kind"] == "tool_result" and t["meta"]["tool"] == "use_skill")
    assert "Skill: Web research (web-research)" in result["content"]
    assert str(skills_runtime.skills_root() / "web-research") in result["content"]
    assert "Files (1): SKILL.md" in result["content"]
    assert "cross-check" in result["content"]  # the body came along
    assert traces[-1]["kind"] == "final"


async def test_skill_tools_list_read_and_refuse_the_unknown(data_dir: Path) -> None:
    skills_runtime.startup()
    record = db.with_session(store.get_skill, "code-review")
    assert record is not None
    (skills_runtime.resolve_skill_dir(record) / "references").mkdir(exist_ok=True)
    (skills_runtime.resolve_skill_dir(record) / "references" / "extra.md").write_text("# Extra\nlook here\n")

    agent = db.with_session(store.create_agent, name="Tooly", role="Work", skills=["code-review"])
    ctx = tools.ToolContext(agent=agent)

    listed = await tools.execute(ctx, "list_skills", {})
    assert "code-review — Code review" in listed
    assert "web-research" not in listed  # only this agent's effective skills

    loaded = await tools.execute(ctx, "use_skill", {"name": "Code Review"})  # by name, any case
    assert "Skill: Code review (code-review)" in loaded
    assert "references/extra.md" in loaded
    assert ctx.scratch["skill_dir"].endswith("/code-review")
    assert ctx.scratch["skills_loaded"] == ["code-review"]

    read = await tools.execute(ctx, "read_skill_file", {"name": "code-review", "path": "references/extra.md"})
    assert "look here" in read

    blocked = await tools.execute(
        ctx, "read_skill_file", {"name": "code-review", "path": "../../settings.json"}
    )
    assert blocked.startswith("[error]") and "outside" in blocked

    unknown = await tools.execute(ctx, "use_skill", {"name": "no-such-skill"})
    assert unknown.startswith("[error]")
    assert "code-review" in unknown  # the error lists what is available

    not_mine = await tools.execute(ctx, "use_skill", {"name": "web-research"})
    assert not_mine.startswith("[error]")  # enabled, but neither attached nor scope "all"

    # Every agent kind gets the skill tools.
    for kind in ("worker", "administrator", "concierge"):
        names = {t["name"] for t in tools.tools_for({"kind": kind, "id": 1, "name": kind})}
        assert {"list_skills", "use_skill", "read_skill_file"} <= names


def test_run_shell_env_points_at_the_skills_folders(data_dir: Path) -> None:
    skills_runtime.startup()
    agent = db.with_session(store.create_agent, name="Shelly", role="Work", skills=["web-research"])
    ctx = tools.ToolContext(agent=agent)

    env = ctx.shell_env()
    assert env["AGENTDESK_SKILLS_DIR"] == str(skills_runtime.skills_root())
    assert "AGENTDESK_SKILL_DIR" not in env

    ctx.scratch["skill_dir"] = str(skills_runtime.skills_root() / "web-research")
    assert ctx.shell_env()["AGENTDESK_SKILL_DIR"].endswith("/web-research")


# --------------------------------------------------------------------------- #
# Import
# --------------------------------------------------------------------------- #

IMPORTED = """---
name: Cold Email
description: Write a first-contact email that gets a reply.
tags: [sales, writing]
version: 3
---

## Structure

One sentence on why them, one on why now, one ask.
"""


def test_import_from_text(client: TestClient) -> None:
    response = client.post("/api/skills/import", json={"text": IMPORTED})
    assert response.status_code == 200, response.text
    record = response.json()
    assert record["slug"] == "cold-email"
    assert record["name"] == "Cold Email"
    assert record["description"] == "Write a first-contact email that gets a reply."
    assert record["tags"] == ["sales", "writing"]
    assert record["version"] == "3"
    assert record["source"] == "import"
    assert "why them" in record["body"]

    on_disk = Path(record["path"]) / "SKILL.md"
    assert on_disk.is_file()
    assert skills_runtime.parse_skill_md(on_disk.read_text())[0]["name"] == "Cold Email"
    assert "cold-email" in _slugs(client.get("/api/skills").json())

    assert client.post("/api/skills/import", json={}).status_code == 400
    assert client.post("/api/skills/import", json={"text": "   "}).status_code == 400
    assert client.post("/api/skills/import", json={"url": "notaurl"}).status_code == 400


def test_import_from_a_zip_file(client: TestClient) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("zipped-skill/SKILL.md", IMPORTED.replace("Cold Email", "Zipped Skill"))
        archive.writestr("zipped-skill/scripts/run.sh", "echo hi\n")
        archive.writestr("zipped-skill/../escape.md", "nope\n")
    response = client.post(
        "/api/skills/import",
        files={"file": ("skill.zip", buffer.getvalue(), "application/zip")},
    )
    assert response.status_code == 200, response.text
    record = response.json()
    assert record["slug"] == "zipped-skill"
    assert sorted(skills_runtime.list_skill_files(record)) == ["SKILL.md", "scripts/run.sh"]
    assert not (skills_runtime.skills_root() / "escape.md").exists()

    bad = client.post("/api/skills/import", files={"file": ("x.zip", b"not a zip", "application/zip")})
    assert bad.status_code == 400


def test_github_folder_url_parsing() -> None:
    assert skills_runtime.github_folder("https://github.com/owner/repo/tree/main/skills/foo") == (
        "owner",
        "repo",
        "skills/foo",
        "main",
    )
    assert skills_runtime.github_folder("https://github.com/owner/repo") == ("owner", "repo", "", "")
    assert skills_runtime.github_folder("https://github.com/owner/repo/blob/main/SKILL.md") is None
    assert skills_runtime.github_folder("https://example.com/skills/foo") is None
    assert (
        skills_runtime._raw_github_url("https://github.com/o/r/blob/main/skills/foo/SKILL.md")
        == "https://raw.githubusercontent.com/o/r/main/skills/foo/SKILL.md"
    )


def test_import_from_a_github_folder_url(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The contents API is walked recursively; only the HTTP seam is stubbed."""
    url = "https://github.com/acme/playbooks/tree/main/skills/pricing-review"
    base = "https://api.github.com/repos/acme/playbooks/contents"
    api = {
        f"{base}/skills/pricing-review?ref=main": [
            {"type": "file", "name": "SKILL.md", "download_url": "https://raw/skill"},
            {"type": "dir", "name": "references"},
        ],
        f"{base}/skills/pricing-review/references?ref=main": [
            {"type": "file", "name": "matrix.csv", "download_url": "https://raw/matrix"},
        ],
    }
    downloads = {
        "https://raw/skill": IMPORTED.replace("Cold Email", "Pricing Review").encode(),
        "https://raw/matrix": b"tier,price\npro,20\n",
    }
    seen: list[str] = []

    def fake_json(target: str) -> Any:
        seen.append(target)
        if target not in api:
            raise skills_runtime.SkillError(f"{target} returned HTTP 404.")
        return api[target]

    def fake_bytes(target: str) -> bytes:
        seen.append(target)
        return downloads[target]

    monkeypatch.setattr(skills_runtime, "_http_json", fake_json)
    monkeypatch.setattr(skills_runtime, "_http_bytes", fake_bytes)

    response = client.post("/api/skills/import", json={"url": url})
    assert response.status_code == 200, response.text
    record = response.json()
    assert record["slug"] == "pricing-review"
    assert record["name"] == "Pricing Review"
    assert record["source"] == "import" and record["source_url"] == url
    assert sorted(skills_runtime.list_skill_files(record)) == ["SKILL.md", "references/matrix.csv"]
    assert "tier,price" in (Path(record["path"]) / "references" / "matrix.csv").read_text()
    assert seen[0].endswith("skills/pricing-review?ref=main")

    # A folder with no SKILL.md is a clear error, not a half-made skill.
    api[f"{base}/skills/pricing-review?ref=main"] = [
        {"type": "file", "name": "README.md", "download_url": "https://raw/matrix"}
    ]
    failed = client.post("/api/skills/import", json={"url": url})
    assert failed.status_code == 400
    assert "SKILL.md" in failed.json()["detail"]


def test_import_from_a_raw_url(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        skills_runtime,
        "_http_bytes",
        lambda target: IMPORTED.replace("Cold Email", "Raw Fetched").encode(),
    )
    record = client.post(
        "/api/skills/import",
        json={"url": "https://raw.githubusercontent.com/o/r/main/skills/raw-fetched/SKILL.md"},
    ).json()
    assert record["slug"] == "raw-fetched"
    assert record["source"] == "import"
    assert record["source_url"].endswith("SKILL.md")


# --------------------------------------------------------------------------- #
# Websocket + state
# --------------------------------------------------------------------------- #


def test_state_and_websocket_carry_the_skills(client: TestClient) -> None:
    state = client.get("/api/state").json()
    assert STARTERS <= _slugs(state["skills"])
    assert state["settings"]["skills_root"] == str(skills_runtime.skills_root())

    with client.websocket_connect("/ws") as socket:
        assert socket.receive_json()["type"] == "state_snapshot"
        client.post("/api/skills", json={"name": "Event Check", "description": "d", "body": "b"})
        types = []
        for _ in range(4):
            event = socket.receive_json()
            types.append(event["type"])
            if event["type"] == "skills_changed":
                assert "event-check" in _slugs(event["skills"])
                break
        assert "skills_changed" in types, types


def test_skill_json_columns_survive_junk(data_dir: Path) -> None:
    """A hand-edited ``skills_json`` must not break the agent payload."""
    from sqlalchemy import text

    agent = db.with_session(store.create_agent, name="Junky", role="Work")
    statement = text("UPDATE agents SET skills_json = 'not json' WHERE id = :id")
    db.with_session(lambda session: session.execute(statement, {"id": agent["id"]}))
    reloaded = db.with_session(store.get_agent, agent["id"])
    assert reloaded is not None and reloaded["skills"] == []


def test_skills_json_round_trips_through_the_store(data_dir: Path) -> None:
    from agentdesk.models import Agent

    skills_runtime.startup()
    agent = db.with_session(store.create_agent, name="Rounder", role="Work")
    updated = db.with_session(
        store.set_agent_skills, agent["id"], ["Code Review", "code-review", "web-research"]
    )
    assert updated is not None
    assert updated["skills"] == ["code-review", "web-research"]  # names resolved, duplicates dropped
    stored = db.with_session(lambda session: session.get(Agent, agent["id"]).skills_json)
    assert json.loads(stored) == ["code-review", "web-research"]
    assert db.with_session(store.set_agent_skills, 99999, []) is None
