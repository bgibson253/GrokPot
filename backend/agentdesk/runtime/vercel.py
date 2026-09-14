"""Vercel REST client, the deploy engine and the ``vercel`` agent tool (v4.0 §32).

Three layers, top to bottom:

* :class:`VercelClient` — one method per Vercel API call GrokPot makes, built on an
  ``httpx.AsyncClient`` whose **transport is injectable** (``TRANSPORT``): the tests drive
  the whole surface through an ``httpx.MockTransport`` with no network at all. Every
  method raises :class:`VercelError` (never an httpx exception) and every message has
  been through :func:`scrub`.
* The **engine** — :func:`link_project`, :func:`deploy`, :func:`list_deployments`,
  :func:`cancel_deployment` … — the single implementation of each operation. The REST
  endpoints (``routers/vercel.py``), ``operate_agentdesk`` and the agent tool all call
  these, so the three can never drift apart.
* The ``vercel`` **tool**: :func:`run`, registered on the toolkit for workers, leads and
  the Administrator, hidden until a token is pasted.

Two rules hold everywhere in this module:

* **Secrets never leak.** The token and every environment-variable value stay out of
  errors, log lines, traces and tool results (``tools.redact_arguments`` covers the
  ``tool_call`` trace and the approval row; nothing here ever echoes a value back).
* **Nothing raises at the tool boundary, and no background task ever raises.**
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from .. import config, db, store
from ..events import bus
from . import github, notify, prompts, toolkit
from .inbox import publish_state

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .tools import ToolContext

log = logging.getLogger("agentdesk.vercel")

#: ``AGENTDESK_VERCEL_API`` points the client at a stand-in server (the browser e2e
#: harness uses it); production leaves it unset.
API_BASE = os.environ.get("AGENTDESK_VERCEL_API", "").strip() or "https://api.vercel.com"
WEB_BASE = "https://vercel.com"
#: Where the user creates a personal access token (``vcp_…``). A URL, not a secret.
TOKEN_PAGE = "https://vercel.com/account/tokens"  # noqa: S105
#: Installing this on a repository is what lets Vercel deploy it from git.
GITHUB_APP_URL = "https://github.com/apps/vercel"
TIMEOUT = 30.0

#: Substituted for a secret wherever text could be shown to a person or a model.
REDACTED = "[redacted]"

#: A transport used when a caller does not pass one. Tests set this to an
#: ``httpx.MockTransport``; in production it stays ``None`` (httpx's own transport).
TRANSPORT: httpx.AsyncBaseTransport | None = None

NOT_CONNECTED = "Vercel is not connected — Settings → General → Connect Vercel"

STATES: tuple[str, ...] = ("QUEUED", "INITIALIZING", "BUILDING", "READY", "ERROR", "CANCELED")
FINAL_STATES: frozenset[str] = frozenset({"READY", "ERROR", "CANCELED"})
TARGETS: tuple[str, ...] = ("production", "preview")
SOURCES: tuple[str, ...] = ("auto", "git", "files")
ENV_TARGETS: tuple[str, ...] = ("production", "preview", "development")

#: The watcher polls every 2 s, backing off to 5 s after a minute, for at most 20 minutes.
POLL_INTERVAL = 2.0
SLOW_POLL_INTERVAL = 5.0
SLOW_AFTER = 60.0
WATCH_TIMEOUT = 20 * 60.0
#: Consecutive failed polls before the watcher gives up (a revoked token, Vercel down).
MAX_POLL_FAILURES = 10
#: How long the agent tool waits for a deployment when asked to (``wait: true``).
TOOL_WAIT_TIMEOUT = 10 * 60.0

#: Vercel's own limits for a files deployment.
MAX_FILE_BYTES = 100 * 1024 * 1024
MAX_TOTAL_BYTES = 500 * 1024 * 1024
UPLOAD_CONCURRENCY = 8
#: Vercel's default ignore list (what the CLI skips), applied to every path segment.
DEFAULT_IGNORE: tuple[str, ...] = (
    ".git",
    ".hg",
    ".svn",
    ".cache",
    "node_modules",
    ".next",
    ".now",
    ".vercel",
    ".npmignore",
    ".dockerignore",
    ".gitignore",
    ".*.swp",
    ".DS_Store",
    ".wafpicke-*",
    ".lock-wscript",
    "npm-debug.log",
    "config.gypi",
    "CVS",
    "venv",
    ".venv",
    "__pycache__",
    # Local env files would be served as plain files by a static deployment.
    ".env.local",
    ".env.*.local",
)
VERCELIGNORE = ".vercelignore"

#: Build-log lines kept per deployment (and returned by ``GET /api/deployments/{id}``).
LOG_LINES = 200
TOOL_LOG_LINES = 100
FAILURE_LOG_LINES = 30

#: ``package.json`` dependency -> Vercel framework preset, checked in this order (a
#: SvelteKit or Astro app also depends on vite, so the frameworks come first).
FRAMEWORK_DEPENDENCIES: tuple[tuple[str, str], ...] = (
    ("next", "nextjs"),
    ("nuxt", "nuxt"),
    ("@sveltejs/kit", "sveltekit"),
    ("astro", "astro"),
    ("@remix-run/react", "remix"),
    ("@remix-run/dev", "remix"),
    ("gatsby", "gatsby"),
    ("react-scripts", "create-react-app"),
    ("vite", "vite"),
    ("vue", "vue"),
    ("svelte", "svelte"),
)

_ENV_KEY_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")
_SLUG_RE = re.compile(r"[^a-z0-9._-]+")
#: ``vcp_…`` / ``vca_…`` tokens and ``vck_…`` AI Gateway keys, recognised by shape.
_TOKEN_LIKE_RE = re.compile(r"\b(vc[pak]_[A-Za-z0-9]{8,})\b")
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}")
_TOKEN_QUERY_RE = re.compile(r"(?i)([?&]token=)[^&\s'\"]+")


class VercelError(Exception):
    """Anything that went wrong talking to Vercel, already scrubbed of the token.

    ``status`` is the HTTP status when there was one and ``code`` Vercel's error code
    (or one of ours, e.g. ``repo_not_accessible``) so callers can branch without
    parsing the message.
    """

    def __init__(self, message: str, status: int | None = None, code: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class DeploymentBusy(VercelError):
    """A second deployment was asked for while one is still building (409)."""

    def __init__(self, message: str = "a deployment is already building — cancel it first.") -> None:
        super().__init__(message, status=409, code="busy")


# --------------------------------------------------------------------------- #
# Secret hygiene
# --------------------------------------------------------------------------- #


def _configured_token() -> str:
    try:
        return str(config.get_settings().vercel_token or "").strip()
    except Exception as exc:  # noqa: BLE001 - scrubbing must work even with no settings
        log.debug("could not read the Vercel token while scrubbing: %s", exc)
        return ""


def _configured_team() -> str:
    try:
        return str(config.get_settings().vercel_team_id or "").strip()
    except Exception:  # noqa: BLE001 - defensive, same as above
        return ""


def _configured_gateway_key() -> str:
    try:
        return str(config.get_settings().vercel_ai_gateway_api_key or "").strip()
    except Exception:  # noqa: BLE001 - defensive
        return ""


def scrub(text: Any, token: str = "") -> str:
    """Remove the configured token (and anything token-shaped) from ``text``.

    Called on every error, every log line and every tool result. ``token`` is for a
    token that is not (yet) saved, such as the one ``POST /api/vercel/connect`` verifies.
    """
    out = str(text if text is not None else "")
    for secret in (token, _configured_token(), _configured_gateway_key()):
        secret = str(secret or "").strip()
        if len(secret) >= 8 and secret in out:
            out = out.replace(secret, REDACTED)
    out = _BEARER_RE.sub(f"Bearer {REDACTED}", out)
    out = _TOKEN_QUERY_RE.sub(rf"\g<1>{REDACTED}", out)
    return _TOKEN_LIKE_RE.sub(REDACTED, out)


def configured() -> bool:
    return bool(_configured_token())


# --------------------------------------------------------------------------- #
# Normalised shapes
# --------------------------------------------------------------------------- #


def _iso(value: Any) -> str | None:
    """Vercel's millisecond timestamps (or an ISO string) as UTC ISO with offset, else ``None``.

    The offset matters: a bare ``2026-09-12T13:22:00`` is read as local time by
    the browser, so deploy times showed the UTC clock.
    """
    if value in (None, "", 0):
        return None
    if isinstance(value, (int, float)):
        try:
            stamp = datetime.fromtimestamp(float(value) / 1000.0, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
        return stamp.isoformat()
    text = str(value)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _project_summary(row: dict[str, Any]) -> dict[str, Any]:
    """``ProjectSummary {id, name, framework, link, production_url, updated_at}``."""
    row = row if isinstance(row, dict) else {}
    name = str(row.get("name") or "")
    raw_link = row.get("link") if isinstance(row.get("link"), dict) else {}
    link: dict[str, Any] | None = None
    if raw_link.get("repo") or raw_link.get("org"):
        link = {
            "type": str(raw_link.get("type") or "github"),
            "org": str(raw_link.get("org") or ""),
            "repo": str(raw_link.get("repo") or ""),
            "production_branch": str(raw_link.get("productionBranch") or ""),
        }
    aliases: list[str] = []
    targets = row.get("targets") if isinstance(row.get("targets"), dict) else {}
    production = targets.get("production") if isinstance(targets.get("production"), dict) else {}
    for item in list(production.get("alias") or []) + list(row.get("alias") or []):
        if isinstance(item, dict):
            item = item.get("domain") or item.get("alias") or ""
        text = str(item or "").strip()
        if text and text not in aliases:
            aliases.append(text)
    production_url = f"https://{aliases[0]}" if aliases else (f"https://{name}.vercel.app" if name else "")
    return {
        "id": str(row.get("id") or ""),
        "name": name,
        "framework": str(row.get("framework") or "") or None,
        "link": link,
        "production_url": production_url,
        "updated_at": _iso(row.get("updatedAt") or row.get("createdAt")),
    }


def _deployment_summary(row: dict[str, Any]) -> dict[str, Any]:
    """``Deployment {id, url, inspector_url, state, target, source, ref, sha, …}``."""
    row = row if isinstance(row, dict) else {}
    url = str(row.get("url") or "")
    if url and "://" not in url:
        url = f"https://{url}"
    state = str(row.get("readyState") or row.get("state") or "QUEUED").upper()
    target = str(row.get("target") or "preview").lower()
    meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
    git_source = row.get("gitSource") if isinstance(row.get("gitSource"), dict) else {}
    ref = str(meta.get("githubCommitRef") or meta.get("gitlabCommitRef") or git_source.get("ref") or "")
    sha = str(meta.get("githubCommitSha") or meta.get("gitlabCommitSha") or git_source.get("sha") or "")
    source = "git" if (git_source or ref or sha or meta.get("githubOrg") or meta.get("githubRepo")) else "files"
    return {
        "id": str(row.get("id") or row.get("uid") or ""),
        "url": url,
        "inspector_url": str(row.get("inspectorUrl") or ""),
        "state": state,
        "target": "production" if target == "production" else "preview",
        "source": source,
        "ref": ref,
        "sha": sha,
        "created_at": _iso(row.get("createdAt") or row.get("created")),
        "ready_at": _iso(row.get("ready")),
        "error": str(row.get("errorMessage") or ""),
        "meta": meta,
    }


def _event_summary(row: dict[str, Any]) -> dict[str, Any] | None:
    """One build-log event as ``{text, created, type}``, or ``None`` when it has no text."""
    if not isinstance(row, dict):
        return None
    payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
    text = row.get("text")
    if text is None:
        text = payload.get("text")
    if text is None:
        return None
    return {
        "text": str(text).rstrip("\n"),
        "created": row.get("created") if row.get("created") is not None else payload.get("date"),
        "type": str(row.get("type") or ""),
    }


def _env_row(row: dict[str, Any]) -> dict[str, Any]:
    """``{id, key, target, type, updated_at}`` — never the value."""
    row = row if isinstance(row, dict) else {}
    target = row.get("target")
    if isinstance(target, str):
        target = [target]
    return {
        "id": str(row.get("id") or ""),
        "key": str(row.get("key") or ""),
        "target": [str(t) for t in (target or []) if str(t)],
        "type": str(row.get("type") or ""),
        "updated_at": _iso(row.get("updatedAt") or row.get("createdAt")),
    }


def _domain_row(row: dict[str, Any]) -> dict[str, Any]:
    row = row if isinstance(row, dict) else {}
    return {
        "name": str(row.get("name") or ""),
        "verified": bool(row.get("verified")),
        "redirect": str(row.get("redirect") or "") or None,
    }


# --------------------------------------------------------------------------- #
# The client
# --------------------------------------------------------------------------- #


class VercelClient:
    """Vercel REST, one method per thing GrokPot does.

    ``transport`` is the seam the tests use: pass an ``httpx.MockTransport`` and no
    socket is ever opened. Every request adds ``?teamId=`` when a team is selected
    (``settings.vercel_team_id``); a team-scoped token does not need it, but it is
    harmless there.
    """

    def __init__(
        self,
        token: str = "",
        *,
        team_id: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url: str = API_BASE,
        timeout: float = TIMEOUT,
    ) -> None:
        self.token = str(token or "")
        self.team_id = str(team_id if team_id is not None else _configured_team()).strip()
        self.base_url = str(base_url or API_BASE).rstrip("/")
        self.timeout = float(timeout)
        self._transport = transport if transport is not None else TRANSPORT

    # -- plumbing ---------------------------------------------------------- #

    def headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": "GrokPot"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    @asynccontextmanager
    async def _open(self) -> AsyncIterator[httpx.AsyncClient]:
        async with httpx.AsyncClient(
            base_url=self.base_url,
            headers=self.headers(),
            timeout=self.timeout,
            transport=self._transport,
            follow_redirects=True,
        ) as client:
            yield client

    def _scrub(self, text: Any) -> str:
        return scrub(text, self.token)

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """One API call. Returns the decoded body (``{}`` when there is none)."""
        if not self.token:
            raise VercelError(NOT_CONNECTED + ".", status=None, code="not_connected")
        query = {key: value for key, value in (params or {}).items() if value not in (None, "")}
        if self.team_id:
            query.setdefault("teamId", self.team_id)
        try:
            async with self._open() as client:
                response = await client.request(
                    method.upper(),
                    path,
                    params=query,
                    json=json_body,
                    content=content,
                    headers=headers,
                )
        except httpx.TimeoutException as exc:
            raise VercelError(f"Vercel timed out after {self.timeout:.0f}s.", code="timeout") from exc
        except httpx.HTTPError as exc:
            raise VercelError(f"could not reach Vercel: {self._scrub(exc)}", code="unreachable") from exc
        if response.status_code >= 400:
            message, code = self._error(response)
            raise VercelError(message, status=response.status_code, code=code)
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise VercelError("Vercel returned a response that is not JSON.", code="bad_json") from exc

    def _error(self, response: httpx.Response) -> tuple[str, str]:
        status = response.status_code
        detail = ""
        code = ""
        try:
            body = response.json()
        except ValueError:
            body = None
            detail = response.text[:300]
        if isinstance(body, dict):
            error = body.get("error")
            if isinstance(error, dict):
                detail = str(error.get("message") or "")
                code = str(error.get("code") or "")
            elif isinstance(error, str):
                detail = error
            detail = detail or str(body.get("message") or "")
        detail = self._scrub(detail).strip()
        if status == 401:
            return "Vercel rejected the token (401) — reconnect Vercel in Settings.", code or "unauthorized"
        if status == 403:
            return (
                f"Vercel: no access (403): {detail or 'the token cannot reach this team or project.'}",
                code or "forbidden",
            )
        if status == 404:
            return f"Vercel: not found (404): {detail or 'check the project and your access.'}", code or "not_found"
        if status == 429:
            retry = str(response.headers.get("Retry-After") or "").strip()
            hint = f" — retry after {retry}s" if retry else ""
            return f"Vercel rate limit reached (429){hint}: {detail}".rstrip(": "), code or "rate_limited"
        return f"Vercel returned {status}: {detail}"[:600].rstrip(": "), code

    # -- identity ---------------------------------------------------------- #

    async def verify(self) -> dict[str, Any]:
        """``{id, username, email, name}`` for the token's owner (``GET /v2/user``)."""
        body = await self.request("GET", "/v2/user")
        user = body.get("user") if isinstance(body, dict) and isinstance(body.get("user"), dict) else body
        user = user if isinstance(user, dict) else {}
        username = str(user.get("username") or "").strip()
        if not username and not user.get("id"):
            raise VercelError("Vercel accepted the token but returned no user.", code="no_user")
        return {
            "id": str(user.get("id") or ""),
            "username": username,
            "email": str(user.get("email") or ""),
            "name": str(user.get("name") or "") or username,
        }

    async def teams(self) -> list[dict[str, Any]]:
        """``[{id, slug, name}]`` — the teams the token can act for (``GET /v2/teams``)."""
        body = await self.request("GET", "/v2/teams", params={"limit": 100})
        rows = body.get("teams") if isinstance(body, dict) else body
        out: list[dict[str, Any]] = []
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get("id"):
                out.append(
                    {
                        "id": str(row["id"]),
                        "slug": str(row.get("slug") or ""),
                        "name": str(row.get("name") or row.get("slug") or ""),
                    }
                )
        return out

    # -- projects ---------------------------------------------------------- #

    async def projects(self, q: str = "", limit: int = 50) -> list[dict[str, Any]]:
        """``[ProjectSummary]`` matching ``q`` (``GET /v10/projects?search=&limit=``)."""
        limit = max(1, min(int(limit or 50), 100))
        body = await self.request(
            "GET", "/v10/projects", params={"search": str(q or "").strip() or None, "limit": limit}
        )
        rows = body.get("projects") if isinstance(body, dict) else body
        return [_project_summary(row) for row in (rows if isinstance(rows, list) else []) if isinstance(row, dict)][
            :limit
        ]

    async def project(self, id_or_name: str) -> dict[str, Any]:
        ident = str(id_or_name or "").strip()
        if not ident:
            raise VercelError("a Vercel project id or name is required.", code="bad_request")
        return _project_summary(await self.request("GET", f"/v9/projects/{ident}"))

    async def create_project(
        self,
        name: str,
        framework: str | None = None,
        git_repo: str | None = None,
        root_directory: str | None = None,
    ) -> dict[str, Any]:
        """``POST /v11/projects`` — connected to ``git_repo`` (``owner/name``) when given.

        A 4xx that mentions the repository or the app installation becomes the friendly
        "Vercel cannot see owner/name" error (``code="repo_not_accessible"``) so callers
        can fall back to a plain project for folder deploys.
        """
        project_name = str(name or "").strip()
        if not project_name:
            raise VercelError("a project name is required.", code="bad_request")
        payload: dict[str, Any] = {"name": project_name}
        if framework:
            payload["framework"] = str(framework)
        if git_repo:
            payload["gitRepository"] = {"type": "github", "repo": str(git_repo)}
        if root_directory:
            payload["rootDirectory"] = str(root_directory)
        try:
            return _project_summary(await self.request("POST", "/v11/projects", json_body=payload))
        except VercelError as exc:
            if git_repo and exc.status is not None and 400 <= exc.status < 500 and _mentions_repo(str(exc)):
                raise VercelError(
                    f"Vercel cannot see {git_repo} — install the Vercel GitHub app for it "
                    f"({GITHUB_APP_URL}) or deploy the folder instead.",
                    status=exc.status,
                    code="repo_not_accessible",
                ) from exc
            raise

    # -- deployments ------------------------------------------------------- #

    async def deployments(self, project_id: str, limit: int = 20) -> list[dict[str, Any]]:
        """``[Deployment]`` newest first (``GET /v7/deployments?projectId=&limit=``)."""
        limit = max(1, min(int(limit or 20), 100))
        body = await self.request("GET", "/v7/deployments", params={"projectId": project_id, "limit": limit})
        rows = body.get("deployments") if isinstance(body, dict) else body
        return [
            _deployment_summary(row) for row in (rows if isinstance(rows, list) else []) if isinstance(row, dict)
        ][:limit]

    async def deployment(self, deployment_id: str) -> dict[str, Any]:
        return _deployment_summary(await self.request("GET", f"/v13/deployments/{deployment_id}"))

    async def events(self, deployment_id: str, since: int | None = None) -> list[dict[str, Any]]:
        """Build-log lines ``[{text, created, type}]`` (``GET /v3/deployments/{id}/events``)."""
        body = await self.request(
            "GET",
            f"/v3/deployments/{deployment_id}/events",
            params={"since": int(since) if since else None},
        )
        rows = body if isinstance(body, list) else (body.get("events") if isinstance(body, dict) else [])
        out: list[dict[str, Any]] = []
        for row in rows if isinstance(rows, list) else []:
            entry = _event_summary(row)
            if entry is not None:
                out.append(entry)
        return out

    async def cancel(self, deployment_id: str) -> dict[str, Any]:
        return _deployment_summary(await self.request("PATCH", f"/v12/deployments/{deployment_id}/cancel"))

    async def create_git_deployment(
        self,
        project: str,
        org: str,
        repo: str,
        ref: str,
        target: str | None = None,
        *,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """``POST /v13/deployments`` from a commit ref of the linked GitHub repository."""
        payload: dict[str, Any] = {
            "name": project,
            "project": project_id or project,
            "gitSource": {"type": "github", "org": org, "repo": repo, "ref": ref},
        }
        if target:
            payload["target"] = target
        return _deployment_summary(await self.request("POST", "/v13/deployments", json_body=payload))

    async def upload_file(self, sha1: str, data: bytes) -> dict[str, Any]:
        """``POST /v2/files`` — 200 whether the blob is new or already known (idempotent)."""
        await self.request(
            "POST",
            "/v2/files",
            content=bytes(data),
            headers={
                "x-vercel-digest": str(sha1),
                "Content-Length": str(len(data)),
                "Content-Type": "application/octet-stream",
            },
        )
        return {"sha": str(sha1), "size": len(data)}

    async def create_files_deployment(
        self,
        project: str,
        files: list[dict[str, Any]],
        target: str | None = None,
        project_settings: dict[str, Any] | None = None,
        *,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """``POST /v13/deployments?skipAutoDetectionConfirmation=1`` from uploaded blobs."""
        payload: dict[str, Any] = {
            "name": project,
            "project": project_id or project,
            "files": [
                {"file": str(item["file"]), "sha": str(item["sha"]), "size": int(item["size"])} for item in files
            ],
        }
        if project_settings is not None:
            payload["projectSettings"] = dict(project_settings)
        if target:
            payload["target"] = target
        return _deployment_summary(
            await self.request(
                "POST", "/v13/deployments", params={"skipAutoDetectionConfirmation": "1"}, json_body=payload
            )
        )

    # -- environment variables --------------------------------------------- #

    async def env_list(self, project_id: str) -> list[dict[str, Any]]:
        """``[{id, key, target, type, updated_at}]`` — values are never returned."""
        body = await self.request("GET", f"/v10/projects/{project_id}/env")
        rows = body.get("envs") if isinstance(body, dict) else body
        return [_env_row(row) for row in (rows if isinstance(rows, list) else []) if isinstance(row, dict)]

    async def env_set(
        self, project_id: str, key: str, value: str, targets: list[str] | None = None
    ) -> dict[str, Any]:
        """Create (or replace) an encrypted variable; the same key with the same targets is replaced."""
        name = str(key or "").strip()
        if not _ENV_KEY_RE.match(name):
            raise VercelError(f"'{name}' is not a valid environment variable name.", code="bad_request")
        wanted = _env_targets(targets)
        for row in await self.env_list(project_id):
            if row["key"] == name and set(row["target"]) == set(wanted):
                await self.env_remove(project_id, row["id"])
        body = await self.request(
            "POST",
            f"/v10/projects/{project_id}/env",
            json_body={"key": name, "value": str(value), "type": "encrypted", "target": wanted},
        )
        created = body.get("created") if isinstance(body, dict) else body
        if isinstance(created, list):
            created = created[0] if created else {}
        failed = body.get("failed") if isinstance(body, dict) else None
        if isinstance(failed, list) and failed and not created:
            first = failed[0] if isinstance(failed[0], dict) else {}
            error = first.get("error") if isinstance(first.get("error"), dict) else {}
            raise VercelError(
                f"Vercel refused {name}: {self._scrub(error.get('message') or first or 'unknown error')}",
                code=str(error.get("code") or "env_failed"),
            )
        row = _env_row(created if isinstance(created, dict) else {})
        row["key"] = row["key"] or name
        row["target"] = row["target"] or wanted
        return row

    async def env_remove(self, project_id: str, env_id: str) -> dict[str, Any]:
        await self.request("DELETE", f"/v9/projects/{project_id}/env/{env_id}")
        return {"id": str(env_id), "removed": True}

    # -- domains, promote, rollback ----------------------------------------- #

    async def domains(self, project_id: str) -> list[dict[str, Any]]:
        body = await self.request("GET", f"/v9/projects/{project_id}/domains")
        rows = body.get("domains") if isinstance(body, dict) else body
        return [_domain_row(row) for row in (rows if isinstance(rows, list) else []) if isinstance(row, dict)]

    async def add_domain(self, project_id: str, name: str) -> dict[str, Any]:
        domain = str(name or "").strip().lower()
        if not domain or " " in domain or "/" in domain:
            raise VercelError(f"'{name}' is not a domain name.", code="bad_request")
        body = await self.request("POST", f"/v10/projects/{project_id}/domains", json_body={"name": domain})
        row = _domain_row(body if isinstance(body, dict) else {})
        row["name"] = row["name"] or domain
        return row

    async def promote(self, project_id: str, deployment_id: str) -> dict[str, Any]:
        await self.request("POST", f"/v10/projects/{project_id}/promote/{deployment_id}")
        return {"project_id": str(project_id), "deployment_id": str(deployment_id), "promoted": True}

    async def rollback(self, project_id: str, deployment_id: str) -> dict[str, Any]:
        await self.request("POST", f"/v1/projects/{project_id}/rollback/{deployment_id}")
        return {"project_id": str(project_id), "deployment_id": str(deployment_id), "rolled_back": True}


def client(
    token: str = "", *, team_id: str | None = None, transport: httpx.AsyncBaseTransport | None = None
) -> VercelClient:
    """A client for the configured token (or ``token`` when verifying a new one)."""
    return VercelClient(token or _configured_token(), team_id=team_id, transport=transport)


def _mentions_repo(text: str) -> bool:
    lowered = str(text or "").lower()
    return any(
        needle in lowered
        for needle in ("repositor", "installation", "integration", "github", "not accessible", "not found")
    )


def _env_targets(targets: Any) -> list[str]:
    """The env targets asked for (default: all three), validated."""
    if isinstance(targets, str):
        targets = [part.strip() for part in targets.split(",")]
    wanted = [str(t).strip().lower() for t in (targets or []) if str(t).strip()]
    if not wanted:
        return list(ENV_TARGETS)
    bad = sorted(set(wanted) - set(ENV_TARGETS))
    if bad:
        raise VercelError(
            f"unknown env target(s) {', '.join(bad)} — use {', '.join(ENV_TARGETS)}.", code="bad_request"
        )
    return list(dict.fromkeys(wanted))


# --------------------------------------------------------------------------- #
# Folder deploys: framework detection and the file walk
# --------------------------------------------------------------------------- #


def detect_framework(root: Path | str) -> str | None:
    """The Vercel framework preset a folder's ``package.json`` implies, else ``None``.

    ``None`` means "no build step we know of": an ``index.html``-only site is static,
    and an empty folder is nothing at all — :func:`describe_framework` tells the two apart
    for the UI.
    """
    package = Path(root) / "package.json"
    if not package.is_file():
        return None
    try:
        data = json.loads(package.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    dependencies: set[str] = set()
    for key in ("dependencies", "devDependencies", "peerDependencies"):
        block = data.get(key)
        if isinstance(block, dict):
            dependencies.update(str(name).strip().lower() for name in block)
    for dependency, framework in FRAMEWORK_DEPENDENCIES:
        if dependency in dependencies:
            return framework
    return None


def describe_framework(root: Path | str) -> str | None:
    """What the Deploy tab shows: the preset, ``"static"`` for an index.html site, else ``None``."""
    framework = detect_framework(root)
    if framework:
        return framework
    return "static" if (Path(root) / "index.html").is_file() else None


def deploy_root(project: dict[str, Any]) -> Path:
    """The folder a files deployment uploads (§32.1).

    ``vercel_deploy_root`` when the user set one; otherwise the repo clone when the
    project has one on disk, ``<workspace>/repo`` when that exists, else the workspace.
    """
    configured_root = str(project.get("vercel_deploy_root") or "").strip()
    if configured_root:
        return Path(configured_root).expanduser()
    workspace_path = str(project.get("workspace_path") or "").strip()
    workspace = (
        Path(workspace_path)
        if workspace_path
        else config.get_settings().resolved_workspace_root() / f"project-{int(project.get('id') or 0)}"
    )
    repo_path = str(project.get("repo_path") or "").strip()
    if str(project.get("repo_url") or "").strip() and repo_path and Path(repo_path).is_dir():
        return Path(repo_path)
    if (workspace / "repo").is_dir():
        return workspace / "repo"
    return workspace


def _ignore_rules(root: Path) -> tuple[list[str], list[str]]:
    """``(ignored, re-included)`` patterns: Vercel's defaults plus the folder's ``.vercelignore``."""
    patterns = list(DEFAULT_IGNORE)
    negated: list[str] = []
    path = root / VERCELIGNORE
    if path.is_file():
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("!"):
                negated.append(line[1:].strip())
            else:
                patterns.append(line)
    return patterns, negated


def _matches(pattern: str, relative: str, name: str, is_dir: bool) -> bool:
    """gitignore-style, good enough: a bare pattern matches any path segment, one with a
    slash matches the path from the root (and everything under it)."""
    text = str(pattern or "").strip()
    if not text:
        return False
    dir_only = text.endswith("/")
    text = text.rstrip("/")
    if dir_only and not is_dir:
        return False
    if text.startswith("/"):
        text = text.lstrip("/")
        return fnmatch.fnmatchcase(relative, text) or fnmatch.fnmatchcase(relative, f"{text}/*")
    if "/" in text:
        return fnmatch.fnmatchcase(relative, text) or fnmatch.fnmatchcase(relative, f"{text}/*")
    if fnmatch.fnmatchcase(name, text):
        return True
    return any(fnmatch.fnmatchcase(part, text) for part in relative.split("/")[:-1])


def _ignored(relative: str, name: str, is_dir: bool, patterns: list[str], negated: list[str]) -> bool:
    if any(_matches(pattern, relative, name, is_dir) for pattern in negated):
        return False
    return any(_matches(pattern, relative, name, is_dir) for pattern in patterns)


def _sha1(path: Path) -> str:
    digest = hashlib.sha1()  # noqa: S324 - Vercel's content-addressing uses SHA-1
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def collect_files(root: Path | str) -> list[tuple[str, Path, str, int]]:
    """Every file to upload as ``(relative path, path, sha1, size)``, sorted by path.

    Honours Vercel's default ignore list and a ``.vercelignore`` in the root (gitignore
    style: a ``!pattern`` re-includes a file, but never one inside an excluded folder),
    skips symlinks, and refuses a file over 100 MB or a folder over 500 MB with a clear
    error.
    """
    base = Path(root)
    if not base.is_dir():
        raise VercelError(f"the deploy folder {base} does not exist.", code="no_folder")
    patterns, negated = _ignore_rules(base)
    out: list[tuple[str, Path, str, int]] = []
    total = 0
    for current, dirs, files in os.walk(base):
        here = Path(current)
        keep: list[str] = []
        for name in sorted(dirs):
            relative = (here / name).relative_to(base).as_posix()
            if (here / name).is_symlink() or _ignored(relative, name, True, patterns, negated):
                continue
            keep.append(name)
        dirs[:] = keep
        for name in sorted(files):
            path = here / name
            relative = path.relative_to(base).as_posix()
            if path.is_symlink() or not path.is_file() or _ignored(relative, name, False, patterns, negated):
                continue
            size = path.stat().st_size
            if size > MAX_FILE_BYTES:
                raise VercelError(
                    f"{relative} is {size / (1024 * 1024):.0f} MB — Vercel accepts files up to 100 MB. "
                    f"Add it to {VERCELIGNORE} or leave it out of the deploy folder.",
                    code="too_large",
                )
            total += size
            if total > MAX_TOTAL_BYTES:
                raise VercelError(
                    f"the deploy folder {base} is over 500 MB — trim it (or use {VERCELIGNORE}) "
                    "before deploying.",
                    code="too_large",
                )
            out.append((relative, path, _sha1(path), size))
    if not out:
        raise VercelError(f"nothing to deploy: {base} has no files (after the ignore rules).", code="empty")
    return sorted(out, key=lambda item: item[0])


# --------------------------------------------------------------------------- #
# The engine: link, deploy, watch
# --------------------------------------------------------------------------- #

#: local deployment id -> the task polling it.
_watchers: dict[int, asyncio.Task[None]] = {}
#: project id -> the local deployment id currently building from GrokPot (one at a time).
_active: dict[int, int] = {}
#: local deployment id -> the last :data:`LOG_LINES` build-log lines seen by the watcher.
_logs: dict[int, list[str]] = {}


async def _project_or_404(project_id: int) -> dict[str, Any]:
    project = await db.run_db(store.get_project, int(project_id))
    if project is None:
        raise LookupError(f"there is no project {project_id}.")
    return project


async def _linked_project(project_id: int) -> dict[str, Any]:
    """The project, which must exist, with Vercel connected and a Vercel project linked."""
    project = await _project_or_404(project_id)
    if not configured():
        raise VercelError(NOT_CONNECTED + ".", code="not_connected")
    if not str(project.get("vercel_project_id") or "").strip():
        raise VercelError(
            f"{project['name']} is not linked to a Vercel project — link one first "
            "(the project's Deploy tab, or the vercel tool's link action).",
            code="not_linked",
        )
    return project


def _slug(text: str) -> str:
    """A Vercel project name from a project name: lower-case, ``[a-z0-9._-]``, ≤ 100 chars."""
    lowered = _SLUG_RE.sub("-", str(text or "").strip().lower())
    lowered = re.sub(r"-{2,}", "-", lowered).strip("-._")
    return (lowered or "project")[:100].strip("-._") or "project"


def _git_info(project: dict[str, Any], link: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """``{org, repo, branch}`` for the project's GitHub repository, else ``None``."""
    owner, name = github.try_parse_repo(str(project.get("repo_url") or ""))
    if not owner:
        return None
    branch = str(project.get("repo_branch") or "").strip() or str((link or {}).get("production_branch") or "")
    return {"org": owner, "repo": name, "branch": branch}


def _link_matches(project: dict[str, Any], summary: dict[str, Any] | None) -> bool:
    """Whether the Vercel project's git link is the GrokPot project's repository."""
    link = (summary or {}).get("link") or {}
    owner, name = github.try_parse_repo(str(project.get("repo_url") or ""))
    if not owner or not link:
        return False
    return (
        str(link.get("org") or "").lower() == owner.lower() and str(link.get("repo") or "").lower() == name.lower()
    )


def _name_taken(exc: VercelError) -> bool:
    lowered = str(exc).lower()
    return exc.status == 409 or "already exist" in lowered or "already taken" in lowered or exc.code == "conflict"


async def _create_for(
    api: VercelClient,
    project: dict[str, Any],
    name: str | None,
    framework: str | None,
    root: Path | None,
) -> dict[str, Any]:
    """Create the Vercel project for a GrokPot project (§32.1 ``create``).

    Named after the project (slugified, ``-2``/``-3`` on a clash), connected to the
    GitHub repository when there is one and the Vercel app can see it, else a plain
    project for folder deploys.
    """
    base = _slug(name or str(project.get("name") or f"project-{project.get('id')}"))
    owner, repo = github.try_parse_repo(str(project.get("repo_url") or ""))
    git_repo: str | None = f"{owner}/{repo}" if owner else None
    detected = framework or detect_framework(root or deploy_root(project))
    last_error: VercelError | None = None
    attempt = 1
    while attempt <= 5:
        candidate = base if attempt == 1 else f"{base}-{attempt}"
        try:
            return await api.create_project(candidate, framework=detected, git_repo=git_repo)
        except VercelError as exc:
            if git_repo and exc.code == "repo_not_accessible":
                log.info("Vercel cannot see %s — creating %s as a plain project instead", git_repo, candidate)
                git_repo = None
                continue
            if _name_taken(exc):
                last_error = exc
                attempt += 1
                continue
            raise
    raise VercelError(
        f"could not find a free name for {base} on Vercel: {last_error}",
        status=getattr(last_error, "status", None),
        code="conflict",
    )


async def link_project(
    project_id: int,
    *,
    vercel_project: str | None = None,
    create: bool = False,
    name: str | None = None,
    deploy_root: str | None = None,
    framework: str | None = None,
) -> dict[str, Any]:
    """Link a project to a Vercel project — an existing one, or one created for it."""
    project = await _project_or_404(project_id)
    if not configured():
        raise VercelError(NOT_CONNECTED + ".", code="not_connected")
    root: Path | None = None
    if str(deploy_root or "").strip():
        root = Path(str(deploy_root).strip()).expanduser()
        if not root.is_dir():
            raise VercelError(f"the deploy folder {root} does not exist.", code="no_folder")
    api = client()
    if str(vercel_project or "").strip():
        summary = await api.project(str(vercel_project).strip())
    elif create:
        summary = await _create_for(api, project, name, framework, root)
    else:
        raise VercelError(
            "pass vercel_project (an existing Vercel project id or name) or create: true.", code="bad_request"
        )
    updated = await db.run_db(
        store.set_project_vercel,
        int(project["id"]),
        summary["id"],
        summary["name"],
        summary["production_url"],
        str(root) if root is not None else "",
    )
    if updated is not None:
        bus.publish("project", project=updated)
    await publish_state()
    return await project_vercel(int(project["id"]), summary=summary)


async def unlink_project(project_id: int) -> dict[str, Any]:
    """Forget the link. Nothing on Vercel is deleted; the deployment history stays."""
    await _project_or_404(project_id)
    updated = await db.run_db(store.clear_project_vercel, int(project_id))
    if updated is not None:
        bus.publish("project", project=updated)
    await publish_state()
    return await project_vercel(int(project_id))


async def project_vercel(project_id: int, summary: dict[str, Any] | None = None) -> dict[str, Any]:
    """``ProjectVercel`` — never raises for a missing connection (``connected: false``)."""
    project = await _project_or_404(project_id)
    pid = int(project["id"])
    connected = configured()
    linked = bool(str(project.get("vercel_project_id") or "").strip())
    root = deploy_root(project)
    rows = await db.run_db(store.list_deployments, pid, 50)
    payload: dict[str, Any] = {
        "connected": connected,
        "linked": linked,
        "vercel_project_id": str(project.get("vercel_project_id") or "") or None,
        "vercel_project_name": str(project.get("vercel_project_name") or "") or None,
        "vercel_url": str(project.get("vercel_url") or "") or None,
        "deploy_root": str(root),
        "deploy_source": "files",
        "framework": describe_framework(root),
        "git": _git_info(project),
        "last_deployment": rows[0] if rows else None,
        "production_deployment": next(
            (row for row in rows if row["target"] == "production" and row["state"] == "READY"), None
        ),
        "error": "",
    }
    if not (connected and linked):
        return payload
    if summary is None:
        try:
            summary = await client().project(str(project["vercel_project_id"]))
        except VercelError as exc:
            payload["error"] = scrub(exc)
            return payload
    link = summary.get("link")
    if _link_matches(project, summary):
        payload["deploy_source"] = "git"
        payload["git"] = _git_info(project, link)
    payload["framework"] = payload["framework"] or summary.get("framework")
    payload["vercel_url"] = payload["vercel_url"] or summary.get("production_url") or None
    return payload


def _plan_source(
    project: dict[str, Any], summary: dict[str, Any], source: str, ref: str | None
) -> dict[str, str]:
    """git or files (§32.1): git when the Vercel project's link is the GrokPot repo."""
    link = summary.get("link") or {}
    matches = _link_matches(project, summary)
    if source in ("auto", "git") and matches:
        branch = str(ref or "").strip() or str(project.get("repo_branch") or "").strip()
        return {
            "source": "git",
            "org": str(link.get("org") or ""),
            "repo": str(link.get("repo") or ""),
            "ref": branch or str(link.get("production_branch") or "") or "main",
        }
    if source == "git":
        if link:
            # Asked for git explicitly: deploy the Vercel project's own repository.
            return {
                "source": "git",
                "org": str(link.get("org") or ""),
                "repo": str(link.get("repo") or ""),
                "ref": str(ref or "").strip() or str(link.get("production_branch") or "") or "main",
            }
        raise VercelError(
            f"the Vercel project {summary.get('name')} has no git repository connected — "
            "connect one on Vercel, or deploy the folder (source: files).",
            code="no_git_link",
        )
    return {"source": "files", "org": "", "repo": "", "ref": ""}


def _busy(project_id: int) -> bool:
    current = _active.get(int(project_id))
    if current is None:
        return False
    task = _watchers.get(current)
    return task is None or not task.done()


def _publish(row: dict[str, Any]) -> None:
    bus.publish("deployment", project_id=int(row["project_id"]), deployment=row)


def _publish_log(project_id: int, deployment_id: int, lines: list[str]) -> None:
    if not lines:
        return
    clean = [scrub(line) for line in lines]
    kept = _logs.setdefault(int(deployment_id), [])
    kept.extend(clean)
    if len(kept) > LOG_LINES:
        del kept[:-LOG_LINES]
    bus.publish("deployment_log", project_id=int(project_id), deployment_id=int(deployment_id), lines=clean)


async def _note(project_id: int, text: str, agent_id: int | None = None) -> None:
    """A system note in the project transcript (the Activity view); best-effort."""
    try:
        message = await db.run_db(
            store.add_message,
            content=scrub(text),
            role="system",
            channel="chat",
            project_id=int(project_id),
            from_agent_id=int(agent_id) if agent_id else None,
        )
        bus.publish("message", message=message)
    except Exception as exc:  # noqa: BLE001 - a note is never worth a failure
        log.warning("could not write the deployment note: %s", scrub(exc))


async def deploy(
    project_id: int,
    *,
    production: bool = False,
    source: str = "auto",
    ref: str | None = None,
    agent_id: int | None = None,
    task_id: int | None = None,
) -> dict[str, Any]:
    """Start a deployment and return its ``DeploymentRow`` (progress arrives over WS).

    Git when the Vercel project is connected to the GrokPot repository (or ``source``
    says so), else the deploy folder is hashed and uploaded. The row exists (``QUEUED``)
    before any upload starts; a background watcher then follows it to a final state.
    """
    project = await _linked_project(project_id)
    pid = int(project["id"])
    choice = str(source or "auto").strip().lower() or "auto"
    if choice not in SOURCES:
        raise VercelError(f"source must be one of {', '.join(SOURCES)}.", code="bad_request")
    if _busy(pid):
        raise DeploymentBusy()
    api = client()
    summary = await api.project(str(project["vercel_project_id"]))
    plan = _plan_source(project, summary, choice, ref)
    target = "production" if production else "preview"
    row = await db.run_db(
        store.add_deployment,
        project_id=pid,
        state="QUEUED",
        target=target,
        source=plan["source"],
        ref=plan["ref"],
        agent_id=agent_id,
        task_id=task_id,
    )
    local_id = int(row["id"])
    _active[pid] = local_id
    _publish(row)
    try:
        if plan["source"] == "git":
            created = await api.create_git_deployment(
                summary["name"],
                plan["org"],
                plan["repo"],
                plan["ref"],
                "production" if production else None,
                project_id=summary["id"],
            )
        else:
            created = await _deploy_files(api, project, summary, "production" if production else None)
    except asyncio.CancelledError:
        _active.pop(pid, None)
        raise
    except Exception as exc:  # noqa: BLE001 - the row records why, then the caller hears it
        message = scrub(exc)
        failed = await db.run_db(store.update_deployment, local_id, state="ERROR", error=message) or {
            **row,
            "state": "ERROR",
            "error": message,
        }
        _active.pop(pid, None)
        _publish(failed)
        await _note(pid, f"{target.capitalize()} deploy failed: {message}{await _who(agent_id)}", agent_id)
        if isinstance(exc, VercelError):
            raise
        raise VercelError(message) from exc
    row = await db.run_db(
        store.update_deployment,
        local_id,
        vercel_id=created["id"],
        url=created["url"],
        inspector_url=created["inspector_url"],
        state=created["state"] or "QUEUED",
        ref=created["ref"] or plan["ref"] or None,
        sha=created["sha"] or None,
    ) or row
    _publish(row)
    _start_watcher(local_id, pid)
    return row


async def _deploy_files(
    api: VercelClient, project: dict[str, Any], summary: dict[str, Any], target: str | None
) -> dict[str, Any]:
    """Hash the deploy folder, upload every blob (≤ 8 at a time) and create the deployment."""
    root = deploy_root(project)
    files = await asyncio.to_thread(collect_files, root)
    framework = detect_framework(root)
    unique: dict[str, Path] = {}
    for _relative, path, sha, _size in files:
        unique.setdefault(sha, path)
    semaphore = asyncio.Semaphore(UPLOAD_CONCURRENCY)

    async def push(sha: str, path: Path) -> None:
        async with semaphore:
            data = await asyncio.to_thread(path.read_bytes)
            await api.upload_file(sha, data)

    await asyncio.gather(*(push(sha, path) for sha, path in unique.items()))
    return await api.create_files_deployment(
        summary["name"],
        [{"file": relative, "sha": sha, "size": size} for relative, _path, sha, size in files],
        target,
        # The API requires the settings on a project's first deployment; harmless afterwards.
        {"framework": framework or None},
        project_id=summary["id"],
    )


def _agent_of(row: dict[str, Any]) -> int | None:
    """The agent that started a deployment row (``triggered_by.agent_id``), if any."""
    triggered = row.get("triggered_by") if isinstance(row.get("triggered_by"), dict) else {}
    agent_id = triggered.get("agent_id")
    return int(agent_id) if agent_id else None


async def _who(agent_id: int | None) -> str:
    """`` (agent X)`` for a note, or ``""`` when a person started it."""
    if not agent_id:
        return ""
    agent = await db.run_db(store.get_agent, int(agent_id))
    return f" (agent {agent['name']})" if agent else ""


def _start_watcher(deployment_id: int, project_id: int) -> asyncio.Task[None]:
    task = asyncio.create_task(_watch(deployment_id, project_id), name=f"vercel-watch-{deployment_id}")
    _watchers[deployment_id] = task
    task.add_done_callback(
        lambda done: _watchers.pop(deployment_id, None) if _watchers.get(deployment_id) is done else None
    )
    return task


async def _watch(deployment_id: int, project_id: int) -> None:
    """Follow one deployment to a final state. Never raises (it is a background task)."""
    try:
        await _watch_inner(deployment_id, project_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - a watcher must never take the loop down
        log.warning("deployment %s watcher failed: %s", deployment_id, scrub(exc))
    finally:
        if _active.get(project_id) == deployment_id:
            _active.pop(project_id, None)


async def _watch_inner(deployment_id: int, project_id: int) -> None:
    row = await db.run_db(store.get_deployment, deployment_id)
    if row is None or not row.get("vercel_id"):
        return
    api = client()
    loop = asyncio.get_running_loop()
    started = loop.time()
    state = str(row["state"])
    # Every (timestamp, text) pair already published: the API's ``since`` is only a hint
    # (inclusive or not), and two lines can share a millisecond.
    seen: set[tuple[Any, str]] = set()
    last_created: int | None = None
    failures = 0
    while True:
        current: dict[str, Any] | None = None
        try:
            current = await api.deployment(str(row["vercel_id"]))
            failures = 0
        except VercelError as exc:
            failures += 1
            log.info("deployment %s poll failed (%s in a row): %s", deployment_id, failures, exc)
            if failures >= MAX_POLL_FAILURES:
                row = (
                    await db.run_db(
                        store.update_deployment,
                        deployment_id,
                        error=f"GrokPot lost track of the build ({exc}) — check Vercel for the outcome.",
                    )
                    or row
                )
                _publish(row)
                return
        if current is not None:
            if current["state"] != state or (current["url"] and not row.get("url")):
                fields: dict[str, Any] = {
                    "state": current["state"],
                    "url": current["url"] or None,
                    "inspector_url": current["inspector_url"] or None,
                    "error": current["error"] or None,
                    "sha": current["sha"] or None,
                }
                if current["state"] == "READY":
                    fields["ready_at"] = current["ready_at"] or datetime.now(timezone.utc).replace(tzinfo=None)
                row = await db.run_db(store.update_deployment, deployment_id, **fields) or row
                state = str(row["state"])
                _publish(row)
            try:
                events = await api.events(str(row["vercel_id"]), since=last_created)
            except VercelError as exc:
                log.info("deployment %s events failed: %s", deployment_id, exc)
                events = []
            fresh: list[dict[str, Any]] = []
            for event in events:
                key = (event.get("created"), event["text"])
                if key in seen:
                    continue
                seen.add(key)
                fresh.append(event)
                if isinstance(event.get("created"), (int, float)):
                    last_created = max(int(event["created"]), last_created or 0)
            if fresh:
                _publish_log(project_id, deployment_id, [e["text"] for e in fresh])
        if state in FINAL_STATES:
            await _finished(row)
            return
        if loop.time() - started > WATCH_TIMEOUT:
            row = (
                await db.run_db(
                    store.update_deployment,
                    deployment_id,
                    error="GrokPot stopped watching after 20 minutes — check Vercel for the outcome.",
                )
                or row
            )
            _publish(row)
            return
        await asyncio.sleep(POLL_INTERVAL if loop.time() - started < SLOW_AFTER else SLOW_POLL_INTERVAL)


async def _finished(row: dict[str, Any]) -> None:
    """A final state landed: transcript note, notification, and the production URL."""
    pid = int(row["project_id"])
    project = await db.run_db(store.get_project, pid)
    if project is None:
        return
    who = await _who(_agent_of(row))
    production = row.get("target") == "production"
    label = "production" if production else "preview"
    state = str(row.get("state") or "")
    link = {"type": "project", "id": pid, "tab": "deploy"}
    if state == "READY":
        url = str(row.get("url") or "")
        if production:
            live = url
            try:
                summary = await client().project(str(project.get("vercel_project_id") or ""))
                live = summary.get("production_url") or url
            except VercelError as exc:
                log.info("could not refresh the production URL of project %s: %s", pid, exc)
            updated = await db.run_db(store.set_project_vercel, pid, url=live)
            if updated is not None:
                bus.publish("project", project=updated)
                await publish_state()
            await _note(pid, f"Deployed to production: {live}{who}", _agent_of(row))
            await notify.notify(
                f"Deployed {project['name']} to production", live, "info", {**link, "url": live}
            )
        else:
            await _note(pid, f"Deployed preview: {url}{who}", _agent_of(row))
            await notify.notify(f"Preview deployed: {project['name']}", url, "info", {**link, "url": url})
        return
    if state == "ERROR":
        error = str(row.get("error") or "the build failed — see the build log.")
        await _note(pid, f"{label.capitalize()} deploy failed: {error}{who}", _agent_of(row))
        inspector = str(row.get("inspector_url") or "")
        await notify.notify(
            f"Deploy failed: {project['name']}",
            error[:300],
            "error",
            {**link, "url": inspector} if inspector else link,
        )
        return
    await _note(pid, f"{label.capitalize()} deploy cancelled{who}.", _agent_of(row))


async def wait(deployment_id: int, timeout: float = TOOL_WAIT_TIMEOUT) -> dict[str, Any] | None:
    """The row once its watcher has finished (or after ``timeout`` seconds, as it is then)."""
    task = _watchers.get(int(deployment_id))
    if task is not None and not task.done():
        try:
            await asyncio.wait_for(asyncio.shield(task), max(0.1, float(timeout)))
        except (asyncio.TimeoutError, TimeoutError):
            pass
        except asyncio.CancelledError:
            # The watcher itself was cancelled (shutdown, or a cancel): the row says so.
            # A cancellation of *this* caller must carry on up.
            if not task.cancelled():
                raise
    return await db.run_db(store.get_deployment, int(deployment_id))


def watching(deployment_id: int) -> bool:
    task = _watchers.get(int(deployment_id))
    return task is not None and not task.done()


async def shutdown() -> None:
    """Cancel every watcher (the app lifespan calls this)."""
    tasks = list(_watchers.values())
    _watchers.clear()
    for task in tasks:
        task.cancel()
    for task in tasks:
        with suppress(BaseException):  # draining on shutdown
            await task
    _active.clear()
    _logs.clear()


# --------------------------------------------------------------------------- #
# The engine: deployments, cancel / promote / rollback, env, domains
# --------------------------------------------------------------------------- #


async def list_deployments(project_id: int, limit: int = store.DEPLOYMENT_LIMIT) -> list[dict[str, Any]]:
    """Local rows merged with Vercel's list (deployments made elsewhere appear too)."""
    project = await _project_or_404(project_id)
    pid = int(project["id"])
    limit = max(1, min(int(limit or store.DEPLOYMENT_LIMIT), 100))
    vercel_project_id = str(project.get("vercel_project_id") or "").strip()
    if configured() and vercel_project_id:
        try:
            remote = await client().deployments(vercel_project_id, limit)
        except VercelError as exc:
            log.info("could not list Vercel deployments of project %s: %s", pid, exc)
            remote = []
        local = await db.run_db(store.list_deployments, pid, 200)
        by_vercel_id = {str(row.get("vercel_id") or ""): row for row in local if row.get("vercel_id")}
        for item in remote:
            existing = by_vercel_id.get(item["id"])
            if existing is None:
                await db.run_db(
                    store.add_deployment,
                    project_id=pid,
                    vercel_id=item["id"],
                    url=item["url"],
                    inspector_url=item["inspector_url"],
                    state=item["state"],
                    target=item["target"],
                    source=item["source"],
                    ref=item["ref"],
                    sha=item["sha"],
                    error=item["error"],
                    created_at=item["created_at"],
                    ready_at=item["ready_at"],
                )
            elif (
                existing["state"] not in FINAL_STATES
                and not watching(int(existing["id"]))
                and item["state"] != existing["state"]
            ):
                await db.run_db(
                    store.update_deployment,
                    int(existing["id"]),
                    state=item["state"],
                    url=item["url"] or None,
                    inspector_url=item["inspector_url"] or None,
                    error=item["error"] or None,
                    ready_at=item["ready_at"],
                )
    return await db.run_db(store.list_deployments, pid, limit)


async def _row_or_404(deployment_id: int) -> dict[str, Any]:
    row = await db.run_db(store.get_deployment, int(deployment_id))
    if row is None:
        raise LookupError(f"there is no deployment {deployment_id}.")
    return row


async def deployment_row(deployment_id: int, events: bool = True) -> dict[str, Any]:
    """``DeploymentRow`` plus the last :data:`LOG_LINES` build-log lines."""
    row = await _row_or_404(deployment_id)
    lines: list[dict[str, Any]] = []
    if events and configured() and row.get("vercel_id"):
        try:
            lines = (await client().events(str(row["vercel_id"])))[-LOG_LINES:]
        except VercelError as exc:
            log.info("could not read the build log of deployment %s: %s", deployment_id, exc)
            lines = [{"text": text, "created": None} for text in _logs.get(int(deployment_id), [])]
    return {**row, "events": [{"text": scrub(e["text"]), "created": e.get("created")} for e in lines]}


async def cancel_deployment(deployment_id: int) -> dict[str, Any]:
    row = await _row_or_404(deployment_id)
    project = await _linked_project(int(row["project_id"]))
    if row["state"] in FINAL_STATES:
        raise VercelError(f"deployment {deployment_id} is already {row['state']}.", code="final")
    if not row.get("vercel_id"):
        raise VercelError(f"deployment {deployment_id} has not been created on Vercel yet.", code="pending")
    summary = await client().cancel(str(row["vercel_id"]))
    task = _watchers.pop(int(row["id"]), None)
    if task is not None:
        task.cancel()
        with suppress(BaseException):
            await task
    if _active.get(int(project["id"])) == int(row["id"]):
        _active.pop(int(project["id"]), None)
    updated = await db.run_db(
        store.update_deployment, int(row["id"]), state=summary["state"] if summary["state"] in FINAL_STATES else "CANCELED"
    ) or row
    _publish(updated)
    await _note(int(project["id"]), f"{updated['target'].capitalize()} deploy cancelled.", None)
    return updated


async def promote_deployment(deployment_id: int) -> dict[str, Any]:
    """Make a (READY) deployment the current production one (``POST …/promote/{id}``)."""
    row = await _row_or_404(deployment_id)
    project = await _linked_project(int(row["project_id"]))
    if not row.get("vercel_id"):
        raise VercelError(f"deployment {deployment_id} has not been created on Vercel yet.", code="pending")
    api = client()
    await api.promote(str(project["vercel_project_id"]), str(row["vercel_id"]))
    await _refresh_production_url(project, api, fallback=str(row.get("url") or ""))
    pid = int(project["id"])
    await _note(pid, f"Promoted {row.get('url') or 'a deployment'} to production.", None)
    await notify.notify(
        f"Promoted to production: {project['name']}", str(row.get("url") or ""), "info", {"type": "project", "id": pid, "tab": "deploy"}
    )
    return await _row_or_404(deployment_id)


async def rollback_deployment(deployment_id: int) -> dict[str, Any]:
    """Point production back at an earlier deployment (``POST …/rollback/{id}``)."""
    row = await _row_or_404(deployment_id)
    project = await _linked_project(int(row["project_id"]))
    if not row.get("vercel_id"):
        raise VercelError(f"deployment {deployment_id} has not been created on Vercel yet.", code="pending")
    api = client()
    await api.rollback(str(project["vercel_project_id"]), str(row["vercel_id"]))
    await _refresh_production_url(project, api, fallback=str(row.get("url") or ""))
    pid = int(project["id"])
    await _note(pid, f"Rolled production back to {row.get('url') or 'an earlier deployment'}.", None)
    await notify.notify(
        f"Rolled back production: {project['name']}", str(row.get("url") or ""), "info", {"type": "project", "id": pid, "tab": "deploy"}
    )
    return await _row_or_404(deployment_id)


async def _refresh_production_url(project: dict[str, Any], api: VercelClient, fallback: str = "") -> None:
    live = fallback
    try:
        summary = await api.project(str(project.get("vercel_project_id") or ""))
        live = summary.get("production_url") or fallback
    except VercelError as exc:
        log.info("could not refresh the production URL of project %s: %s", project.get("id"), exc)
    if live:
        updated = await db.run_db(store.set_project_vercel, int(project["id"]), url=live)
        if updated is not None:
            bus.publish("project", project=updated)


async def env_list(project_id: int) -> list[dict[str, Any]]:
    project = await _linked_project(project_id)
    return await client().env_list(str(project["vercel_project_id"]))


async def env_set(project_id: int, key: str, value: str, targets: list[str] | None = None) -> list[dict[str, Any]]:
    """Set (replace) a variable and return the list — the value is never echoed."""
    project = await _linked_project(project_id)
    if str(value or "") == "":
        raise VercelError("an environment variable needs a value.", code="bad_request")
    api = client()
    await api.env_set(str(project["vercel_project_id"]), key, value, targets)
    return await api.env_list(str(project["vercel_project_id"]))


async def env_remove(project_id: int, env_id: str) -> list[dict[str, Any]]:
    project = await _linked_project(project_id)
    api = client()
    await api.env_remove(str(project["vercel_project_id"]), str(env_id))
    return await api.env_list(str(project["vercel_project_id"]))


async def env_remove_key(project_id: int, key: str) -> list[dict[str, Any]]:
    """Remove every variable named ``key`` (the tool works by name, not id)."""
    project = await _linked_project(project_id)
    api = client()
    name = str(key or "").strip()
    rows = [row for row in await api.env_list(str(project["vercel_project_id"])) if row["key"] == name]
    if not rows:
        raise VercelError(f"there is no environment variable {name} on {project['vercel_project_name']}.", code="not_found")
    for row in rows:
        await api.env_remove(str(project["vercel_project_id"]), row["id"])
    return await api.env_list(str(project["vercel_project_id"]))


async def domains(project_id: int) -> list[dict[str, Any]]:
    project = await _linked_project(project_id)
    return await client().domains(str(project["vercel_project_id"]))


async def add_domain(project_id: int, name: str) -> list[dict[str, Any]]:
    project = await _linked_project(project_id)
    api = client()
    await api.add_domain(str(project["vercel_project_id"]), name)
    return await api.domains(str(project["vercel_project_id"]))


# --------------------------------------------------------------------------- #
# The ``vercel`` tool (v4.0 §32.2)
# --------------------------------------------------------------------------- #

TOOL_NAME = "vercel"

ACTIONS: tuple[str, ...] = (
    "status",
    "deploy",
    "deployments",
    "logs",
    "cancel",
    "promote",
    "rollback",
    "env_list",
    "env_set",
    "env_remove",
    "domains",
    "add_domain",
    "link",
)

DESCRIPTION = (
    "Deploy the project to Vercel and manage its deployments, environment variables and "
    "domains. Actions: status (the link, last and production deployments), "
    "deploy{production?,source?,ref?,wait?} (a preview by default — returns the URL; with "
    "wait, the final state and the build log on failure), deployments{limit?}, "
    "logs{deployment_id}, cancel{deployment_id}, promote{deployment_id}, "
    "rollback{deployment_id}, env_list, env_set{key,value,targets?}, env_remove{key}, "
    "domains, add_domain{name}, link{create?,vercel_project?,name?}. When the project is "
    "not linked, deploy creates a Vercel project for it (git-connected when the project "
    "has a GitHub repo) — say so in your report. Production deploys, promote, rollback and "
    "env_set ask the user first. "
    + prompts.WORKER_VERCEL_HINT
)

SCHEMA: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "description": f"What to do. One of: {', '.join(ACTIONS)}."},
            "project_id": {
                "type": "integer",
                "description": "The GrokPot project (Administrator only; project agents use their own).",
            },
            "production": {"type": "boolean", "description": "For deploy: ship to production (asks the user)."},
            "source": {"type": "string", "description": "For deploy: auto (default), git or files."},
            "ref": {"type": "string", "description": "For deploy from git: the branch or commit (default: the project's)."},
            "wait": {
                "type": "boolean",
                "description": "For deploy: wait for the build to finish (default true, up to 10 minutes).",
            },
            "deployment_id": {"type": "integer", "description": "For logs/cancel/promote/rollback: the deployment id."},
            "limit": {"type": "integer", "description": "For deployments: how many rows (default 10)."},
            "key": {"type": "string", "description": "For env_set / env_remove: the variable name."},
            "value": {"type": "string", "description": "For env_set: the value (stored encrypted, never shown)."},
            "targets": {
                "type": "array",
                "items": {"type": "string"},
                "description": "For env_set: production, preview and/or development (default all three).",
            },
            "name": {"type": "string", "description": "For add_domain: the domain. For link with create: the project name."},
            "vercel_project": {"type": "string", "description": "For link: an existing Vercel project id or name."},
            "create": {"type": "boolean", "description": "For link: create a Vercel project for this project."},
        },
        "required": ["action"],
    },
}


def _compact_row(row: dict[str, Any]) -> dict[str, Any]:
    """The fields an agent needs from a row — every token counts."""
    return {
        "id": row["id"],
        "state": row["state"],
        "target": row["target"],
        "source": row["source"],
        "url": row["url"] or None,
        "inspector_url": row["inspector_url"] or None,
        "ref": row["ref"] or None,
        "error": row["error"] or None,
        "created_at": row["created_at"],
        "ready_at": row["ready_at"],
        "duration_seconds": row["duration_seconds"],
        "triggered_by": (row.get("triggered_by") or {}).get("agent_name") or None,
    }


def _flag(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _project_id_for(ctx: ToolContext, args: dict[str, Any]) -> int | None:
    raw = args.get("project_id")
    if raw not in (None, ""):
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None
    return ctx.project_id


async def _deployment_ref(project_id: int, args: dict[str, Any]) -> int:
    """The local deployment id from ``deployment_id`` (a local id, or a Vercel ``dpl_…`` id)."""
    raw = args.get("deployment_id", args.get("id"))
    if raw in (None, ""):
        raise VercelError("this action needs a `deployment_id` (see the deployments action).", code="bad_request")
    text = str(raw).strip()
    if text.isdigit():
        return int(text)
    row = await db.run_db(store.get_deployment_by_vercel_id, text, project_id)
    if row is None:
        raise VercelError(f"there is no deployment {text} on this project.", code="not_found")
    return int(row["id"])


async def run(ctx: ToolContext, args: dict[str, Any]) -> str:
    """The ``vercel`` tool handler: compact JSON out, ``[error] …`` on failure."""
    action = str((args or {}).get("action") or "").strip().lower()
    if action not in ACTIONS:
        given = f"'{action}'" if action else "no action"
        return f"[error] vercel: {given} is not an action. Use one of: {', '.join(ACTIONS)}."
    if not configured():
        return f"[error] {NOT_CONNECTED}"
    args = dict(args or {})
    project_id = _project_id_for(ctx, args)
    if not project_id:
        if getattr(ctx, "kind", "worker") == "administrator":
            return "[error] vercel: pass project_id — the Administrator is not on a project."
        return "[error] vercel: your agent is not on a project, so there is nothing to deploy."
    try:
        payload = await _dispatch(ctx, action, int(project_id), args)
    except (VercelError, LookupError) as exc:
        return f"[error] vercel {action}: {scrub(exc)}"
    except Exception as exc:  # noqa: BLE001 - a broken call must not kill the agent loop
        log.warning("vercel %s failed: %s", action, scrub(exc))
        return f"[error] vercel {action}: {type(exc).__name__}: {scrub(exc)}"
    return json.dumps({"action": action, "project_id": int(project_id), **payload}, default=str)


async def _dispatch(ctx: ToolContext, action: str, project_id: int, args: dict[str, Any]) -> dict[str, Any]:
    if action == "status":
        state = await project_vercel(project_id)
        hint = ""
        if not state["linked"]:
            hint = "Not linked yet: deploy links it by creating a Vercel project, or call link."
        return {"vercel": _compact_state(state), "hint": hint or None}
    if action == "deploy":
        return await _tool_deploy(ctx, project_id, args)
    if action == "deployments":
        try:
            limit = max(1, min(int(args.get("limit") or 10), 50))
        except (TypeError, ValueError):
            limit = 10
        rows = await list_deployments(project_id, limit)
        return {"count": len(rows), "deployments": [_compact_row(row) for row in rows]}
    if action == "logs":
        local_id = await _deployment_ref(project_id, args)
        detail = await deployment_row(local_id)
        lines = [entry["text"] for entry in detail["events"]][-TOOL_LOG_LINES:]
        return {"deployment": _compact_row(detail), "lines": lines}
    if action == "cancel":
        return {"deployment": _compact_row(await cancel_deployment(await _deployment_ref(project_id, args)))}
    if action == "promote":
        return {"deployment": _compact_row(await promote_deployment(await _deployment_ref(project_id, args)))}
    if action == "rollback":
        return {"deployment": _compact_row(await rollback_deployment(await _deployment_ref(project_id, args)))}
    if action == "env_list":
        return {"env": await env_list(project_id)}
    if action == "env_set":
        key = str(args.get("key") or "").strip()
        rows = await env_set(project_id, key, str(args.get("value") or ""), _targets(args.get("targets")))
        return {"set": key, "targets": _targets(args.get("targets")) or list(ENV_TARGETS), "env": rows}
    if action == "env_remove":
        key = str(args.get("key") or "").strip()
        if not key:
            raise VercelError("env_remove needs a `key`.", code="bad_request")
        return {"removed": key, "env": await env_remove_key(project_id, key)}
    if action == "domains":
        return {"domains": await domains(project_id)}
    if action == "add_domain":
        name = str(args.get("name") or "").strip()
        rows = await add_domain(project_id, name)
        return {"added": name, "domains": rows}
    # link
    vercel_project = str(args.get("vercel_project") or "").strip() or None
    state = await link_project(
        project_id,
        vercel_project=vercel_project,
        create=_flag(args.get("create"), not vercel_project),
        name=str(args.get("name") or "").strip() or None,
    )
    return {
        "vercel": _compact_state(state),
        "note": (
            f"Linked to the Vercel project {state['vercel_project_name']} ({state['deploy_source']} deploys). "
            "The user did not link it — mention this in your report."
        ),
    }


def _targets(value: Any) -> list[str] | None:
    if value in (None, ""):
        return None
    return _env_targets(value)


def _compact_state(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "connected": state["connected"],
        "linked": state["linked"],
        "vercel_project_name": state.get("vercel_project_name"),
        "vercel_url": state.get("vercel_url"),
        "deploy_source": state.get("deploy_source"),
        "deploy_root": state.get("deploy_root"),
        "framework": state.get("framework"),
        "git": state.get("git"),
        "last_deployment": _compact_row(state["last_deployment"]) if state.get("last_deployment") else None,
        "production_deployment": (
            _compact_row(state["production_deployment"]) if state.get("production_deployment") else None
        ),
        "error": state.get("error") or None,
    }


async def _tool_deploy(ctx: ToolContext, project_id: int, args: dict[str, Any]) -> dict[str, Any]:
    project = await _project_or_404(project_id)
    note = ""
    if not str(project.get("vercel_project_id") or "").strip():
        linked = await link_project(project_id, create=True)
        note = (
            f"Created and linked the Vercel project {linked['vercel_project_name']} "
            f"({linked['deploy_source']} deploys) because none was linked — tell the user."
        )
    production = _flag(args.get("production"), False)
    row = await deploy(
        project_id,
        production=production,
        source=str(args.get("source") or "auto"),
        ref=str(args.get("ref") or "").strip() or None,
        agent_id=ctx.agent_id,
        task_id=ctx.task_id,
    )
    waited = _flag(args.get("wait"), True)
    if waited:
        row = await wait(int(row["id"]), TOOL_WAIT_TIMEOUT) or row
    payload: dict[str, Any] = {
        "deployment": _compact_row(row),
        "url": row["url"] or None,
        "state": row["state"],
        "production": production,
        "waited": waited,
    }
    if note:
        payload["note"] = note
    if row["state"] == "ERROR":
        payload["build_log"] = _logs.get(int(row["id"]), [])[-FAILURE_LOG_LINES:]
    elif waited and row["state"] not in FINAL_STATES:
        payload["note"] = (payload.get("note") or "") + " Still building after the wait limit — check logs later."
    return payload


def _enabled(settings: config.Settings) -> bool:
    """Hidden entirely until Vercel is connected — an agent cannot use it without a token."""
    return bool(str(settings.vercel_token or "").strip())


#: Worker, lead and Administrator, group ``deploy``. **Not** ``safe``: production deploys,
#: promote, rollback and env_set go through the approval gate (``approvals.reason_for``).
toolkit.register(
    SCHEMA,
    run,
    kinds=("worker", "lead", "administrator"),
    enabled=_enabled,
    safe=False,
    group="deploy",
    tags=("deploy",),
)
