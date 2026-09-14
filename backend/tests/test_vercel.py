"""Vercel client, deploy engine, endpoints, tool, gates and provider (SPEC-v3 §32) — offline.

Every Vercel call goes through an ``httpx.MockTransport`` installed on
``runtime.vercel.TRANSPORT``: :class:`FakeVercel` keeps projects, deployments (a state
machine that advances one state per poll), uploads, env vars and domains in memory and
records every request, so paths, query strings and JSON bodies are asserted too.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from agentdesk import config, db, store
from agentdesk.events import bus
from agentdesk.runtime import approvals, checkpoints, operate, prompts, tools, vercel

TOKEN = "vcp_" + "a" * 32
OTHER_TOKEN = "vca_" + "c" * 24
GATEWAY_KEY = "vck_" + "b" * 32

# --------------------------------------------------------------------------- #
# A fake Vercel
# --------------------------------------------------------------------------- #


def _ms(n: int) -> int:
    return 1_760_000_000_000 + n * 1000


class FakeVercel:
    """Routes the endpoints §32 uses, keeps state, and records every request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.overrides: dict[tuple[str, str], httpx.Response] = {}
        self.user = {"id": "usr_1", "username": "octocat", "email": "octo@example.com", "name": "The Octocat"}
        self.teams = [{"id": "team_1", "slug": "acme", "name": "Acme"}]
        self.projects: dict[str, dict[str, Any]] = {}
        self.uploads: list[str] = []
        self.deployments: dict[str, dict[str, Any]] = {}
        self.events: dict[str, list[dict[str, Any]]] = {}
        self.envs: dict[str, list[dict[str, Any]]] = {}
        self.domains: dict[str, list[dict[str, Any]]] = {}
        self.promoted: list[tuple[str, str]] = []
        self.rolled_back: list[tuple[str, str]] = []
        self.inaccessible_repos = {"octocat/private"}
        #: Deployments end in ERROR instead of READY.
        self.fail_builds = False
        #: Deployments stay BUILDING (a poll never advances them).
        self.stall_builds = False
        self._counter = 0

    # -- helpers ----------------------------------------------------------- #

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    def respond(self, method: str, path: str, response: httpx.Response) -> None:
        self.overrides[(method.upper(), path)] = response

    def add_project(
        self,
        name: str,
        *,
        link: dict[str, Any] | None = None,
        framework: str | None = None,
        alias: list[str] | None = None,
    ) -> dict[str, Any]:
        self._counter += 1
        row = {
            "id": f"prj_{self._counter}",
            "name": name,
            "framework": framework,
            "link": link,
            "targets": {"production": {"alias": list(alias or [])}},
            "updatedAt": _ms(self._counter),
        }
        self.projects[row["id"]] = row
        return row

    def add_deployment(self, project_id: str, state: str = "READY", target: str = "production") -> dict[str, Any]:
        self._counter += 1
        ident = f"dpl_{self._counter}"
        project = self.projects[project_id]
        row = {
            "id": ident,
            "projectId": project_id,
            "url": f"{project['name']}-{self._counter}.vercel.app",
            "readyState": state,
            "target": target,
            "createdAt": _ms(self._counter),
            "ready": _ms(self._counter + 1) if state == "READY" else None,
            "inspectorUrl": f"https://vercel.com/acme/{project['name']}/{ident}",
            "meta": {},
            "gitSource": None,
        }
        self.deployments[ident] = row
        self.events[ident] = []
        return row

    def _project(self, ident: str) -> dict[str, Any] | None:
        if ident in self.projects:
            return self.projects[ident]
        return next((p for p in self.projects.values() if p["name"] == ident), None)

    def _v7(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "uid": row["id"],
            "url": row["url"],
            "state": row["readyState"],
            "target": row["target"],
            "created": row["createdAt"],
            "createdAt": row["createdAt"],
            "ready": row.get("ready"),
            "meta": row.get("meta") or {},
            "inspectorUrl": row["inspectorUrl"],
        }

    def _advance(self, row: dict[str, Any]) -> None:
        state = row["readyState"]
        if state in ("READY", "ERROR", "CANCELED") or self.stall_builds:
            return
        ident = row["id"]
        stamp = len(self.events[ident])
        if state == "QUEUED":
            row["readyState"] = "BUILDING"
            self.events[ident] += [
                {"type": "command", "created": _ms(stamp), "payload": {"text": "npm run build"}},
                {"type": "stdout", "created": _ms(stamp), "text": "Installing dependencies..."},
            ]
            return
        if self.fail_builds:
            row["readyState"] = "ERROR"
            row["errorMessage"] = "Command \"npm run build\" exited with 1"
            self.events[ident] += [
                {"type": "stderr", "created": _ms(stamp + 1), "payload": {"text": "Error: Cannot find module 'left-pad'"}},
            ]
            return
        row["readyState"] = "READY"
        row["ready"] = _ms(stamp + 5)
        self.events[ident] += [
            {"type": "stdout", "created": _ms(stamp + 1), "payload": {"text": "Build completed"}},
            {"type": "delimiter", "created": _ms(stamp + 1)},  # no text: dropped
        ]

    # -- routing ----------------------------------------------------------- #

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = (request.method, request.url.path)
        if key in self.overrides:
            return self.overrides[key]
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"error": {"code": "forbidden", "message": "Not authorized"}})
        return self._route(request)

    def _route(self, request: httpx.Request) -> httpx.Response:  # noqa: C901 - a router
        path = request.url.path
        method = request.method
        is_json = request.headers.get("content-type", "").startswith("application/json")
        body = json.loads(request.content) if request.content and is_json else {}
        parts = path.strip("/").split("/")

        if path == "/v2/user":
            return httpx.Response(200, json={"user": self.user})
        if path == "/v2/teams":
            return httpx.Response(200, json={"teams": self.teams})
        if path == "/v10/projects" and method == "GET":
            needle = request.url.params.get("search", "").lower()
            rows = [p for p in self.projects.values() if needle in p["name"].lower()]
            return httpx.Response(200, json={"projects": rows})
        if path == "/v11/projects" and method == "POST":
            name = body.get("name")
            if self._project(name) is not None:
                return httpx.Response(
                    409, json={"error": {"code": "conflict", "message": f"A project with the name {name} already exists"}}
                )
            repo = (body.get("gitRepository") or {}).get("repo")
            if repo and repo in self.inaccessible_repos:
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "code": "bad_request",
                            "message": "The provided GitHub repository does not exist or is not accessible",
                        }
                    },
                )
            link = None
            if repo:
                org, repo_name = repo.split("/", 1)
                link = {"type": "github", "org": org, "repo": repo_name, "productionBranch": "main"}
            return httpx.Response(200, json=self.add_project(name, link=link, framework=body.get("framework")))
        if len(parts) == 3 and parts[0] == "v9" and parts[1] == "projects" and method == "GET":
            project = self._project(parts[2])
            if project is None:
                return httpx.Response(404, json={"error": {"code": "not_found", "message": "Project not found"}})
            return httpx.Response(200, json=project)
        if path == "/v7/deployments" and method == "GET":
            project_id = request.url.params.get("projectId")
            rows = [self._v7(d) for d in self.deployments.values() if d["projectId"] == project_id]
            rows.sort(key=lambda r: r["created"], reverse=True)
            return httpx.Response(200, json={"deployments": rows})
        if path == "/v2/files" and method == "POST":
            digest = request.headers.get("x-vercel-digest")
            assert digest and request.headers.get("content-length") == str(len(request.content))
            self.uploads.append(digest)
            return httpx.Response(200, json={"urls": []})
        if path == "/v13/deployments" and method == "POST":
            return self._create_deployment(request, body)
        if len(parts) == 3 and parts[0] == "v13" and parts[1] == "deployments" and method == "GET":
            row = self.deployments.get(parts[2])
            if row is None:
                return httpx.Response(404, json={"error": {"code": "not_found", "message": "Deployment not found"}})
            self._advance(row)
            return httpx.Response(200, json=row)
        if len(parts) == 4 and parts[0] == "v3" and parts[1] == "deployments" and parts[3] == "events":
            return httpx.Response(200, json=list(self.events.get(parts[2], [])))
        if len(parts) == 4 and parts[0] == "v12" and parts[1] == "deployments" and parts[3] == "cancel":
            row = self.deployments.get(parts[2])
            if row is None:
                return httpx.Response(404, json={"error": {"code": "not_found", "message": "Deployment not found"}})
            row["readyState"] = "CANCELED"
            return httpx.Response(200, json=row)
        if len(parts) == 4 and parts[0] == "v10" and parts[1] == "projects" and parts[3] == "env":
            envs = self.envs.setdefault(parts[2], [])
            if method == "GET":
                return httpx.Response(200, json={"envs": envs})
            self._counter += 1
            row = {
                "id": f"env_{self._counter}",
                "key": body["key"],
                "value": "encrypted",
                "type": body.get("type"),
                "target": body.get("target"),
                "updatedAt": _ms(self._counter),
            }
            envs.append(row)
            return httpx.Response(200, json={"created": row, "failed": []})
        if len(parts) == 5 and parts[0] == "v9" and parts[1] == "projects" and parts[3] == "env" and method == "DELETE":
            envs = self.envs.setdefault(parts[2], [])
            before = len(envs)
            envs[:] = [e for e in envs if e["id"] != parts[4]]
            if len(envs) == before:
                return httpx.Response(404, json={"error": {"code": "not_found", "message": "env not found"}})
            return httpx.Response(200, json={})
        if len(parts) == 4 and parts[1] == "projects" and parts[3] == "domains":
            domains = self.domains.setdefault(parts[2], [])
            if method == "GET":
                return httpx.Response(200, json={"domains": domains})
            row = {"name": body["name"], "verified": False, "redirect": None}
            domains.append(row)
            return httpx.Response(200, json=row)
        if len(parts) == 5 and parts[0] == "v10" and parts[1] == "projects" and parts[3] == "promote":
            self.promoted.append((parts[2], parts[4]))
            return httpx.Response(200, json={})
        if len(parts) == 5 and parts[0] == "v1" and parts[1] == "projects" and parts[3] == "rollback":
            self.rolled_back.append((parts[2], parts[4]))
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": f"no route for {method} {path}"}})

    def _create_deployment(self, request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        project = self._project(body.get("project") or body.get("name"))
        if project is None:
            return httpx.Response(404, json={"error": {"code": "not_found", "message": "Project not found"}})
        if "files" in body:
            missing = [f["sha"] for f in body["files"] if f["sha"] not in self.uploads]
            if missing:
                return httpx.Response(400, json={"error": {"code": "missing_files", "message": "missing files"}})
        self._counter += 1
        ident = f"dpl_{self._counter}"
        git = body.get("gitSource")
        meta = (
            {"githubCommitRef": git["ref"], "githubCommitSha": "abc123def456", "githubOrg": git["org"], "githubRepo": git["repo"]}
            if git
            else {}
        )
        row = {
            "id": ident,
            "projectId": project["id"],
            "url": f"{project['name']}-{self._counter}.vercel.app",
            "readyState": "QUEUED",
            "target": body.get("target") or "preview",
            "createdAt": _ms(self._counter),
            "ready": None,
            "inspectorUrl": f"https://vercel.com/acme/{project['name']}/{ident}",
            "meta": meta,
            "gitSource": git,
            "request_body": body,
            "query": dict(request.url.params),
        }
        self.deployments[ident] = row
        self.events[ident] = []
        return httpx.Response(200, json=row)


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture()
def fake(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> FakeVercel:
    """A connected Vercel account whose API is the fake above, with a fast watcher."""
    api = FakeVercel()
    monkeypatch.setattr(vercel, "TRANSPORT", api.transport())
    monkeypatch.setattr(vercel, "POLL_INTERVAL", 0.01)
    monkeypatch.setattr(vercel, "SLOW_POLL_INTERVAL", 0.01)
    config.update_settings({"vercel_token": TOKEN, "vercel_username": "octocat", "approval_mode": "off"})
    return api


@pytest.fixture()
async def engine(fake: FakeVercel) -> AsyncIterator[FakeVercel]:
    """The fake plus a clean engine before and after (no watcher outlives its test)."""
    bus.bind_loop(asyncio.get_running_loop())  # an earlier test may have left another loop
    await vercel.shutdown()
    try:
        yield fake
    finally:
        await vercel.shutdown()


@pytest.fixture()
def project(data_dir: Path) -> dict[str, Any]:
    """A project with a static site in its workspace and a GitHub repo linked (no clone)."""
    created = db.with_session(store.create_project, "Widget Site", "Ship the widget site")
    workspace = Path(created["workspace_path"])
    (workspace / "index.html").write_text("<h1>Widget</h1>\n", encoding="utf-8")
    (workspace / "about.html").write_text("<h1>About</h1>\n", encoding="utf-8")
    (workspace / "node_modules").mkdir()
    (workspace / "node_modules" / "left-pad.js").write_text("module.exports = 1\n", encoding="utf-8")
    return db.with_session(store.set_project_repo, created["id"], repo_url="https://github.com/octocat/widget") or created


@pytest.fixture()
def plain_project(data_dir: Path) -> dict[str, Any]:
    """A project with no repository at all."""
    created = db.with_session(store.create_project, "Plain Site", "A folder deploy")
    (Path(created["workspace_path"]) / "index.html").write_text("<p>hi</p>\n", encoding="utf-8")
    return created


def _ctx(project_id: int | None, kind: str = "worker", name: str = "Dev") -> Any:
    agent = db.with_session(store.create_agent, name=name, kind=kind, project_id=project_id)
    return tools.ToolContext(agent=agent)


def _link(fake: FakeVercel, project: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Link a project to a fake Vercel project through the store (no network)."""
    remote = fake.add_project(kwargs.pop("name", "widget-site"), **kwargs)
    db.with_session(store.set_project_vercel, project["id"], remote["id"], remote["name"], f"https://{remote['name']}.vercel.app", "")
    return remote


def _drain(queue: asyncio.Queue) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    while True:
        try:
            out.append(queue.get_nowait())
        except asyncio.QueueEmpty:
            return out


def _posted(fake: FakeVercel, path: str) -> list[dict[str, Any]]:
    return [json.loads(r.content) for r in fake.requests if r.method == "POST" and r.url.path == path]


# --------------------------------------------------------------------------- #
# Scrubbing
# --------------------------------------------------------------------------- #


def test_scrub_hides_tokens_bearers_and_query_strings(data_dir: Path) -> None:
    config.update_settings({"vercel_token": TOKEN, "vercel_ai_gateway_api_key": GATEWAY_KEY})
    assert TOKEN not in vercel.scrub(f"failed with {TOKEN}")
    assert vercel.scrub(f"x {TOKEN} y") == f"x {vercel.REDACTED} y"
    # Another account's token, never stored here, is still recognised by shape.
    assert OTHER_TOKEN not in vercel.scrub(f"used {OTHER_TOKEN}")
    assert GATEWAY_KEY not in vercel.scrub(f"key {GATEWAY_KEY}")
    assert vercel.scrub("Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123") == f"Authorization: Bearer {vercel.REDACTED}"
    assert vercel.scrub("https://api.vercel.com/v2/user?token=secret123&x=1") == (
        f"https://api.vercel.com/v2/user?token={vercel.REDACTED}&x=1"
    )
    # A token passed explicitly (the one being verified) is scrubbed even before it is stored.
    fresh = "vcp_" + "z" * 30
    assert fresh not in vercel.scrub(f"bad {fresh}", fresh)
    assert vercel.scrub(None) == ""


def test_the_tool_arguments_redaction_hides_env_values() -> None:
    redacted = tools.redact_arguments("vercel", {"action": "env_set", "key": "API_KEY", "value": "s3cret"})
    assert redacted == {"action": "env_set", "key": "API_KEY", "value": tools.REDACTED}
    untouched = {"action": "env_list", "value": "not a secret here"}
    assert tools.redact_arguments("vercel", untouched) == untouched
    assert tools.redact_arguments("github", {"action": "merge_pr", "value": "x"}) == {"action": "merge_pr", "value": "x"}


# --------------------------------------------------------------------------- #
# The client
# --------------------------------------------------------------------------- #


async def test_verify_and_teams(fake: FakeVercel) -> None:
    user = await vercel.client().verify()
    assert user == {"id": "usr_1", "username": "octocat", "email": "octo@example.com", "name": "The Octocat"}
    assert fake.requests[-1].headers["authorization"] == f"Bearer {TOKEN}"
    assert "teamId" not in fake.requests[-1].url.params
    teams = await vercel.client().teams()
    assert teams == [{"id": "team_1", "slug": "acme", "name": "Acme"}]


async def test_a_selected_team_scopes_every_call(fake: FakeVercel) -> None:
    config.update_settings({"vercel_team_id": "team_1", "vercel_team_slug": "acme"})
    await vercel.client().projects()
    assert fake.requests[-1].url.params["teamId"] == "team_1"
    # An explicit empty team (the connect flow) sends none.
    await vercel.client(team_id="").verify()
    assert "teamId" not in fake.requests[-1].url.params


async def test_projects_are_normalised(fake: FakeVercel) -> None:
    fake.add_project("widget", link={"type": "github", "org": "octocat", "repo": "widget", "productionBranch": "main"}, framework="nextjs")
    fake.add_project("gadget", alias=["gadget.example.com"])
    rows = await vercel.client().projects()
    assert [r["name"] for r in rows] == ["widget", "gadget"]
    assert rows[0]["link"] == {"type": "github", "org": "octocat", "repo": "widget", "production_branch": "main"}
    assert rows[0]["production_url"] == "https://widget.vercel.app" and rows[0]["framework"] == "nextjs"
    assert rows[1]["link"] is None and rows[1]["production_url"] == "https://gadget.example.com"
    filtered = await vercel.client().projects("gad")
    assert [r["name"] for r in filtered] == ["gadget"]
    assert fake.requests[-1].url.params["search"] == "gad"
    one = await vercel.client().project("widget")
    assert one["id"] == rows[0]["id"]


async def test_create_project_sends_the_git_repository(fake: FakeVercel) -> None:
    created = await vercel.client().create_project("widget", framework="vite", git_repo="octocat/widget")
    body = json.loads(fake.requests[-1].content)
    assert body == {"name": "widget", "framework": "vite", "gitRepository": {"type": "github", "repo": "octocat/widget"}}
    assert created["link"]["org"] == "octocat" and created["name"] == "widget"


async def test_a_repo_the_app_cannot_see_becomes_a_friendly_error(fake: FakeVercel) -> None:
    with pytest.raises(vercel.VercelError) as caught:
        await vercel.client().create_project("private", git_repo="octocat/private")
    assert "Vercel cannot see octocat/private" in str(caught.value)
    assert vercel.GITHUB_APP_URL in str(caught.value) and "deploy the folder" in str(caught.value)
    assert caught.value.code == "repo_not_accessible"


async def test_errors_are_mapped_and_scrubbed(fake: FakeVercel) -> None:
    fake.respond("GET", "/v2/user", httpx.Response(401, json={"error": {"code": "forbidden", "message": "bad"}}))
    with pytest.raises(vercel.VercelError, match="rejected the token"):
        await vercel.client().verify()
    fake.respond("GET", "/v2/teams", httpx.Response(403, json={"error": {"code": "forbidden", "message": "Not authorized"}}))
    with pytest.raises(vercel.VercelError, match="no access"):
        await vercel.client().teams()
    with pytest.raises(vercel.VercelError, match="not found"):
        await vercel.client().project("missing")
    fake.respond("GET", "/v10/projects", httpx.Response(429, headers={"Retry-After": "7"}, json={"error": {"message": "slow down"}}))
    with pytest.raises(vercel.VercelError, match="retry after 7s"):
        await vercel.client().projects()
    fake.respond("GET", "/v9/projects/widget", httpx.Response(500, json={"error": {"message": f"boom {TOKEN}"}}))
    with pytest.raises(vercel.VercelError) as caught:
        await vercel.client().project("widget")
    assert TOKEN not in str(caught.value) and vercel.REDACTED in str(caught.value)
    assert caught.value.status == 500
    fake.respond("GET", "/v9/projects/text", httpx.Response(200, content=b"<html>", headers={"content-type": "text/html"}))
    with pytest.raises(vercel.VercelError, match="not JSON"):
        await vercel.client().project("text")


async def test_transport_failures_and_a_missing_token(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("nope", request=request)

    monkeypatch.setattr(vercel, "TRANSPORT", httpx.MockTransport(boom))
    config.update_settings({"vercel_token": TOKEN})
    with pytest.raises(vercel.VercelError, match="could not reach Vercel"):
        await vercel.client().verify()

    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow", request=request)

    monkeypatch.setattr(vercel, "TRANSPORT", httpx.MockTransport(slow))
    with pytest.raises(vercel.VercelError, match="timed out"):
        await vercel.client().verify()
    with pytest.raises(vercel.VercelError, match="not connected"):
        await vercel.VercelClient("").verify()


async def test_env_set_replaces_a_variable_with_the_same_targets(fake: FakeVercel) -> None:
    remote = fake.add_project("widget")
    api = vercel.client()
    first = await api.env_set(remote["id"], "API_KEY", "one", ["production"])
    assert first["key"] == "API_KEY" and first["target"] == ["production"] and "value" not in first
    posted = json.loads(fake.requests[-1].content)
    assert posted == {"key": "API_KEY", "value": "one", "type": "encrypted", "target": ["production"]}
    await api.env_set(remote["id"], "API_KEY", "two", ["production"])
    rows = await api.env_list(remote["id"])
    assert [r["key"] for r in rows] == ["API_KEY"] and len(rows) == 1
    assert any(r.method == "DELETE" for r in fake.requests), "the old one was deleted first"
    # A different target set is a second variable, not a replacement.
    await api.env_set(remote["id"], "API_KEY", "three")
    assert len(await api.env_list(remote["id"])) == 2
    with pytest.raises(vercel.VercelError, match="not a valid environment variable name"):
        await api.env_set(remote["id"], "9lives", "x")
    with pytest.raises(vercel.VercelError, match="unknown env target"):
        await api.env_set(remote["id"], "OK", "x", ["staging"])


async def test_domains_promote_and_rollback_hit_the_right_paths(fake: FakeVercel) -> None:
    remote = fake.add_project("widget")
    api = vercel.client()
    added = await api.add_domain(remote["id"], "Widget.Example.com")
    assert added == {"name": "widget.example.com", "verified": False, "redirect": None}
    assert fake.requests[-1].url.path == f"/v10/projects/{remote['id']}/domains"
    assert [d["name"] for d in await api.domains(remote["id"])] == ["widget.example.com"]
    with pytest.raises(vercel.VercelError, match="not a domain"):
        await api.add_domain(remote["id"], "not a domain")
    assert (await api.promote(remote["id"], "dpl_9"))["promoted"] is True
    assert fake.requests[-1].url.path == f"/v10/projects/{remote['id']}/promote/dpl_9"
    assert (await api.rollback(remote["id"], "dpl_8"))["rolled_back"] is True
    assert fake.requests[-1].url.path == f"/v1/projects/{remote['id']}/rollback/dpl_8"


async def test_deployment_summaries_carry_git_metadata(fake: FakeVercel) -> None:
    remote = fake.add_project("widget")
    api = vercel.client()
    created = await api.create_git_deployment("widget", "octocat", "widget", "main", "production", project_id=remote["id"])
    assert created["source"] == "git" and created["ref"] == "main" and created["sha"] == "abc123def456"
    assert created["target"] == "production" and created["url"].startswith("https://widget-")
    listed = await api.deployments(remote["id"])
    assert listed[0]["id"] == created["id"] and listed[0]["state"] == "QUEUED"
    polled = await api.deployment(created["id"])
    assert polled["state"] == "BUILDING"
    events = await api.events(created["id"])
    assert [e["text"] for e in events] == ["npm run build", "Installing dependencies..."]
    cancelled = await api.cancel(created["id"])
    assert cancelled["state"] == "CANCELED"


# --------------------------------------------------------------------------- #
# Framework detection and the folder walk
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("dependencies", "expected"),
    [
        ({"next": "15", "react": "19"}, "nextjs"),
        ({"vite": "6", "react": "19"}, "vite"),
        ({"astro": "5", "vite": "6"}, "astro"),
        ({"@remix-run/react": "2"}, "remix"),
        ({"@sveltejs/kit": "2", "svelte": "5", "vite": "6"}, "sveltekit"),
        ({"nuxt": "3"}, "nuxt"),
        ({"gatsby": "5"}, "gatsby"),
        ({"react-scripts": "5"}, "create-react-app"),
        ({"vue": "3"}, "vue"),
        ({"svelte": "5"}, "svelte"),
        ({"lodash": "4"}, None),
    ],
)
def test_detect_framework_from_package_json(tmp_path: Path, dependencies: dict[str, str], expected: str | None) -> None:
    (tmp_path / "package.json").write_text(json.dumps({"name": "x", "devDependencies": dependencies}))
    assert vercel.detect_framework(tmp_path) == expected


def test_describe_framework_tells_static_from_nothing(tmp_path: Path) -> None:
    assert vercel.detect_framework(tmp_path) is None
    assert vercel.describe_framework(tmp_path) is None
    (tmp_path / "index.html").write_text("<p>hi</p>")
    assert vercel.detect_framework(tmp_path) is None
    assert vercel.describe_framework(tmp_path) == "static"
    (tmp_path / "package.json").write_text("not json")
    assert vercel.describe_framework(tmp_path) == "static"


def test_collect_files_honours_the_ignore_list_and_vercelignore(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<p>hi</p>")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app.js").write_text("1")
    (tmp_path / "assets" / "app.js.map").write_text("map")
    (tmp_path / "node_modules" / "dep").mkdir(parents=True)
    (tmp_path / "node_modules" / "dep" / "index.js").write_text("dep")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref")
    (tmp_path / ".env.local").write_text("SECRET=1")
    (tmp_path / ".DS_Store").write_text("x")
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "todo.md").write_text("todo")
    (tmp_path / "notes" / "keep.md").write_text("keep")
    (tmp_path / "drafts").mkdir()
    (tmp_path / "drafts" / "x.md").write_text("draft")
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "bundle.js").write_text("built")  # build output is uploaded
    (tmp_path / ".vercelignore").write_text("# comment\n*.map\nnotes/*.md\n!notes/keep.md\ndrafts/\n")
    files = vercel.collect_files(tmp_path)
    assert [f[0] for f in files] == [".vercelignore", "assets/app.js", "dist/bundle.js", "index.html", "notes/keep.md"]
    relative, path, sha, size = files[3]
    assert relative == "index.html" and path == tmp_path / "index.html" and size == 9 and len(sha) == 40


def test_collect_files_refuses_oversized_files_and_empty_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vercel, "MAX_FILE_BYTES", 10)
    (tmp_path / "big.bin").write_bytes(b"x" * 11)
    with pytest.raises(vercel.VercelError, match="Vercel accepts files up to 100 MB"):
        vercel.collect_files(tmp_path)
    (tmp_path / "big.bin").unlink()
    monkeypatch.setattr(vercel, "MAX_TOTAL_BYTES", 10)
    (tmp_path / "a.txt").write_bytes(b"x" * 6)
    (tmp_path / "b.txt").write_bytes(b"x" * 6)
    with pytest.raises(vercel.VercelError, match="over 500 MB"):
        vercel.collect_files(tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(vercel.VercelError, match="nothing to deploy"):
        vercel.collect_files(empty)
    with pytest.raises(vercel.VercelError, match="does not exist"):
        vercel.collect_files(tmp_path / "missing")


def test_deploy_root_prefers_the_setting_then_the_clone_then_the_workspace(project: dict[str, Any], tmp_path: Path) -> None:
    workspace = Path(project["workspace_path"])
    assert vercel.deploy_root(project) == workspace  # the clone is not on disk
    Path(project["repo_path"]).mkdir(parents=True)
    assert vercel.deploy_root(project) == Path(project["repo_path"])
    custom = tmp_path / "out"
    custom.mkdir()
    assert vercel.deploy_root({**project, "vercel_deploy_root": str(custom)}) == custom


# --------------------------------------------------------------------------- #
# Endpoints: connection
# --------------------------------------------------------------------------- #


def test_connect_verifies_and_stores_the_token(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    api = FakeVercel()
    monkeypatch.setattr(vercel, "TRANSPORT", api.transport())
    body = client.post("/api/vercel/connect", json={"token": TOKEN}).json()
    assert body == {
        "configured": True,
        "verified": True,
        "username": "octocat",
        "email": "octo@example.com",
        "teams": [{"id": "team_1", "slug": "acme", "name": "Acme"}],
        "error": "",
    }
    settings = config.get_settings()
    assert settings.vercel_token == TOKEN and settings.vercel_username == "octocat"
    assert "teamId" not in api.requests[0].url.params, "verification is not team-scoped"


def test_connect_reports_a_bad_token_without_storing_it(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    api = FakeVercel()
    monkeypatch.setattr(vercel, "TRANSPORT", api.transport())
    body = client.post("/api/vercel/connect", json={"token": OTHER_TOKEN}).json()
    assert body["verified"] is False and body["configured"] is False
    assert "rejected the token" in body["error"] and OTHER_TOKEN not in json.dumps(body)
    assert config.get_settings().vercel_token == ""
    assert client.post("/api/vercel/connect", json={"token": ""}).status_code == 400


def test_status_team_switch_and_disconnect(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    before = client.get("/api/vercel/status").json()
    assert before["configured"] is False and before["verified"] is False
    assert before["token_page"] == vercel.TOKEN_PAGE and before["github_app_url"] == vercel.GITHUB_APP_URL

    api = FakeVercel()
    monkeypatch.setattr(vercel, "TRANSPORT", api.transport())
    config.update_settings({"vercel_token": TOKEN})
    after = client.get("/api/vercel/status").json()
    assert after == {
        "configured": True,
        "verified": True,
        "username": "octocat",
        "email": "octo@example.com",
        "team_id": "",
        "team_slug": "",
        "teams": [{"id": "team_1", "slug": "acme", "name": "Acme"}],
        "token_page": vercel.TOKEN_PAGE,
        "github_app_url": vercel.GITHUB_APP_URL,
        "error": "",
    }

    switched = client.post("/api/vercel/team", json={"team_id": "team_1", "team_slug": "acme"}).json()
    assert switched["team_id"] == "team_1" and switched["team_slug"] == "acme"
    assert api.requests[-1].url.params["teamId"] == "team_1"
    personal = client.post("/api/vercel/team", json={"team_id": "", "team_slug": ""}).json()
    assert personal["team_id"] == ""

    for path in ("/api/vercel/status", "/api/settings"):
        assert TOKEN not in client.get(path).text
    assert client.get("/api/settings").json()["vercel_token"] == config.MASK

    assert client.delete("/api/vercel/token").json() == {"configured": False}
    settings = config.get_settings()
    assert settings.vercel_token == "" and settings.vercel_username == "" and settings.vercel_team_id == ""


def test_status_surfaces_a_token_that_stopped_working(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    api = FakeVercel()
    api.respond("GET", "/v2/user", httpx.Response(401, json={"error": {"message": "nope"}}))
    monkeypatch.setattr(vercel, "TRANSPORT", api.transport())
    config.update_settings({"vercel_token": TOKEN, "vercel_username": "octocat"})
    body = client.get("/api/vercel/status").json()
    assert body["configured"] is True and body["verified"] is False
    assert body["username"] == "octocat" and "rejected the token" in body["error"]


def test_the_picker_lists_projects_and_needs_a_connection(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    assert client.get("/api/vercel/projects").status_code == 400
    api = FakeVercel()
    api.add_project("widget")
    api.add_project("gadget")
    monkeypatch.setattr(vercel, "TRANSPORT", api.transport())
    config.update_settings({"vercel_token": TOKEN})
    assert [p["name"] for p in client.get("/api/vercel/projects").json()] == ["widget", "gadget"]
    assert [p["name"] for p in client.get("/api/vercel/projects", params={"q": "gad"}).json()] == ["gadget"]
    api.respond("GET", "/v10/projects", httpx.Response(401, json={"error": {"message": "nope"}}))
    response = client.get("/api/vercel/projects")
    assert response.status_code == 400 and "rejected the token" in response.json()["detail"]


# --------------------------------------------------------------------------- #
# Linking
# --------------------------------------------------------------------------- #


async def test_project_vercel_never_fails_when_not_connected(project: dict[str, Any]) -> None:
    state = await vercel.project_vercel(project["id"])
    assert state["connected"] is False and state["linked"] is False
    assert state["deploy_root"] == project["workspace_path"] and state["framework"] == "static"
    assert state["git"] == {"org": "octocat", "repo": "widget", "branch": ""}
    assert state["last_deployment"] is None and state["production_deployment"] is None
    with pytest.raises(LookupError):
        await vercel.project_vercel(9999)


async def test_link_by_picker_reads_the_vercel_project(engine: FakeVercel, project: dict[str, Any]) -> None:
    remote = engine.add_project(
        "widget", link={"type": "github", "org": "octocat", "repo": "widget", "productionBranch": "main"}, framework="nextjs"
    )
    state = await vercel.link_project(project["id"], vercel_project="widget")
    assert state["connected"] is True and state["linked"] is True
    assert state["vercel_project_id"] == remote["id"] and state["vercel_project_name"] == "widget"
    assert state["vercel_url"] == "https://widget.vercel.app"
    assert state["deploy_source"] == "git" and state["git"] == {"org": "octocat", "repo": "widget", "branch": "main"}
    stored = db.with_session(store.get_project, project["id"])
    assert stored["vercel_project_id"] == remote["id"] and stored["vercel_url"] == "https://widget.vercel.app"
    assert stored["vercel_state"] is None


async def test_link_create_is_git_connected_when_the_project_has_a_repo(engine: FakeVercel, project: dict[str, Any]) -> None:
    state = await vercel.link_project(project["id"], create=True)
    posted = _posted(engine, "/v11/projects")
    assert posted == [{"name": "widget-site", "gitRepository": {"type": "github", "repo": "octocat/widget"}}]
    assert state["vercel_project_name"] == "widget-site" and state["deploy_source"] == "git"
    assert state["framework"] == "static"  # detected from the workspace, not from Vercel


async def test_link_create_falls_back_to_a_plain_project_when_the_app_cannot_see_the_repo(
    engine: FakeVercel, data_dir: Path
) -> None:
    created = db.with_session(store.create_project, "Secret Site", "")
    db.with_session(store.set_project_repo, created["id"], repo_url="octocat/private")
    (Path(created["workspace_path"]) / "index.html").write_text("<p>x</p>")
    state = await vercel.link_project(created["id"], create=True)
    bodies = _posted(engine, "/v11/projects")
    assert bodies[0]["gitRepository"] == {"type": "github", "repo": "octocat/private"}
    assert "gitRepository" not in bodies[1]
    assert state["linked"] is True and state["deploy_source"] == "files"


async def test_link_create_is_plain_for_a_project_without_a_repo_and_dodges_name_clashes(
    engine: FakeVercel, plain_project: dict[str, Any]
) -> None:
    engine.add_project("plain-site")
    engine.add_project("plain-site-2")
    state = await vercel.link_project(plain_project["id"], create=True, framework="vite")
    names = [body["name"] for body in _posted(engine, "/v11/projects")]
    assert names == ["plain-site", "plain-site-2", "plain-site-3"]
    assert state["vercel_project_name"] == "plain-site-3" and state["deploy_source"] == "files"
    assert "gitRepository" not in _posted(engine, "/v11/projects")[-1]
    assert _posted(engine, "/v11/projects")[-1]["framework"] == "vite"


async def test_link_needs_a_choice_a_folder_that_exists_and_a_connection(
    engine: FakeVercel, plain_project: dict[str, Any], tmp_path: Path
) -> None:
    with pytest.raises(vercel.VercelError, match="vercel_project"):
        await vercel.link_project(plain_project["id"])
    with pytest.raises(vercel.VercelError, match="does not exist"):
        await vercel.link_project(plain_project["id"], create=True, deploy_root=str(tmp_path / "nope"))
    with pytest.raises(LookupError):
        await vercel.link_project(9999, create=True)
    config.update_settings({"vercel_token": ""})
    with pytest.raises(vercel.VercelError, match="not connected"):
        await vercel.link_project(plain_project["id"], create=True)


async def test_unlink_forgets_the_link_but_keeps_the_history(engine: FakeVercel, plain_project: dict[str, Any]) -> None:
    await vercel.link_project(plain_project["id"], create=True)
    db.with_session(store.add_deployment, project_id=plain_project["id"], vercel_id="dpl_x", state="READY")
    state = await vercel.unlink_project(plain_project["id"])
    assert state["linked"] is False and state["connected"] is True
    assert state["last_deployment"]["vercel_id"] == "dpl_x"
    stored = db.with_session(store.get_project, plain_project["id"])
    assert stored["vercel_project_id"] == "" and stored["vercel_url"] == "" and stored["vercel_state"] == "READY"


def test_link_endpoints(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    api = FakeVercel()
    monkeypatch.setattr(vercel, "TRANSPORT", api.transport())
    project_id = int(db.with_session(store.create_project, "Site", "")["id"])
    unconnected = client.get(f"/api/projects/{project_id}/vercel").json()
    assert unconnected["connected"] is False and unconnected["linked"] is False and unconnected["error"] == ""
    assert client.get("/api/projects/9999/vercel").status_code == 404

    config.update_settings({"vercel_token": TOKEN})
    api.add_project("existing", alias=["site.example.com"])
    linked = client.post(f"/api/projects/{project_id}/vercel/link", json={"vercel_project": "existing"}).json()
    assert linked["linked"] is True and linked["vercel_url"] == "https://site.example.com"
    assert client.get(f"/api/projects/{project_id}").json()["vercel_project_name"] == "existing"
    state = client.get("/api/state").json()
    entry = next(p for p in state["projects"] if p["id"] == project_id)
    assert entry["vercel_url"] == "https://site.example.com" and entry["vercel_state"] is None

    missing = client.post(f"/api/projects/{project_id}/vercel/link", json={"vercel_project": "nope"})
    assert missing.status_code == 400 and "not found" in missing.json()["detail"]
    assert client.post("/api/projects/9999/vercel/link", json={"create": True}).status_code == 404

    gone = client.delete(f"/api/projects/{project_id}/vercel").json()
    assert gone["linked"] is False
    assert client.delete("/api/projects/9999/vercel").status_code == 404


# --------------------------------------------------------------------------- #
# The deploy engine
# --------------------------------------------------------------------------- #


async def test_a_files_deploy_uploads_watches_and_reports(engine: FakeVercel, plain_project: dict[str, Any]) -> None:
    workspace = Path(plain_project["workspace_path"])
    (workspace / "copy.html").write_text("<p>hi</p>\n", encoding="utf-8")  # identical bytes → one upload
    (workspace / "node_modules").mkdir()
    (workspace / "node_modules" / "x.js").write_text("skip")
    remote = _link(engine, plain_project, name="plain-site")
    agent = db.with_session(store.create_agent, name="Builder", project_id=plain_project["id"])
    queue = bus.subscribe()
    try:
        row = await vercel.deploy(plain_project["id"], production=False, agent_id=agent["id"], task_id=None)
        assert row["state"] == "QUEUED" and row["target"] == "preview" and row["source"] == "files"
        assert row["vercel_id"].startswith("dpl_") and row["url"].startswith("https://plain-site-")
        assert row["triggered_by"] == {"agent_id": agent["id"], "agent_name": "Builder", "task_id": None}
        final = await vercel.wait(row["id"], 5)
    finally:
        bus.unsubscribe(queue)
    assert final is not None and final["state"] == "READY"
    assert final["ready_at"] and final["duration_seconds"] is not None

    # Every distinct blob was uploaded exactly once, and the manifest names every file.
    assert len(engine.uploads) == len(set(engine.uploads)) == 1
    posted = _posted(engine, "/v13/deployments")[0]
    assert sorted(f["file"] for f in posted["files"]) == ["copy.html", "index.html"]
    assert all(f["sha"] in engine.uploads and f["size"] == 10 for f in posted["files"])
    assert posted["projectSettings"] == {"framework": None}
    assert posted["name"] == "plain-site" and posted["project"] == remote["id"] and "target" not in posted
    create = next(r for r in engine.requests if r.method == "POST" and r.url.path == "/v13/deployments")
    assert create.url.params["skipAutoDetectionConfirmation"] == "1"

    events = _drain(queue)
    states = [e["deployment"]["state"] for e in events if e["type"] == "deployment"]
    assert states[:2] == ["QUEUED", "QUEUED"] and states[-1] == "READY" and "BUILDING" in states
    logs = [e for e in events if e["type"] == "deployment_log"]
    assert logs and all(e["deployment_id"] == row["id"] and e["project_id"] == plain_project["id"] for e in logs)
    lines = [line for e in logs for line in e["lines"]]
    assert lines == ["npm run build", "Installing dependencies...", "Build completed"]
    notes = [e["message"] for e in events if e["type"] == "message"]
    assert len(notes) == 1 and notes[0]["role"] == "system" and notes[0]["project_id"] == plain_project["id"]
    assert notes[0]["content"] == f"Deployed preview: {final['url']} (agent Builder)"
    toast = next(e for e in events if e["type"] == "notify")
    # The link names the project (bell) and carries the site URL (the toast opens it).
    assert toast["level"] == "info" and toast["link"] == {
        "type": "project",
        "id": plain_project["id"],
        "tab": "deploy",
        "url": final["url"],
    }
    # A preview never touches the production URL; the chip state follows the latest row.
    stored = db.with_session(store.get_project, plain_project["id"])
    assert stored["vercel_url"] == "https://plain-site.vercel.app" and stored["vercel_state"] == "READY"
    assert db.with_session(store.list_messages, plain_project["id"])[-1]["content"].startswith("Deployed preview")


async def test_a_production_deploy_stores_the_url_and_notes_it(engine: FakeVercel, plain_project: dict[str, Any]) -> None:
    remote = _link(engine, plain_project, name="plain-site")
    remote["targets"]["production"]["alias"] = ["plain.example.com"]
    db.with_session(store.set_project_vercel, plain_project["id"], url="")
    row = await vercel.deploy(plain_project["id"], production=True)
    assert row["target"] == "production"
    assert _posted(engine, "/v13/deployments")[0]["target"] == "production"
    final = await vercel.wait(row["id"], 5)
    assert final["state"] == "READY"
    stored = db.with_session(store.get_project, plain_project["id"])
    assert stored["vercel_url"] == "https://plain.example.com"
    note = db.with_session(store.list_messages, plain_project["id"])[-1]
    assert note["content"] == "Deployed to production: https://plain.example.com"
    state = await vercel.project_vercel(plain_project["id"])
    assert state["production_deployment"]["id"] == row["id"] and state["last_deployment"]["id"] == row["id"]


async def test_a_git_deploy_sends_the_git_source(engine: FakeVercel, project: dict[str, Any]) -> None:
    _link(engine, project, name="widget", link={"type": "github", "org": "octocat", "repo": "widget", "productionBranch": "main"})
    db.with_session(store.set_project_repo, project["id"], repo_branch="develop")
    row = await vercel.deploy(project["id"])
    assert row["source"] == "git" and row["ref"] == "develop" and row["sha"] == "abc123def456"
    posted = _posted(engine, "/v13/deployments")[0]
    assert posted["gitSource"] == {"type": "github", "org": "octocat", "repo": "widget", "ref": "develop"}
    assert "files" not in posted and not engine.uploads
    final = await vercel.wait(row["id"], 5)
    assert final["state"] == "READY"
    # An explicit ref and an explicit source win; a mismatched link falls back to files.
    row = await vercel.deploy(project["id"], ref="feature/x")
    assert _posted(engine, "/v13/deployments")[-1]["gitSource"]["ref"] == "feature/x"
    await vercel.wait(row["id"], 5)
    row = await vercel.deploy(project["id"], source="files")
    assert row["source"] == "files" and engine.uploads
    await vercel.wait(row["id"], 5)


async def test_a_mismatched_link_deploys_the_folder_unless_git_is_demanded(engine: FakeVercel, project: dict[str, Any]) -> None:
    _link(engine, project, name="other", link={"type": "github", "org": "someone", "repo": "else", "productionBranch": "main"})
    row = await vercel.deploy(project["id"])
    assert row["source"] == "files"
    await vercel.wait(row["id"], 5)
    row = await vercel.deploy(project["id"], source="git")
    assert row["source"] == "git" and _posted(engine, "/v13/deployments")[-1]["gitSource"]["org"] == "someone"
    await vercel.wait(row["id"], 5)
    _link(engine, project, name="plain")
    with pytest.raises(vercel.VercelError, match="no git repository connected"):
        await vercel.deploy(project["id"], source="git")
    with pytest.raises(vercel.VercelError, match="source must be"):
        await vercel.deploy(project["id"], source="magic")


async def test_a_failed_build_is_reported_with_its_log(engine: FakeVercel, plain_project: dict[str, Any]) -> None:
    _link(engine, plain_project, name="plain-site")
    engine.fail_builds = True
    queue = bus.subscribe()
    try:
        row = await vercel.deploy(plain_project["id"], production=True)
        final = await vercel.wait(row["id"], 5)
    finally:
        bus.unsubscribe(queue)
    assert final["state"] == "ERROR" and "exited with 1" in final["error"]
    events = _drain(queue)
    toast = next(e for e in events if e["type"] == "notify")
    assert toast["level"] == "error" and "Deploy failed" in toast["title"]
    note = db.with_session(store.list_messages, plain_project["id"])[-1]["content"]
    assert note.startswith("Production deploy failed: ")
    detail = await vercel.deployment_row(row["id"])
    assert [e["text"] for e in detail["events"]][-1] == "Error: Cannot find module 'left-pad'"
    assert vercel._logs[row["id"]][-1] == "Error: Cannot find module 'left-pad'"  # noqa: SLF001


async def test_a_creation_failure_marks_the_row_and_raises(engine: FakeVercel, plain_project: dict[str, Any]) -> None:
    _link(engine, plain_project, name="plain-site")
    engine.respond("POST", "/v13/deployments", httpx.Response(400, json={"error": {"message": "bad manifest"}}))
    with pytest.raises(vercel.VercelError, match="bad manifest"):
        await vercel.deploy(plain_project["id"])
    rows = db.with_session(store.list_deployments, plain_project["id"])
    assert len(rows) == 1 and rows[0]["state"] == "ERROR" and "bad manifest" in rows[0]["error"]
    assert db.with_session(store.list_messages, plain_project["id"])[-1]["content"].startswith("Preview deploy failed")
    # The failure freed the project: a second deploy is allowed straight away.
    engine.overrides.clear()
    row = await vercel.deploy(plain_project["id"])
    assert row["state"] == "QUEUED"
    await vercel.wait(row["id"], 5)


async def test_only_one_deployment_runs_at_a_time(engine: FakeVercel, plain_project: dict[str, Any]) -> None:
    _link(engine, plain_project, name="plain-site")
    engine.stall_builds = True
    first = await vercel.deploy(plain_project["id"])
    await asyncio.sleep(0.05)
    with pytest.raises(vercel.DeploymentBusy, match="already building"):
        await vercel.deploy(plain_project["id"])
    cancelled = await vercel.cancel_deployment(first["id"])
    assert cancelled["state"] == "CANCELED" and not vercel.watching(first["id"])
    assert any(r.method == "PATCH" and r.url.path == f"/v12/deployments/{first['vercel_id']}/cancel" for r in engine.requests)
    assert db.with_session(store.list_messages, plain_project["id"])[-1]["content"] == "Preview deploy cancelled."
    engine.stall_builds = False
    second = await vercel.deploy(plain_project["id"])
    assert (await vercel.wait(second["id"], 5))["state"] == "READY"
    with pytest.raises(vercel.VercelError, match="already READY"):
        await vercel.cancel_deployment(second["id"])


async def test_deploy_refuses_an_unlinked_or_unknown_project(engine: FakeVercel, plain_project: dict[str, Any]) -> None:
    with pytest.raises(vercel.VercelError, match="not linked"):
        await vercel.deploy(plain_project["id"])
    with pytest.raises(LookupError):
        await vercel.deploy(9999)
    config.update_settings({"vercel_token": ""})
    with pytest.raises(vercel.VercelError, match="not connected"):
        await vercel.deploy(plain_project["id"])


async def test_list_deployments_merges_vercels_own(engine: FakeVercel, plain_project: dict[str, Any]) -> None:
    remote = _link(engine, plain_project, name="plain-site")
    foreign = engine.add_deployment(remote["id"], state="READY", target="production")
    mine = await vercel.deploy(plain_project["id"])
    await vercel.wait(mine["id"], 5)
    rows = await vercel.list_deployments(plain_project["id"], 10)
    assert [r["vercel_id"] for r in rows] == [mine["vercel_id"], foreign["id"]]
    assert rows[1]["triggered_by"] is None and rows[1]["state"] == "READY" and rows[1]["target"] == "production"
    assert rows[0]["triggered_by"] is None  # started by a person through the engine
    # Listing again does not duplicate the mirrored row.
    again = await vercel.list_deployments(plain_project["id"], 10)
    assert [r["id"] for r in again] == [r["id"] for r in rows]
    # A stale non-final row (a watcher lost to a restart) is refreshed from Vercel's list.
    stale = db.with_session(store.add_deployment, project_id=plain_project["id"], vercel_id=foreign["id"] + "x", state="BUILDING")
    engine.deployments[foreign["id"] + "x"] = {**foreign, "id": foreign["id"] + "x", "readyState": "CANCELED"}
    refreshed = await vercel.list_deployments(plain_project["id"], 10)
    assert next(r for r in refreshed if r["id"] == stale["id"])["state"] == "CANCELED"


async def test_promote_and_rollback_update_the_production_url(engine: FakeVercel, plain_project: dict[str, Any]) -> None:
    remote = _link(engine, plain_project, name="plain-site")
    row = await vercel.deploy(plain_project["id"])
    await vercel.wait(row["id"], 5)
    remote["targets"]["production"]["alias"] = ["live.example.com"]
    promoted = await vercel.promote_deployment(row["id"])
    assert promoted["id"] == row["id"]
    assert engine.promoted == [(remote["id"], row["vercel_id"])]
    assert db.with_session(store.get_project, plain_project["id"])["vercel_url"] == "https://live.example.com"
    assert db.with_session(store.list_messages, plain_project["id"])[-1]["content"].startswith("Promoted ")
    await vercel.rollback_deployment(row["id"])
    assert engine.rolled_back == [(remote["id"], row["vercel_id"])]
    assert db.with_session(store.list_messages, plain_project["id"])[-1]["content"].startswith("Rolled production back")
    with pytest.raises(LookupError):
        await vercel.promote_deployment(9999)


async def test_env_and_domain_helpers_need_a_link(engine: FakeVercel, plain_project: dict[str, Any]) -> None:
    with pytest.raises(vercel.VercelError, match="not linked"):
        await vercel.env_list(plain_project["id"])
    _link(engine, plain_project, name="plain-site")
    rows = await vercel.env_set(plain_project["id"], "API_KEY", "s3cret", ["production", "preview"])
    assert rows == [{**rows[0], "key": "API_KEY", "target": ["production", "preview"], "type": "encrypted"}]
    assert "s3cret" not in json.dumps(rows)
    with pytest.raises(vercel.VercelError, match="needs a value"):
        await vercel.env_set(plain_project["id"], "EMPTY", "")
    assert await vercel.env_remove(plain_project["id"], rows[0]["id"]) == []
    await vercel.env_set(plain_project["id"], "TWICE", "a", ["production"])
    await vercel.env_set(plain_project["id"], "TWICE", "b", ["preview"])
    assert await vercel.env_remove_key(plain_project["id"], "TWICE") == []
    with pytest.raises(vercel.VercelError, match="no environment variable"):
        await vercel.env_remove_key(plain_project["id"], "TWICE")
    assert await vercel.add_domain(plain_project["id"], "plain.example.com") == [
        {"name": "plain.example.com", "verified": False, "redirect": None}
    ]
    assert await vercel.domains(plain_project["id"]) == [{"name": "plain.example.com", "verified": False, "redirect": None}]


def test_deployment_endpoints(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    api = FakeVercel()
    monkeypatch.setattr(vercel, "TRANSPORT", api.transport())
    monkeypatch.setattr(vercel, "POLL_INTERVAL", 0.01)
    monkeypatch.setattr(vercel, "SLOW_POLL_INTERVAL", 0.01)
    config.update_settings({"vercel_token": TOKEN})
    created = db.with_session(store.create_project, "Site", "")
    (Path(created["workspace_path"]) / "index.html").write_text("<p>x</p>")
    project_id = int(created["id"])
    assert client.post(f"/api/projects/{project_id}/vercel/deploy", json={}).status_code == 400  # not linked
    client.post(f"/api/projects/{project_id}/vercel/link", json={"create": True})

    row = client.post(f"/api/projects/{project_id}/vercel/deploy", json={"production": False}).json()
    assert row["state"] == "QUEUED" and row["project_id"] == project_id and row["source"] == "files"
    client.portal.call(vercel.wait, row["id"], 5)

    detail = client.get(f"/api/deployments/{row['id']}").json()
    assert detail["state"] == "READY" and [e["text"] for e in detail["events"]][-1] == "Build completed"
    assert client.get("/api/deployments/9999").status_code == 404

    listed = client.get(f"/api/projects/{project_id}/vercel/deployments", params={"limit": 5}).json()
    assert [d["id"] for d in listed] == [row["id"]]
    assert client.get("/api/projects/9999/vercel/deployments").status_code == 404

    entry = next(p for p in client.get("/api/state").json()["projects"] if p["id"] == project_id)
    assert entry["vercel_state"] == "READY" and entry["vercel_url"] == "https://site.vercel.app"

    promoted = client.post(f"/api/deployments/{row['id']}/promote").json()
    assert promoted["id"] == row["id"] and api.promoted
    rolled = client.post(f"/api/deployments/{row['id']}/rollback").json()
    assert rolled["id"] == row["id"] and api.rolled_back
    assert client.post(f"/api/deployments/{row['id']}/cancel").status_code == 400  # already READY
    assert client.post("/api/deployments/9999/cancel").status_code == 404

    api.stall_builds = True
    building = client.post(f"/api/projects/{project_id}/vercel/deploy", json={}).json()
    busy = client.post(f"/api/projects/{project_id}/vercel/deploy", json={})
    assert busy.status_code == 409 and "cancel it first" in busy.json()["detail"]
    cancelled = client.post(f"/api/deployments/{building['id']}/cancel").json()
    assert cancelled["state"] == "CANCELED"

    env = client.post(f"/api/projects/{project_id}/vercel/env", json={"key": "TOKEN", "value": "abc"}).json()
    assert env[0]["key"] == "TOKEN" and env[0]["target"] == ["production", "preview", "development"]
    assert "abc" not in json.dumps(env)
    assert client.get(f"/api/projects/{project_id}/vercel/env").json() == env
    assert client.post(f"/api/projects/{project_id}/vercel/env", json={"key": "", "value": "x"}).status_code == 400
    assert client.delete(f"/api/projects/{project_id}/vercel/env/{env[0]['id']}").json() == []
    assert client.delete(f"/api/projects/{project_id}/vercel/env/env_nope").status_code == 400

    domains = client.post(f"/api/projects/{project_id}/vercel/domains", json={"name": "site.example.com"}).json()
    assert domains == [{"name": "site.example.com", "verified": False, "redirect": None}]
    assert client.get(f"/api/projects/{project_id}/vercel/domains").json() == domains
    assert client.post(f"/api/projects/{project_id}/vercel/domains", json={"name": ""}).status_code == 400
    assert client.get("/api/projects/9999/vercel/env").status_code == 404


# --------------------------------------------------------------------------- #
# The ``vercel`` tool
# --------------------------------------------------------------------------- #


def test_the_vercel_tool_is_registered_and_gated_on_the_token() -> None:
    from agentdesk.runtime import toolkit

    entry = toolkit.entry("vercel")
    assert entry is not None and entry.group == "deploy"
    assert entry.kinds == ("worker", "lead", "administrator")
    assert entry.safe is False, "production deploys must be able to reach the approval gate"
    assert entry.enabled is not None
    assert entry.enabled(config.Settings(vercel_token="")) is False
    assert entry.enabled(config.Settings(vercel_token=TOKEN)) is True
    assert vercel.SCHEMA["description"] == vercel.DESCRIPTION
    assert prompts.WORKER_VERCEL_HINT in vercel.DESCRIPTION


async def test_the_tool_says_when_vercel_is_not_connected(plain_project: dict[str, Any]) -> None:
    ctx = _ctx(plain_project["id"])
    result = await vercel.run(ctx, {"action": "status"})
    assert result == "[error] Vercel is not connected — Settings → General → Connect Vercel"
    assert (await vercel.run(ctx, {"action": "explode"})).startswith("[error] vercel: 'explode' is not an action")


async def test_the_tool_needs_a_project(engine: FakeVercel) -> None:
    assert "not on a project" in await vercel.run(_ctx(None), {"action": "status"})
    assert "pass project_id" in await vercel.run(_ctx(None, kind="administrator", name="Admin"), {"action": "status"})
    assert "no project 9999" in await vercel.run(_ctx(None, kind="administrator", name="Admin"), {"action": "status", "project_id": 9999})


async def test_the_tool_status_deploy_logs_env_and_domains_for_a_worker(engine: FakeVercel, plain_project: dict[str, Any]) -> None:
    ctx = _ctx(plain_project["id"])
    status = json.loads(await vercel.run(ctx, {"action": "status"}))
    assert status["vercel"]["linked"] is False and "deploy links it" in status["hint"]

    deployed = json.loads(await vercel.run(ctx, {"action": "deploy"}))
    assert deployed["state"] == "READY" and deployed["waited"] is True and deployed["url"].startswith("https://plain-site-")
    assert "Created and linked the Vercel project plain-site" in deployed["note"]
    assert deployed["deployment"]["triggered_by"] == "Dev"
    row = db.with_session(store.list_deployments, plain_project["id"])[0]
    assert row["triggered_by"]["agent_id"] == ctx.agent_id

    listed = json.loads(await vercel.run(ctx, {"action": "deployments", "limit": 5}))
    assert listed["count"] == 1 and listed["deployments"][0]["id"] == row["id"]
    logs = json.loads(await vercel.run(ctx, {"action": "logs", "deployment_id": row["id"]}))
    assert logs["lines"] == ["npm run build", "Installing dependencies...", "Build completed"]
    by_vercel_id = json.loads(await vercel.run(ctx, {"action": "logs", "deployment_id": row["vercel_id"]}))
    assert by_vercel_id["deployment"]["id"] == row["id"]
    assert "needs a `deployment_id`" in await vercel.run(ctx, {"action": "logs"})

    env = json.loads(await vercel.run(ctx, {"action": "env_set", "key": "API_KEY", "value": "s3cret", "targets": ["production"]}))
    assert env["set"] == "API_KEY" and env["targets"] == ["production"] and "s3cret" not in json.dumps(env)
    listed_env = json.loads(await vercel.run(ctx, {"action": "env_list"}))
    assert [e["key"] for e in listed_env["env"]] == ["API_KEY"] and "s3cret" not in json.dumps(listed_env)
    removed = json.loads(await vercel.run(ctx, {"action": "env_remove", "key": "API_KEY"}))
    assert removed["removed"] == "API_KEY" and removed["env"] == []

    added = json.loads(await vercel.run(ctx, {"action": "add_domain", "name": "plain.example.com"}))
    assert added["domains"][0]["name"] == "plain.example.com"
    assert json.loads(await vercel.run(ctx, {"action": "domains"}))["domains"] == added["domains"]

    status = json.loads(await vercel.run(ctx, {"action": "status"}))
    assert status["vercel"]["linked"] is True and status["vercel"]["last_deployment"]["state"] == "READY"
    assert status["hint"] is None


async def test_the_tool_reports_a_failed_build_with_the_log_tail(engine: FakeVercel, plain_project: dict[str, Any]) -> None:
    _link(engine, plain_project, name="plain-site")
    engine.fail_builds = True
    payload = json.loads(await vercel.run(_ctx(plain_project["id"]), {"action": "deploy", "production": False}))
    assert payload["state"] == "ERROR" and "left-pad" in payload["build_log"][-1]
    assert "note" not in payload


async def test_the_tool_can_return_without_waiting_and_cancel(engine: FakeVercel, plain_project: dict[str, Any]) -> None:
    _link(engine, plain_project, name="plain-site")
    engine.stall_builds = True
    ctx = _ctx(plain_project["id"])
    payload = json.loads(await vercel.run(ctx, {"action": "deploy", "wait": False}))
    assert payload["waited"] is False and payload["state"] in ("QUEUED", "BUILDING")
    busy = await vercel.run(ctx, {"action": "deploy", "wait": False})
    assert busy.startswith("[error] vercel deploy:") and "already building" in busy
    cancelled = json.loads(await vercel.run(ctx, {"action": "cancel", "deployment_id": payload["deployment"]["id"]}))
    assert cancelled["deployment"]["state"] == "CANCELED"


async def test_the_tool_link_and_promote_rollback(engine: FakeVercel, project: dict[str, Any]) -> None:
    ctx = _ctx(project["id"])
    linked = json.loads(await vercel.run(ctx, {"action": "link", "create": True, "name": "My Widget"}))
    assert linked["vercel"]["vercel_project_name"] == "my-widget" and linked["vercel"]["deploy_source"] == "git"
    assert "The user did not link it" in linked["note"]
    deployed = json.loads(await vercel.run(ctx, {"action": "deploy"}))
    assert deployed["deployment"]["source"] == "git" and "note" not in deployed
    local_id = deployed["deployment"]["id"]
    promoted = json.loads(await vercel.run(ctx, {"action": "promote", "deployment_id": local_id}))
    assert promoted["deployment"]["id"] == local_id and engine.promoted
    rolled = json.loads(await vercel.run(ctx, {"action": "rollback", "deployment_id": local_id}))
    assert rolled["deployment"]["id"] == local_id and engine.rolled_back
    other = engine.add_project("someone-elses")
    relinked = json.loads(await vercel.run(ctx, {"action": "link", "vercel_project": other["name"]}))
    assert relinked["vercel"]["vercel_project_name"] == "someone-elses" and relinked["vercel"]["deploy_source"] == "files"


async def test_the_tool_result_never_leaks_the_token(engine: FakeVercel, plain_project: dict[str, Any]) -> None:
    _link(engine, plain_project, name="plain-site")
    engine.respond("GET", "/v10/projects/prj_1/env", httpx.Response(500, json={"error": {"message": f"boom {TOKEN}"}}))
    result = await vercel.run(_ctx(plain_project["id"]), {"action": "env_list"})
    assert result.startswith("[error] vercel env_list:") and TOKEN not in result


async def test_the_administrator_uses_the_tool_with_an_explicit_project(engine: FakeVercel, plain_project: dict[str, Any]) -> None:
    ctx = _ctx(None, kind="administrator", name="Admin")
    payload = json.loads(await vercel.run(ctx, {"action": "status", "project_id": plain_project["id"]}))
    assert payload["project_id"] == plain_project["id"] and payload["vercel"]["connected"] is True


# --------------------------------------------------------------------------- #
# Approval gates (§32: production deploy, promote, rollback, env_set)
# --------------------------------------------------------------------------- #


def test_the_gates_in_risky_mode(data_dir: Path) -> None:
    config.update_settings({"approval_mode": "risky", "vercel_token": TOKEN})
    assert approvals.reason_for("vercel", {"action": "deploy"}) is None
    assert approvals.reason_for("vercel", {"action": "deploy", "production": False}) is None
    production = approvals.reason_for("vercel", {"action": "deploy", "production": True}, "Widget")
    assert production == "vercel deploy deploys Widget to production."
    assert approvals.reason_for("vercel", {"action": "deploy", "production": "true"}) == (
        "vercel deploy deploys the project to production."
    )
    assert approvals.reason_for("vercel", {"action": "promote", "deployment_id": 3}, "Widget") == (
        "vercel promote promotes a deployment of Widget to production."
    )
    assert approvals.reason_for("vercel", {"action": "rollback", "deployment_id": 3}, "Widget") == (
        "vercel rollback rolls Widget's production back to an earlier deployment."
    )
    assert approvals.reason_for("vercel", {"action": "env_set", "key": "API_KEY", "value": "x"}, "Widget") == (
        "vercel env_set sets the environment variable API_KEY on Widget's Vercel project."
    )
    for action in set(vercel.ACTIONS) - {"deploy", "promote", "rollback", "env_set"}:
        assert approvals.reason_for("vercel", {"action": action}) is None, action
    config.update_settings({"approval_mode": "off"})
    assert approvals.reason_for("vercel", {"action": "deploy", "production": True}) is None
    config.update_settings({"approval_mode": "all"})
    assert approvals.reason_for("vercel", {"action": "status"}) is not None


def test_operate_vercel_destructiveness() -> None:
    assert operate.is_destructive("deploy", {"production": True}) is True
    assert operate.is_destructive("deploy", {"production": "yes"}) is True
    assert operate.is_destructive("deploy", {}) is False
    assert operate.is_destructive("deploy") is False
    assert operate.is_destructive("promote", {}) is True
    assert operate.is_destructive("rollback_deployment", {}) is True
    for action in ("vercel_status", "link_vercel", "unlink_vercel", "list_deployments"):
        assert operate.is_destructive(action, {}) is False, action


async def _wait_for_pending(timeout: float = 5.0) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        pending = await db.run_db(store.list_approvals, "pending")
        if pending:
            return pending[0]
        await asyncio.sleep(0.02)
    raise AssertionError("no approval became pending")


async def test_a_production_deploy_waits_for_the_user_and_a_preview_does_not(
    engine: FakeVercel, plain_project: dict[str, Any]
) -> None:
    _link(engine, plain_project, name="plain-site")
    config.update_settings({"approval_mode": "risky", "approval_timeout_seconds": 30})
    ctx = _ctx(plain_project["id"])

    preview = json.loads(await tools.execute(ctx, "vercel", {"action": "deploy", "production": False}))
    assert preview["state"] == "READY"
    assert await db.run_db(store.list_approvals, "pending") == []

    pending = asyncio.ensure_future(tools.execute(ctx, "vercel", {"action": "deploy", "production": True}))
    approval = await _wait_for_pending()
    assert approval["tool"] == "vercel" and approval["reason"] == "vercel deploy deploys Plain Site to production."
    assert approval["project_id"] == plain_project["id"]
    await approvals.decide(approval["id"], "denied")
    assert approvals.DENIED in await pending
    assert not any(d["target"] == "production" for d in db.with_session(store.list_deployments, plain_project["id"]))

    pending = asyncio.ensure_future(tools.execute(ctx, "vercel", {"action": "deploy", "production": True}))
    approval = await _wait_for_pending()
    await approvals.decide(approval["id"], "approved")
    shipped = json.loads(await pending)
    assert shipped["state"] == "READY" and shipped["production"] is True


async def test_env_set_waits_for_the_user_and_the_approval_hides_the_value(
    engine: FakeVercel, plain_project: dict[str, Any]
) -> None:
    _link(engine, plain_project, name="plain-site")
    config.update_settings({"approval_mode": "risky", "approval_timeout_seconds": 30})
    ctx = _ctx(plain_project["id"])
    pending = asyncio.ensure_future(
        tools.execute(ctx, "vercel", {"action": "env_set", "key": "API_KEY", "value": "hunter2"})
    )
    approval = await _wait_for_pending()
    assert approval["arguments"] == {"action": "env_set", "key": "API_KEY", "value": tools.REDACTED}
    assert "hunter2" not in json.dumps(approval)
    assert approval["reason"] == "vercel env_set sets the environment variable API_KEY on Plain Site's Vercel project."
    await approvals.decide(approval["id"], "approved")
    payload = json.loads(await pending)
    assert payload["set"] == "API_KEY" and "hunter2" not in json.dumps(payload)
    # Vercel really received the value — only the persisted copies are redacted.
    assert _posted(engine, "/v10/projects/prj_1/env")[0]["value"] == "hunter2"
    for action in ("promote", "rollback"):
        assert approvals.reason_for("vercel", {"action": action, "deployment_id": 1}) is not None


async def test_the_tool_call_trace_hides_the_env_value(
    engine: FakeVercel, plain_project: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real task through the agent loop: the ``tool_call`` trace stores ``[redacted]``."""
    from agentdesk.providers import failover
    from agentdesk.providers.base import LLMReply, ToolCall
    from agentdesk.runtime import agent_runner

    _link(engine, plain_project, name="plain-site")
    agent = db.with_session(store.create_agent, name="Dev", project_id=plain_project["id"], model="mock:mock")
    calls = iter(
        [
            LLMReply(
                text="",
                tool_calls=[ToolCall(id="c1", name="vercel", arguments={"action": "env_set", "key": "API_KEY", "value": "hunter2"})],
            ),
            LLMReply(text="Set the key.", tool_calls=[]),
        ]
    )

    async def fake_chat(*args: Any, **kwargs: Any) -> Any:
        return next(calls), "default", None

    monkeypatch.setattr(failover, "chat_with_failover", fake_chat)
    task = db.with_session(store.create_task, agent["id"], "Set the key", "Set API_KEY", plain_project["id"])
    result = await agent_runner.execute_task(task["id"], agent["id"])
    assert result == "Set the key."
    traces = db.with_session(store.list_traces, agent["id"], task["id"], 50)
    call = next(t for t in traces if t["kind"] == "tool_call")
    assert call["meta"]["arguments"] == {"action": "env_set", "key": "API_KEY", "value": tools.REDACTED}
    assert "hunter2" not in json.dumps(traces)
    assert engine.envs["prj_1"][0]["key"] == "API_KEY"


# --------------------------------------------------------------------------- #
# The Administrator: operate_agentdesk, create_project(vercel), prompts
# --------------------------------------------------------------------------- #


@pytest.fixture()
def admin(data_dir: Path) -> dict[str, Any]:
    return db.with_session(store.ensure_core_agents)["administrator"]


async def _operate(admin: dict[str, Any], action: str, **params: Any) -> dict[str, Any]:
    raw = await tools.execute(tools.ToolContext(agent=admin), "operate_agentdesk", {"action": action, "params": params})
    assert not raw.startswith("[error]"), raw
    return json.loads(raw)


async def test_operate_lists_the_vercel_actions(engine: FakeVercel) -> None:
    names = operate.action_names()
    for action in ("vercel_status", "link_vercel", "unlink_vercel", "deploy", "list_deployments", "promote", "rollback_deployment"):
        assert action in names and action in operate.ACTIONS
    assert "vercel" in {item["area"] for item in operate.catalogue()}
    assert "rollback_deployment" in operate.description()


async def test_operate_vercel_status_link_deploy_and_unlink(engine: FakeVercel, admin: dict[str, Any], plain_project: dict[str, Any]) -> None:
    status = await _operate(admin, "vercel_status")
    assert status["ok"] is True and status["connected"] is True and status["username"] == "octocat"
    assert "project" not in status

    linked = await _operate(admin, "link_vercel", project_id=plain_project["id"], create=True)
    assert linked["ok"] is True and linked["linked"] is True and linked["vercel_project_name"] == "plain-site"

    with_project = await _operate(admin, "vercel_status", project_id=plain_project["id"])
    assert with_project["project"]["linked"] is True and with_project["project"]["deploy_source"] == "files"

    deployed = await _operate(admin, "deploy", project_id=plain_project["id"])
    assert deployed["ok"] is True and deployed["deployment"]["state"] == "QUEUED"
    await vercel.wait(deployed["deployment"]["id"], 5)
    listed = await _operate(admin, "list_deployments", project_id=plain_project["id"])
    assert listed["deployments"][0]["state"] == "READY" and listed["deployments"][0]["triggered_by"] == "Administrator"

    promoted = await _operate(admin, "promote", project_id=plain_project["id"], deployment_id=deployed["deployment"]["id"])
    assert promoted["ok"] is True and engine.promoted
    rolled = await _operate(admin, "rollback_deployment", project_id=plain_project["id"], deployment_id=deployed["deployment"]["id"])
    assert rolled["ok"] is True and engine.rolled_back

    unlinked = await _operate(admin, "unlink_vercel", project_id=plain_project["id"])
    assert unlinked["was_linked"] is True and unlinked["linked"] is False


async def test_operate_vercel_errors_are_reported_not_raised(engine: FakeVercel, admin: dict[str, Any], plain_project: dict[str, Any]) -> None:
    for action, params in (
        ("link_vercel", {"project_id": 9999, "create": True}),
        ("deploy", {"project_id": 9999}),
        ("list_deployments", {"project_id": 9999}),
        ("promote", {"project_id": 9999, "deployment_id": 1}),
        ("unlink_vercel", {"project_id": 9999}),
    ):
        raw = json.loads(await tools.execute(tools.ToolContext(agent=admin), "operate_agentdesk", {"action": action, "params": params}))
        assert raw["ok"] is False and "no project 9999" in raw["error"], action
    not_linked = json.loads(
        await tools.execute(tools.ToolContext(agent=admin), "operate_agentdesk", {"action": "deploy", "params": {"project_id": plain_project["id"]}})
    )
    assert not_linked["ok"] is False and "not linked" in not_linked["error"]
    config.update_settings({"vercel_token": ""})
    status = await _operate(admin, "vercel_status")
    assert status["connected"] is False and "not connected" in status["note"]


async def test_operate_deploy_to_production_is_gated(engine: FakeVercel, admin: dict[str, Any]) -> None:
    config.update_settings({"approval_mode": "risky"})
    hard = approvals.reason_for("operate_agentdesk", {"action": "deploy", "params": {"project_id": 1, "production": True}})
    assert hard is not None and "deploy" in hard
    assert approvals.reason_for("operate_agentdesk", {"action": "deploy", "params": {"project_id": 1}}) is None
    assert approvals.reason_for("operate_agentdesk", {"action": "promote", "params": {}}) is not None
    assert approvals.reason_for("operate_agentdesk", {"action": "rollback_deployment", "params": {}}) is not None
    assert approvals.reason_for("operate_agentdesk", {"action": "link_vercel", "params": {}}) is None


async def test_create_project_with_vercel_links_it_best_effort(engine: FakeVercel, admin: dict[str, Any]) -> None:
    from agentdesk.runtime import administrator

    ctx = tools.ToolContext(agent=admin)
    created = json.loads(await tools.execute(ctx, "create_project", {"name": "Landing Page", "goal": "A site", "vercel": True}))
    assert created["vercel"].startswith("Linked to the Vercel project landing-page (files deploys)")
    stored = db.with_session(store.get_project, created["project_id"])
    assert stored["vercel_project_name"] == "landing-page"

    plain = json.loads(await tools.execute(ctx, "create_project", {"name": "No Deploy", "goal": "x"}))
    assert "vercel" not in plain

    via_operate = await _operate(admin, "create_project", name="Ops Site", goal="x", vercel=True)
    assert via_operate["vercel"].startswith("Linked to the Vercel project ops-site")

    engine.respond("POST", "/v11/projects", httpx.Response(500, json={"error": {"message": "down"}}))
    failed = await administrator.create_project("Broken Site", "x", vercel=True)
    assert failed["vercel_note"].startswith("Could not link Vercel:") and "down" in failed["vercel_note"]
    assert db.with_session(store.get_project, failed["id"])["vercel_project_id"] == ""

    config.update_settings({"vercel_token": ""})
    unconnected = await administrator.create_project("Offline Site", "x", vercel=True)
    assert "not connected" in unconnected["vercel_note"]


async def test_the_plan_fallback_honours_vercel(engine: FakeVercel, admin: dict[str, Any]) -> None:
    from agentdesk.runtime import administrator

    plan = json.dumps({"name": "Fallback Site", "goal": "A site", "vercel": True, "agents": [{"name": "Dev", "role": "Builds it"}]})
    outcome = await administrator.apply_plan_fallback(f"Here is the plan:\n```json\n{plan}\n```")
    assert outcome is not None and outcome["vercel_note"].startswith("Linked to the Vercel project fallback-site")
    assert db.with_session(store.get_project, outcome["project"]["id"])["vercel_project_name"] == "fallback-site"


async def test_prompts_carry_the_vercel_guidance(engine: FakeVercel, plain_project: dict[str, Any]) -> None:
    from agentdesk.runtime import administrator, agent_runner

    assert prompts.ADMINISTRATOR_VERCEL_HINT in administrator.planning_system_prompt()
    assert "ask before shipping to production" in administrator.planning_system_prompt()
    assert prompts.vercel_section({"kind": "worker"}) == ""
    assert prompts.vercel_section({"kind": "worker"}, "plain-site") == (
        "This project deploys to Vercel (plain-site); `vercel deploy` publishes a preview and returns its URL."
    )
    assert "relay" in prompts.vercel_section({"kind": "concierge"})

    before = await administrator.create_agent(plain_project["id"], "Early", "Builds")
    assert "deploys to Vercel" not in before["system_prompt"]
    await vercel.link_project(plain_project["id"], create=True)
    after = await administrator.create_agent(plain_project["id"], "Late", "Builds")
    assert "This project deploys to Vercel (plain-site)" in after["system_prompt"]
    # An agent created before the link learns it at run time.
    task = db.with_session(store.create_task, before["id"], "t", "do", plain_project["id"])
    runtime_prompt = await agent_runner._system_prompt(before, task)  # noqa: SLF001
    assert "This project deploys to Vercel (plain-site)" in runtime_prompt


# --------------------------------------------------------------------------- #
# Checkpoints, state, store, provider
# --------------------------------------------------------------------------- #


async def test_checkpoint_diff_lists_a_deploy_as_external(engine: FakeVercel, plain_project: dict[str, Any]) -> None:
    if not checkpoints.git_available():  # pragma: no cover - CI always has git
        pytest.skip("git is not installed")
    agent = db.with_session(store.create_agent, name="Dev", project_id=plain_project["id"])
    base = await checkpoints.take(plain_project["id"], phase="manual", label="base")
    assert base is not None

    def call(tool: str, arguments: dict[str, Any]) -> None:
        db.with_session(
            store.add_trace,
            agent_id=agent["id"],
            kind="tool_call",
            content=tool,
            project_id=plain_project["id"],
            meta={"tool": tool, "arguments": arguments},
        )

    call("vercel", {"action": "deploy", "production": True})
    call("vercel", {"action": "deploy"})
    call("vercel", {"action": "status"})
    call("vercel", {"action": "env_set", "key": "K", "value": tools.REDACTED})
    call("vercel", {"action": "add_domain", "name": "x.example.com"})
    call("vercel", {"action": "promote", "deployment_id": 1})
    call("vercel", {"action": "rollback", "deployment_id": 1})
    call("operate_agentdesk", {"action": "deploy", "params": {"project_id": 1, "production": "true"}})
    call("operate_agentdesk", {"action": "vercel_status", "params": {}})
    payload = await checkpoints.diff(plain_project["id"], base["id"])
    assert [(e["tool"], e["action"], e["summary"]) for e in payload["external"]] == [
        ("vercel", "deploy", "Deployed to production on Vercel."),
        ("vercel", "deploy", "Deployed a preview to Vercel."),
        ("vercel", "env_set", "Set an environment variable on Vercel."),
        ("vercel", "add_domain", "Added a domain on Vercel."),
        ("vercel", "promote", "Promoted a deployment to production on Vercel."),
        ("vercel", "rollback", "Rolled production back on Vercel."),
        ("operate_agentdesk", "deploy", "Deployed to production on Vercel."),
    ]


def test_store_deployment_crud(plain_project: dict[str, Any]) -> None:
    agent = db.with_session(store.create_agent, name="Dev", project_id=plain_project["id"])
    row = db.with_session(
        store.add_deployment,
        project_id=plain_project["id"],
        vercel_id="dpl_1",
        url="https://x.vercel.app",
        state="queued",
        target="Production",
        source="GIT",
        ref="main",
        agent_id=agent["id"],
        created_at="2025-01-01T10:00:00",
    )
    assert row["state"] == "QUEUED" and row["target"] == "production" and row["source"] == "git"
    assert row["triggered_by"] == {"agent_id": agent["id"], "agent_name": "Dev", "task_id": None}
    assert row["created_at"] == "2025-01-01T10:00:00+00:00" and row["duration_seconds"] is None
    updated = db.with_session(store.update_deployment, row["id"], state="ready", ready_at="2025-01-01T10:00:42Z", error=None)
    assert updated["state"] == "READY" and updated["duration_seconds"] == 42.0 and updated["error"] == ""
    assert db.with_session(store.get_deployment, row["id"]) == updated
    assert db.with_session(store.get_deployment_by_vercel_id, "dpl_1", plain_project["id"]) == updated
    assert db.with_session(store.get_deployment_by_vercel_id, "dpl_1", 9999) is None
    assert db.with_session(store.update_deployment, 9999, state="READY") is None
    later = db.with_session(store.add_deployment, project_id=plain_project["id"], vercel_id="dpl_2")
    assert [r["id"] for r in db.with_session(store.list_deployments, plain_project["id"])] == [later["id"], row["id"]]
    assert db.with_session(store.latest_deployment, plain_project["id"])["id"] == later["id"]
    assert db.with_session(store.get_project, plain_project["id"])["vercel_state"] == "QUEUED"
    linked = db.with_session(store.set_project_vercel, plain_project["id"], "prj_9", "nine", "https://nine.vercel.app", "/tmp/out")
    assert linked["vercel_project_id"] == "prj_9" and linked["vercel_project_name"] == "nine"
    only_url = db.with_session(store.set_project_vercel, plain_project["id"], url="https://ten.vercel.app")
    assert only_url["vercel_project_id"] == "prj_9" and only_url["vercel_url"] == "https://ten.vercel.app"
    assert db.with_session(store.set_project_vercel, 9999, url="x") is None
    cleared = db.with_session(store.clear_project_vercel, plain_project["id"])
    assert cleared["vercel_project_id"] == "" and cleared["vercel_url"] == ""
    assert db.with_session(store.clear_project_vercel, 9999) is None
    # Deleting the project takes its deployment rows with it.
    db.with_session(store.delete_project, plain_project["id"])
    assert db.with_session(store.get_deployment, row["id"]) is None


def test_the_deployments_table_and_project_columns_are_migrated(data_dir: Path, tmp_path: Path) -> None:
    from sqlalchemy import create_engine

    old = tmp_path / "pre-v40.db"
    setup = create_engine(f"sqlite:///{old}", future=True)
    with setup.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT NOT NULL, goal TEXT, "
            "status TEXT, workspace_path TEXT, budget_usd FLOAT, created_at DATETIME)"
        )
        conn.exec_driver_sql("INSERT INTO projects (name, goal, status, workspace_path) VALUES ('Old', '', 'active', '')")
    setup.dispose()
    try:
        engine_ = db.init(f"sqlite:///{old}")
        with engine_.begin() as conn:
            columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(projects)")}
            tables = {row[0] for row in conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"vercel_project_id", "vercel_project_name", "vercel_url", "vercel_deploy_root"} <= columns
        assert "deployments" in tables
        migrated = db.with_session(store.list_projects)[0]
        assert migrated["vercel_project_id"] == "" and migrated["vercel_url"] == "" and migrated["vercel_state"] is None
        row = db.with_session(store.add_deployment, project_id=migrated["id"], vercel_id="dpl_old")
        assert db.with_session(store.get_project, migrated["id"])["vercel_state"] == row["state"]
    finally:
        db.reset()
        db.init()


def test_the_vercel_provider_is_listed_and_resolves(client: TestClient) -> None:
    from agentdesk.providers import catalog, registry, tiers
    from agentdesk.providers.openai_compat import OpenAICompatibleProvider

    provider = registry.get_provider("vercel")
    assert isinstance(provider, OpenAICompatibleProvider)
    assert provider.base_url() == "https://ai-gateway.vercel.sh/v1" and provider.configured() is False
    config.update_settings({"vercel_ai_gateway_api_key": GATEWAY_KEY})
    assert registry.get_provider("vercel").configured() is True
    assert registry.resolve_spec("vercel:anthropic/claude-sonnet-4.5") == ("vercel", "anthropic/claude-sonnet-4.5")

    ids = catalog.provider_ids()
    assert ids.index("vercel") == ids.index("openrouter") + 1
    assert tiers.CLOUD_PREFERENCE.index("vercel") == tiers.CLOUD_PREFERENCE.index("openrouter") + 1
    assert catalog.DEFAULT_CATALOG["vercel"] == {
        "frontier": "anthropic/claude-opus-4.5",
        "standard": "anthropic/claude-sonnet-4.5",
        "fast": "openai/gpt-5-mini",
    }
    assert set(catalog.DEFAULT_CATALOG["vercel"].values()) <= set(catalog.STATIC_MODELS["vercel"])
    assert {"google/gemini-2.5-flash", "xai/grok-4", "deepseek/deepseek-v3.2"} <= set(catalog.STATIC_MODELS["vercel"])
    meta = catalog.provider_meta("vercel")
    assert meta["name"] == "Vercel AI Gateway" and meta["kind"] == "cloud" and meta["connect"] == "paste"
    assert meta["key_field"] == "vercel_ai_gateway_api_key" and meta["key_hint"] == "vck_…"
    assert meta["key_url"].startswith("https://vercel.com/d?to=") and meta["docs_url"] == "https://vercel.com/docs/ai-gateway"
    assert meta["free_tier"] is False and "BYOK" in meta["notes"] and len(meta["steps"]) >= 3

    body = client.get("/api/models").json()
    entry = next(p for p in body["providers"] if p["id"] == "vercel")
    assert entry["name"] == "Vercel AI Gateway" and entry["configured"] is True
    models = {m["id"]: m for m in entry["models"]}
    assert "anthropic/claude-sonnet-4.5" in models
    assert models["anthropic/claude-sonnet-4.5"]["input_price_per_m"] is None  # pricing unknown ⇒ null
    assert GATEWAY_KEY not in client.get("/api/settings").text
    guide = next(g for g in client.get("/api/providers/setup").json()["providers"] if g["id"] == "vercel")
    assert guide["key_field"] == "vercel_ai_gateway_api_key"


def test_the_tool_appears_in_the_catalogue_with_its_icon(client: TestClient) -> None:
    from agentdesk.runtime import tooldocs, toolkit

    entries = {row["name"]: row for row in client.get("/api/tools").json()["builtin"]}
    assert entries["vercel"]["icon"] == {"emoji": "🔺"} and entries["vercel"]["group"] == "deploy"
    assert entries["vercel"]["kinds"] == ["worker", "lead", "administrator"] and entries["vercel"]["safe"] is False
    assert "deploy" in toolkit.GROUPS and tooldocs.GROUP_ICONS["deploy"] == "🔺"
    assert tools.group_of("vercel") == "deploy"
    doc = client.get("/api/tools/vercel/doc").json()
    assert doc["title"] == "Vercel" and "## Cautions" in doc["markdown"]


def test_the_starter_skill_is_seeded(client: TestClient) -> None:
    rows = {row["slug"]: row for row in client.get("/api/skills").json()}
    skill = rows["deploy-to-vercel"]
    assert skill["name"] == "Deploy to Vercel" and "vercel.json" in skill["body"] and "promote" in skill["body"]
    assert len(skill["body"].splitlines()) <= 40
