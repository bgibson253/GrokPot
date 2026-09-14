"""Project export and the data-directory backup (SPEC-v3 §9)."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentdesk import config, db, store

CANARY = "sk-ant-super-secret-key"


@pytest.fixture()
def exported(client: TestClient) -> dict[str, Any]:
    config.update_settings({"anthropic_api_key": CANARY})
    project = db.with_session(store.create_project, "Kingfisher", "Count the birds", "active")
    agent = db.with_session(
        store.create_agent,
        name="Ornithologist",
        role="Counts kingfishers",
        project_id=project["id"],
        recommended_tier="standard",
        skills=[],
    )
    db.with_session(
        store.create_plan,
        project["id"],
        "# Kingfisher — Plan v1\n\n## Summary\nWatch the river.\n",
        {"summary": "Watch the river."},
    )
    task = db.with_session(store.create_task, agent["id"], "Survey the weir", "Count them", project["id"])
    db.with_session(store.update_task, task["id"], "done", "Eleven birds.", True)
    for kind, content, meta in (
        ("user", "Count the kingfishers at the weir.", {}),
        ("tool_call", "run_shell", {"tool": "run_shell", "arguments": {"command": "ls"}}),
        ("tool_result", "a\nb\nc", {"tool": "run_shell"}),
        ("final", "I counted eleven kingfishers.", {}),
    ):
        db.with_session(
            store.add_trace,
            agent_id=agent["id"],
            kind=kind,
            content=content,
            task_id=task["id"],
            project_id=project["id"],
            meta=meta,
        )
    db.with_session(
        store.add_usage,
        agent_id=agent["id"],
        project_id=project["id"],
        provider="mock",
        model="mock",
        input_tokens=100,
        output_tokens=10,
        cost_usd=1.25,
    )
    db.with_session(store.set_project_budget, project["id"], 10.0)
    db.with_session(
        store.upsert_memory, scope=f"project:{project['id']}", key="site", content="The weir is upstream."
    )
    return {"project": project, "agent": agent, "task": task}


def test_markdown_export_is_readable(client: TestClient, exported: dict[str, Any]) -> None:
    response = client.get(f"/api/projects/{exported['project']['id']}/export.md")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/markdown")
    text = response.text

    assert text.startswith("# Kingfisher")
    assert "| Status | active |" in text
    assert "Count the birds" in text
    assert "$1.25 of $10.00" in text
    assert "## Plan (v1)" in text
    assert "### Summary" in text, "the plan's own headings are pushed down a level"
    assert "Watch the river." in text
    assert "## Agents" in text and "| Ornithologist |" in text
    assert "## Tasks" in text and "| Survey the weir | done |" in text
    assert "## Project memory" in text and "The weir is upstream." in text
    assert "## Transcript — Ornithologist" in text
    assert "**Instructions.** Count the kingfishers at the weir." in text
    assert "`→ run_shell`" in text, "tool calls are one line each"
    assert "`← run_shell`" in text
    assert "I counted eleven kingfishers." in text


def test_the_export_carries_no_secrets(client: TestClient, exported: dict[str, Any]) -> None:
    for suffix in ("md", "json"):
        response = client.get(f"/api/projects/{exported['project']['id']}/export.{suffix}")
        assert CANARY not in response.text
        assert "api_key" not in response.text.lower()


def test_json_export_is_the_full_dump(client: TestClient, exported: dict[str, Any]) -> None:
    payload = client.get(f"/api/projects/{exported['project']['id']}/export.json").json()
    assert payload["project"]["name"] == "Kingfisher"
    assert payload["project"]["spend_month_usd"] == 1.25
    assert payload["plan"]["version"] == 1
    assert [a["name"] for a in payload["agents"]] == ["Ornithologist"]
    assert [t["title"] for t in payload["tasks"]] == ["Survey the weir"]
    assert payload["tasks_summary"]["done"] == 1
    assert payload["usage"]["total"]["cost_usd"] == 1.25
    assert payload["memories"][0]["content"] == "The weir is upstream."
    traces = payload["transcripts"][str(exported["agent"]["id"])]
    assert [t["kind"] for t in traces] == ["user", "tool_call", "tool_result", "final"]


def test_exporting_an_unknown_project_is_a_404(client: TestClient) -> None:
    assert client.get("/api/projects/9999/export.md").status_code == 404
    assert client.get("/api/projects/9999/export.json").status_code == 404


def test_an_empty_project_still_exports(client: TestClient) -> None:
    project = db.with_session(store.create_project, "Empty", "", "planning")
    text = client.get(f"/api/projects/{project['id']}/export.md").text
    assert "# Empty" in text
    assert "_No plan recorded._" in text
    assert "_No agents._" in text


# --------------------------------------------------------------------------- #
# Backup
# --------------------------------------------------------------------------- #


def test_the_backup_zip_holds_the_data_dir_without_the_workspaces(
    client: TestClient, data_dir: Path
) -> None:
    (data_dir / "workspaces").mkdir(parents=True, exist_ok=True)
    (data_dir / "workspaces" / "big.bin").write_bytes(b"0" * 1024)
    (data_dir / "skills").mkdir(parents=True, exist_ok=True)
    (data_dir / "skills" / "note.md").write_text("a skill file")

    response = client.get("/api/system/backup")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert "agentdesk-backup-" in response.headers["content-disposition"]

    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        names = set(archive.namelist())
    assert "settings.json" in names
    assert "agentdesk.db" in names
    assert "skills/note.md" in names
    assert not any(name.startswith("workspaces/") for name in names)


def test_the_backup_can_include_the_workspaces(client: TestClient, data_dir: Path) -> None:
    (data_dir / "workspaces" / "project-1").mkdir(parents=True, exist_ok=True)
    (data_dir / "workspaces" / "project-1" / "report.md").write_text("findings")

    response = client.get("/api/system/backup?workspaces=1")
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert "workspaces/project-1/report.md" in archive.namelist()
        assert archive.read("workspaces/project-1/report.md") == b"findings"
