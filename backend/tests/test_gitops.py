"""Git operations (SPEC-v3 §25) against a real local repository — no network.

``git init --bare`` in a temp folder is a perfectly good remote: cloning from a file path
exercises the same code an https GitHub remote does, so clone/status/checkout/commit/push
and the dirty / ahead / behind arithmetic are all tested against real git rather than a
mock. The two things a local remote cannot exercise — the credential helper and the
timeout watchdog — are tested directly.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from agentdesk import config, db, store
from agentdesk.runtime import gitops

# --------------------------------------------------------------------------- #
# A real repository
# --------------------------------------------------------------------------- #


def _git(*args: str, cwd: Path) -> str:
    """Run git for test setup — identity passed inline so a bare CI box works."""
    result = subprocess.run(
        ["git", "-c", "user.name=Seed", "-c", "user.email=seed@example.com", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


@pytest.fixture()
def origin(data_dir: Path) -> Path:
    """A bare repository with one commit on ``main``, plus a seed clone that pushed it."""
    bare = data_dir / "remotes" / "widget.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    _git("init", "--bare", "-b", "main", str(bare), cwd=data_dir)
    seed = data_dir / "seed"
    seed.mkdir()
    _git("init", "-b", "main", cwd=seed)
    (seed / "README.md").write_text("# Widget\n\nA thing that widgets.\n" + "line\n" * 80)
    (seed / "src").mkdir()
    (seed / "src" / "main.py").write_text("print('hi')\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "initial", cwd=seed)
    _git("remote", "add", "origin", str(bare), cwd=seed)
    _git("push", "-u", "origin", "main", cwd=seed)
    return bare


@pytest.fixture()
def project(data_dir: Path, origin: Path) -> dict[str, Any]:
    """A project whose repository is the bare repo above (not cloned yet)."""
    created = db.with_session(store.create_project, "Widget", "Ship the widget")
    return db.with_session(store.set_project_repo, created["id"], repo_url=str(origin)) or created


@pytest.fixture()
async def clone(project: dict[str, Any]) -> Path:
    path = Path(project["repo_path"])
    await gitops.clone(project["repo_url"], path)
    return path


# --------------------------------------------------------------------------- #
# Clone
# --------------------------------------------------------------------------- #


async def test_clone_checks_out_the_repository_and_streams_progress(project: dict[str, Any]) -> None:
    path = Path(project["repo_path"])
    lines: list[str] = []
    result = await gitops.clone(project["repo_url"], path, on_line=lines.append)

    assert result["ok"] and result["already"] is False
    assert (path / "README.md").is_file()
    assert (path / "src" / "main.py").read_text() == "print('hi')\n"
    assert gitops.is_repo(path)
    assert lines, "git clone --progress should have produced at least one line"


async def test_a_second_clone_of_the_same_path_is_a_no_op(clone: Path, project: dict[str, Any]) -> None:
    again = await gitops.clone(project["repo_url"], clone)
    assert again["already"] is True


async def test_cloning_into_a_non_empty_folder_refuses(project: dict[str, Any]) -> None:
    path = Path(project["repo_path"])
    os.makedirs(path)
    (path / "notes.txt").write_text("mine")
    with pytest.raises(gitops.GitError, match="not empty"):
        await gitops.clone(project["repo_url"], path)


async def test_clone_reports_a_bad_remote_without_hanging(data_dir: Path) -> None:
    with pytest.raises(gitops.GitError, match="could not clone"):
        await gitops.clone(str(data_dir / "nowhere.git"), data_dir / "target")


# --------------------------------------------------------------------------- #
# Status: dirty / ahead / behind
# --------------------------------------------------------------------------- #


async def test_status_of_a_fresh_clone_is_clean(clone: Path) -> None:
    info = await gitops.status(clone)
    assert info["cloned"] is True
    assert info["branch"] == "main"
    assert (info["ahead"], info["behind"], info["dirty"], info["changes"]) == (0, 0, False, 0)
    assert info["last_commit"]["message"] == "initial"
    assert info["last_commit"]["sha"] and info["last_commit"]["date"]
    assert info["checked_at"]


async def test_status_of_a_path_that_is_not_a_repository(data_dir: Path) -> None:
    info = await gitops.status(data_dir / "not-a-repo")
    assert info["cloned"] is False and info["branch"] == "" and info["last_commit"] is None


async def test_editing_a_file_makes_the_status_dirty(clone: Path) -> None:
    (clone / "src" / "main.py").write_text("print('bye')\n")
    info = await gitops.status(clone)
    assert info["dirty"] is True and info["changes"] == 1


async def test_commit_makes_the_branch_ahead_and_push_clears_it(clone: Path) -> None:
    (clone / "src" / "main.py").write_text("print('bye')\n")
    staged = await gitops.add(clone, ["src/main.py"])
    assert staged["added"] == ["src/main.py"]
    assert (await gitops.diff(clone, staged=True))["empty"] is False

    committed = await gitops.commit(clone, "change the greeting")
    assert committed["committed"] is True
    assert committed["commit"]["message"] == "change the greeting"
    assert committed["status"]["ahead"] == 1
    assert committed["status"]["dirty"] is False

    pushed = await gitops.push(clone)
    assert pushed["pushed"] is True and pushed["branch"] == "main"
    assert pushed["status"]["ahead"] == 0


async def test_status_reports_behind_after_the_remote_moves_on(
    clone: Path, data_dir: Path
) -> None:
    seed = data_dir / "seed"
    (seed / "extra.txt").write_text("later\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "second", cwd=seed)
    _git("push", cwd=seed)

    await gitops.run_git(["fetch", "origin"], cwd=clone)
    assert (await gitops.status(clone))["behind"] == 1

    pulled = await gitops.pull(clone)
    assert pulled["status"]["behind"] == 0
    assert (clone / "extra.txt").is_file()


async def test_commit_with_nothing_staged_says_so(clone: Path) -> None:
    with pytest.raises(gitops.GitError, match="nothing to commit"):
        await gitops.commit(clone, "empty")


async def test_commit_needs_a_message(clone: Path) -> None:
    with pytest.raises(gitops.GitError, match="needs a message"):
        await gitops.commit(clone, "   ")


async def test_commit_uses_the_agentdesk_identity_when_the_repo_has_none(
    clone: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Point git at empty config files so the developer's own identity cannot leak in and
    # make this pass (or fail) for the wrong reason.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(data_dir / "empty.gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(data_dir / "empty.gitconfig"))
    config.update_settings({"github_username": "octocat"})
    assert gitops.author_identity() == ("GrokPot", "octocat@users.noreply.github.com")

    (clone / "new.txt").write_text("x\n")
    await gitops.add(clone, ["."])
    await gitops.commit(clone, "add a file")
    author = _git("log", "-1", "--pretty=%an <%ae>", cwd=clone).strip()
    assert author == "GrokPot <octocat@users.noreply.github.com>"


async def test_commit_leaves_a_configured_identity_alone(clone: Path) -> None:
    _git("config", "user.name", "Dev", cwd=clone)
    _git("config", "user.email", "dev@example.com", cwd=clone)
    assert await gitops._identity_args(clone) == []
    (clone / "theirs.txt").write_text("x\n")
    await gitops.add(clone, ["."])
    await gitops.commit(clone, "their commit")
    assert _git("log", "-1", "--pretty=%an <%ae>", cwd=clone).strip() == "Dev <dev@example.com>"


# --------------------------------------------------------------------------- #
# Branches, diff, log
# --------------------------------------------------------------------------- #


async def test_checkout_creates_and_switches_branches(clone: Path) -> None:
    created = await gitops.checkout(clone, "feature/cache", create=True)
    assert created["branch"] == "feature/cache" and created["created"] is True
    assert (await gitops.status(clone))["branch"] == "feature/cache"

    listing = await gitops.branches(clone)
    assert listing["current"] == "feature/cache"
    assert {"main", "feature/cache"} <= set(listing["local"])
    assert listing["remote"] == ["origin/main"]

    back = await gitops.checkout(clone, "main")
    assert back["branch"] == "main" and back["created"] is False


async def test_checkout_create_falls_back_to_switching_when_it_exists(clone: Path) -> None:
    await gitops.checkout(clone, "feature/x", create=True)
    await gitops.checkout(clone, "main")
    again = await gitops.checkout(clone, "feature/x", create=True)
    assert again["branch"] == "feature/x"


async def test_checkout_rejects_a_missing_or_option_like_branch(clone: Path) -> None:
    with pytest.raises(gitops.GitError, match="needs a branch"):
        await gitops.checkout(clone, "")
    with pytest.raises(gitops.GitError, match="not a branch name"):
        await gitops.checkout(clone, "--orphan")


async def test_diff_is_truncated_and_can_be_scoped(clone: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (clone / "src" / "main.py").write_text("print('bye')\n")
    (clone / "README.md").write_text("# Widget\n\nrewritten\n")

    scoped = await gitops.diff(clone, target="src/main.py")
    assert "src/main.py" in scoped["diff"] and "README.md" not in scoped["diff"]
    assert scoped["truncated"] is False

    monkeypatch.setattr(gitops, "MAX_DIFF_CHARS", 40)
    clipped = await gitops.diff(clone)
    assert clipped["truncated"] is True and clipped["diff"].endswith("[… diff truncated]")


async def test_log_returns_commits_newest_first(clone: Path) -> None:
    (clone / "a.txt").write_text("a\n")
    await gitops.add(clone, ["."])
    await gitops.commit(clone, "add a")
    entries = await gitops.log(clone, 5)
    assert [entry["message"] for entry in entries] == ["add a", "initial"]
    assert entries[0]["short"] and entries[0]["author"]
    assert len(await gitops.log(clone, 1)) == 1


async def test_pull_refuses_to_merge_a_diverged_branch(clone: Path, data_dir: Path) -> None:
    seed = data_dir / "seed"
    (seed / "theirs.txt").write_text("theirs\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "theirs", cwd=seed)
    _git("push", cwd=seed)

    (clone / "mine.txt").write_text("mine\n")
    await gitops.add(clone, ["."])
    await gitops.commit(clone, "mine")
    with pytest.raises(gitops.GitError, match="fast-forward"):
        await gitops.pull(clone)


async def test_push_needs_a_branch(clone: Path) -> None:
    head = _git("rev-parse", "HEAD", cwd=clone).strip()
    _git("checkout", head, cwd=clone)
    with pytest.raises(gitops.GitError, match="no branch is checked out"):
        await gitops.push(clone)


async def test_add_needs_a_real_path(clone: Path) -> None:
    with pytest.raises(gitops.GitError, match="at least one path"):
        await gitops.add(clone, [])
    with pytest.raises(gitops.GitError, match="not a path"):
        await gitops.add(clone, ["--all"])


# --------------------------------------------------------------------------- #
# Force pushing is never possible (§25)
# --------------------------------------------------------------------------- #


async def test_no_git_command_may_carry_force(clone: Path) -> None:
    for forbidden in (["push", "--force"], ["push", "-f"], ["push", "--force-with-lease"]):
        with pytest.raises(gitops.GitError, match="never allowed"):
            await gitops.run_git(forbidden, cwd=clone)


def test_the_tool_refuses_force_anywhere_in_its_arguments() -> None:
    for args in (
        {"action": "push", "set_upstream": "--force"},
        {"action": "commit", "message": "--force-with-lease"},
        {"action": "push", "url": "+refs/heads/main"},
    ):
        with pytest.raises(gitops.GitError, match="never allowed"):
            gitops._guard_arguments(args)


# --------------------------------------------------------------------------- #
# The credential helper (§25)
# --------------------------------------------------------------------------- #


def test_the_askpass_helper_lives_in_the_data_dir_and_holds_no_secret(data_dir: Path) -> None:
    config.update_settings({"github_token": "ghp_" + "s" * 36, "github_username": "octocat"})
    path = gitops.ensure_askpass()

    assert path == data_dir / "bin" / "askpass.sh"
    assert path.parent.parent == data_dir
    assert path.stat().st_mode & 0o777 == 0o700
    body = path.read_text()
    assert "ghp_" not in body, "the token must never be written to disk by the helper"
    assert "AGENTDESK_GIT_TOKEN" in body


def test_the_askpass_helper_is_never_written_into_a_workspace(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard: a workspace is handed to agents, so no credential helper may live there."""
    monkeypatch.setattr(
        config.Settings, "resolved_workspace_root", lambda self: data_dir / "bin"
    )
    with pytest.raises(gitops.GitError, match="inside a workspace"):
        gitops.ensure_askpass()


def test_the_workspace_root_never_contains_the_helper(data_dir: Path) -> None:
    gitops.ensure_askpass()
    workspaces = config.get_settings().resolved_workspace_root()
    assert not list(workspaces.rglob("askpass.sh"))


def test_git_env_passes_the_token_by_environment_only(data_dir: Path) -> None:
    config.update_settings({"github_token": "ghp_" + "t" * 36, "github_username": "octocat"})
    env = gitops.git_env()
    assert env["AGENTDESK_GIT_TOKEN"] == "ghp_" + "t" * 36
    assert env["AGENTDESK_GIT_USERNAME"] == "octocat"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_ASKPASS"] == str(gitops.askpass_path())
    assert "SSH_ASKPASS" not in env


async def test_git_output_is_scrubbed_of_the_token(clone: Path) -> None:
    """A remote URL with the token in it must not come back out of ``status``."""
    token = "ghp_" + "z" * 36
    config.update_settings({"github_token": token})
    _git("remote", "set-url", "origin", f"https://octocat:{token}@example.invalid/o/n.git", cwd=clone)

    info = await gitops.status(clone)
    assert token not in info["remote"]
    assert "[redacted]" in info["remote"]

    failed = await gitops.run_git(["push"], cwd=clone)
    assert failed.ok is False
    assert token not in failed.stderr + failed.stdout + failed.error


# --------------------------------------------------------------------------- #
# The timeout watchdog (§25: 120 s for commands, its own budget for a clone)
# --------------------------------------------------------------------------- #


def test_a_command_that_never_finishes_is_killed(data_dir: Path) -> None:
    """The clone runner's watchdog, driven with a command that just sleeps."""
    started = time.monotonic()
    result = gitops._clone_blocking(
        ["sh", "-c", "echo starting; sleep 30"], data_dir, gitops.git_env(), 1.0, None
    )
    assert result.timed_out is True and result.ok is False
    assert time.monotonic() - started < 20, "the watchdog should have killed it after ~1s"


async def test_run_git_reports_a_failure_rather_than_raising(data_dir: Path) -> None:
    result = await gitops.run_git(["status"], cwd=data_dir)
    assert result.ok is False
    assert result.exit_code not in (0, None)
    assert "not a git repository" in result.error.lower()


# --------------------------------------------------------------------------- #
# The clone job: repo_progress events, cached status, notification (§25)
# --------------------------------------------------------------------------- #


async def test_the_clone_job_streams_progress_and_caches_the_status(
    project: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(
        gitops.bus, "publish", lambda kind, **fields: events.append({"type": kind, **fields})
    )
    notes: list[tuple[str, str]] = []

    async def fake_notify(title: str, body: str = "", level: str = "info", link: Any = None, **kw: Any) -> None:
        notes.append((title, level))

    from agentdesk.runtime import notify as notify_bus

    monkeypatch.setattr(notify_bus, "notify", fake_notify)

    result = await gitops.clone_project(project["id"])
    assert result["ok"] is True

    progress = [event for event in events if event["type"] == "repo_progress"]
    assert progress[0]["status"] == "cloning" and progress[0]["project_id"] == project["id"]
    assert progress[-1]["status"] == "done"
    assert all("line" in event for event in progress)

    stored = db.with_session(store.get_project_repo, project["id"])
    assert stored["status"]["cloned"] is True and stored["status"]["branch"] == "main"
    assert stored["branch"] == "main", "the job records the branch the clone landed on"
    assert notes and notes[-1][1] == "info"


async def test_the_clone_job_reports_an_error_without_raising(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = db.with_session(store.create_project, "Broken", "")
    db.with_session(store.set_project_repo, created["id"], repo_url=str(data_dir / "missing.git"))
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(
        gitops.bus, "publish", lambda kind, **fields: events.append({"type": kind, **fields})
    )

    result = await gitops.clone_project(created["id"])
    assert result["ok"] is False and result["error"]
    assert [event["status"] for event in events if event["type"] == "repo_progress"][-1] == "error"
    stored = db.with_session(store.get_project_repo, created["id"])
    assert stored["status"]["cloned"] is False and stored["status"]["error"]


async def test_the_clone_job_for_a_project_with_no_repo_is_an_error(data_dir: Path) -> None:
    created = db.with_session(store.create_project, "Bare", "")
    result = await gitops.clone_project(created["id"])
    assert result["ok"] is False and "no repository" in result["error"]


async def test_two_clone_requests_share_one_job(project: dict[str, Any]) -> None:
    first = gitops.start_clone_job(project["id"])
    second = gitops.start_clone_job(project["id"])
    assert first is second
    assert gitops.job_running(project["id"]) is True
    assert (await first)["ok"] is True
    assert gitops.job_running(project["id"]) is False


async def test_a_slow_clone_falls_back_to_the_background(
    project: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``clone_now_or_background`` returns ``pending`` rather than blocking the request."""
    import asyncio

    real = gitops.clone

    async def slow(*args: Any, **kwargs: Any) -> dict[str, Any]:
        await asyncio.sleep(0.5)
        return await real(*args, **kwargs)

    monkeypatch.setattr(gitops, "clone", slow)
    result = await gitops.clone_now_or_background(project["id"], wait=0.05)
    assert result["pending"] is True
    assert (await gitops._jobs[project["id"]])["ok"] is True


# --------------------------------------------------------------------------- #
# repo_summary — what the Administrator plans from (§25)
# --------------------------------------------------------------------------- #


def test_repo_summary_reads_the_tree_and_the_first_readme_lines(data_dir: Path) -> None:
    root = data_dir / "summary-repo"
    (root / ".git").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "README.md").write_text("\n".join(f"line {n}" for n in range(200)))
    (root / "pyproject.toml").write_text("[project]\n")

    summary = gitops.repo_summary(root)
    assert "src/" in summary["tree"] and "pyproject.toml" in summary["tree"]
    assert ".git" not in summary["tree"]
    assert summary["readme_path"] == "README.md"
    assert summary["readme"].count("\n") == gitops.README_LINES - 1
    assert "line 59" in summary["readme"] and "line 60" not in summary["readme"]


def test_repo_summary_of_a_missing_folder_is_empty(data_dir: Path) -> None:
    assert gitops.repo_summary(data_dir / "nope") == {"tree": [], "readme": "", "readme_path": ""}


# --------------------------------------------------------------------------- #
# The ``git`` tool
# --------------------------------------------------------------------------- #


def _ctx(project_id: int | None) -> Any:
    from agentdesk.runtime.tools import ToolContext

    return ToolContext(agent={"id": 1, "name": "Dev", "kind": "worker", "project_id": project_id})


async def test_the_tool_runs_status_add_commit_on_the_project_repo(clone: Path, project: dict[str, Any]) -> None:
    import json

    ctx = _ctx(project["id"])
    status = json.loads(await gitops.run(ctx, {"action": "status"}))
    assert status["ok"] is True and status["status"]["branch"] == "main"

    (clone / "tool.txt").write_text("from the tool\n")
    assert json.loads(await gitops.run(ctx, {"action": "add", "paths": ["."]}))["ok"] is True
    committed = json.loads(await gitops.run(ctx, {"action": "commit", "message": "via the tool"}))
    assert committed["commit"]["message"] == "via the tool"
    listing = json.loads(await gitops.run(ctx, {"action": "branches"}))
    assert listing["current"] == "main"
    pushed = json.loads(await gitops.run(ctx, {"action": "push"}))
    assert pushed["pushed"] is True


async def test_the_tool_caches_the_status_it_measures(clone: Path, project: dict[str, Any]) -> None:
    import json

    json.loads(await gitops.run(_ctx(project["id"]), {"action": "status"}))
    stored = db.with_session(store.get_project_repo, project["id"])
    assert stored["status"]["cloned"] is True


async def test_the_tool_tells_a_worker_to_ask_for_a_repo(data_dir: Path) -> None:
    created = db.with_session(store.create_project, "No repo", "")
    result = await gitops.run(_ctx(created["id"]), {"action": "status"})
    assert result.startswith("[error] git status:")
    assert "no GitHub repository linked" in result
    assert "Repo tab" in result


async def test_the_tool_tells_the_administrator_to_link_one_itself(data_dir: Path) -> None:
    from agentdesk.runtime.tools import ToolContext

    created = db.with_session(store.create_project, "No repo", "")
    ctx = ToolContext(agent={"id": 2, "name": "Admin", "kind": "administrator", "project_id": None})
    ctx.scratch["project_id"] = created["id"]
    result = await gitops.run(ctx, {"action": "status"})
    assert "operate_agentdesk" in result and "link_repo" in result


async def test_the_tool_rejects_an_unknown_action(project: dict[str, Any]) -> None:
    result = await gitops.run(_ctx(project["id"]), {"action": "rebase"})
    assert result.startswith("[error] git:") and "is not an action" in result


async def test_the_tool_says_the_repo_is_not_cloned_yet(project: dict[str, Any]) -> None:
    result = await gitops.run(_ctx(project["id"]), {"action": "status"})
    assert "not cloned yet" in result


async def test_the_tool_can_clone_the_projects_repo(
    project: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    events: list[dict[str, Any]] = []
    monkeypatch.setattr(
        gitops.bus, "publish", lambda kind, **fields: events.append({"type": kind, **fields})
    )
    payload = json.loads(await gitops.run(_ctx(project["id"]), {"action": "clone"}))
    assert payload["ok"] is True and payload["status"]["branch"] == "main"
    assert (Path(project["repo_path"]) / "README.md").is_file()

    progress = [event for event in events if event["type"] == "repo_progress"]
    assert [progress[0]["status"], progress[-1]["status"]] == ["cloning", "done"]


async def test_a_failed_clone_from_the_tool_reports_progress_and_an_error(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = db.with_session(store.create_project, "Broken", "")
    db.with_session(store.set_project_repo, created["id"], repo_url=str(data_dir / "missing.git"))
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(
        gitops.bus, "publish", lambda kind, **fields: events.append({"type": kind, **fields})
    )
    result = await gitops.run(_ctx(created["id"]), {"action": "clone"})
    assert result.startswith("[error] git clone:")
    assert [e["status"] for e in events if e["type"] == "repo_progress"][-1] == "error"


async def test_the_git_tool_is_registered_for_workers_and_the_administrator() -> None:
    from agentdesk.runtime import toolkit

    entry = toolkit.entry("git")
    assert entry is not None
    assert entry.group == "github"
    assert entry.kinds == ("worker", "lead", "administrator")
    assert entry.safe is False, "push must be able to reach the approval gate"
