"""Workspace checkpoints and rollback (v3.7 §29).

Every task is bracketed by a **checkpoint** of its project's workspace, so "undo what the
agents just did" is a real operation rather than an apology. The history of project *N*
is a git directory of its own at ``<data_dir>/history/project-<N>.git`` — bare, with its
own index file — driven against the live workspace as a work tree::

    git --git-dir=<hist> --work-tree=<workspace> -c core.excludesFile=<excludes> add -A

Three things follow from that shape:

* the workspace never gets a ``.git`` of its own, so the project's own ``repo/`` clone and
  anything the user does with it are untouched;
* ``core.excludesFile`` (plus ``<hist>/info/exclude`` for oversized files, rewritten on
  every take) keeps ``repo/``, dependency folders and anything over 25 MB out of the
  history — and out of the way of ``git clean -fd`` during a rollback, which never removes
  ignored files;
* nothing here is a working copy, so a checkpoint is ``write-tree`` + ``commit-tree`` +
  ``update-ref``: no merge, no checkout, no chance of a half-applied state.

The project's ``repo/`` clone is captured separately and by reference: its ``HEAD``, its
branch, and ``git stash create`` — a commit object that holds the dirty working tree
without touching the stash list or the index. A rollback puts the clone back with
``reset --hard`` + ``clean -fd`` + ``stash apply``.

Nothing in here raises into the task runner: :func:`take` logs and returns ``None`` when
git is missing, the project has no workspace, or git fails. :func:`diff` and
:func:`rollback` are user-facing, so they raise :class:`CheckpointError` (the router turns
it into 503/404/409) rather than failing quietly.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import config, db, store
from ..events import bus
from . import notify

log = logging.getLogger("agentdesk.checkpoints")

#: Everything the history never records. ``repo/`` is the project's own git clone (it has
#: its own history, captured by reference below); the rest is rebuildable bulk.
EXCLUDE_PATTERNS: tuple[str, ...] = (
    "repo/",
    "node_modules/",
    ".venv/",
    "venv/",
    "__pycache__/",
    "*.pyc",
    ".browser/",
    ".DS_Store",
)

#: A file bigger than this is not worth a git object; it is excluded per-run instead.
MAX_FILE_BYTES = 25 * 1024 * 1024

#: Every git call here is local, so a long timeout only ever hides a hang.
GIT_TIMEOUT = 60

#: How long ``rollback(cancel_running=True)`` waits for the running tasks to stop.
CANCEL_WAIT_SECONDS = 10.0

#: git's empty tree — the "before" side of the very first checkpoint's diff.
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

GIT_MISSING_MESSAGE = (
    "Checkpoints need git, which is not installed (or not on the PATH). "
    "Install git and restart GrokPot to get workspace history and rollback."
)

#: What a checkpoint commits as.
AUTHOR_NAME = "GrokPot"
AUTHOR_EMAIL = "agentdesk@users.noreply.github.com"

#: The external actions a rollback cannot undo (§29). ``tool -> what counts``.
EXTERNAL_GIT_ACTIONS: frozenset[str] = frozenset({"push"})
EXTERNAL_GITHUB_ACTIONS: frozenset[str] = frozenset(
    {"create_pr", "merge_pr", "create_issue", "comment_issue"}
)
#: v4.0 §32: what the ``vercel`` tool did on Vercel stays done after a rollback.
EXTERNAL_VERCEL_ACTIONS: dict[str, str] = {
    "deploy": "Deployed to Vercel.",
    "promote": "Promoted a deployment to production on Vercel.",
    "rollback": "Rolled production back on Vercel.",
    "env_set": "Set an environment variable on Vercel.",
    "add_domain": "Added a domain on Vercel.",
}
#: The same three, done by the Administrator through ``operate_agentdesk``.
EXTERNAL_OPERATE_VERCEL_ACTIONS: dict[str, str] = {
    "deploy": "Deployed to Vercel.",
    "promote": "Promoted a deployment to production on Vercel.",
    "rollback_deployment": "Rolled production back on Vercel.",
}
#: Channels that are "just the app", so a message on one is not an external action.
LOCAL_CHANNELS: frozenset[str] = frozenset({"chat", "voice", ""})

_git_warned = False

#: One lock per project, so two agents finishing at the same moment do not both drive
#: ``git add -A`` through the same index file (git would refuse the second one). Keyed by
#: the loop as well: every test — and every process run — has its own.
_locks: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}


def _lock(project_id: int) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    entry = _locks.get(int(project_id))
    if entry is None or entry[0] is not loop:
        entry = (loop, asyncio.Lock())
        _locks[int(project_id)] = entry
    return entry[1]


class CheckpointError(Exception):
    """A checkpoint operation the user asked for and that cannot be done."""


class ProjectBusy(CheckpointError):
    """A rollback was refused because the project is still working (409)."""

    def __init__(self, tasks: list[dict[str, Any]]) -> None:
        titles = ", ".join(str(t.get("title") or f"task {t['id']}") for t in tasks) or "a task"
        super().__init__(
            f"{titles} is still running. Cancel it first, or roll back with "
            '"cancel running tasks" ticked.'
        )
        self.tasks = tasks


class GitMissing(CheckpointError):
    """git is not installed, so there is no history to read or restore (503)."""

    def __init__(self) -> None:
        super().__init__(GIT_MISSING_MESSAGE)


# --------------------------------------------------------------------------- #
# Paths and git plumbing
# --------------------------------------------------------------------------- #


def history_root() -> Path:
    path = config.data_dir() / "history"
    path.mkdir(parents=True, exist_ok=True)
    return path


def history_dir(project_id: int) -> Path:
    return history_root() / f"project-{int(project_id)}.git"


def excludes_path() -> Path:
    """``<data_dir>/history/excludes`` — the shared ignore list, written if missing."""
    path = history_root() / "excludes"
    body = "\n".join(EXCLUDE_PATTERNS) + "\n"
    try:
        if not path.exists() or path.read_text(encoding="utf-8") != body:
            path.write_text(body, encoding="utf-8")
    except OSError as exc:  # pragma: no cover - unwritable data dir
        log.warning("could not write the checkpoint excludes file: %s", exc)
    return path


def git_available() -> bool:
    """Whether git is on the PATH. Warns once, then stays quiet (§29)."""
    global _git_warned
    if shutil.which("git"):
        return True
    if not _git_warned:
        _git_warned = True
        log.warning("%s", GIT_MISSING_MESSAGE)
    return False


def _env(index_file: Path | None = None, isolated: bool = False) -> dict[str, str]:
    """The environment a checkpoint git child gets.

    ``isolated`` is for the *history* repository: the user's global config has no business
    in it (an ``excludesFile``, a template dir or a hook there would change what a
    checkpoint contains). Calls against the project's own ``repo/`` clone keep the
    ambient environment, so the user's filters and settings still apply to their files.
    """
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_PAGER"] = "cat"
    env["LC_ALL"] = "C"
    env["GIT_AUTHOR_NAME"] = AUTHOR_NAME
    env["GIT_AUTHOR_EMAIL"] = AUTHOR_EMAIL
    env["GIT_COMMITTER_NAME"] = AUTHOR_NAME
    env["GIT_COMMITTER_EMAIL"] = AUTHOR_EMAIL
    if isolated:
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_GLOBAL"] = str(history_root() / "gitconfig")
    if index_file is not None:
        env["GIT_INDEX_FILE"] = str(index_file)
    return env


async def _run(
    args: list[str],
    *,
    cwd: Path,
    index_file: Path | None = None,
    isolated: bool = False,
    timeout: int = GIT_TIMEOUT,
) -> tuple[bool, str, str]:
    """One git command in a thread with a hard timeout → ``(ok, stdout, stderr)``."""
    from . import tools  # imported here: tools.py imports half the runtime

    result = await tools.run_command(
        ["git", *[str(a) for a in args]],
        cwd=str(cwd),
        env=_env(index_file, isolated),
        timeout=timeout,
    )
    if result.error:  # the sandbox refused to start anything
        return False, "", result.error
    ok = result.exit_code == 0 and not result.timed_out
    if result.timed_out:
        return False, result.stdout or "", (result.stderr or "") + " (git timed out)"
    return ok, (result.stdout or "").strip(), (result.stderr or "").strip()


class _History:
    """One project's history repository: every git call it needs, already wired up."""

    def __init__(self, project_id: int, workspace: Path) -> None:
        self.project_id = int(project_id)
        self.workspace = workspace
        self.git_dir = history_dir(project_id)
        self.index = self.git_dir / "index"

    async def run(self, *args: Any, work_tree: bool = False) -> tuple[bool, str, str]:
        prefix: list[Any] = [f"--git-dir={self.git_dir}"]
        if work_tree:
            prefix += ["--work-tree", str(self.workspace), "-c", f"core.excludesFile={excludes_path()}"]
        return await _run(
            [*prefix, *args], cwd=self.workspace, index_file=self.index, isolated=True
        )

    async def ensure(self) -> bool:
        """Create the bare repository if it is not there yet."""
        if (self.git_dir / "HEAD").exists():
            return True
        self.git_dir.parent.mkdir(parents=True, exist_ok=True)
        ok, _out, err = await _run(
            ["init", "--bare", "--quiet", str(self.git_dir)], cwd=history_root(), isolated=True
        )
        if not ok:
            log.warning("could not create the history repo for project %s: %s", self.project_id, err)
            return False
        return True

    def write_oversized_excludes(self) -> list[str]:
        """List files over :data:`MAX_FILE_BYTES` in ``<git dir>/info/exclude`` (§29).

        The size filter has to run before ``add -A`` — a 4 GB video in a workspace would
        otherwise become a 4 GB git object. Written every take, so a file that shrinks
        comes back into the history on its own.
        """
        skipped: list[str] = []
        prune = {p.rstrip("/") for p in EXCLUDE_PATTERNS if p.endswith("/")}
        for root, dirs, files in os.walk(self.workspace):
            dirs[:] = [d for d in dirs if d not in prune and d != ".git"]
            for name in files:
                path = Path(root) / name
                try:
                    if path.is_symlink() or path.stat().st_size <= MAX_FILE_BYTES:
                        continue
                except OSError:  # pragma: no cover - vanished mid-walk
                    continue
                skipped.append(path.relative_to(self.workspace).as_posix())
        info = self.git_dir / "info"
        try:
            info.mkdir(parents=True, exist_ok=True)
            body = "# Written by GrokPot: files over 25 MB are not checkpointed.\n"
            body += "".join(f"/{entry}\n" for entry in skipped)
            (info / "exclude").write_text(body, encoding="utf-8")
        except OSError as exc:  # pragma: no cover - unwritable history dir
            log.warning("could not write the oversized-file excludes: %s", exc)
        if skipped:
            log.info(
                "project %s: %s file(s) over 25 MB are not checkpointed (%s)",
                self.project_id,
                len(skipped),
                ", ".join(skipped[:5]),
            )
        return skipped

    async def stage(self) -> bool:
        """``git add -A`` — the index then mirrors the workspace, minus the excludes."""
        self.write_oversized_excludes()
        ok, _out, err = await self.run("add", "-A", work_tree=True)
        if not ok:
            log.warning("could not stage project %s: %s", self.project_id, err)
        return ok

    async def write_tree(self) -> str:
        ok, out, err = await self.run("write-tree")
        if not ok:
            log.warning("could not write the tree for project %s: %s", self.project_id, err)
            return ""
        return out.strip()

    async def tree_of(self, commit: str) -> str:
        ok, out, _err = await self.run("rev-parse", f"{commit}^{{tree}}")
        return out.strip() if ok else ""

    async def commit(self, tree: str, message: str, parent: str = "") -> str:
        args: list[Any] = ["commit-tree", tree, "-m", message or "checkpoint"]
        if parent:
            args += ["-p", parent]
        ok, out, err = await self.run(*args)
        if not ok or not out.strip():
            log.warning("could not commit project %s: %s", self.project_id, err)
            return ""
        sha = out.strip()
        await self.run("update-ref", "HEAD", sha)
        return sha

    async def name_status(self, *args: Any) -> list[tuple[str, str]]:
        """``[(status, path)]`` from a ``--name-status`` diff.

        ``--no-renames`` on purpose: a rename shows up as one delete and one add, which is
        exactly what a rollback will do to it.
        """
        ok, out, _err = await self.run(*args, "--name-status", "--no-renames")
        if not ok:
            return []
        rows: list[tuple[str, str]] = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            status = parts[0].strip()[:1].upper()
            rows.append((status, parts[-1].strip()))
        return rows

    async def numstat(self, *args: Any) -> dict[str, tuple[int | None, int | None]]:
        """``path -> (additions, deletions)``; ``(None, None)`` for a binary file."""
        ok, out, _err = await self.run(*args, "--numstat", "--no-renames")
        if not ok:
            return {}
        counts: dict[str, tuple[int | None, int | None]] = {}
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            added, removed, path = parts[0], parts[1], parts[-1]
            counts[path.strip()] = (
                None if added.strip() == "-" else int(added or 0),
                None if removed.strip() == "-" else int(removed or 0),
            )
        return counts


def summarise(rows: list[tuple[str, str]]) -> tuple[int, str]:
    """``(files_changed, "+3 −1 ~2 files")`` from ``--name-status`` rows (§29)."""
    added = sum(1 for status, _ in rows if status == "A")
    deleted = sum(1 for status, _ in rows if status == "D")
    modified = sum(1 for status, _ in rows if status not in ("A", "D"))
    total = added + deleted + modified
    if not total:
        return 0, "no changes"
    plural = "file" if total == 1 else "files"
    return total, f"+{added} −{deleted} ~{modified} {plural}"


# --------------------------------------------------------------------------- #
# The project's own repo/ clone, captured by reference
# --------------------------------------------------------------------------- #


async def _capture_repo(project: dict[str, Any]) -> dict[str, str | None]:
    """``{repo_head, repo_stash, repo_branch}`` for the project's clone, if it has one."""
    blank: dict[str, str | None] = {"repo_head": None, "repo_stash": None, "repo_branch": None}
    path = _repo_path(project)
    if path is None:
        return blank
    ok, head, _err = await _run(["rev-parse", "HEAD"], cwd=path)
    if not ok or not head:
        return blank  # a clone with no commits yet has nothing to restore to
    ok, branch, _err = await _run(["rev-parse", "--abbrev-ref", "HEAD"], cwd=path)
    # `stash create` writes a commit object for the dirty tree without touching the stash
    # list; it prints nothing at all when the working copy is clean.
    _ok, stash, _err = await _run(["stash", "create"], cwd=path)
    return {
        "repo_head": head.strip(),
        "repo_stash": stash.strip() or None,
        "repo_branch": (branch.strip() if ok else "") or None,
    }


def _workspace_path(project: dict[str, Any]) -> Path | None:
    """The project's workspace folder, when it exists on disk.

    A plain sync helper so the blocking ``is_dir`` never happens inside a coroutine.
    """
    raw = str((project or {}).get("workspace_path") or "").strip()
    if not raw:
        return None
    path = Path(raw)
    return path if path.is_dir() else None


def _repo_path(project: dict[str, Any]) -> Path | None:
    """The project's clone, when it is really a git working copy."""
    raw = str(project.get("repo_path") or "").strip()
    if not raw:
        return None
    path = Path(raw)
    return path if (path / ".git").exists() else None


async def _repo_state(project: dict[str, Any], checkpoint: dict[str, Any]) -> dict[str, Any] | None:
    """``{head, dirty, ahead_of_checkpoint}`` for the clone as it is now (§29 diff)."""
    path = _repo_path(project)
    if path is None:
        return None
    ok, head, _err = await _run(["rev-parse", "HEAD"], cwd=path)
    head = head.strip() if ok else ""
    ok, porcelain, _err = await _run(["status", "--porcelain"], cwd=path)
    dirty = bool(porcelain.strip()) if ok else False
    ahead = 0
    recorded = str(checkpoint.get("repo_head") or "")
    if recorded and head and recorded != head:
        ok, count, _err = await _run(["rev-list", "--count", f"{recorded}..{head}"], cwd=path)
        if ok and count.strip().isdigit():
            ahead = int(count.strip())
    return {"head": head, "dirty": dirty, "ahead_of_checkpoint": ahead}


# --------------------------------------------------------------------------- #
# take
# --------------------------------------------------------------------------- #


async def take(
    project_id: int,
    *,
    task_id: int | None = None,
    agent_id: int | None = None,
    phase: str = "manual",
    label: str = "",
) -> dict[str, Any] | None:
    """Snapshot a project's workspace and record the row (§29).

    Returns the :class:`~agentdesk.models.Checkpoint` dict, or ``None`` when there is
    nothing to snapshot (no project, no workspace, no git) or git failed — this is called
    from the task runner, so it never raises.
    """
    try:
        return await _take(project_id, task_id=task_id, agent_id=agent_id, phase=phase, label=label)
    except Exception as exc:  # noqa: BLE001 - a checkpoint must never break a task
        log.warning("checkpoint (%s) for project %s failed: %s", phase, project_id, exc)
        return None


async def _take(
    project_id: int,
    *,
    task_id: int | None,
    agent_id: int | None,
    phase: str,
    label: str,
) -> dict[str, Any] | None:
    if not project_id or not git_available():
        return None
    project = await db.run_db(store.get_project, int(project_id))
    workspace = _workspace_path(project or {})
    if project is None or workspace is None:
        return None

    history = _History(int(project_id), workspace)
    async with _lock(int(project_id)):
        if not await history.ensure() or not await history.stage():
            return None
        tree = await history.write_tree()
        if not tree:
            return None

        previous = await db.run_db(store.latest_checkpoint, int(project_id))
        previous_sha = str((previous or {}).get("commit_sha") or "")
        previous_tree = await history.tree_of(previous_sha) if previous_sha else ""
        if previous_sha and not previous_tree:
            # The history directory was cleared behind our back (someone reclaiming disk)
            # while the rows stayed. Start a new root commit rather than fail every take
            # from here on with "unknown parent".
            log.info(
                "project %s: checkpoint %s is no longer in the history — starting a new root",
                project_id,
                previous_sha[:12],
            )
            previous_sha = ""

        rows = await history.name_status("diff-tree", "-r", previous_tree or EMPTY_TREE, tree)
        files_changed, summary = summarise(rows)

        if previous_tree and previous_tree == tree:
            # §29: an identical tree reuses the previous commit — the row is still written,
            # so "before/after this task" always has both ends.
            sha = previous_sha
        else:
            sha = await history.commit(tree, f"{phase}: {label or 'checkpoint'}", parent=previous_sha)
            if not sha:
                return None

        # Still under the lock: the row is what the *next* take compares itself against,
        # so writing it has to be part of the same critical section.
        repo = await _capture_repo(project)
        row = await db.run_db(
            store.create_checkpoint,
            project_id=int(project_id),
            commit_sha=sha,
            phase=phase,
            label=label,
            task_id=task_id,
            agent_id=agent_id,
            files_changed=files_changed,
            summary=summary,
            **repo,
        )
    bus.publish("checkpoint", checkpoint=row)
    return row


async def take_for_task(
    task: dict[str, Any], agent: dict[str, Any] | None = None, phase: str = "before"
) -> dict[str, Any] | None:
    """The hook ``agent_runner.execute_task`` calls around every task (§29).

    A task with no project — the Concierge's turns, the Administrator's planning — has no
    workspace to snapshot, so it is skipped.
    """
    project_id = task.get("project_id")
    if not project_id:
        return None
    return await take(
        int(project_id),
        task_id=int(task["id"]),
        agent_id=int((agent or {}).get("id") or task.get("agent_id") or 0) or None,
        phase=phase,
        label=str(task.get("title") or f"Task {task['id']}"),
    )


# --------------------------------------------------------------------------- #
# diff
# --------------------------------------------------------------------------- #


async def diff(project_id: int, checkpoint_id: int, *, patch: bool = False) -> dict[str, Any]:
    """What changed since a checkpoint — i.e. what rolling back to it would undo (§29).

    ``{checkpoint, files: [{path, status, additions?, deletions?}], repo: {...}|null,
    external: [ExternalAction]}``. The row rides along so the diff panel can title itself
    without a second request (the shared ``CheckpointDiff`` contract expects it).
    """
    if not git_available():
        raise GitMissing()
    project, checkpoint = await _resolve(project_id, checkpoint_id)
    workspace = _workspace_path(project)
    files: list[dict[str, Any]] = []
    patch_text = ""
    if workspace is not None:
        history = _History(int(project["id"]), workspace)
        async with _lock(int(project["id"])):
            staged = await history.ensure() and await history.stage()
            if staged:
                sha = str(checkpoint["commit_sha"] or EMPTY_TREE)
                counts = await history.numstat("diff", "--cached", sha)
                rows = await history.name_status("diff", "--cached", sha)
                if patch:
                    ok, patch_text, _ = await history.run("diff", "--cached", "--no-ext-diff", "--no-textconv", "--no-color", "--unified=3", sha, "--")
                    if not ok:
                        raise CheckpointError("Could not read the checkpoint patch. Try again.")
            else:  # pragma: no cover - git failed mid-request
                counts, rows = {}, []
        for status, path in rows:
            added, removed = counts.get(path, (None, None))
            entry: dict[str, Any] = {"path": path, "status": status if status in "AMD" else "M"}
            if added is not None:
                entry["additions"] = added
            if removed is not None:
                entry["deletions"] = removed
            files.append(entry)
    return {
        "checkpoint": checkpoint,
        "files": files,
        "repo": await _repo_state(project, checkpoint),
        "external": await external_actions(int(project["id"]), checkpoint),
        **({"patch": patch_text[:200_000], "patch_truncated": len(patch_text) > 200_000} if patch else {}),
    }


async def _resolve(project_id: int, checkpoint_id: int) -> tuple[dict[str, Any], dict[str, Any]]:
    """The project and the checkpoint, or :class:`CheckpointError` (404)."""
    checkpoint = await db.run_db(store.get_checkpoint, int(checkpoint_id))
    if checkpoint is None:
        raise CheckpointError(f"There is no checkpoint {checkpoint_id}.")
    if project_id and int(checkpoint["project_id"]) != int(project_id):
        raise CheckpointError(
            f"Checkpoint {checkpoint_id} belongs to project {checkpoint['project_id']}."
        )
    project = await db.run_db(store.get_project, int(checkpoint["project_id"]))
    if project is None:
        raise CheckpointError(f"There is no project {checkpoint['project_id']}.")
    return project, checkpoint


# --------------------------------------------------------------------------- #
# External actions (what a rollback cannot undo)
# --------------------------------------------------------------------------- #


def external_action(trace: dict[str, Any]) -> dict[str, Any] | None:
    """One trace as an external action, or ``None`` when it is undoable (§29)."""
    meta = trace.get("meta") or {}
    tool = str(meta.get("tool") or trace.get("content") or "").strip()
    args = meta.get("arguments") if isinstance(meta.get("arguments"), dict) else {}
    action = str(args.get("action") or "").strip().lower()
    summary = ""
    if tool == "git" and action in EXTERNAL_GIT_ACTIONS:
        summary = "Pushed commits to the remote."
    elif tool == "github" and action in EXTERNAL_GITHUB_ACTIONS:
        summary = {
            "create_pr": "Opened a pull request.",
            "merge_pr": "Merged a pull request.",
            "create_issue": "Opened an issue.",
            "comment_issue": "Commented on an issue.",
        }[action]
    elif tool == "vercel" and action in EXTERNAL_VERCEL_ACTIONS:
        summary = EXTERNAL_VERCEL_ACTIONS[action]
        if action == "deploy":
            summary = _deploy_summary(args)
    elif tool == "message_user":
        channel = _channel_of(args)
        if channel in LOCAL_CHANNELS:
            return None
        action = channel
        summary = f"Sent you a message over {channel}."
    elif tool == "operate_agentdesk" and action == "send_message":
        channel = _channel_of(args.get("params") if isinstance(args.get("params"), dict) else {})
        if channel in LOCAL_CHANNELS:
            return None
        summary = f"Sent you a message over {channel}."
    elif tool == "operate_agentdesk" and action in EXTERNAL_OPERATE_VERCEL_ACTIONS:
        params = args.get("params") if isinstance(args.get("params"), dict) else {}
        summary = EXTERNAL_OPERATE_VERCEL_ACTIONS[action]
        if action == "deploy":
            summary = _deploy_summary(params)
    else:
        return None
    return {
        "trace_id": trace.get("id"),
        "tool": tool,
        "action": action,
        "summary": summary,
        "created_at": trace.get("created_at"),
    }


def _truthy(value: Any) -> bool:
    """``production: "true"`` counts as much as ``production: true``."""
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _deploy_summary(args: dict[str, Any]) -> str:
    """What a ``deploy`` did, by its ``production`` flag."""
    return "Deployed to production on Vercel." if _truthy(args.get("production")) else "Deployed a preview to Vercel."


def _channel_of(args: dict[str, Any]) -> str:
    """Where a ``message_user``/``send_message`` call actually went."""
    channel = str((args or {}).get("channel") or "").strip().lower()
    if channel:
        return channel
    return str(config.get_settings().preferred_channel or "chat").strip().lower()


async def external_actions(project_id: int, checkpoint: dict[str, Any]) -> list[dict[str, Any]]:
    """Everything done on this project since ``checkpoint`` that cannot be undone (§29)."""
    since = _parsed(checkpoint.get("created_at"))
    if since is None:  # pragma: no cover - every row has a timestamp
        return []
    traces = await db.run_db(store.traces_since, int(project_id), since)
    out: list[dict[str, Any]] = []
    for trace in traces:
        entry = external_action(trace)
        if entry is not None:
            out.append(entry)
    return out


def _parsed(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):  # pragma: no cover - iso strings come from the store
        return None


# --------------------------------------------------------------------------- #
# rollback
# --------------------------------------------------------------------------- #


async def rollback(
    project_id: int, checkpoint_id: int, cancel_running: bool = False
) -> dict[str, Any]:
    """Put a project's workspace (and its ``repo/`` clone) back to a checkpoint (§29).

    Refuses while an agent on the project is running unless ``cancel_running``. Takes a
    ``pre-rollback`` checkpoint first, so the rollback can itself be undone.
    """
    if not git_available():
        raise GitMissing()
    project, checkpoint = await _resolve(project_id, checkpoint_id)
    pid = int(project["id"])

    running = await db.run_db(store.running_tasks, pid)
    if running:
        if not cancel_running:
            raise ProjectBusy(running)
        await _stop(running)

    external = await external_actions(pid, checkpoint)
    pre = await take(
        pid,
        phase="pre-rollback",
        label=f"Before rolling back to {_describe(checkpoint)}",
        task_id=checkpoint.get("task_id"),
        agent_id=checkpoint.get("agent_id"),
    )
    if pre is None:
        raise CheckpointError(
            "Could not snapshot the workspace before rolling back, so nothing was changed."
        )

    workspace = _workspace_path(project)
    if workspace is None:
        raise CheckpointError("This project has no workspace folder to restore.")
    history = _History(pid, workspace)
    target = str(checkpoint["commit_sha"] or "")
    async with _lock(pid):
        restored = await _count_restore(history, str(pre["commit_sha"] or ""), target)
        ok, _out, err = await history.run("read-tree", "--reset", "-u", target, work_tree=True)
        if not ok:
            raise CheckpointError(f"Could not restore the workspace: {err or 'git failed'}")
        # Excluded paths are ignored, and `clean -fd` never removes ignored files — so
        # `repo/`, `node_modules/` and friends are left exactly as they are.
        await history.run("clean", "-fd", work_tree=True)

    repo = await _restore_repo(project, checkpoint)
    project = await db.run_db(store.get_project, pid) or project
    bus.publish("project", project=project)
    from .inbox import publish_state

    await publish_state()
    await notify.notify(
        f"Rolled back {project['name']} to before {_describe(checkpoint)}",
        f"{restored['files_restored']} file(s) restored, {restored['files_removed']} removed.",
        "info",
        {"type": "project", "id": pid, "tab": "history"},
    )
    return {
        "ok": True,
        "restored": restored,
        "repo": repo,
        "external_not_undone": external,
        "checkpoint": pre,
    }


def _describe(checkpoint: dict[str, Any]) -> str:
    """How a checkpoint is named in a sentence: the task it bracketed, else its label."""
    return str(checkpoint.get("task_title") or checkpoint.get("label") or "that checkpoint")


async def _stop(running: list[dict[str, Any]]) -> None:
    """Cancel the project's running tasks and wait (briefly) for them to settle."""
    from . import control

    for task in running:
        await control.cancel_task(int(task["id"]))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + CANCEL_WAIT_SECONDS
    ids = [int(t["id"]) for t in running]
    while loop.time() < deadline:
        rows = [await db.run_db(store.get_task, task_id) for task_id in ids]
        if all(row is None or row["status"] != "running" for row in rows):
            return
        await asyncio.sleep(0.05)
    log.warning("rolling back with %s task(s) still marked running", len(ids))


async def _count_restore(history: _History, pre_sha: str, target_sha: str) -> dict[str, int]:
    """How many files the restore will rewrite and how many it will remove."""
    rows = await history.name_status("diff-tree", "-r", pre_sha or EMPTY_TREE, target_sha)
    return {
        # A file only the target has is written back; one only the pre-rollback state has
        # goes away; the rest are overwritten with the checkpoint's content.
        "files_restored": sum(1 for status, _ in rows if status != "D"),
        "files_removed": sum(1 for status, _ in rows if status == "D"),
    }


async def _restore_repo(
    project: dict[str, Any], checkpoint: dict[str, Any]
) -> dict[str, Any] | None:
    """Put the project's ``repo/`` clone back to what the checkpoint recorded (§29)."""
    path = _repo_path(project)
    head = str(checkpoint.get("repo_head") or "")
    if path is None:
        if head:
            return {
                "restored": False,
                "head": head,
                "note": "The repository clone is gone, so it was not restored. Clone it again.",
            }
        return None
    if not head:
        return {
            "restored": False,
            "head": "",
            "note": "This checkpoint predates the repository clone, so it was left as it is.",
        }
    ok, _out, err = await _run(["reset", "--hard", head], cwd=path)
    if not ok:
        return {"restored": False, "head": head, "note": f"Could not reset the clone: {err}"}
    await _run(["clean", "-fd"], cwd=path)
    branch = str(checkpoint.get("repo_branch") or "")
    stash = str(checkpoint.get("repo_stash") or "")
    applied = False
    if stash:
        applied, _out, err = await _run(["stash", "apply", stash], cwd=path)
        if not applied:
            log.warning("could not re-apply the repo stash %s: %s", stash, err)
    return {
        "restored": True,
        "head": head,
        "branch": branch,
        "stash_applied": applied,
        "note": (
            "Uncommitted changes were restored from the checkpoint's stash."
            if applied
            else "The clone was reset to the checkpoint's commit."
        ),
    }


# --------------------------------------------------------------------------- #
# Housekeeping
# --------------------------------------------------------------------------- #


def forget(project_id: int) -> bool:
    """Remove a deleted project's history directory. Rows go with the project."""
    _locks.pop(int(project_id), None)
    path = history_dir(project_id)
    if not path.exists():
        return False
    shutil.rmtree(path, ignore_errors=True)
    return not path.exists()
