"""Checkpoints and rollback (SPEC-v3.7 §29) against real git — no network.

Everything here runs the actual engine: a bare history repository per project under
``<data_dir>/history``, real ``git add``/``commit-tree``/``read-tree``, and a real clone
(from a local bare repo) for the ``repo/`` half. A task that changes the workspace is a
real task too — the mock provider's ``write file `path` `content``` script makes the agent
call ``write_file`` — so the ``before``/``after`` hooks are exercised where they live.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from agentdesk import config, db, store
from agentdesk.runtime import agent_runner, checkpoints, tools
from agentdesk.runtime.inbox import orchestrator

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="checkpoints need git")


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture()
def project(data_dir: Path) -> dict[str, Any]:
    """A project with a workspace holding one file and one excluded folder."""
    db.with_session(store.ensure_core_agents)
    row = db.with_session(store.create_project, "Newsletter Bot", "Ship issue #12", "active")
    workspace = Path(row["workspace_path"])
    (workspace / "notes.md").write_text("issue 12 draft\n", encoding="utf-8")
    (workspace / "node_modules").mkdir()
    (workspace / "node_modules" / "left-pad.js").write_text("module.exports = 1\n", encoding="utf-8")
    return row


@pytest.fixture()
def writer(project: dict[str, Any]) -> dict[str, Any]:
    """An agent whose only move is to write ``draft.md`` in the workspace."""
    config.update_settings({"approval_mode": "off"})
    return db.with_session(
        store.create_agent,
        name="Scribe",
        project_id=project["id"],
        system_prompt="You are Scribe. Do the work by write file `draft.md` `hello from the agent`.",
    )


@pytest.fixture()
async def app_client(data_dir: Path):
    from agentdesk.app import create_app

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        try:
            yield client
        finally:
            await orchestrator.shutdown()


def _git(*args: str, cwd: Path) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=Seed", "-c", "user.email=seed@example.com", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


@pytest.fixture()
def cloned(project: dict[str, Any], data_dir: Path) -> Path:
    """The project's ``repo/`` clone of a local bare repository, with one commit."""
    bare = data_dir / "remotes" / "widget.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    _git("init", "--bare", "-b", "main", str(bare), cwd=data_dir)
    seed = data_dir / "seed"
    seed.mkdir()
    _git("init", "-b", "main", cwd=seed)
    (seed / "app.py").write_text("print('one')\n", encoding="utf-8")
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "initial", cwd=seed)
    _git("remote", "add", "origin", str(bare), cwd=seed)
    _git("push", "-u", "origin", "main", cwd=seed)

    clone = Path(project["workspace_path"]) / "repo"
    _git("clone", str(bare), str(clone), cwd=data_dir)
    db.with_session(
        store.set_project_repo, project["id"], repo_url=str(bare), repo_path=str(clone), repo_branch="main"
    )
    return clone


async def _run_task(agent: dict[str, Any], title: str = "Draft the issue") -> dict[str, Any]:
    """Run one task to completion through the real runner (hooks included)."""
    task = db.with_session(store.create_task, agent["id"], title, "Write the draft.", agent["project_id"])
    await agent_runner.execute_task(int(task["id"]), int(agent["id"]))
    return db.with_session(store.get_task, task["id"])


# --------------------------------------------------------------------------- #
# take: the hooks around a task
# --------------------------------------------------------------------------- #


async def test_a_task_is_bracketed_by_a_before_and_after_checkpoint(
    writer: dict[str, Any], project: dict[str, Any]
) -> None:
    workspace = Path(project["workspace_path"])
    task = await _run_task(writer)
    assert task["status"] == "done"
    assert (workspace / "draft.md").read_text() == "hello from the agent"

    rows = db.with_session(store.list_checkpoints, project["id"])
    assert [r["phase"] for r in rows] == ["after", "before"]  # newest first
    before, after = rows[1], rows[0]
    for row in rows:
        assert row["task_id"] == task["id"]
        assert row["agent_id"] == writer["id"]
        assert row["agent_name"] == "Scribe"
        assert row["task_title"] == "Draft the issue"
        assert row["label"] == "Draft the issue"
        assert len(row["commit_sha"]) == 40
    # The `before` snapshot has notes.md but not the file the task went on to write; the
    # `after` one has both, and says so.
    assert after["commit_sha"] != before["commit_sha"]
    assert after["files_changed"] == 1
    assert after["summary"] == "+1 −0 ~0 file"

    both = db.with_session(store.task_checkpoints, task["id"])
    assert both["before"]["id"] == before["id"] and both["after"]["id"] == after["id"]

    # The history is a bare repo of its own; the workspace never gets a .git.
    assert (checkpoints.history_dir(project["id"]) / "HEAD").is_file()
    assert not (workspace / ".git").exists()
    # …and the excluded folder is not in it.
    files = await _tracked(project, after["commit_sha"])
    assert "notes.md" in files and "draft.md" in files
    assert not [f for f in files if f.startswith("node_modules/")]


async def _tracked(project: dict[str, Any], sha: str) -> list[str]:
    # Straight into the engine's git runner: what the history holds is the assertion.
    ok, out, _err = await checkpoints._run(
        [f"--git-dir={checkpoints.history_dir(project['id'])}", "ls-tree", "-r", "--name-only", sha],
        cwd=Path(project["workspace_path"]),
        isolated=True,
    )
    assert ok
    return [line.strip() for line in out.splitlines() if line.strip()]


async def test_an_unchanged_workspace_reuses_the_previous_commit(project: dict[str, Any]) -> None:
    first = await checkpoints.take(project["id"], phase="manual", label="one")
    second = await checkpoints.take(project["id"], phase="manual", label="two")
    assert first is not None and second is not None
    assert second["commit_sha"] == first["commit_sha"], "an identical tree must not make a new commit"
    assert second["files_changed"] == 0 and second["summary"] == "no changes"
    # The row is still written: "before/after this task" always has both ends.
    assert len(db.with_session(store.list_checkpoints, project["id"])) == 2

    (Path(project["workspace_path"]) / "notes.md").write_text("changed\n", encoding="utf-8")
    third = await checkpoints.take(project["id"], phase="manual", label="three")
    assert third is not None and third["commit_sha"] != first["commit_sha"]
    assert third["summary"] == "+0 −0 ~1 file"


async def test_a_task_without_a_project_is_skipped(data_dir: Path) -> None:
    db.with_session(store.ensure_core_agents)
    admin = db.with_session(store.get_agent_by_kind, "administrator")
    task = db.with_session(store.create_task, admin["id"], "Think", "Think about it.", None)
    assert await checkpoints.take_for_task(task, admin, "before") is None
    assert db.with_session(store.list_checkpoints, 0) == []


async def test_an_oversized_file_is_left_out_of_the_history(project: dict[str, Any], monkeypatch) -> None:
    monkeypatch.setattr(checkpoints, "MAX_FILE_BYTES", 1024)
    workspace = Path(project["workspace_path"])
    (workspace / "huge.bin").write_bytes(b"x" * 4096)
    row = await checkpoints.take(project["id"], phase="manual", label="with a big file")
    assert row is not None
    assert "huge.bin" not in await _tracked(project, row["commit_sha"])
    exclude = (checkpoints.history_dir(project["id"]) / "info" / "exclude").read_text()
    assert "/huge.bin" in exclude
    # And it is still on disk, untouched.
    assert (workspace / "huge.bin").stat().st_size == 4096


# --------------------------------------------------------------------------- #
# diff
# --------------------------------------------------------------------------- #


async def test_diff_lists_what_changed_since_the_checkpoint(project: dict[str, Any]) -> None:
    workspace = Path(project["workspace_path"])
    (workspace / "gone.md").write_text("delete me\n", encoding="utf-8")
    base = await checkpoints.take(project["id"], phase="manual", label="base")
    assert base is not None

    (workspace / "draft.md").write_text("two\nlines\n", encoding="utf-8")
    (workspace / "notes.md").write_text("issue 12 draft\nplus one\n", encoding="utf-8")
    (workspace / "gone.md").unlink()
    (workspace / "node_modules" / "another.js").write_text("ignored\n", encoding="utf-8")

    payload = await checkpoints.diff(project["id"], base["id"])
    # The row rides along, so the diff panel can title itself from one request.
    assert payload["checkpoint"]["id"] == base["id"]
    by_path = {f["path"]: f for f in payload["files"]}
    assert set(by_path) == {"draft.md", "notes.md", "gone.md"}, "excluded paths never show up"
    assert by_path["draft.md"]["status"] == "A" and by_path["draft.md"]["additions"] == 2
    assert by_path["notes.md"]["status"] == "M" and by_path["notes.md"]["additions"] == 1
    assert by_path["gone.md"]["status"] == "D" and by_path["gone.md"]["deletions"] == 1
    assert payload["repo"] is None  # this project has no clone
    assert payload["external"] == []


async def test_diff_reports_the_repo_clone(project: dict[str, Any], cloned: Path) -> None:
    base = await checkpoints.take(project["id"], phase="manual", label="with a clone")
    assert base is not None
    assert len(base["repo_head"]) == 40
    assert base["repo_branch"] == "main"
    assert base["repo_stash"] is None  # the clone was clean

    (cloned / "app.py").write_text("print('two')\n", encoding="utf-8")
    _git("add", "-A", cwd=cloned)
    _git("commit", "-m", "second", cwd=cloned)
    (cloned / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")

    payload = await checkpoints.diff(project["id"], base["id"])
    assert payload["repo"]["ahead_of_checkpoint"] == 1
    assert payload["repo"]["dirty"] is True
    assert payload["repo"]["head"] != base["repo_head"]
    # `repo/` is excluded from the workspace history, so none of it is in `files`.
    assert not [f for f in payload["files"] if f["path"].startswith("repo/")]


async def test_diff_and_rollback_404_on_an_unknown_checkpoint(project: dict[str, Any]) -> None:
    with pytest.raises(checkpoints.CheckpointError, match="no checkpoint 4242"):
        await checkpoints.diff(project["id"], 4242)
    with pytest.raises(checkpoints.CheckpointError, match="no checkpoint 4242"):
        await checkpoints.rollback(project["id"], 4242)

    other = db.with_session(store.create_project, "Other", "", "active")
    mine = await checkpoints.take(project["id"], phase="manual", label="mine")
    assert mine is not None
    with pytest.raises(checkpoints.CheckpointError, match="belongs to project"):
        await checkpoints.diff(other["id"], mine["id"])


# --------------------------------------------------------------------------- #
# rollback
# --------------------------------------------------------------------------- #


async def test_rollback_restores_the_workspace_and_leaves_excluded_folders_alone(
    writer: dict[str, Any], project: dict[str, Any]
) -> None:
    workspace = Path(project["workspace_path"])
    task = await _run_task(writer)
    before = db.with_session(store.task_checkpoints, task["id"])["before"]
    assert before is not None

    # More changes after the task: an edit, a new file, a deletion, and dependency bulk.
    (workspace / "notes.md").write_text("hand-edited\n", encoding="utf-8")
    (workspace / "extra.md").write_text("added later\n", encoding="utf-8")
    (workspace / "node_modules" / "new-dep.js").write_text("keep me\n", encoding="utf-8")

    outcome = await checkpoints.rollback(project["id"], before["id"])
    assert outcome["ok"] is True
    assert outcome["restored"]["files_restored"] == 1  # notes.md put back
    assert outcome["restored"]["files_removed"] == 2  # draft.md and extra.md
    assert outcome["repo"] is None
    assert outcome["external_not_undone"] == []

    assert (workspace / "notes.md").read_text() == "issue 12 draft\n"
    assert not (workspace / "draft.md").exists(), "the file the agent wrote is gone"
    assert not (workspace / "extra.md").exists()
    # Excluded paths are never touched — `git clean` does not remove ignored files.
    assert (workspace / "node_modules" / "left-pad.js").is_file()
    assert (workspace / "node_modules" / "new-dep.js").read_text() == "keep me\n"

    # §29: the rollback itself can be undone.
    rows = db.with_session(store.list_checkpoints, project["id"])
    assert rows[0]["phase"] == "pre-rollback"
    assert rows[0]["id"] == outcome["checkpoint"]["id"]
    assert "Draft the issue" in rows[0]["label"]

    undo = await checkpoints.rollback(project["id"], rows[0]["id"])
    assert undo["ok"] is True
    assert (workspace / "draft.md").read_text() == "hello from the agent"
    assert (workspace / "extra.md").is_file()


async def test_rollback_restores_a_dirty_repo_clone_through_the_stash(
    project: dict[str, Any], cloned: Path
) -> None:
    (cloned / "app.py").write_text("print('work in progress')\n", encoding="utf-8")
    (cloned / "scratch.txt").write_text("untracked but tracked by the stash\n", encoding="utf-8")
    _git("add", "scratch.txt", cwd=cloned)  # staged, so `stash create` captures it
    base = await checkpoints.take(project["id"], phase="manual", label="dirty clone")
    assert base is not None and base["repo_stash"] is not None
    head = base["repo_head"]

    # The agents then commit, and change the file again.
    _git("add", "-A", cwd=cloned)
    _git("commit", "-m", "committed the work", cwd=cloned)
    (cloned / "app.py").write_text("print('even further')\n", encoding="utf-8")

    outcome = await checkpoints.rollback(project["id"], base["id"])
    assert outcome["repo"]["restored"] is True
    assert outcome["repo"]["head"] == head
    assert outcome["repo"]["stash_applied"] is True
    assert outcome["repo"]["branch"] == "main"
    assert _git("rev-parse", "HEAD", cwd=cloned).strip() == head
    assert (cloned / "app.py").read_text() == "print('work in progress')\n"
    assert (cloned / "scratch.txt").is_file()


async def test_rollback_says_so_when_the_checkpoint_predates_the_clone(
    project: dict[str, Any], cloned: Path
) -> None:
    row = db.with_session(
        store.create_checkpoint,
        project_id=project["id"],
        commit_sha=(await checkpoints.take(project["id"], phase="manual", label="x"))["commit_sha"],
        phase="manual",
        label="before the clone existed",
    )
    outcome = await checkpoints.rollback(project["id"], row["id"])
    assert outcome["repo"]["restored"] is False
    assert "left as it is" in outcome["repo"]["note"]
    assert (cloned / "app.py").is_file()


async def test_rollback_refuses_while_an_agent_is_running_unless_told_to_cancel(
    project: dict[str, Any], data_dir: Path
) -> None:
    agent = db.with_session(
        store.create_agent,
        name="Sleepy",
        project_id=project["id"],
        system_prompt="You are Sleepy. Do the work by run shell `sleep 30`, then report.",
    )
    config.update_settings({"approval_mode": "off"})
    base = await checkpoints.take(project["id"], phase="manual", label="before the long task")
    assert base is not None

    task = await agent_runner.start_task(agent["id"], "Long one", "Sleep.", project["id"])
    running = await _wait_for(
        lambda: _task_is(task["id"], "running"), message="the long task never started"
    )
    assert running["status"] == "running"

    with pytest.raises(checkpoints.ProjectBusy) as refused:
        await checkpoints.rollback(project["id"], base["id"])
    assert "Long one" in str(refused.value)
    assert [t["id"] for t in refused.value.tasks] == [task["id"]]

    outcome = await checkpoints.rollback(project["id"], base["id"], cancel_running=True)
    assert outcome["ok"] is True
    assert db.with_session(store.get_task, task["id"])["status"] == "cancelled"
    await orchestrator.shutdown()


async def _task_is(task_id: int, status: str) -> dict[str, Any] | None:
    task = await db.run_db(store.get_task, task_id)
    return task if task and task["status"] == status else None


async def _wait_for(predicate: Any, timeout: float = 5.0, message: str = "condition") -> Any:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        outcome = await predicate()
        if outcome:
            return outcome
        await asyncio.sleep(0.02)
    raise AssertionError(f"{message} within {timeout}s")


# --------------------------------------------------------------------------- #
# External actions
# --------------------------------------------------------------------------- #


async def test_external_actions_are_listed_and_never_claimed_as_undone(
    project: dict[str, Any], writer: dict[str, Any]
) -> None:
    base = await checkpoints.take(project["id"], phase="manual", label="base")
    assert base is not None

    def call(tool: str, arguments: dict[str, Any]) -> None:
        db.with_session(
            store.add_trace,
            agent_id=writer["id"],
            kind="tool_call",
            content=tool,
            project_id=project["id"],
            task_id=None,
            meta={"tool": tool, "arguments": arguments},
        )

    call("git", {"action": "push"})
    call("git", {"action": "status"})  # reading is not an external action
    call("github", {"action": "merge_pr", "number": 7})
    call("github", {"action": "list_prs"})
    call("message_user", {"text": "shipped", "channel": "telegram"})
    call("message_user", {"text": "shipped", "channel": "chat"})  # in-app only
    call("operate_agentdesk", {"action": "send_message", "params": {"text": "hi", "channel": "slack"}})
    call("write_file", {"path": "notes.md"})  # undoable, so not listed

    payload = await checkpoints.diff(project["id"], base["id"])
    assert [(e["tool"], e["action"]) for e in payload["external"]] == [
        ("git", "push"),
        ("github", "merge_pr"),
        ("message_user", "telegram"),
        ("operate_agentdesk", "send_message"),
    ]
    assert all(e["summary"] and e["trace_id"] and e["created_at"] for e in payload["external"])

    outcome = await checkpoints.rollback(project["id"], base["id"])
    assert [e["tool"] for e in outcome["external_not_undone"]] == [
        "git",
        "github",
        "message_user",
        "operate_agentdesk",
    ]


def test_message_user_without_a_channel_follows_the_preferred_one(data_dir: Path) -> None:
    trace = {"id": 1, "content": "message_user", "created_at": "2026-01-01T00:00:00", "meta": {
        "tool": "message_user", "arguments": {"text": "hi"}}}
    config.update_settings({"preferred_channel": "chat"})
    assert checkpoints.external_action(trace) is None
    config.update_settings({"preferred_channel": "telegram"})
    entry = checkpoints.external_action(trace)
    assert entry is not None and entry["action"] == "telegram"


# --------------------------------------------------------------------------- #
# The API
# --------------------------------------------------------------------------- #


async def test_the_checkpoint_endpoints(app_client: httpx.AsyncClient, data_dir: Path) -> None:
    db.with_session(store.ensure_core_agents)
    project = db.with_session(store.create_project, "Api", "Through HTTP", "active")
    workspace = Path(project["workspace_path"])
    (workspace / "one.md").write_text("first\n", encoding="utf-8")

    taken = await app_client.post(f"/api/projects/{project['id']}/checkpoints", json={"label": "By hand"})
    assert taken.status_code == 200, taken.text
    row = taken.json()
    assert row["phase"] == "manual" and row["label"] == "By hand"

    (workspace / "one.md").write_text("first\nsecond\n", encoding="utf-8")
    (workspace / "two.md").write_text("new\n", encoding="utf-8")

    listing = (await app_client.get(f"/api/projects/{project['id']}/checkpoints")).json()
    assert [r["id"] for r in listing] == [row["id"]]
    assert "agent_name" in listing[0] and "task_title" in listing[0]

    diff = (await app_client.get(f"/api/checkpoints/{row['id']}/diff")).json()
    assert sorted(f["path"] for f in diff["files"]) == ["one.md", "two.md"]
    assert diff["checkpoint"]["id"] == row["id"] and diff["repo"] is None

    rolled = await app_client.post(f"/api/checkpoints/{row['id']}/rollback", json={})
    assert rolled.status_code == 200, rolled.text
    body = rolled.json()
    assert body["ok"] is True
    assert body["restored"] == {"files_restored": 1, "files_removed": 1}
    assert body["checkpoint"]["phase"] == "pre-rollback"
    assert (workspace / "one.md").read_text() == "first\n"
    assert not (workspace / "two.md").exists()

    # 404s: unknown project, checkpoint, task and message.
    assert (await app_client.get("/api/projects/999999/checkpoints")).status_code == 404
    assert (await app_client.post("/api/projects/999999/checkpoints", json={})).status_code == 404
    assert (await app_client.get("/api/checkpoints/999999/diff")).status_code == 404
    assert (await app_client.post("/api/checkpoints/999999/rollback", json={})).status_code == 404
    assert (await app_client.get("/api/tasks/999999/checkpoints")).status_code == 404
    assert (await app_client.get("/api/messages/999999/rollback-points")).status_code == 404


async def test_the_task_and_message_rollback_points(
    app_client: httpx.AsyncClient, project: dict[str, Any], writer: dict[str, Any]
) -> None:
    asked = db.with_session(
        store.add_message, content="Draft issue 12 please", role="user", channel="chat"
    )
    # A checkpoint from before the user asked must never be offered as a rollback point.
    earlier = await checkpoints.take(project["id"], phase="before", label="last week")
    assert earlier is not None
    await asyncio.sleep(0.01)  # the rows are ordered by timestamp, so keep them apart
    later = db.with_session(store.add_message, content="and again", role="user", channel="chat")

    task = await _run_task(writer)
    both = (await app_client.get(f"/api/tasks/{task['id']}/checkpoints")).json()
    assert both["before"]["phase"] == "before" and both["after"]["phase"] == "after"
    assert both["before"]["task_id"] == task["id"]

    points = (await app_client.get(f"/api/messages/{later['id']}/rollback-points")).json()
    assert [p["project_id"] for p in points] == [project["id"]]
    assert points[0]["project_name"] == "Newsletter Bot"
    assert points[0]["checkpoint"]["id"] == both["before"]["id"], "the earliest `before` after the message"

    # The older message sees the older checkpoint instead.
    first = (await app_client.get(f"/api/messages/{asked['id']}/rollback-points")).json()
    assert first[0]["checkpoint"]["id"] == earlier["id"]

    # A project with no history at all is simply not listed.
    db.with_session(store.create_project, "Untouched", "", "active")
    assert len((await app_client.get(f"/api/messages/{later['id']}/rollback-points")).json()) == 1


async def test_the_api_refuses_while_a_task_runs_unless_cancel_running(
    app_client: httpx.AsyncClient, project: dict[str, Any]
) -> None:
    config.update_settings({"approval_mode": "off"})
    agent = db.with_session(
        store.create_agent,
        name="Sleepy",
        project_id=project["id"],
        system_prompt="You are Sleepy. Do the work by run shell `sleep 30`, then report.",
    )
    base = await checkpoints.take(project["id"], phase="manual", label="base")
    assert base is not None
    task = await agent_runner.start_task(agent["id"], "Long one", "Sleep.", project["id"])
    await _wait_for(lambda: _task_is(task["id"], "running"), message="the long task never started")

    busy = await app_client.post(f"/api/checkpoints/{base['id']}/rollback", json={})
    assert busy.status_code == 409
    assert "Long one" in busy.json()["detail"]

    ok = await app_client.post(
        f"/api/checkpoints/{base['id']}/rollback", json={"cancel_running": True}
    )
    assert ok.status_code == 200
    assert db.with_session(store.get_task, task["id"])["status"] == "cancelled"


async def test_without_git_the_hooks_skip_and_the_api_says_503(
    app_client: httpx.AsyncClient, project: dict[str, Any], writer: dict[str, Any], monkeypatch
) -> None:
    row = await checkpoints.take(project["id"], phase="manual", label="while git worked")
    assert row is not None

    monkeypatch.setattr(checkpoints.shutil, "which", lambda _name: None)
    monkeypatch.setattr(checkpoints, "_git_warned", False)
    assert checkpoints.git_available() is False

    # The task still runs; it simply gets no checkpoints.
    task = await _run_task(writer, "Runs without history")
    assert task["status"] == "done"
    assert [r["label"] for r in db.with_session(store.list_checkpoints, project["id"])] == [
        "while git worked"
    ]

    for response in (
        await app_client.get(f"/api/checkpoints/{row['id']}/diff"),
        await app_client.post(f"/api/checkpoints/{row['id']}/rollback", json={}),
        await app_client.post(f"/api/projects/{project['id']}/checkpoints", json={}),
    ):
        assert response.status_code == 503
        assert "git" in response.json()["detail"]

    # Reading the rows never needs git.
    assert (await app_client.get(f"/api/projects/{project['id']}/checkpoints")).status_code == 200


# --------------------------------------------------------------------------- #
# Websocket events, deletion and operate_agentdesk
# --------------------------------------------------------------------------- #


async def test_taking_and_rolling_back_publish_events(project: dict[str, Any]) -> None:
    from agentdesk.events import bus

    bus.bind_loop(asyncio.get_running_loop())  # an earlier test may have left another loop
    queue = bus.subscribe()
    try:
        row = await checkpoints.take(project["id"], phase="manual", label="watch me")
        (Path(project["workspace_path"]) / "after.md").write_text("x\n", encoding="utf-8")
        await checkpoints.rollback(project["id"], row["id"])
    finally:
        bus.unsubscribe(queue)

    events: list[dict[str, Any]] = []
    while not queue.empty():
        events.append(queue.get_nowait())
    kinds = [e["type"] for e in events]
    assert kinds.count("checkpoint") == 2  # the manual one and the pre-rollback one
    assert "project" in kinds
    first = next(e for e in events if e["type"] == "checkpoint")
    assert first["checkpoint"]["label"] == "watch me"
    assert any(e["type"] == "notify" and "Rolled back" in e["title"] for e in events)


async def test_deleting_the_project_forgets_its_history(
    app_client: httpx.AsyncClient, project: dict[str, Any]
) -> None:
    await checkpoints.take(project["id"], phase="manual", label="doomed")
    history = checkpoints.history_dir(project["id"])
    assert history.is_dir()

    assert (await app_client.delete(f"/api/projects/{project['id']}")).status_code == 200
    assert db.with_session(store.list_checkpoints, project["id"]) == []
    assert not history.exists()


async def test_operate_can_list_checkpoints_and_roll_back(
    project: dict[str, Any], writer: dict[str, Any]
) -> None:
    from agentdesk.runtime import approvals, operate

    config.update_settings({"approval_mode": "off"})
    admin = db.with_session(store.get_agent_by_kind, "administrator")
    ctx = tools.ToolContext(agent=admin)

    async def call(action: str, **params: Any) -> dict[str, Any]:
        return json.loads(
            await tools.execute(ctx, "operate_agentdesk", {"action": action, "params": params})
        )

    assert {"list_checkpoints", "rollback"} <= set(operate.ACTIONS)
    # A rollback rewrites files, so it is destructive: in `risky` mode it waits for the user.
    assert operate.is_destructive("rollback") is True
    assert "rollback" in operate.DESTRUCTIVE_ACTIONS
    config.update_settings({"approval_mode": "risky"})
    assert approvals.reason_for("operate_agentdesk", {"action": "rollback"}) is not None
    config.update_settings({"approval_mode": "off"})

    await _run_task(writer)
    listed = await call("list_checkpoints", project_id=project["id"])
    assert [c["phase"] for c in listed["checkpoints"]] == ["after", "before"]
    assert listed["checkpoints"][0]["agent"] == "Scribe"

    before = listed["checkpoints"][1]
    outcome = await call("rollback", project_id=project["id"], checkpoint_id=before["id"])
    assert outcome["ok"] is True
    assert outcome["restored"]["files_removed"] == 1
    assert outcome["undo_checkpoint_id"]
    assert not (Path(project["workspace_path"]) / "draft.md").exists()

    missing = await call("rollback", project_id=project["id"], checkpoint_id=999999)
    assert missing["ok"] is False and "no checkpoint" in missing["error"]
