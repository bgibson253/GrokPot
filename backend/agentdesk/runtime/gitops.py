"""Git against a project's working copy, and the ``git`` agent tool (v3.3 §25).

Everything here is real ``git``, run as a subprocess through the shared
:func:`agentdesk.runtime.tools.run_command` (same timeout and process-group kill as
``run_shell``). The one exception is :func:`clone`, which needs its own process so the
progress lines can be streamed to the UI while they happen — a clone is a background job
with a websocket feed, not a call that returns a blob at the end.

Authentication is a `GIT_ASKPASS` helper at ``<data_dir>/bin/askpass.sh`` (mode 700).
The script itself holds no secret: it prints ``$AGENTDESK_GIT_USERNAME`` or
``$AGENTDESK_GIT_TOKEN`` from the environment of the git process. So the token is never
written into a workspace, never appears in a command line (where ``ps`` would show it)
and never ends up in a remote URL. Every line that leaves this module — results, errors,
log records, ``repo_progress`` events — goes through :func:`agentdesk.runtime.github.scrub`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import config
from ..events import bus
from . import toolkit
from . import prompts
from .github import clone_url, no_repo_message, scrub

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .tools import ToolContext

#: Named ``logger`` rather than ``log`` (the house style) because §25 also asks for a
#: git ``log`` function, and the two names cannot both live in this module.
logger = logging.getLogger("agentdesk.gitops")

#: §25: the shared command timeout for every git call except the clone.
DEFAULT_TIMEOUT = 120
#: A clone of a real repository can legitimately take minutes; it runs as a job.
CLONE_TIMEOUT = 600
#: How long ``POST /api/projects`` waits for a clone before letting it finish in the
#: background (§25: "clone synchronously if fast (<20 s) else background").
FAST_CLONE_SECONDS = 20.0

#: ``diff`` never hands the model more than this.
MAX_DIFF_CHARS = 12_000
MAX_LOG_ENTRIES = 100

ASKPASS_NAME = "askpass.sh"
ASKPASS_BODY = """#!/bin/sh
# GrokPot git credentials (v3.3 §25). No secret is stored in this file: git calls it
# with the prompt as $1 and it echoes the value from its own environment, which only the
# git process GrokPot starts ever has.
case "$1" in
  *[Uu]sername*) printf '%s\\n' "${AGENTDESK_GIT_USERNAME}" ;;
  *) printf '%s\\n' "${AGENTDESK_GIT_TOKEN}" ;;
esac
"""

#: What git commits as when the repository has no identity configured.
DEFAULT_AUTHOR_NAME = "GrokPot"
DEFAULT_AUTHOR_DOMAIN = "users.noreply.github.com"

#: Arguments an agent may never talk us into: a force push rewrites the remote's history.
FORBIDDEN_ARGS: tuple[str, ...] = ("--force", "-f", "--force-with-lease", "--delete", "--mirror", "+refs")

ACTIONS: tuple[str, ...] = (
    "status",
    "pull",
    "checkout",
    "diff",
    "log",
    "add",
    "commit",
    "push",
    "branches",
    "clone",
)


class GitError(Exception):
    """A git command that failed, already scrubbed of the token."""


@dataclass
class GitResult:
    """What one git invocation produced."""

    ok: bool = False
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    lines: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        """stdout, falling back to stderr — git writes plenty of useful things there."""
        return (self.stdout or self.stderr or "").strip()

    @property
    def error(self) -> str:
        if self.ok:
            return ""
        if self.timed_out:
            return "git timed out"
        detail = (self.stderr or self.stdout or "").strip().splitlines()
        return (detail[-1] if detail else f"git exited {self.exit_code}").strip()


# --------------------------------------------------------------------------- #
# Credentials & environment
# --------------------------------------------------------------------------- #


def askpass_path() -> Path:
    """``<data_dir>/bin/askpass.sh`` — never inside a workspace (§25)."""
    return config.data_dir() / "bin" / ASKPASS_NAME


def ensure_askpass() -> Path:
    """Write the helper if needed and return its path, mode 700."""
    path = askpass_path()
    workspaces = config.get_settings().resolved_workspace_root().resolve()
    resolved = path.parent.resolve()
    if resolved == workspaces or workspaces in resolved.parents:
        # A workspace is handed to agents and to `run_shell`; a credential helper must
        # never be reachable from there.
        raise GitError("refusing to write the git credential helper inside a workspace.")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        current = path.read_text(encoding="utf-8") if path.exists() else ""
    except OSError:  # pragma: no cover - unreadable but existing
        current = ""
    if current != ASKPASS_BODY:
        path.write_text(ASKPASS_BODY, encoding="utf-8")
    path.chmod(0o700)
    return path


def git_env(token: str = "", username: str = "") -> dict[str, str]:
    """The environment every git child gets: askpass, no prompts, stable output."""
    settings = config.get_settings()
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = str(ensure_askpass())
    env.pop("SSH_ASKPASS", None)
    env["AGENTDESK_GIT_TOKEN"] = str(token or settings.github_token or "")
    env["AGENTDESK_GIT_USERNAME"] = str(username or settings.github_username or "x-access-token")
    # Porcelain output is parsed below; a localised git would break it.
    env["LC_ALL"] = "C"
    env["GIT_PAGER"] = "cat"
    return env


def author_identity() -> tuple[str, str]:
    """``(name, email)`` for commits GrokPot makes on the user's behalf."""
    login = str(config.get_settings().github_username or "").strip()
    email = f"{login or 'agentdesk'}@{DEFAULT_AUTHOR_DOMAIN}"
    return DEFAULT_AUTHOR_NAME, email


# --------------------------------------------------------------------------- #
# Running git
# --------------------------------------------------------------------------- #


def _reject_forbidden(args: list[str]) -> None:
    for arg in args:
        text = str(arg)
        if text in FORBIDDEN_ARGS or text.startswith("--force"):
            raise GitError(f"'{text}' is never allowed — GrokPot does not rewrite remote history.")


async def run_git(
    args: list[str],
    *,
    cwd: Path | str,
    timeout: int = DEFAULT_TIMEOUT,
    token: str = "",
) -> GitResult:
    """One git command in ``cwd``. Never raises for a non-zero exit — check ``.ok``."""
    from . import tools  # imported here: tools.py is imported by everything

    _reject_forbidden(args)
    # Deliberately no ``workspace_for_docker``: git needs the credential helper and the
    # network, so it runs on the host even when ``shell_backend == "docker"``.
    result = await tools.run_command(
        ["git", *[str(arg) for arg in args]],
        cwd=str(cwd),
        env=git_env(token),
        timeout=timeout,
    )
    if result.error:  # the sandbox refused to start anything at all
        return GitResult(ok=False, stderr=scrub(result.error))
    return GitResult(
        ok=result.exit_code == 0 and not result.timed_out,
        exit_code=result.exit_code,
        stdout=scrub(result.stdout),
        stderr=scrub(result.stderr),
        timed_out=result.timed_out,
    )


async def _require(args: list[str], *, cwd: Path | str, timeout: int = DEFAULT_TIMEOUT) -> GitResult:
    """:func:`run_git`, but a failure raises :class:`GitError`."""
    result = await run_git(args, cwd=cwd, timeout=timeout)
    if not result.ok:
        raise GitError(result.error)
    return result


def is_repo(path: Path | str) -> bool:
    """Whether ``path`` looks like a git working copy (``.git`` dir or worktree file)."""
    try:
        return (Path(path) / ".git").exists()
    except OSError:  # pragma: no cover - unreadable path
        return False


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------- #
# Status
# --------------------------------------------------------------------------- #


def empty_status(path: Path | str = "") -> dict[str, Any]:
    return {
        "cloned": False,
        "branch": "",
        "ahead": 0,
        "behind": 0,
        "dirty": False,
        "changes": 0,
        "last_commit": None,
        "remote": "",
        "path": str(path or ""),
        "checked_at": _now(),
    }


def _parse_branch_line(line: str) -> tuple[str, int, int]:
    """``## main...origin/main [ahead 2, behind 1]`` -> ``("main", 2, 1)``."""
    text = line[2:].strip() if line.startswith("##") else line.strip()
    ahead = behind = 0
    if "[" in text and text.rstrip().endswith("]"):
        head, _, tail = text.rpartition("[")
        text = head.strip()
        for part in tail.rstrip("]").split(","):
            piece = part.strip()
            if piece.startswith("ahead "):
                ahead = int(piece[6:] or 0)
            elif piece.startswith("behind "):
                behind = int(piece[7:] or 0)
    branch = text.split("...", 1)[0].strip()
    if branch.startswith("HEAD (no branch)") or branch == "HEAD":
        branch = "(detached)"
    if branch.lower().startswith("no commits yet on "):
        branch = branch[len("No commits yet on ") :].strip()
    return branch, ahead, behind


async def status(path: Path | str) -> dict[str, Any]:
    """The cached-status dict §25 defines, measured now. Cheap: three git calls."""
    info = empty_status(path)
    target = Path(path) if path else None
    if target is None or not is_repo(target):
        return info
    porcelain = await run_git(["status", "--porcelain=v1", "--branch"], cwd=target)
    if not porcelain.ok:
        info["error"] = porcelain.error
        return info
    info["cloned"] = True
    lines = [line for line in porcelain.stdout.splitlines() if line.strip()]
    changed = [line for line in lines if not line.startswith("##")]
    if lines and lines[0].startswith("##"):
        info["branch"], info["ahead"], info["behind"] = _parse_branch_line(lines[0])
    info["changes"] = len(changed)
    info["dirty"] = bool(changed)

    commit = await run_git(
        ["log", "-1", "--pretty=format:%H%x1f%h%x1f%s%x1f%an%x1f%aI"], cwd=target
    )
    if commit.ok and commit.stdout.strip():
        parts = commit.stdout.strip().split("\x1f")
        while len(parts) < 5:
            parts.append("")
        info["last_commit"] = {
            "sha": parts[0],
            "short": parts[1],
            "message": parts[2],
            "author": parts[3],
            "date": parts[4],
        }
    remote = await run_git(["remote", "get-url", "origin"], cwd=target)
    if remote.ok:
        info["remote"] = scrub(remote.stdout.strip())
    info["checked_at"] = _now()
    return info


# --------------------------------------------------------------------------- #
# Working-copy operations
# --------------------------------------------------------------------------- #


async def pull(path: Path | str) -> dict[str, Any]:
    """Fast-forward from the remote. A diverged branch fails loudly rather than merging."""
    result = await run_git(["pull", "--ff-only"], cwd=path)
    if not result.ok:
        raise GitError(
            f"{result.error} (GrokPot only fast-forwards; "
            "rebase or merge locally if the branch has diverged)"
        )
    return {"output": result.text, "status": await status(path)}


async def checkout(path: Path | str, branch: str, create: bool = False) -> dict[str, Any]:
    name = str(branch or "").strip()
    if not name:
        raise GitError("checkout needs a branch name.")
    if name.startswith("-"):
        raise GitError(f"'{name}' is not a branch name.")
    args = ["checkout", "-b", name] if create else ["checkout", name]
    result = await run_git(args, cwd=path)
    if not result.ok and create and "already exists" in (result.stderr + result.stdout):
        result = await run_git(["checkout", name], cwd=path)
    if not result.ok:
        raise GitError(result.error)
    return {"branch": name, "created": bool(create), "output": result.text}


async def diff(path: Path | str, staged: bool = False, target: str = "") -> dict[str, Any]:
    args = ["diff"]
    if staged:
        args.append("--staged")
    if str(target or "").strip():
        args += ["--", str(target).strip()]
    result = await run_git(args, cwd=path)
    if not result.ok:
        raise GitError(result.error)
    text = result.stdout
    truncated = len(text) > MAX_DIFF_CHARS
    return {
        "staged": bool(staged),
        "target": str(target or ""),
        "diff": text[:MAX_DIFF_CHARS] + ("\n[… diff truncated]" if truncated else ""),
        "truncated": truncated,
        "empty": not text.strip(),
    }


async def log(path: Path | str, n: int = 20) -> list[dict[str, Any]]:
    count = max(1, min(int(n or 20), MAX_LOG_ENTRIES))
    result = await run_git(
        ["log", f"-{count}", "--pretty=format:%H%x1f%h%x1f%s%x1f%an%x1f%aI"], cwd=path
    )
    if not result.ok:
        raise GitError(result.error)
    out: list[dict[str, Any]] = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\x1f")
        while len(parts) < 5:
            parts.append("")
        out.append(
            {"sha": parts[0], "short": parts[1], "message": parts[2], "author": parts[3], "date": parts[4]}
        )
    return out


async def add(path: Path | str, paths: list[str] | str) -> dict[str, Any]:
    targets = [paths] if isinstance(paths, str) else list(paths or [])
    cleaned = [str(item).strip() for item in targets if str(item).strip()]
    if not cleaned:
        raise GitError("add needs at least one path (use '.' for everything).")
    for item in cleaned:
        if item.startswith("-"):
            raise GitError(f"'{item}' is not a path.")
    result = await run_git(["add", "--", *cleaned], cwd=path)
    if not result.ok:
        raise GitError(result.error)
    return {"added": cleaned, "status": await status(path)}


async def _identity_args(path: Path | str) -> list[str]:
    """``-c user.name=… -c user.email=…``, unless the repository already has an identity."""
    existing = await run_git(["config", "--get", "user.email"], cwd=path)
    if existing.ok and existing.stdout.strip():
        return []
    name, email = author_identity()
    return ["-c", f"user.name={name}", "-c", f"user.email={email}"]


async def commit(path: Path | str, message: str) -> dict[str, Any]:
    text = str(message or "").strip()
    if not text:
        raise GitError("commit needs a message.")
    identity = await _identity_args(path)
    result = await run_git([*identity, "commit", "-m", text], cwd=path)
    if not result.ok:
        blob = f"{result.stdout}\n{result.stderr}".lower()
        if "nothing to commit" in blob or "no changes added" in blob:
            raise GitError("nothing to commit — stage files with add first.")
        raise GitError(result.error)
    fresh = await status(path)
    return {"committed": True, "output": result.text, "commit": fresh.get("last_commit"), "status": fresh}


async def push(path: Path | str, set_upstream: bool = True) -> dict[str, Any]:
    """Push the current branch. Force pushing is never possible (§25)."""
    info = await status(path)
    branch = str(info.get("branch") or "").strip()
    if not branch or branch == "(detached)":
        raise GitError("cannot push: no branch is checked out.")
    args = ["push", "--set-upstream", "origin", branch] if set_upstream else ["push"]
    result = await run_git(args, cwd=path)
    if not result.ok:
        raise GitError(result.error)
    return {"pushed": True, "branch": branch, "output": result.text, "status": await status(path)}


async def branches(path: Path | str) -> dict[str, Any]:
    result = await run_git(["branch", "--format=%(refname:short)%09%(HEAD)"], cwd=path)
    if not result.ok:
        raise GitError(result.error)
    local: list[str] = []
    current = ""
    for line in result.stdout.splitlines():
        name, _, marker = line.partition("\t")
        name = name.strip()
        if not name:
            continue
        local.append(name)
        if marker.strip() == "*":
            current = name
    remote = await run_git(["branch", "-r", "--format=%(refname:short)"], cwd=path)
    # ``refs/remotes/origin/HEAD`` shortens to just "origin" — a pointer, not a branch.
    tracked = (
        [
            line.strip()
            for line in remote.stdout.splitlines()
            if "/" in line.strip() and not line.strip().endswith("/HEAD")
        ]
        if remote.ok
        else []
    )
    return {"current": current, "local": local, "remote": tracked}


# --------------------------------------------------------------------------- #
# Clone (its own process, so progress can stream)
# --------------------------------------------------------------------------- #

ProgressFn = Callable[[str], None]


def _kill(proc: subprocess.Popen[str]) -> None:
    from . import tools

    tools._kill_tree(proc)  # noqa: SLF001 - the same process-group kill run_shell uses


def _clone_blocking(
    argv: list[str], cwd: Path, env: dict[str, str], timeout: float, on_line: ProgressFn | None
) -> GitResult:
    """Run ``git clone`` in this thread, handing every output line to ``on_line``.

    ``text=True`` turns on universal newlines, so git's ``\\r`` progress updates arrive
    as separate lines — which is exactly the feed the UI wants.
    """
    lines: list[str] = []
    state = {"timed_out": False}
    proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        argv,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
        start_new_session=True,
        bufsize=1,
    )

    def expire() -> None:
        state["timed_out"] = True
        _kill(proc)

    watchdog = threading.Timer(max(1.0, float(timeout)), expire)
    watchdog.daemon = True
    watchdog.start()
    try:
        for raw in proc.stdout or ():
            line = scrub(raw.strip())
            if not line:
                continue
            lines.append(line)
            if on_line is not None:
                try:
                    on_line(line)
                except Exception as exc:  # noqa: BLE001 - a broken listener must not stop the clone
                    logger.debug("clone progress listener failed: %s", exc)
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:  # pragma: no cover - the pipe closed but git lingers
        state["timed_out"] = True
        _kill(proc)
    finally:
        watchdog.cancel()
        if proc.stdout is not None:
            proc.stdout.close()
    timed_out = bool(state["timed_out"])
    return GitResult(
        ok=proc.returncode == 0 and not timed_out,
        exit_code=proc.returncode,
        stdout="\n".join(lines),
        stderr="\n".join(lines[-5:]),
        timed_out=timed_out,
        lines=lines,
    )


def _prepare_target(path: Path | str) -> tuple[Path, bool]:
    """Resolve the clone target, make its parent, and say whether it is already a clone."""
    target = Path(path).expanduser()
    if is_repo(target):
        return target, True
    if target.exists() and any(target.iterdir()):
        raise GitError(f"{target} already exists and is not empty — remove it or pick another path.")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target, False


async def clone(
    url: str,
    path: Path | str,
    branch: str = "",
    *,
    on_line: ProgressFn | None = None,
    timeout: float = CLONE_TIMEOUT,
) -> dict[str, Any]:
    """Clone ``url`` into ``path``, streaming progress lines to ``on_line``.

    Any remote git can reach is accepted, not only GitHub: a local bare repository or a
    self-hosted server works the same, which is also what makes this testable offline.
    """
    remote = clone_url(url)
    if not remote:
        raise GitError("clone needs a repository URL.")
    target, already = await asyncio.to_thread(_prepare_target, path)
    if already:
        return {"ok": True, "path": str(target), "already": True, "output": "already cloned"}

    argv = ["git", "clone", "--progress"]
    if str(branch or "").strip():
        argv += ["--branch", str(branch).strip()]
    argv += ["--", remote, str(target)]
    env = git_env()
    result = await asyncio.to_thread(_clone_blocking, argv, target.parent, env, timeout, on_line)
    if not result.ok:
        detail = "the clone timed out" if result.timed_out else result.error
        raise GitError(f"could not clone {scrub(remote)}: {detail}")
    return {"ok": True, "path": str(target), "already": False, "output": result.stdout[-2000:]}


# --------------------------------------------------------------------------- #
# The clone job: WS repo_progress + cached status + a notification (§25)
# --------------------------------------------------------------------------- #

#: project id -> the clone task in flight, so a second request joins it.
_jobs: dict[int, asyncio.Task[dict[str, Any]]] = {}


def publish_progress(project_id: int, state: str, line: str = "") -> None:
    """The ``repo_progress`` websocket event: ``{project_id, status, line}``."""
    bus.publish("repo_progress", project_id=int(project_id), status=state, line=scrub(line))


def job_running(project_id: int) -> bool:
    task = _jobs.get(int(project_id))
    return task is not None and not task.done()


async def _record_status(project_id: int, info: dict[str, Any]) -> None:
    from .. import db, store

    project = await db.run_db(store.set_repo_status, int(project_id), info)
    if project is not None:
        bus.publish("project", project=project)


async def clone_project(project_id: int) -> dict[str, Any]:
    """Clone the repository linked to one project, streaming progress and notifying.

    Returns ``{"ok": bool, "path": …, "status": {…}, "error": …}`` and never raises: it is
    the body of a background task as well as of ``POST …/repo/sync``-style calls.
    """
    from .. import db, store
    from . import notify as notify_bus

    linked = await db.run_db(store.get_project_repo, int(project_id))
    if linked is None:
        return {"ok": False, "error": "this project has no repository linked."}
    path = Path(str(linked["path"]))
    url = str(linked["repo_url"])
    branch = str(linked.get("branch") or "")
    publish_progress(project_id, "cloning", f"Cloning {scrub(url)} into {path}")
    try:
        result = await clone(
            url, path, branch, on_line=lambda line: publish_progress(project_id, "cloning", line)
        )
    except GitError as exc:
        message = scrub(exc)
        publish_progress(project_id, "error", message)
        info = {**empty_status(path), "error": message}
        await _record_status(project_id, info)
        await notify_bus.notify(
            f"Could not clone {scrub(url)}",
            message,
            "error",
            {"type": "project", "id": int(project_id)},
        )
        return {"ok": False, "error": message, "path": str(path), "status": info}

    info = await status(path)
    if info.get("branch") and not branch:
        await db.run_db(store.set_project_repo, int(project_id), repo_branch=str(info["branch"]))
    await _record_status(project_id, info)
    publish_progress(project_id, "done", f"Cloned into {path}")
    await notify_bus.notify(
        f"Repository ready: {scrub(url)}",
        f"Cloned into {path} on branch {info.get('branch') or '?'}.",
        "info",
        {"type": "project", "id": int(project_id)},
    )
    return {"ok": True, "path": str(path), "status": info, "already": bool(result.get("already"))}


def start_clone_job(project_id: int) -> asyncio.Task[dict[str, Any]]:
    """Start (or join) the background clone for one project."""
    key = int(project_id)
    existing = _jobs.get(key)
    if existing is not None and not existing.done():
        return existing
    task = asyncio.create_task(clone_project(key), name=f"repo-clone-{key}")
    _jobs[key] = task
    task.add_done_callback(lambda done: _jobs.pop(key, None) if _jobs.get(key) is done else None)
    return task


async def clone_now_or_background(project_id: int, wait: float = FAST_CLONE_SECONDS) -> dict[str, Any]:
    """Wait up to ``wait`` seconds for the clone, then let it finish in the background.

    §25's "link + clone synchronously if fast (<20 s) else background", in one call: the
    caller gets ``{"ok": …}`` when it finished and ``{"pending": True}`` when it did not.
    """
    task = start_clone_job(project_id)
    try:
        return await asyncio.wait_for(asyncio.shield(task), max(0.1, float(wait)))
    except (asyncio.TimeoutError, TimeoutError):
        return {"ok": False, "pending": True, "error": "", "status": None}


# --------------------------------------------------------------------------- #
# Reading the clone for the Administrator's planning prompt (§25)
# --------------------------------------------------------------------------- #

README_LINES = 60
TREE_ENTRIES = 40
README_NAMES = ("README.md", "README.rst", "README.txt", "README", "readme.md")


def repo_summary(path: Path | str) -> dict[str, Any]:
    """``{tree: [names], readme: str}`` — the first 60 README lines and the top level."""
    target = Path(path)
    out: dict[str, Any] = {"tree": [], "readme": "", "readme_path": ""}
    if not target.is_dir():
        return out
    try:
        entries = sorted(target.iterdir(), key=lambda item: (item.is_file(), item.name.lower()))
    except OSError as exc:  # pragma: no cover - unreadable clone
        logger.info("could not list %s: %s", target, exc)
        return out
    out["tree"] = [
        f"{item.name}/" if item.is_dir() else item.name
        for item in entries
        if item.name != ".git"
    ][:TREE_ENTRIES]
    for name in README_NAMES:
        candidate = target / name
        if candidate.is_file():
            try:
                text = candidate.read_text(encoding="utf-8", errors="replace")
            except OSError:  # pragma: no cover - unreadable README
                continue
            out["readme"] = "\n".join(text.splitlines()[:README_LINES]).strip()
            out["readme_path"] = name
            break
    return out


# --------------------------------------------------------------------------- #
# The ``git`` tool (v3.3 §25)
# --------------------------------------------------------------------------- #

TOOL_NAME = "git"

DESCRIPTION = (
    "Run git on the project's working copy. Actions: status, pull, checkout{branch,create?}, "
    "diff{staged?,path?}, log{n?}, add{paths}, commit{message}, push{set_upstream?}, "
    "branches, clone. Work on a branch and open a pull request with the `github` tool. "
    "push asks the user first; force pushing is never possible. "
    # The same guidance the v3.3 prompt block gives, so an agent whose stored system
    # prompt predates the repo link still knows how to work with it.
    + prompts.WORKER_REPO_HINT
)

SCHEMA: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "description": f"What to do. One of: {', '.join(ACTIONS)}."},
            "branch": {"type": "string", "description": "For checkout (and clone): the branch."},
            "create": {"type": "boolean", "description": "For checkout: create the branch first."},
            "staged": {"type": "boolean", "description": "For diff: show what is staged instead."},
            "path": {"type": "string", "description": "For diff: limit it to one file or folder."},
            "paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "For add: the paths to stage ('.' for everything).",
            },
            "message": {"type": "string", "description": "For commit: the commit message."},
            "n": {"type": "integer", "description": "For log: how many commits (default 20)."},
            "set_upstream": {
                "type": "boolean",
                "description": "For push: also set origin as the branch's upstream (default true).",
            },
            "url": {"type": "string", "description": "For clone: the repository (default: the project's)."},
        },
        "required": ["action"],
    },
}


def _guard_arguments(args: dict[str, Any]) -> None:
    """No force pushing, whatever the model puts in a string parameter (§25)."""
    blob = json.dumps(args or {}, default=str).lower()
    for needle in ("--force", "force-with-lease", "--mirror", "+refs/"):
        if needle in blob:
            raise GitError("force pushing and mirroring are never allowed.")


async def _repo_for(ctx: ToolContext) -> dict[str, Any]:
    from .. import db, store

    project_id = ctx.project_id
    linked = await db.run_db(store.get_project_repo, project_id) if project_id else None
    if linked is None:
        raise GitError(no_repo_message(ctx))
    return linked


async def run(ctx: ToolContext, args: dict[str, Any]) -> str:
    """The ``git`` tool handler: compact JSON out, ``[error] …`` on failure."""
    action = str((args or {}).get("action") or "").strip().lower()
    if action not in ACTIONS:
        given = f"'{action}'" if action else "no action"
        return f"[error] git: {given} is not an action. Use one of: {', '.join(ACTIONS)}."
    args = dict(args or {})
    try:
        _guard_arguments(args)
        linked = await _repo_for(ctx)
        payload = await _dispatch(ctx, action, linked, args)
    except GitError as exc:
        return f"[error] git {action}: {scrub(exc)}"
    except Exception as exc:  # noqa: BLE001 - a broken call must not kill the agent loop
        logger.warning("git %s failed: %s", action, scrub(exc))
        return f"[error] git {action}: {type(exc).__name__}: {scrub(exc)}"
    return json.dumps({"action": action, **payload}, default=str)


async def _dispatch(
    ctx: ToolContext, action: str, linked: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    path = Path(str(linked["path"]))
    project_id = int(linked["project_id"])
    if action == "clone":
        url = str(args.get("url") or linked["repo_url"])
        publish_progress(project_id, "cloning", f"Cloning {scrub(url)} into {path}")
        try:
            result = await clone(
                url,
                path,
                str(args.get("branch") or linked.get("branch") or ""),
                on_line=lambda line: publish_progress(project_id, "cloning", line),
            )
        except GitError as exc:
            publish_progress(project_id, "error", scrub(exc))
            raise
        info = await status(path)
        await _record_status(project_id, info)
        publish_progress(project_id, "done", f"Cloned into {path}")
        return {"ok": True, "path": str(path), "already": result.get("already"), "status": info}
    if not is_repo(path):
        raise GitError(
            f"the repository is not cloned yet at {path} — run git(action=\"clone\") first "
            "(or wait for the clone that is already running)."
        )
    if action == "status":
        info = await status(path)
        await _record_status(project_id, info)
        return {"ok": True, "status": info}
    if action == "pull":
        payload = await pull(path)
        await _record_status(project_id, payload["status"])
        return {"ok": True, **payload}
    if action == "checkout":
        payload = await checkout(path, str(args.get("branch") or ""), bool(args.get("create")))
        info = await status(path)
        await _record_status(project_id, info)
        return {"ok": True, **payload, "status": info}
    if action == "diff":
        return {"ok": True, **await diff(path, bool(args.get("staged")), str(args.get("path") or ""))}
    if action == "log":
        entries = await log(path, int(args.get("n") or 20))
        return {"ok": True, "count": len(entries), "commits": entries}
    if action == "add":
        payload = await add(path, args.get("paths") or args.get("path") or [])
        await _record_status(project_id, payload["status"])
        return {"ok": True, **payload}
    if action == "commit":
        payload = await commit(path, str(args.get("message") or ""))
        await _record_status(project_id, payload["status"])
        return {"ok": True, **payload}
    if action == "push":
        set_upstream = args.get("set_upstream")
        payload = await push(path, True if set_upstream is None else bool(set_upstream))
        await _record_status(project_id, payload["status"])
        return {"ok": True, **payload}
    # branches
    return {"ok": True, **await branches(path)}


#: Worker, lead and Administrator, group ``github``. **Not** ``safe``: ``push`` goes through the
#: approval gate (``approvals.reason_for``), which a safe tool would skip.
toolkit.register(
    SCHEMA,
    run,
    kinds=("worker", "lead", "administrator"),
    safe=False,
    group="github",
    tags=("github",),
)
