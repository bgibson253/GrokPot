"""GitHub REST client and the ``github`` agent tool (v3.3 §25).

A deliberately thin wrapper over the parts of the GitHub API GrokPot needs:
repositories, issues, pull requests, branches, file contents, code search and workflow
runs. Everything goes through :class:`GitHubClient`, which is built on an
``httpx.AsyncClient`` whose **transport is injectable** — the tests drive the whole
surface through an ``httpx.MockTransport`` with no network at all.

Three rules hold everywhere in this module:

* **The token never leaks.** Every error string, log line and tool result goes through
  :func:`scrub`, so a token can never reach a trace, a websocket event or the model.
* **Nothing raises at the tool boundary.** :func:`run` turns a :class:`GitHubError` into
  ``[error] …`` text the model can act on.
* **The project's repository is the default.** An agent working on a project with a
  linked repo calls ``github(action="list_prs")`` with no owner/name at all.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import httpx

from .. import config
from . import prompts, toolkit

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .tools import ToolContext

log = logging.getLogger("agentdesk.github")

API_BASE = "https://api.github.com"
WEB_BASE = "https://github.com"
API_VERSION = "2022-11-28"
TIMEOUT = 20.0

#: ``list_*`` walks at most this many pages, 100 items each (§25).
MAX_PAGES = 5
PER_PAGE = 100

#: ``get_file`` refuses anything larger — an agent cannot use a 5 MB blob anyway.
MAX_FILE_BYTES = 200 * 1024

#: Where the user creates a token with the scopes GrokPot needs. A URL, not a secret —
#: the UI opens it so the scopes are pre-ticked.
TOKEN_PAGE = "https://github.com/settings/tokens/new?scopes=repo,read:org,workflow&description=GrokPot"  # noqa: S105

#: Substituted for a token wherever text could be shown to a person or a model.
REDACTED = "[redacted]"

#: A transport used when a caller does not pass one. Tests set this to an
#: ``httpx.MockTransport``; in production it stays ``None`` (httpx's own transport).
TRANSPORT: httpx.AsyncBaseTransport | None = None

#: Hosts :func:`parse_repo` recognises as "this is a GitHub repository".
GITHUB_HOSTS: frozenset[str] = frozenset({"github.com", "api.github.com"})
#: URL schemes a GitHub remote can legitimately use (``file://`` is not one).
URL_SCHEMES: frozenset[str] = frozenset({"http", "https", "ssh", "git", "git+ssh"})

_SCHEME_RE = re.compile(r"\A([A-Za-z][A-Za-z0-9+.-]*)://(.*)\Z", re.DOTALL)
_OWNER_RE = re.compile(r"\A[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})\Z")
_NAME_RE = re.compile(r"\A[A-Za-z0-9._-]{1,100}\Z")
#: ``ghp_…`` / ``github_pat_…`` / ``gho_…`` and the generic 40-hex classic token.
_TOKEN_LIKE_RE = re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})\b")
#: ``https://user:secret@host`` — git and httpx both like to quote URLs back at you.
_URL_CREDENTIALS_RE = re.compile(r"(?<=://)[^/\s@]+:[^/\s@]+(?=@)")


class GitHubError(Exception):
    """Anything that went wrong talking to GitHub, already scrubbed of the token."""


# --------------------------------------------------------------------------- #
# Token hygiene
# --------------------------------------------------------------------------- #


def scrub(text: Any, token: str = "") -> str:
    """Remove the configured token (and anything token-shaped) from ``text``.

    Called on every error, every log line and every progress line. ``token`` defaults to
    the configured one; pass it explicitly when a call used a token that is not (yet)
    saved, such as the one being verified by ``POST /api/github/connect``.
    """
    out = str(text if text is not None else "")
    secrets = [token, _configured_token()]
    for secret in secrets:
        secret = str(secret or "").strip()
        if len(secret) >= 8 and secret in out:
            out = out.replace(secret, REDACTED)
    out = _URL_CREDENTIALS_RE.sub(REDACTED, out)
    return _TOKEN_LIKE_RE.sub(REDACTED, out)


def _configured_token() -> str:
    try:
        return str(config.get_settings().github_token or "").strip()
    except Exception as exc:  # noqa: BLE001 - scrubbing must work even with no settings
        log.debug("could not read the GitHub token while scrubbing: %s", exc)
        return ""


def configured() -> bool:
    return bool(_configured_token())


# --------------------------------------------------------------------------- #
# owner/name parsing
# --------------------------------------------------------------------------- #


def _normalise_host(host: str) -> str:
    return str(host or "").strip().lower().split(":", 1)[0].removeprefix("www.")


def parse_repo(value: str) -> tuple[str, str]:
    """``(owner, name)`` from any way a person writes a GitHub repository.

    Accepts ``https://github.com/o/n``, ``…/n.git``, ``git@github.com:o/n.git``,
    ``ssh://git@github.com/o/n.git``, ``github.com/o/n``, a deep link such as
    ``https://github.com/o/n/tree/main/src`` and the bare ``o/n``. Everything else — a
    filesystem path, ``file://``, another host — raises :class:`GitHubError`; callers that
    must also accept non-GitHub remotes use :func:`try_parse_repo`.
    """
    raw = str(value or "").strip()
    if not raw:
        raise GitHubError("no repository given — pass owner/name or a github.com URL.")
    bad = GitHubError(f"'{raw}' is not a GitHub repository — use owner/name or a github.com URL.")
    text = raw
    named_host = ""
    if text.lower().startswith("git@"):
        host, _, rest = text[len("git@") :].partition(":")
        if _normalise_host(host) not in GITHUB_HOSTS:
            raise bad
        text, named_host = rest, _normalise_host(host)
    elif (scheme := _SCHEME_RE.match(text)) is not None:
        if scheme.group(1).lower() not in URL_SCHEMES:
            raise bad
        rest = scheme.group(2)
        if "@" in rest.split("/", 1)[0]:  # ssh://git@github.com/o/n
            rest = rest.split("@", 1)[1]
        host, _, tail = rest.partition("/")
        if _normalise_host(host) not in GITHUB_HOSTS:
            raise bad
        text, named_host = tail, _normalise_host(host)
    else:
        head = text.split("/", 1)[0]
        if _normalise_host(head) in GITHUB_HOSTS:
            named_host = _normalise_host(head)
            text = text.split("/", 1)[1] if "/" in text else ""
        elif "." in head or ":" in head or "\\" in text or text[:1] in ("/", "~", "."):
            # A path or an unknown host, not the bare ``owner/name`` shorthand.
            raise bad
    text = text.strip().strip("/")
    if named_host == "api.github.com" and text.lower().startswith("repos/"):
        text = text[len("repos/") :]  # https://api.github.com/repos/owner/name
    if text.lower().endswith(".git"):
        text = text[: -len(".git")]
    parts = [part for part in text.split("/") if part]
    # Without a host, only the exact two-segment shorthand counts: ``a/b/c`` is a path.
    if len(parts) < 2 or (not named_host and len(parts) != 2):
        raise bad
    owner, name = parts[0], parts[1]
    if not _OWNER_RE.match(owner) or not _NAME_RE.match(name):
        raise bad
    return owner, name


def try_parse_repo(value: str) -> tuple[str, str]:
    """:func:`parse_repo` that returns ``("", "")`` instead of raising.

    Linking accepts any remote git can clone (a local bare repo, a self-hosted GitLab),
    and the GitHub-only features simply stay quiet for those.
    """
    try:
        return parse_repo(value)
    except GitHubError:
        return "", ""


def html_url(value: str) -> str:
    """The canonical ``https://github.com/owner/name`` for a repo reference, else ``""``."""
    owner, name = try_parse_repo(value)
    return f"{WEB_BASE}/{owner}/{name}" if owner else ""


def clone_url(value: str) -> str:
    """What ``git clone`` should be given: the https URL for GitHub, else ``value``."""
    owner, name = try_parse_repo(value)
    if owner:
        return f"{WEB_BASE}/{owner}/{name}.git"
    return str(value or "").strip()


# --------------------------------------------------------------------------- #
# The client
# --------------------------------------------------------------------------- #


class GitHubClient:
    """GitHub REST v3, one method per thing GrokPot does.

    ``transport`` is the seam the tests use: pass an ``httpx.MockTransport`` and no
    socket is ever opened. Every method raises :class:`GitHubError` (never an httpx
    exception) so callers have exactly one thing to catch.
    """

    def __init__(
        self,
        token: str = "",
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url: str = API_BASE,
        timeout: float = TIMEOUT,
    ) -> None:
        self.token = str(token or "")
        self.base_url = str(base_url or API_BASE).rstrip("/")
        self.timeout = float(timeout)
        self._transport = transport if transport is not None else TRANSPORT

    # -- plumbing ---------------------------------------------------------- #

    def headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "GrokPot",
        }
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
    ) -> Any:
        """One API call. Returns the decoded body (``{}`` when there is none)."""
        if not self.token:
            raise GitHubError("GitHub is not connected — add a personal access token in Settings.")
        try:
            async with self._open() as client:
                response = await client.request(
                    method.upper(),
                    path,
                    params={key: value for key, value in (params or {}).items() if value not in (None, "")},
                    json=json_body,
                )
        except httpx.TimeoutException as exc:
            raise GitHubError(f"GitHub timed out after {self.timeout:.0f}s.") from exc
        except httpx.HTTPError as exc:
            raise GitHubError(f"could not reach GitHub: {self._scrub(exc)}") from exc
        if response.status_code >= 400:
            raise GitHubError(self._error_text(response))
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise GitHubError("GitHub returned a response that is not JSON.") from exc

    def _error_text(self, response: httpx.Response) -> str:
        code = response.status_code
        detail = ""
        try:
            body = response.json()
            if isinstance(body, dict):
                detail = str(body.get("message") or "")
                errors = body.get("errors")
                if isinstance(errors, list) and errors:
                    parts = [
                        str(item.get("message") or item.get("field") or item)
                        for item in errors
                        if item is not None
                    ]
                    detail = "; ".join([detail, *parts]).strip("; ")
        except ValueError:
            detail = response.text[:300]
        detail = self._scrub(detail).strip()
        if code == 401:
            return "GitHub rejected the token (401) — reconnect GitHub in Settings."
        if code == 403 and "rate limit" in detail.lower():
            return f"GitHub rate limit reached: {detail}"
        if code == 403:
            return f"GitHub refused the request (403): {detail or 'the token is missing a scope.'}"
        if code == 404:
            return f"GitHub: not found (404): {detail or 'check the owner, name and your access.'}"
        if code == 422:
            return f"GitHub rejected the request (422): {detail}"
        return f"GitHub returned {code}: {detail}"[:600]

    async def paginate(
        self, path: str, *, params: dict[str, Any] | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Walk up to :data:`MAX_PAGES` pages, stopping at ``limit`` items."""
        limit = max(1, int(limit))
        per_page = min(PER_PAGE, limit)
        out: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            batch = await self.request(
                "GET", path, params={**(params or {}), "per_page": per_page, "page": page}
            )
            items = batch if isinstance(batch, list) else (batch or {}).get("items") or []
            if not isinstance(items, list) or not items:
                break
            out.extend(item for item in items if isinstance(item, dict))
            if len(out) >= limit or len(items) < per_page:
                break
        return out[:limit]

    # -- identity ---------------------------------------------------------- #

    async def verify(self) -> dict[str, Any]:
        """``{login, name, avatar_url}`` for the token's owner."""
        user = await self.request("GET", "/user")
        login = str((user or {}).get("login") or "").strip()
        if not login:
            raise GitHubError("GitHub accepted the token but returned no login.")
        return {
            "login": login,
            "name": str(user.get("name") or "") or login,
            "avatar_url": str(user.get("avatar_url") or ""),
            "html_url": str(user.get("html_url") or f"{WEB_BASE}/{login}"),
        }

    # -- repositories ------------------------------------------------------ #

    async def list_repos(self, query: str = "", limit: int = 50) -> list[dict[str, Any]]:
        """The token owner's repositories, most recently pushed first.

        ``query`` filters locally on full name and description rather than going through
        the search API: one endpoint, no extra rate-limit bucket, and it works the same
        for a user with 12 repositories and one with 1,200.
        """
        rows = await self.paginate(
            "/user/repos",
            params={"sort": "pushed", "direction": "desc", "affiliation": "owner,collaborator,organization_member"},
            limit=max(limit, 100) if query else limit,
        )
        needle = str(query or "").strip().lower()
        if needle:
            rows = [
                row
                for row in rows
                if needle in str(row.get("full_name") or "").lower()
                or needle in str(row.get("description") or "").lower()
            ]
        return [_repo_summary(row) for row in rows[: max(1, int(limit))]]

    async def repo(self, owner: str, name: str) -> dict[str, Any]:
        return _repo_summary(await self.request("GET", f"/repos/{owner}/{name}"))

    async def create_repo(
        self, name: str, private: bool = True, description: str = "", auto_init: bool = True
    ) -> dict[str, Any]:
        """Create a repository on the token owner's account.

        ``auto_init`` writes an initial commit with a README: an empty repository has no
        default branch, so a clone of it cannot be checked out or pushed from.
        """
        payload = {
            "name": str(name).strip(),
            "private": bool(private),
            "description": str(description or ""),
            "auto_init": bool(auto_init),
        }
        return _repo_summary(await self.request("POST", "/user/repos", json_body=payload))

    async def list_branches(self, owner: str, name: str, limit: int = 100) -> list[dict[str, Any]]:
        rows = await self.paginate(f"/repos/{owner}/{name}/branches", limit=limit)
        return [
            {
                "name": str(row.get("name") or ""),
                "protected": bool(row.get("protected")),
                "sha": str((row.get("commit") or {}).get("sha") or "")[:12],
            }
            for row in rows
        ]

    async def get_file(self, owner: str, name: str, path: str, ref: str = "") -> dict[str, Any]:
        """One file's decoded text (≤ :data:`MAX_FILE_BYTES`)."""
        target = str(path or "").strip().lstrip("/")
        if not target:
            raise GitHubError("get_file needs a path.")
        body = await self.request(
            "GET", f"/repos/{owner}/{name}/contents/{target}", params={"ref": ref or None}
        )
        if isinstance(body, list):
            return {
                "path": target,
                "type": "dir",
                "entries": [
                    {"name": str(item.get("name") or ""), "type": str(item.get("type") or "")}
                    for item in body
                    if isinstance(item, dict)
                ],
            }
        size = int((body or {}).get("size") or 0)
        if size > MAX_FILE_BYTES:
            raise GitHubError(f"{target} is {size} bytes — larger than the {MAX_FILE_BYTES} byte limit.")
        encoded = str((body or {}).get("content") or "")
        text = ""
        if encoded:
            try:
                raw = base64.b64decode(encoded)
            except (binascii.Error, ValueError) as exc:
                raise GitHubError(f"could not decode {target}: {exc}") from exc
            if len(raw) > MAX_FILE_BYTES:
                raise GitHubError(f"{target} decodes to more than the {MAX_FILE_BYTES} byte limit.")
            text = raw.decode("utf-8", errors="replace")
        return {
            "path": target,
            "type": "file",
            "size": size,
            "sha": str((body or {}).get("sha") or "")[:12],
            "html_url": str((body or {}).get("html_url") or ""),
            "content": text,
        }

    async def search_code(self, query: str, owner: str = "", name: str = "", limit: int = 20) -> list[dict[str, Any]]:
        text = str(query or "").strip()
        if not text:
            raise GitHubError("search_code needs a query.")
        if owner and name and "repo:" not in text:
            text = f"{text} repo:{owner}/{name}"
        rows = await self.paginate("/search/code", params={"q": text}, limit=limit)
        return [
            {
                "path": str(row.get("path") or ""),
                "repository": str((row.get("repository") or {}).get("full_name") or ""),
                "html_url": str(row.get("html_url") or ""),
            }
            for row in rows
        ]

    async def list_workflow_runs(self, owner: str, name: str, limit: int = 10) -> list[dict[str, Any]]:
        body = await self.request(
            "GET", f"/repos/{owner}/{name}/actions/runs", params={"per_page": min(PER_PAGE, max(1, int(limit)))}
        )
        rows = (body or {}).get("workflow_runs") or []
        return [
            {
                "id": row.get("id"),
                "name": str(row.get("name") or ""),
                "branch": str(row.get("head_branch") or ""),
                "event": str(row.get("event") or ""),
                "status": str(row.get("status") or ""),
                "conclusion": str(row.get("conclusion") or ""),
                "created_at": str(row.get("created_at") or ""),
                "html_url": str(row.get("html_url") or ""),
            }
            for row in rows
            if isinstance(row, dict)
        ][: max(1, int(limit))]

    # -- issues ------------------------------------------------------------ #

    async def list_issues(
        self, owner: str, name: str, state: str = "open", labels: str = "", limit: int = 50
    ) -> list[dict[str, Any]]:
        """Issues only — GitHub returns pull requests from this endpoint too."""
        rows = await self.paginate(
            f"/repos/{owner}/{name}/issues",
            params={"state": _state(state), "labels": labels or None},
            limit=limit,
        )
        return [_issue_summary(row) for row in rows if "pull_request" not in row]

    async def get_issue(self, owner: str, name: str, number: int) -> dict[str, Any]:
        issue = await self.request("GET", f"/repos/{owner}/{name}/issues/{int(number)}")
        summary = _issue_summary(issue)
        summary["body"] = _clip(str((issue or {}).get("body") or ""), 4000)
        return summary

    async def create_issue(
        self, owner: str, name: str, title: str, body: str = "", labels: list[str] | None = None
    ) -> dict[str, Any]:
        if not str(title or "").strip():
            raise GitHubError("create_issue needs a title.")
        payload: dict[str, Any] = {"title": str(title).strip(), "body": str(body or "")}
        if labels:
            payload["labels"] = [str(label) for label in labels if str(label).strip()]
        return _issue_summary(await self.request("POST", f"/repos/{owner}/{name}/issues", json_body=payload))

    async def comment_issue(self, owner: str, name: str, number: int, body: str) -> dict[str, Any]:
        if not str(body or "").strip():
            raise GitHubError("comment_issue needs a body.")
        comment = await self.request(
            "POST", f"/repos/{owner}/{name}/issues/{int(number)}/comments", json_body={"body": str(body)}
        )
        return {
            "id": comment.get("id"),
            "number": int(number),
            "html_url": str(comment.get("html_url") or ""),
        }

    # -- pull requests ----------------------------------------------------- #

    async def list_prs(self, owner: str, name: str, state: str = "open", limit: int = 50) -> list[dict[str, Any]]:
        rows = await self.paginate(
            f"/repos/{owner}/{name}/pulls", params={"state": _state(state)}, limit=limit
        )
        return [_pr_summary(row) for row in rows]

    async def get_pr(self, owner: str, name: str, number: int) -> dict[str, Any]:
        """One pull request plus a diff summary (files, additions, deletions)."""
        pr = await self.request("GET", f"/repos/{owner}/{name}/pulls/{int(number)}")
        summary = _pr_summary(pr)
        summary["body"] = _clip(str((pr or {}).get("body") or ""), 4000)
        summary["mergeable"] = pr.get("mergeable")
        summary["mergeable_state"] = str(pr.get("mergeable_state") or "")
        files: list[dict[str, Any]] = []
        try:
            rows = await self.paginate(f"/repos/{owner}/{name}/pulls/{int(number)}/files", limit=30)
            files = [
                {
                    "filename": str(row.get("filename") or ""),
                    "status": str(row.get("status") or ""),
                    "additions": int(row.get("additions") or 0),
                    "deletions": int(row.get("deletions") or 0),
                }
                for row in rows
            ]
        except GitHubError as exc:  # a diff we cannot read must not hide the PR itself
            log.info("could not list files of PR #%s: %s", number, exc)
        summary["diff"] = {
            "changed_files": int(pr.get("changed_files") or len(files)),
            "additions": int(pr.get("additions") or sum(f["additions"] for f in files)),
            "deletions": int(pr.get("deletions") or sum(f["deletions"] for f in files)),
            "files": files,
        }
        return summary

    async def create_pr(
        self,
        owner: str,
        name: str,
        title: str,
        head: str,
        base: str = "",
        body: str = "",
        draft: bool = False,
    ) -> dict[str, Any]:
        if not str(title or "").strip():
            raise GitHubError("create_pr needs a title.")
        if not str(head or "").strip():
            raise GitHubError("create_pr needs the head branch (the one with your commits).")
        target = str(base or "").strip()
        if not target:
            target = str((await self.repo(owner, name)).get("default_branch") or "main")
        payload = {
            "title": str(title).strip(),
            "head": str(head).strip(),
            "base": target,
            "body": str(body or ""),
            "draft": bool(draft),
        }
        return _pr_summary(await self.request("POST", f"/repos/{owner}/{name}/pulls", json_body=payload))

    async def merge_pr(self, owner: str, name: str, number: int, method: str = "merge") -> dict[str, Any]:
        choice = str(method or "merge").strip().lower()
        if choice not in ("merge", "squash", "rebase"):
            raise GitHubError("merge method must be merge, squash or rebase.")
        body = await self.request(
            "PUT",
            f"/repos/{owner}/{name}/pulls/{int(number)}/merge",
            json_body={"merge_method": choice},
        )
        return {
            "number": int(number),
            "merged": bool((body or {}).get("merged", True)),
            "sha": str((body or {}).get("sha") or "")[:12],
            "message": str((body or {}).get("message") or ""),
            "method": choice,
        }

    # -- convenience for the endpoints ------------------------------------- #

    async def counts(self, owner: str, name: str) -> dict[str, int]:
        """``{open_prs, open_issues}`` — one search-free pair of cheap list calls."""
        prs = await self.list_prs(owner, name, "open", limit=100)
        issues = await self.list_issues(owner, name, "open", limit=100)
        return {"open_prs": len(prs), "open_issues": len(issues)}


def client(token: str = "", *, transport: httpx.AsyncBaseTransport | None = None) -> GitHubClient:
    """A client for the configured token (or ``token`` when verifying a new one)."""
    return GitHubClient(token or _configured_token(), transport=transport)


# --------------------------------------------------------------------------- #
# Trimming: agents pay for every token, so only useful fields come back
# --------------------------------------------------------------------------- #


def _state(value: str) -> str:
    text = str(value or "open").strip().lower()
    return text if text in ("open", "closed", "all") else "open"


def _clip(text: str, limit: int) -> str:
    flat = str(text or "")
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _repo_summary(row: dict[str, Any]) -> dict[str, Any]:
    row = row or {}
    return {
        "full_name": str(row.get("full_name") or ""),
        "name": str(row.get("name") or ""),
        "owner": str((row.get("owner") or {}).get("login") or ""),
        "private": bool(row.get("private")),
        "default_branch": str(row.get("default_branch") or ""),
        "description": _clip(str(row.get("description") or ""), 300),
        "html_url": str(row.get("html_url") or ""),
        "clone_url": str(row.get("clone_url") or ""),
        "pushed_at": str(row.get("pushed_at") or ""),
        "open_issues_count": int(row.get("open_issues_count") or 0),
        "archived": bool(row.get("archived")),
    }


def _issue_summary(row: dict[str, Any]) -> dict[str, Any]:
    row = row or {}
    return {
        "number": int(row.get("number") or 0),
        "title": _clip(str(row.get("title") or ""), 300),
        "state": str(row.get("state") or ""),
        "labels": [str(label.get("name") or "") for label in row.get("labels") or [] if isinstance(label, dict)],
        # ``author`` reads better for the model; ``user`` is the name the UI's
        # ``RepoIssue`` / ``RepoPullRequest`` types use. Both, so neither has to translate.
        "author": str((row.get("user") or {}).get("login") or ""),
        "user": str((row.get("user") or {}).get("login") or ""),
        "comments": int(row.get("comments") or 0),
        "created_at": str(row.get("created_at") or ""),
        "updated_at": str(row.get("updated_at") or ""),
        "html_url": str(row.get("html_url") or ""),
    }


def _pr_summary(row: dict[str, Any]) -> dict[str, Any]:
    row = row or {}
    return {
        "number": int(row.get("number") or 0),
        "title": _clip(str(row.get("title") or ""), 300),
        "state": str(row.get("state") or ""),
        "draft": bool(row.get("draft")),
        "head": str((row.get("head") or {}).get("ref") or ""),
        "base": str((row.get("base") or {}).get("ref") or ""),
        "author": str((row.get("user") or {}).get("login") or ""),
        "user": str((row.get("user") or {}).get("login") or ""),
        "merged": bool(row.get("merged")),
        "created_at": str(row.get("created_at") or ""),
        "updated_at": str(row.get("updated_at") or ""),
        "html_url": str(row.get("html_url") or ""),
    }


# --------------------------------------------------------------------------- #
# The ``github`` tool (v3.3 §25)
# --------------------------------------------------------------------------- #

TOOL_NAME = "github"

#: Every action, in the order the description lists them. ``merge_pr`` is the only one
#: that changes anything a person cannot undo with a click, and it is gated.
ACTIONS: tuple[str, ...] = (
    "list_repos",
    "repo",
    "list_issues",
    "get_issue",
    "create_issue",
    "comment_issue",
    "list_prs",
    "get_pr",
    "create_pr",
    "merge_pr",
    "list_branches",
    "get_file",
    "search_code",
    "list_workflow_runs",
)

#: Actions that do not need a repository at all.
_REPO_FREE: frozenset[str] = frozenset({"list_repos"})

DESCRIPTION = (
    "Work with GitHub: repositories, issues, pull requests, branches, files, code search "
    "and workflow runs. Every action except list_repos works on the project's linked "
    "repository unless you pass owner and name. Actions: "
    "list_repos{query?}, repo{owner?,name?}, list_issues{state?,labels?}, get_issue{number}, "
    "create_issue{title,body?,labels?}, comment_issue{number,body}, list_prs{state?}, "
    "get_pr{number} (with a diff summary), create_pr{title,body?,head,base?,draft?}, "
    "merge_pr{number,method?}, list_branches, get_file{path,ref?}, search_code{query}, "
    "list_workflow_runs{limit?}. Use `git` for the working copy (branches, commits, push) "
    "and this for anything on github.com. merge_pr asks the user first. "
    # The same guidance the v3.3 prompt block gives (see runtime/prompts.py).
    + prompts.WORKER_REPO_HINT
)

SCHEMA: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "description": f"What to do. One of: {', '.join(ACTIONS)}."},
            "owner": {"type": "string", "description": "Repository owner. Defaults to the project's repo."},
            "name": {"type": "string", "description": "Repository name. Defaults to the project's repo."},
            "number": {"type": "integer", "description": "Issue or pull request number."},
            "title": {"type": "string", "description": "For create_issue / create_pr: the title."},
            "body": {"type": "string", "description": "Issue body, PR description or comment text."},
            "labels": {
                "type": "array",
                "items": {"type": "string"},
                "description": "For create_issue: labels to set. For list_issues: a comma-separated filter.",
            },
            "state": {"type": "string", "description": "For list_issues / list_prs: open (default), closed or all."},
            "head": {"type": "string", "description": "For create_pr: the branch holding your commits."},
            "base": {"type": "string", "description": "For create_pr: the target branch (default: the repo's)."},
            "draft": {"type": "boolean", "description": "For create_pr: open it as a draft."},
            "method": {"type": "string", "description": "For merge_pr: merge (default), squash or rebase."},
            "path": {"type": "string", "description": "For get_file: the path inside the repository."},
            "ref": {"type": "string", "description": "For get_file: a branch, tag or commit (default: the repo's)."},
            "query": {"type": "string", "description": "For list_repos: a filter. For search_code: the search."},
            "limit": {"type": "integer", "description": "How many rows to return (default 20-50 by action)."},
        },
        "required": ["action"],
    },
}


def _labels(value: Any) -> list[str]:
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _number(args: dict[str, Any]) -> int:
    raw = args.get("number", args.get("issue", args.get("pr")))
    try:
        number = int(raw)
    except (TypeError, ValueError) as exc:
        raise GitHubError("this action needs a `number` (the issue or pull request number).") from exc
    if number <= 0:
        raise GitHubError("`number` must be a positive issue or pull request number.")
    return number


def _limit(args: dict[str, Any], default: int) -> int:
    try:
        return max(1, min(int(args.get("limit") or default), 100))
    except (TypeError, ValueError):
        return default


async def _resolve_repo(ctx: ToolContext, args: dict[str, Any]) -> tuple[str, str]:
    """owner/name from the arguments, else from the project's linked repository."""
    owner = str(args.get("owner") or "").strip()
    name = str(args.get("name") or "").strip()
    if owner and name:
        return owner, name
    if owner and "/" in owner:  # the model passed "acme/widget" as owner
        return parse_repo(owner)
    if name and "/" in name:
        return parse_repo(name)

    from .. import db, store

    project_id = ctx.project_id
    linked = await db.run_db(store.get_project_repo, project_id) if project_id else None
    if linked:
        parsed_owner, parsed_name = try_parse_repo(str(linked.get("repo_url") or ""))
        if parsed_owner:
            return parsed_owner, parsed_name
        raise GitHubError(
            f"this project's repository ({linked.get('repo_url')}) is not on GitHub, "
            "so only the `git` tool can work with it."
        )
    raise GitHubError(no_repo_message(ctx))


def no_repo_message(ctx: ToolContext | None = None) -> str:
    """What to tell an agent whose project has no repository linked."""
    if ctx is not None and getattr(ctx, "kind", "worker") == "administrator":
        return (
            "this project has no GitHub repository linked. Link one yourself with "
            'operate_agentdesk(action="link_repo", params={"project_id": …, "repo_url": "owner/name"}), '
            "or pass owner and name to work with another repository."
        )
    return (
        "this project has no GitHub repository linked. Ask the user to link one "
        "(the project's Repo tab → Link repo), or pass owner and name explicitly."
    )


async def run(ctx: ToolContext, args: dict[str, Any]) -> str:
    """The ``github`` tool handler: compact JSON out, ``[error] …`` on failure."""
    action = str((args or {}).get("action") or "").strip().lower()
    if action not in ACTIONS:
        listed = ", ".join(ACTIONS)
        given = f"'{action}'" if action else "no action"
        return f"[error] github: {given} is not an action. Use one of: {listed}."
    args = dict(args or {})
    try:
        api = client()
        owner, name = ("", "")
        if action not in _REPO_FREE:
            owner, name = await _resolve_repo(ctx, args)
        payload = await _dispatch(api, action, owner, name, args)
    except GitHubError as exc:
        return f"[error] github {action}: {scrub(exc)}"
    except Exception as exc:  # noqa: BLE001 - a broken call must not kill the agent loop
        log.warning("github %s failed: %s", action, scrub(exc))
        return f"[error] github {action}: {type(exc).__name__}: {scrub(exc)}"
    return json.dumps({"action": action, "repo": f"{owner}/{name}" if owner else None, **payload}, default=str)


async def _dispatch(
    api: GitHubClient, action: str, owner: str, name: str, args: dict[str, Any]
) -> dict[str, Any]:
    if action == "list_repos":
        repos = await api.list_repos(str(args.get("query") or ""), _limit(args, 50))
        return {"count": len(repos), "repos": repos}
    if action == "repo":
        return {"repo_info": await api.repo(owner, name)}
    if action == "list_issues":
        issues = await api.list_issues(
            owner, name, str(args.get("state") or "open"), ",".join(_labels(args.get("labels"))), _limit(args, 50)
        )
        return {"count": len(issues), "issues": issues}
    if action == "get_issue":
        return {"issue": await api.get_issue(owner, name, _number(args))}
    if action == "create_issue":
        return {
            "created": await api.create_issue(
                owner, name, str(args.get("title") or ""), str(args.get("body") or ""), _labels(args.get("labels"))
            )
        }
    if action == "comment_issue":
        return {"comment": await api.comment_issue(owner, name, _number(args), str(args.get("body") or ""))}
    if action == "list_prs":
        prs = await api.list_prs(owner, name, str(args.get("state") or "open"), _limit(args, 50))
        return {"count": len(prs), "pull_requests": prs}
    if action == "get_pr":
        return {"pull_request": await api.get_pr(owner, name, _number(args))}
    if action == "create_pr":
        return {
            "created": await api.create_pr(
                owner,
                name,
                str(args.get("title") or ""),
                str(args.get("head") or ""),
                str(args.get("base") or ""),
                str(args.get("body") or ""),
                bool(args.get("draft")),
            )
        }
    if action == "merge_pr":
        return {"merged": await api.merge_pr(owner, name, _number(args), str(args.get("method") or "merge"))}
    if action == "list_branches":
        branches = await api.list_branches(owner, name, _limit(args, 100))
        return {"count": len(branches), "branches": branches}
    if action == "get_file":
        return {"file": await api.get_file(owner, name, str(args.get("path") or ""), str(args.get("ref") or ""))}
    if action == "search_code":
        hits = await api.search_code(str(args.get("query") or ""), owner, name, _limit(args, 20))
        return {"count": len(hits), "matches": hits}
    # list_workflow_runs
    runs = await api.list_workflow_runs(owner, name, _limit(args, 10))
    return {"count": len(runs), "runs": runs}


def _enabled(settings: config.Settings) -> bool:
    """Hidden entirely until GitHub is connected — an agent cannot use it without a token."""
    return bool(str(settings.github_token or "").strip())


#: Worker, lead and Administrator, group ``github``. **Not** ``safe``: ``merge_pr`` goes through
#: the approval gate (``approvals.reason_for``), and marking the tool safe would skip it.
toolkit.register(
    SCHEMA,
    run,
    kinds=("worker", "lead", "administrator"),
    enabled=_enabled,
    safe=False,
    group="github",
    tags=("github",),
)
