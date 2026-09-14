"""GitHub endpoints (v3.3 §25): connect a token, browse repos, link one to a project.

Importing this module is also what registers the ``github`` and ``git`` tools on the
toolkit — the same arrangement ``routers/vision.py`` uses for ``view_image``.

The service functions in the middle of the file (:func:`link_repo`, :func:`unlink_repo`,
:func:`repo_detail`, :func:`create_repo_for_project`, :func:`plan_context`) are the
single implementation of each operation. The endpoints below are thin wrappers, and
``operate_agentdesk``'s repo actions call exactly the same functions, so the tool and the
API can never drift apart.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import config, db, store
from ..events import bus
from ..runtime import github, gitops
from ..runtime.inbox import publish_state

log = logging.getLogger("agentdesk.routers.github")

router = APIRouter(prefix="/api", tags=["github"])

#: §25: asking GitHub for the PR/issue counts must never fail (or slow down) the repo
#: endpoint — it is best-effort behind this deadline.
COUNTS_TIMEOUT = 5.0


class ConnectIn(BaseModel):
    token: str = ""


class RepoLinkIn(BaseModel):
    repo_url: str = ""
    branch: str = ""
    clone: bool = True


class RepoCreateIn(BaseModel):
    name: str = ""
    private: bool = True
    description: str = ""
    clone: bool = True


# --------------------------------------------------------------------------- #
# Connection
# --------------------------------------------------------------------------- #


async def verify_token(token: str = "") -> dict[str, Any]:
    """Ping ``/user`` with a token. Never raises; the error is part of the payload."""
    candidate = str(token or config.get_settings().github_token or "").strip()
    if not candidate:
        return {"ok": False, "error": "No GitHub token is configured.", "login": "", "name": "", "avatar_url": ""}
    try:
        user = await github.client(candidate).verify()
    except github.GitHubError as exc:
        return {"ok": False, "error": github.scrub(exc, candidate), "login": "", "name": "", "avatar_url": ""}
    return {"ok": True, "error": "", **user}


@router.post("/github/connect")
async def connect_github(payload: ConnectIn) -> dict[str, Any]:
    """Paste a personal access token once: it is verified, then stored with the login."""
    token = str(payload.token or "").strip()
    if not token or token == config.MASK:
        token = str(config.get_settings().github_token or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="A GitHub token is required.")
    result = await verify_token(token)
    if not result["ok"]:
        # A bad token is a normal outcome of pasting, not a server error — the UI shows it.
        return {"configured": github.configured(), "verified": False, **result}
    config.update_settings({"github_token": token, "github_username": result["login"]})
    bus.publish("settings", settings=config.get_settings().redacted())
    return {"configured": True, "verified": True, **result}


@router.get("/github/status")
async def github_status() -> dict[str, Any]:
    """``{configured, login, name, avatar_url, verified, error}`` for the Settings card."""
    settings = config.get_settings()
    if not str(settings.github_token or "").strip():
        return {
            "configured": False,
            "verified": False,
            "login": "",
            "name": "",
            "avatar_url": "",
            "error": "",
            "token_page": github.TOKEN_PAGE,
            "clone_root": str(settings.github_clone_root or ""),
        }
    result = await verify_token()
    return {
        "configured": True,
        "verified": bool(result["ok"]),
        "login": result.get("login") or str(settings.github_username or ""),
        "name": result.get("name") or "",
        "avatar_url": result.get("avatar_url") or "",
        "error": result.get("error") or "",
        "token_page": github.TOKEN_PAGE,
        "clone_root": str(settings.github_clone_root or ""),
    }


@router.delete("/github/token")
async def disconnect_github() -> dict[str, Any]:
    """Forget the token (projects keep their repo links; git just stops authenticating)."""
    config.update_settings({"github_token": "", "github_username": ""})
    bus.publish("settings", settings=config.get_settings().redacted())
    return {"configured": False, "verified": False}


@router.get("/github/repos")
async def list_github_repos(q: str = "", limit: int = 50) -> list[dict[str, Any]]:
    """The token owner's repositories, for the "Your repositories" picker."""
    try:
        return await github.client().list_repos(q, max(1, min(int(limit or 50), 100)))
    except github.GitHubError as exc:
        raise HTTPException(status_code=400, detail=github.scrub(exc)) from exc


# --------------------------------------------------------------------------- #
# Service functions (shared with operate_agentdesk)
# --------------------------------------------------------------------------- #


async def _project_or_404(project_id: int) -> dict[str, Any]:
    project = await db.run_db(store.get_project, int(project_id))
    if project is None:
        raise LookupError(f"there is no project {project_id}.")
    return project


async def repo_payload(project_id: int, refresh: bool = True, counts: bool = False) -> dict[str, Any]:
    """The ``ProjectRepo`` shape the UI reads, from the stored link plus a live status.

    Every repo endpoint returns this (with its own extra keys on top), so the Repo tab can
    render from whatever call it just made instead of re-fetching.
    """
    linked = await db.run_db(store.get_project_repo, int(project_id))
    if linked is None:
        return {"linked": False, "project_id": int(project_id), "repo_url": "", "status": gitops.empty_status()}
    path = Path(str(linked["path"]))
    info = await gitops.status(path) if refresh else dict(linked.get("status") or gitops.empty_status(path))
    if refresh and info.get("cloned"):
        await db.run_db(store.set_repo_status, int(project_id), info)
    cloning = gitops.job_running(int(project_id))
    owner, name = github.try_parse_repo(str(linked["repo_url"]))
    extra = await _counts(str(linked["repo_url"])) if counts else {}
    return {
        "linked": True,
        "project_id": int(project_id),
        "repo_url": linked["repo_url"],
        "owner": owner,
        "name": name,
        "html_url": github.html_url(str(linked["repo_url"])),
        "branch": info.get("branch") or linked.get("branch") or "",
        "path": str(path),
        "status": {**info, "cloning": cloning},
        "cloning": cloning,
        "open_prs": extra.get("open_prs"),
        "open_issues": extra.get("open_issues"),
    }


async def link_repo(
    project_id: int, repo_url: str, branch: str = "", clone: bool = True, wait: float | None = None
) -> dict[str, Any]:
    """Link a repository to a project and (by default) start cloning it.

    ``wait`` seconds waits for a fast clone before handing it to the background job —
    that is how project creation gets a README to plan from (§25).
    """
    await _project_or_404(project_id)
    url = str(repo_url or "").strip()
    if not url:
        raise ValueError("A repository URL (or owner/name) is required.")
    owner, name = github.try_parse_repo(url)
    stored = f"{github.WEB_BASE}/{owner}/{name}" if owner else url
    project = await db.run_db(
        store.set_project_repo, int(project_id), repo_url=stored, repo_branch=str(branch or "").strip()
    )
    if project is None:  # pragma: no cover - resolved above
        raise LookupError(f"there is no project {project_id}.")
    bus.publish("project", project=project)
    await publish_state()

    outcome: dict[str, Any] = {"cloned": False, "clone_error": ""}
    if clone:
        if wait is None:
            gitops.start_clone_job(int(project_id))
        else:
            result = await gitops.clone_now_or_background(int(project_id), wait)
            outcome["cloned"] = bool(result.get("ok"))
            outcome["clone_error"] = str(result.get("error") or "")
    return {**await repo_payload(project_id, refresh=bool(outcome["cloned"])), "ok": True, **outcome}


def _remove_clone(path: Path) -> bool:
    """Delete a clone, but only when it really is one — never an arbitrary folder."""
    if not path.is_dir() or not gitops.is_repo(path):
        return False
    shutil.rmtree(path, ignore_errors=True)
    return not path.exists()


async def unlink_repo(project_id: int, delete_files: bool = False) -> dict[str, Any]:
    """Unlink the repository, optionally deleting the clone (destructive)."""
    linked = await db.run_db(store.get_project_repo, int(project_id))
    if linked is None:
        await _project_or_404(project_id)
        return {"ok": True, "project_id": int(project_id), "was_linked": False, "deleted": False}
    path = Path(str(linked["path"]))
    deleted = await asyncio.to_thread(_remove_clone, path) if delete_files else False
    project = await db.run_db(store.clear_project_repo, int(project_id))
    if project is not None:
        bus.publish("project", project=project)
        await publish_state()
    return {
        "ok": True,
        "project_id": int(project_id),
        "was_linked": True,
        "repo_url": linked["repo_url"],
        "deleted": deleted,
        "path": str(path),
    }


async def _counts(repo_url: str) -> dict[str, int]:
    """Open PR / issue counts, best-effort behind :data:`COUNTS_TIMEOUT` (§25)."""
    owner, name = github.try_parse_repo(repo_url)
    if not owner or not github.configured():
        return {}
    try:
        return await asyncio.wait_for(github.client().counts(owner, name), COUNTS_TIMEOUT)
    except (asyncio.TimeoutError, TimeoutError):
        log.info("GitHub counts for %s/%s timed out after %ss", owner, name, COUNTS_TIMEOUT)
    except github.GitHubError as exc:
        log.info("GitHub counts for %s/%s failed: %s", owner, name, exc)
    except Exception as exc:  # noqa: BLE001 - this endpoint must never fail on GitHub
        log.warning("GitHub counts for %s/%s failed: %s", owner, name, github.scrub(exc))
    return {}


async def repo_detail(project_id: int) -> dict[str, Any]:
    """What ``GET /api/projects/{id}/repo`` returns: fresh status + best-effort counts."""
    linked = await db.run_db(store.get_project_repo, int(project_id))
    if linked is None:
        await _project_or_404(project_id)
        return {"linked": False, "project_id": int(project_id), "repo_url": ""}
    return await repo_payload(project_id, refresh=True, counts=True)


async def create_repo_for_project(
    project_id: int, name: str, private: bool = True, description: str = "", clone: bool = True
) -> dict[str, Any]:
    """Create a repository on GitHub, link it to the project and clone it (§25)."""
    project = await _project_or_404(project_id)
    repo_name = str(name or "").strip() or _slug(str(project.get("name") or f"project-{project_id}"))
    created = await github.client().create_repo(
        repo_name, private, description or str(project.get("goal") or "")
    )
    linked = await link_repo(
        project_id, created.get("full_name") or repo_name, created.get("default_branch") or "", clone
    )
    return {**linked, "created": created}


async def plan_context(repo_url: str, path: Path | str, branch: str = "") -> str:
    """The repo block §25 puts in the Administrator's planning instructions.

    ``"Repository: <url> (cloned at repo/). Top-level files: … README summary: …"`` — and
    just the first line when the clone has not landed yet.
    """
    url = str(repo_url or "").strip()
    if not url:
        return ""
    target = Path(path) if path else None
    where = "repo/ inside the project workspace"
    lines = [f"Repository: {url} (cloned at {where}{', branch ' + branch if branch else ''})."]
    summary = (
        await asyncio.to_thread(gitops.repo_summary, target)
        if target is not None and gitops.is_repo(target)
        else {"tree": [], "readme": ""}
    )
    if summary["tree"]:
        lines.append("Top-level files: " + ", ".join(summary["tree"]))
    if summary["readme"]:
        lines.append("README summary:\n" + summary["readme"])
    if not summary["tree"] and not summary["readme"]:
        lines.append("The clone is still running — read the files with `git`/`read_file` once it lands.")
    return "\n".join(lines)


def _slug(text: str) -> str:
    keep = [char if char.isalnum() or char in "-_." else "-" for char in str(text or "").strip().lower()]
    return "".join(keep).strip("-._") or "project"


# --------------------------------------------------------------------------- #
# Project repo endpoints
# --------------------------------------------------------------------------- #


def _resolve(exc: Exception) -> HTTPException:
    if isinstance(exc, LookupError):
        return HTTPException(status_code=404, detail=str(exc))
    return HTTPException(status_code=400, detail=github.scrub(exc))


@router.post("/projects/{project_id}/repo")
async def link_project_repo(project_id: int, payload: RepoLinkIn) -> dict[str, Any]:
    try:
        return await link_repo(project_id, payload.repo_url, payload.branch, payload.clone)
    except (LookupError, ValueError, github.GitHubError, gitops.GitError) as exc:
        raise _resolve(exc) from exc


@router.delete("/projects/{project_id}/repo")
async def unlink_project_repo(project_id: int, delete_files: bool = False) -> dict[str, Any]:
    try:
        return await unlink_repo(project_id, delete_files)
    except LookupError as exc:
        raise _resolve(exc) from exc


@router.get("/projects/{project_id}/repo")
async def get_project_repo(project_id: int) -> dict[str, Any]:
    try:
        return await repo_detail(project_id)
    except LookupError as exc:
        raise _resolve(exc) from exc


@router.post("/projects/{project_id}/repo/sync")
async def sync_project_repo(project_id: int) -> dict[str, Any]:
    """Pull the linked repository (cloning it first when it is not there yet)."""
    linked = await _linked_or_404(project_id)
    path = Path(str(linked["path"]))
    if not gitops.is_repo(path):
        result = await gitops.clone_project(int(project_id))
        if not result.get("ok"):
            raise HTTPException(status_code=400, detail=result.get("error") or "the clone failed.")
        return {**await repo_payload(project_id), "ok": True, "cloned": True, "output": ""}
    try:
        payload = await gitops.pull(path)
    except gitops.GitError as exc:
        raise HTTPException(status_code=400, detail=github.scrub(exc)) from exc
    await db.run_db(store.set_repo_status, int(project_id), payload["status"])
    project = await db.run_db(store.get_project, int(project_id))
    if project is not None:
        bus.publish("project", project=project)
    return {
        **await repo_payload(project_id, refresh=False),
        "ok": True,
        "cloned": False,
        "output": payload["output"],
        "status": {**payload["status"], "cloning": False},
    }


@router.get("/projects/{project_id}/repo/log")
async def project_repo_log(project_id: int, n: int = 20) -> list[dict[str, Any]]:
    """The commit log, newest first — ``[]`` while the clone has not landed yet."""
    linked = await _linked_or_404(project_id)
    path = Path(str(linked["path"]))
    if not gitops.is_repo(path):
        return []
    try:
        return await gitops.log(path, n)
    except gitops.GitError as exc:
        raise HTTPException(status_code=400, detail=github.scrub(exc)) from exc


@router.get("/projects/{project_id}/repo/prs")
async def project_repo_prs(project_id: int, state: str = "open") -> list[dict[str, Any]]:
    owner, name = await _github_repo_or_404(project_id)
    try:
        return await github.client().list_prs(owner, name, state)
    except github.GitHubError as exc:
        raise HTTPException(status_code=400, detail=github.scrub(exc)) from exc


@router.get("/projects/{project_id}/repo/issues")
async def project_repo_issues(project_id: int, state: str = "open") -> list[dict[str, Any]]:
    owner, name = await _github_repo_or_404(project_id)
    try:
        return await github.client().list_issues(owner, name, state)
    except github.GitHubError as exc:
        raise HTTPException(status_code=400, detail=github.scrub(exc)) from exc


@router.post("/projects/{project_id}/repo/create")
async def create_project_repo(project_id: int, payload: RepoCreateIn) -> dict[str, Any]:
    try:
        return await create_repo_for_project(
            project_id, payload.name, payload.private, payload.description, payload.clone
        )
    except (LookupError, ValueError, github.GitHubError) as exc:
        raise _resolve(exc) from exc


async def _linked_or_404(project_id: int) -> dict[str, Any]:
    linked = await db.run_db(store.get_project_repo, int(project_id))
    if linked is None:
        if await db.run_db(store.get_project, int(project_id)) is None:
            raise HTTPException(status_code=404, detail=f"There is no project {project_id}.")
        raise HTTPException(status_code=404, detail="This project has no repository linked.")
    return linked


async def _github_repo_or_404(project_id: int) -> tuple[str, str]:
    linked = await _linked_or_404(project_id)
    owner, name = github.try_parse_repo(str(linked["repo_url"]))
    if not owner:
        raise HTTPException(
            status_code=400, detail=f"{linked['repo_url']} is not a GitHub repository."
        )
    return owner, name
