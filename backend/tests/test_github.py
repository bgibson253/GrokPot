"""GitHub client, endpoints, tools and repo actions (SPEC-v3 §25) — offline.

Every GitHub call goes through an ``httpx.MockTransport`` installed on
``runtime.github.TRANSPORT``, so the whole surface (client, tool, endpoints and the
``operate_agentdesk`` repo actions) is exercised without a socket. The recorded requests
are asserted too: paths, query strings and JSON bodies are part of the contract.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from agentdesk import config, db, store
from agentdesk.runtime import approvals, github, gitops, operate

TOKEN = "ghp_" + "a" * 36

# --------------------------------------------------------------------------- #
# A fake GitHub
# --------------------------------------------------------------------------- #

REPO = {
    "full_name": "octocat/widget",
    "name": "widget",
    "owner": {"login": "octocat"},
    "private": True,
    "default_branch": "main",
    "description": "A thing that widgets",
    "html_url": "https://github.com/octocat/widget",
    "clone_url": "https://github.com/octocat/widget.git",
    "pushed_at": "2026-09-01T10:00:00Z",
    "open_issues_count": 3,
}
OTHER_REPO = {**REPO, "full_name": "octocat/gadget", "name": "gadget", "description": "Gadgets"}
ISSUE = {
    "number": 7,
    "title": "Importer is slow",
    "state": "open",
    "body": "It takes 40 seconds.",
    "labels": [{"name": "bug"}, {"name": "perf"}],
    "user": {"login": "octocat"},
    "comments": 2,
    "html_url": "https://github.com/octocat/widget/issues/7",
}
PR = {
    "number": 12,
    "title": "Cache the schema lookups",
    "state": "open",
    "draft": False,
    "head": {"ref": "perf/cache"},
    "base": {"ref": "main"},
    "user": {"login": "octocat"},
    "merged": False,
    "additions": 40,
    "deletions": 5,
    "changed_files": 2,
    "mergeable": True,
    "mergeable_state": "clean",
    "html_url": "https://github.com/octocat/widget/pull/12",
}


class FakeGitHub:
    """Routes the handful of endpoints §25 uses, and records every request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.overrides: dict[tuple[str, str], httpx.Response] = {}

    def respond(self, method: str, path: str, response: httpx.Response) -> None:
        self.overrides[(method.upper(), path)] = response

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = (request.method, request.url.path)
        if key in self.overrides:
            return self.overrides[key]
        return self._route(request)

    def _route(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        page = request.url.params.get("page", "1")
        body = json.loads(request.content) if request.content else {}

        if path == "/user":
            return httpx.Response(
                200, json={"login": "octocat", "name": "The Octocat", "avatar_url": "https://x/y.png"}
            )
        if path == "/user/repos":
            return httpx.Response(200, json=[REPO, OTHER_REPO] if page == "1" else [])
        if path == "/repos/octocat/widget" and request.method == "GET":
            return httpx.Response(200, json=REPO)
        if path == "/user/repos" and request.method == "POST":  # pragma: no cover - handled above
            return httpx.Response(201, json=REPO)
        if path == "/repos/octocat/widget/issues" and request.method == "GET":
            rows = [ISSUE, {**ISSUE, "number": 8, "pull_request": {"url": "…"}}]
            return httpx.Response(200, json=rows if page == "1" else [])
        if path == "/repos/octocat/widget/issues" and request.method == "POST":
            return httpx.Response(201, json={**ISSUE, "number": 9, "title": body.get("title")})
        if path == "/repos/octocat/widget/issues/7":
            return httpx.Response(200, json=ISSUE)
        if path == "/repos/octocat/widget/issues/7/comments":
            return httpx.Response(
                201, json={"id": 555, "html_url": "https://github.com/octocat/widget/issues/7#c555"}
            )
        if path == "/repos/octocat/widget/pulls" and request.method == "GET":
            return httpx.Response(200, json=[PR] if page == "1" else [])
        if path == "/repos/octocat/widget/pulls" and request.method == "POST":
            return httpx.Response(
                201,
                json={
                    **PR,
                    "number": 13,
                    "title": body.get("title"),
                    "head": {"ref": body.get("head")},
                    "base": {"ref": body.get("base")},
                    "draft": bool(body.get("draft")),
                },
            )
        if path == "/repos/octocat/widget/pulls/12" and request.method == "GET":
            return httpx.Response(200, json=PR)
        if path == "/repos/octocat/widget/pulls/12/files":
            rows = [
                {"filename": "src/importer.py", "status": "modified", "additions": 38, "deletions": 4},
                {"filename": "tests/test_importer.py", "status": "added", "additions": 2, "deletions": 1},
            ]
            return httpx.Response(200, json=rows if page == "1" else [])
        if path == "/repos/octocat/widget/pulls/12/merge":
            return httpx.Response(200, json={"merged": True, "sha": "deadbeefcafe0", "message": "Merged"})
        if path == "/repos/octocat/widget/branches":
            rows = [
                {"name": "main", "protected": True, "commit": {"sha": "1111111111111111"}},
                {"name": "perf/cache", "protected": False, "commit": {"sha": "2222222222222222"}},
            ]
            return httpx.Response(200, json=rows if page == "1" else [])
        if path.startswith("/repos/octocat/widget/contents/"):
            return httpx.Response(
                200,
                json={
                    "size": 21,
                    "sha": "abcdef1234567890",
                    "html_url": "https://github.com/octocat/widget/blob/main/README.md",
                    "content": base64.b64encode(b"# Widget\n\nA thing.\n").decode(),
                },
            )
        if path == "/search/code":
            rows = [
                {
                    "path": "src/importer.py",
                    "repository": {"full_name": "octocat/widget"},
                    "html_url": "https://github.com/octocat/widget/blob/main/src/importer.py",
                }
            ]
            return httpx.Response(200, json={"items": rows if page == "1" else []})
        if path == "/repos/octocat/widget/actions/runs":
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {
                            "id": 99,
                            "name": "CI",
                            "head_branch": "main",
                            "event": "push",
                            "status": "completed",
                            "conclusion": "success",
                            "created_at": "2026-09-01T10:00:00Z",
                            "html_url": "https://github.com/octocat/widget/actions/runs/99",
                        }
                    ]
                },
            )
        return httpx.Response(404, json={"message": "Not Found"})


@pytest.fixture()
def fake(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    """A connected GitHub account whose API is the fake above."""
    api = FakeGitHub()
    monkeypatch.setattr(github, "TRANSPORT", api.transport())
    config.update_settings({"github_token": TOKEN, "github_username": "octocat"})
    return api


@pytest.fixture()
def project(data_dir: Path) -> dict[str, Any]:
    created = db.with_session(store.create_project, "Widget", "Ship the widget")
    return (
        db.with_session(
            store.set_project_repo, created["id"], repo_url="https://github.com/octocat/widget"
        )
        or created
    )


def _gone(path: Path) -> bool:
    """Whether a path really is gone (a plain helper, so async tests stay lint-clean)."""
    return not path.exists()


def _ctx(project_id: int | None, kind: str = "worker") -> Any:
    from agentdesk.runtime.tools import ToolContext

    return ToolContext(agent={"id": 1, "name": "Dev", "kind": kind, "project_id": project_id})


# --------------------------------------------------------------------------- #
# owner/name parsing (§25: "Parse owner/name from any GitHub URL form")
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "value",
    [
        "https://github.com/octocat/widget",
        "https://github.com/octocat/widget.git",
        "https://github.com/octocat/widget/",
        "http://github.com/octocat/widget",
        "https://www.github.com/octocat/widget",
        "git@github.com:octocat/widget.git",
        "git@github.com:octocat/widget",
        "ssh://git@github.com/octocat/widget.git",
        "github.com/octocat/widget",
        "octocat/widget",
        "  octocat/widget  ",
        "https://github.com/octocat/widget/tree/main/src",
        "https://api.github.com/repos/octocat/widget",
    ],
)
def test_parse_repo_understands_every_form(value: str) -> None:
    assert github.parse_repo(value) == ("octocat", "widget")


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "widget",
        "https://gitlab.com/octocat/widget",
        "file:///tmp/widget.git",
        "/tmp/repos/octocat/widget.git",
        "./widget",
        "~/repos/widget",
        "a/b/c",
        "octocat/",
        "-bad/widget",
    ],
)
def test_parse_repo_refuses_anything_else(value: str) -> None:
    with pytest.raises(github.GitHubError):
        github.parse_repo(value)
    assert github.try_parse_repo(value) == ("", "")


def test_url_helpers_canonicalise_a_reference() -> None:
    assert github.html_url("git@github.com:octocat/widget.git") == "https://github.com/octocat/widget"
    assert github.clone_url("octocat/widget") == "https://github.com/octocat/widget.git"
    # A remote git can reach but GitHub cannot is passed through untouched.
    assert github.clone_url("/tmp/widget.git") == "/tmp/widget.git"
    assert github.html_url("/tmp/widget.git") == ""


# --------------------------------------------------------------------------- #
# The client
# --------------------------------------------------------------------------- #


async def test_verify_returns_the_account(fake: FakeGitHub) -> None:
    user = await github.client().verify()
    assert user == {
        "login": "octocat",
        "name": "The Octocat",
        "avatar_url": "https://x/y.png",
        "html_url": "https://github.com/octocat",
    }
    request = fake.requests[-1]
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.headers["accept"] == "application/vnd.github+json"
    assert request.headers["x-github-api-version"] == github.API_VERSION


async def test_list_repos_trims_and_filters(fake: FakeGitHub) -> None:
    every = await github.client().list_repos()
    assert [row["full_name"] for row in every] == ["octocat/widget", "octocat/gadget"]
    assert every[0]["default_branch"] == "main" and every[0]["private"] is True
    assert "owner" in every[0] and every[0]["owner"] == "octocat"

    filtered = await github.client().list_repos("gadget")
    assert [row["full_name"] for row in filtered] == ["octocat/gadget"]
    assert fake.requests[0].url.params["sort"] == "pushed"


async def test_pagination_stops_at_the_page_limit(fake: FakeGitHub) -> None:
    fake.respond("GET", "/user/repos", httpx.Response(200, json=[REPO] * 100))
    rows = await github.client().paginate("/user/repos", limit=1000)
    pages = [r for r in fake.requests if r.url.path == "/user/repos"]
    assert len(pages) == github.MAX_PAGES
    assert len(rows) == 100 * github.MAX_PAGES


async def test_list_issues_drops_pull_requests(fake: FakeGitHub) -> None:
    issues = await github.client().list_issues("octocat", "widget")
    assert [row["number"] for row in issues] == [7]
    assert issues[0]["labels"] == ["bug", "perf"]
    assert fake.requests[-1].url.params["state"] == "open"


async def test_create_issue_and_comment_send_the_right_bodies(fake: FakeGitHub) -> None:
    created = await github.client().create_issue(
        "octocat", "widget", "Importer is slow", "40 seconds", ["perf"]
    )
    assert created["number"] == 9 and created["title"] == "Importer is slow"
    body = json.loads(fake.requests[-1].content)
    assert body == {"title": "Importer is slow", "body": "40 seconds", "labels": ["perf"]}

    comment = await github.client().comment_issue("octocat", "widget", 7, "Fixed in #12.")
    assert comment["id"] == 555
    assert json.loads(fake.requests[-1].content) == {"body": "Fixed in #12."}


async def test_create_issue_needs_a_title(fake: FakeGitHub) -> None:
    with pytest.raises(github.GitHubError, match="needs a title"):
        await github.client().create_issue("octocat", "widget", "")


async def test_create_pr_defaults_the_base_to_the_repos_own(fake: FakeGitHub) -> None:
    created = await github.client().create_pr(
        "octocat", "widget", "Cache the schema lookups", "perf/cache"
    )
    assert created["number"] == 13 and created["base"] == "main"
    posted = [r for r in fake.requests if r.method == "POST"][-1]
    assert json.loads(posted.content)["base"] == "main"
    assert any(r.url.path == "/repos/octocat/widget" for r in fake.requests), "it read the default branch"


async def test_create_pr_needs_a_title_and_a_head(fake: FakeGitHub) -> None:
    with pytest.raises(github.GitHubError, match="needs a title"):
        await github.client().create_pr("octocat", "widget", "", "perf/cache")
    with pytest.raises(github.GitHubError, match="head branch"):
        await github.client().create_pr("octocat", "widget", "Title", "")


async def test_get_pr_carries_a_diff_summary(fake: FakeGitHub) -> None:
    pr = await github.client().get_pr("octocat", "widget", 12)
    assert pr["number"] == 12 and pr["head"] == "perf/cache" and pr["base"] == "main"
    assert pr["diff"]["changed_files"] == 2
    assert pr["diff"]["additions"] == 40 and pr["diff"]["deletions"] == 5
    assert [f["filename"] for f in pr["diff"]["files"]] == ["src/importer.py", "tests/test_importer.py"]


async def test_get_pr_survives_a_diff_it_cannot_read(fake: FakeGitHub) -> None:
    fake.respond("GET", "/repos/octocat/widget/pulls/12/files", httpx.Response(500, json={"message": "boom"}))
    pr = await github.client().get_pr("octocat", "widget", 12)
    assert pr["number"] == 12 and pr["diff"]["files"] == []


async def test_merge_pr_sends_the_method_and_validates_it(fake: FakeGitHub) -> None:
    merged = await github.client().merge_pr("octocat", "widget", 12, "squash")
    assert merged == {
        "number": 12,
        "merged": True,
        "sha": "deadbeefcafe",
        "message": "Merged",
        "method": "squash",
    }
    assert json.loads(fake.requests[-1].content) == {"merge_method": "squash"}
    with pytest.raises(github.GitHubError, match="merge, squash or rebase"):
        await github.client().merge_pr("octocat", "widget", 12, "fast-forward")


async def test_list_branches_and_workflow_runs(fake: FakeGitHub) -> None:
    branches = await github.client().list_branches("octocat", "widget")
    assert [row["name"] for row in branches] == ["main", "perf/cache"]
    assert branches[0]["protected"] is True and branches[0]["sha"] == "111111111111"

    runs = await github.client().list_workflow_runs("octocat", "widget", 5)
    assert runs[0]["conclusion"] == "success" and runs[0]["branch"] == "main"


async def test_get_file_decodes_the_content(fake: FakeGitHub) -> None:
    payload = await github.client().get_file("octocat", "widget", "README.md", "main")
    assert payload["content"] == "# Widget\n\nA thing.\n"
    assert payload["type"] == "file" and payload["sha"] == "abcdef123456"
    assert fake.requests[-1].url.params["ref"] == "main"


async def test_get_file_refuses_something_huge(fake: FakeGitHub) -> None:
    fake.respond(
        "GET",
        "/repos/octocat/widget/contents/big.bin",
        httpx.Response(200, json={"size": github.MAX_FILE_BYTES + 1, "content": ""}),
    )
    with pytest.raises(github.GitHubError, match="larger than"):
        await github.client().get_file("octocat", "widget", "big.bin")


async def test_get_file_of_a_directory_lists_it(fake: FakeGitHub) -> None:
    fake.respond(
        "GET",
        "/repos/octocat/widget/contents/src",
        httpx.Response(200, json=[{"name": "importer.py", "type": "file"}]),
    )
    payload = await github.client().get_file("octocat", "widget", "src")
    assert payload["type"] == "dir" and payload["entries"] == [{"name": "importer.py", "type": "file"}]


async def test_search_code_scopes_to_the_repository(fake: FakeGitHub) -> None:
    hits = await github.client().search_code("schema", "octocat", "widget")
    assert hits[0]["path"] == "src/importer.py"
    assert fake.requests[-1].url.params["q"] == "schema repo:octocat/widget"
    with pytest.raises(github.GitHubError, match="needs a query"):
        await github.client().search_code("")


async def test_create_repo_asks_for_an_initial_commit(fake: FakeGitHub) -> None:
    fake.respond("POST", "/user/repos", httpx.Response(201, json=REPO))
    created = await github.client().create_repo("widget", True, "A thing that widgets")
    assert created["full_name"] == "octocat/widget"
    body = json.loads(fake.requests[-1].content)
    assert body == {
        "name": "widget",
        "private": True,
        "description": "A thing that widgets",
        "auto_init": True,
    }


async def test_a_client_with_no_token_refuses_before_calling_out(data_dir: Path) -> None:
    with pytest.raises(github.GitHubError, match="not connected"):
        await github.GitHubClient("").verify()


# --------------------------------------------------------------------------- #
# Errors and token scrubbing
# --------------------------------------------------------------------------- #


async def test_a_401_says_to_reconnect(fake: FakeGitHub) -> None:
    fake.respond("GET", "/user", httpx.Response(401, json={"message": "Bad credentials"}))
    with pytest.raises(github.GitHubError, match="rejected the token"):
        await github.client().verify()


async def test_a_404_names_what_to_check(fake: FakeGitHub) -> None:
    with pytest.raises(github.GitHubError, match="not found"):
        await github.client().repo("octocat", "missing")


async def test_a_rate_limit_is_reported_as_one(fake: FakeGitHub) -> None:
    fake.respond(
        "GET",
        "/repos/octocat/widget",
        httpx.Response(403, json={"message": "API rate limit exceeded for user"}),
    )
    with pytest.raises(github.GitHubError, match="rate limit"):
        await github.client().repo("octocat", "widget")


async def test_a_422_carries_githubs_field_errors(fake: FakeGitHub) -> None:
    fake.respond(
        "POST",
        "/repos/octocat/widget/pulls",
        httpx.Response(
            422,
            json={"message": "Validation Failed", "errors": [{"message": "No commits between main and x"}]},
        ),
    )
    with pytest.raises(github.GitHubError, match="No commits between"):
        await github.client().create_pr("octocat", "widget", "T", "x", "main")


async def test_a_transport_failure_becomes_a_github_error(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("nope", request=request)

    monkeypatch.setattr(github, "TRANSPORT", httpx.MockTransport(boom))
    config.update_settings({"github_token": TOKEN})
    with pytest.raises(github.GitHubError, match="could not reach GitHub"):
        await github.client().verify()


async def test_a_timeout_says_so(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow", request=request)

    monkeypatch.setattr(github, "TRANSPORT", httpx.MockTransport(slow))
    config.update_settings({"github_token": TOKEN})
    with pytest.raises(github.GitHubError, match="timed out"):
        await github.client().verify()


def test_scrub_removes_the_token_in_every_shape(data_dir: Path) -> None:
    config.update_settings({"github_token": TOKEN})
    assert TOKEN not in github.scrub(f"remote: {TOKEN} rejected")
    assert github.scrub(f"x {TOKEN} y") == f"x {github.REDACTED} y"
    # Another account's token, never stored here, is still recognised by shape.
    other = "github_pat_" + "b" * 30
    assert other not in github.scrub(f"used {other}")
    # And credentials embedded in a URL.
    assert github.scrub("https://octocat:hunter2@github.com/o/n.git") == (
        f"https://{github.REDACTED}@github.com/o/n.git"
    )
    assert github.scrub(None) == ""


async def test_an_error_body_that_quotes_the_token_is_scrubbed(fake: FakeGitHub) -> None:
    fake.respond(
        "GET", "/repos/octocat/widget", httpx.Response(400, json={"message": f"bad token {TOKEN}"})
    )
    with pytest.raises(github.GitHubError) as caught:
        await github.client().repo("octocat", "widget")
    assert TOKEN not in str(caught.value)
    assert github.REDACTED in str(caught.value)


async def test_the_tool_result_never_leaks_the_token(fake: FakeGitHub, project: dict[str, Any]) -> None:
    fake.respond("GET", "/repos/octocat/widget", httpx.Response(500, json={"message": f"boom {TOKEN}"}))
    result = await github.run(_ctx(project["id"]), {"action": "repo"})
    assert result.startswith("[error] github repo:") and TOKEN not in result


# --------------------------------------------------------------------------- #
# The ``github`` tool
# --------------------------------------------------------------------------- #


async def test_the_tool_defaults_to_the_projects_repository(fake: FakeGitHub, project: dict[str, Any]) -> None:
    payload = json.loads(await github.run(_ctx(project["id"]), {"action": "list_prs"}))
    assert payload["repo"] == "octocat/widget"
    assert payload["count"] == 1 and payload["pull_requests"][0]["number"] == 12


async def test_the_tool_accepts_an_explicit_repository(fake: FakeGitHub, data_dir: Path) -> None:
    payload = json.loads(
        await github.run(_ctx(None), {"action": "repo", "owner": "octocat", "name": "widget"})
    )
    assert payload["repo_info"]["full_name"] == "octocat/widget"


async def test_the_tool_accepts_owner_slash_name_in_one_field(fake: FakeGitHub, data_dir: Path) -> None:
    payload = json.loads(await github.run(_ctx(None), {"action": "repo", "owner": "octocat/widget"}))
    assert payload["repo"] == "octocat/widget"


async def test_list_repos_needs_no_repository_at_all(fake: FakeGitHub, data_dir: Path) -> None:
    payload = json.loads(await github.run(_ctx(None), {"action": "list_repos"}))
    assert payload["repo"] is None and payload["count"] == 2


async def test_the_tool_tells_a_worker_to_have_a_repo_linked(fake: FakeGitHub, data_dir: Path) -> None:
    created = db.with_session(store.create_project, "No repo", "")
    result = await github.run(_ctx(created["id"]), {"action": "list_prs"})
    assert "no GitHub repository linked" in result and "Repo tab" in result


async def test_the_tool_points_the_administrator_at_operate(fake: FakeGitHub, data_dir: Path) -> None:
    created = db.with_session(store.create_project, "No repo", "")
    ctx = _ctx(None, kind="administrator")
    ctx.scratch["project_id"] = created["id"]
    result = await github.run(ctx, {"action": "list_prs"})
    assert "operate_agentdesk" in result and "link_repo" in result


async def test_the_tool_explains_a_non_github_remote(fake: FakeGitHub, data_dir: Path) -> None:
    created = db.with_session(store.create_project, "Local", "")
    db.with_session(store.set_project_repo, created["id"], repo_url="/srv/git/widget.git")
    result = await github.run(_ctx(created["id"]), {"action": "list_prs"})
    assert "not on GitHub" in result and "`git` tool" in result


async def test_the_tool_rejects_an_unknown_action(fake: FakeGitHub, project: dict[str, Any]) -> None:
    result = await github.run(_ctx(project["id"]), {"action": "fork"})
    assert result.startswith("[error] github:") and "is not an action" in result
    assert "list_repos" in result


async def test_the_tool_needs_a_number_where_one_is_required(fake: FakeGitHub, project: dict[str, Any]) -> None:
    result = await github.run(_ctx(project["id"]), {"action": "get_issue"})
    assert "needs a `number`" in result
    assert "positive" in await github.run(_ctx(project["id"]), {"action": "get_pr", "number": 0})


async def test_every_action_is_reachable(fake: FakeGitHub, project: dict[str, Any]) -> None:
    """One call per action, so no dispatch branch is dead."""
    fake.respond("POST", "/user/repos", httpx.Response(201, json=REPO))
    calls: dict[str, dict[str, Any]] = {
        "list_repos": {},
        "repo": {},
        "list_issues": {"labels": ["bug"]},
        "get_issue": {"number": 7},
        "create_issue": {"title": "New", "body": "b"},
        "comment_issue": {"number": 7, "body": "hi"},
        "list_prs": {"state": "all"},
        "get_pr": {"number": 12},
        "create_pr": {"title": "T", "head": "perf/cache", "base": "main"},
        "merge_pr": {"number": 12},
        "list_branches": {},
        "get_file": {"path": "README.md"},
        "search_code": {"query": "schema"},
        "list_workflow_runs": {"limit": 3},
    }
    assert set(calls) == set(github.ACTIONS)
    for action, args in calls.items():
        raw = await github.run(_ctx(project["id"]), {"action": action, **args})
        assert not raw.startswith("[error]"), f"{action}: {raw}"
        assert json.loads(raw)["action"] == action


def test_the_github_tool_is_registered_and_gated_on_the_token() -> None:
    from agentdesk.runtime import toolkit

    entry = toolkit.entry("github")
    assert entry is not None and entry.group == "github"
    assert entry.kinds == ("worker", "lead", "administrator")
    assert entry.safe is False, "merge_pr must be able to reach the approval gate"
    assert entry.enabled is not None
    assert entry.enabled(config.Settings(github_token="")) is False
    assert entry.enabled(config.Settings(github_token=TOKEN)) is True


# --------------------------------------------------------------------------- #
# Approval gate (§25: git push and github merge_pr)
# --------------------------------------------------------------------------- #


def test_push_and_merge_need_the_user_in_risky_mode(data_dir: Path) -> None:
    config.update_settings({"approval_mode": "risky", "github_token": TOKEN})

    push = approvals.reason_for("git", {"action": "push"})
    assert push is not None and "pushes commits to the remote" in push
    merge = approvals.reason_for("github", {"action": "merge_pr", "number": 12})
    assert merge is not None and "merges a pull request" in merge


def test_everything_else_about_a_repo_runs_without_asking(data_dir: Path) -> None:
    config.update_settings({"approval_mode": "risky", "github_token": TOKEN})
    for action in ("status", "diff", "log", "add", "commit", "branches", "checkout", "pull", "clone"):
        assert approvals.reason_for("git", {"action": action}) is None, action
    for action in set(github.ACTIONS) - {"merge_pr"}:
        assert approvals.reason_for("github", {"action": action}) is None, action


def test_the_repo_gate_is_off_in_off_mode_and_on_for_everything_in_all_mode(data_dir: Path) -> None:
    config.update_settings({"approval_mode": "off"})
    assert approvals.reason_for("git", {"action": "push"}) is None
    config.update_settings({"approval_mode": "all"})
    assert approvals.reason_for("git", {"action": "status"}) is not None


# --------------------------------------------------------------------------- #
# Endpoints: connection
# --------------------------------------------------------------------------- #


@pytest.fixture()
def connected(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    api = FakeGitHub()
    monkeypatch.setattr(github, "TRANSPORT", api.transport())
    config.update_settings({"github_token": TOKEN, "github_username": "octocat"})
    return api


def test_connect_verifies_and_stores_the_token(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    api = FakeGitHub()
    monkeypatch.setattr(github, "TRANSPORT", api.transport())

    body = client.post("/api/github/connect", json={"token": TOKEN}).json()
    assert body == {
        "configured": True,
        "verified": True,
        "ok": True,
        "error": "",
        "login": "octocat",
        "name": "The Octocat",
        "avatar_url": "https://x/y.png",
        "html_url": "https://github.com/octocat",
    }
    settings = config.get_settings()
    assert settings.github_token == TOKEN and settings.github_username == "octocat"


def test_connect_reports_a_bad_token_without_storing_it(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = FakeGitHub()
    api.respond("GET", "/user", httpx.Response(401, json={"message": "Bad credentials"}))
    monkeypatch.setattr(github, "TRANSPORT", api.transport())

    body = client.post("/api/github/connect", json={"token": "ghp_wrong"}).json()
    assert body["verified"] is False and "rejected the token" in body["error"]
    assert config.get_settings().github_token == ""


def test_connect_without_a_token_is_a_400(client: TestClient) -> None:
    assert client.post("/api/github/connect", json={"token": ""}).status_code == 400


def test_status_before_and_after_connecting(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    before = client.get("/api/github/status").json()
    assert before["configured"] is False and before["verified"] is False
    assert before["token_page"] == github.TOKEN_PAGE

    api = FakeGitHub()
    monkeypatch.setattr(github, "TRANSPORT", api.transport())
    config.update_settings({"github_token": TOKEN})
    after = client.get("/api/github/status").json()
    assert after == {
        "configured": True,
        "verified": True,
        "login": "octocat",
        "name": "The Octocat",
        "avatar_url": "https://x/y.png",
        "error": "",
        "token_page": github.TOKEN_PAGE,
        "clone_root": "",
    }


def test_status_surfaces_a_token_that_has_stopped_working(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = FakeGitHub()
    api.respond("GET", "/user", httpx.Response(401, json={"message": "Bad credentials"}))
    monkeypatch.setattr(github, "TRANSPORT", api.transport())
    config.update_settings({"github_token": TOKEN, "github_username": "octocat"})

    body = client.get("/api/github/status").json()
    assert body["configured"] is True and body["verified"] is False
    assert body["login"] == "octocat" and "rejected the token" in body["error"]


def test_disconnect_forgets_the_token(connected: FakeGitHub, client: TestClient) -> None:
    assert client.delete("/api/github/token").json() == {"configured": False, "verified": False}
    assert config.get_settings().github_token == ""
    assert config.get_settings().github_username == ""


def test_the_status_endpoint_never_returns_the_token(connected: FakeGitHub, client: TestClient) -> None:
    for path in ("/api/github/status", "/api/settings"):
        assert TOKEN not in client.get(path).text


def test_repos_endpoint_lists_and_filters(connected: FakeGitHub, client: TestClient) -> None:
    rows = client.get("/api/github/repos").json()
    assert [row["full_name"] for row in rows] == ["octocat/widget", "octocat/gadget"]
    filtered = client.get("/api/github/repos", params={"q": "gadget"}).json()
    assert [row["full_name"] for row in filtered] == ["octocat/gadget"]


def test_repos_endpoint_reports_a_github_failure_as_a_400(
    connected: FakeGitHub, client: TestClient
) -> None:
    connected.respond("GET", "/user/repos", httpx.Response(401, json={"message": "Bad credentials"}))
    response = client.get("/api/github/repos")
    assert response.status_code == 400 and "rejected the token" in response.json()["detail"]


# --------------------------------------------------------------------------- #
# Endpoints: a project's repository
# --------------------------------------------------------------------------- #


def _make_project(client: TestClient, name: str = "Widget") -> int:
    return int(db.with_session(store.create_project, name, "Ship it")["id"])


def test_link_normalises_the_url_and_derives_the_clone_path(
    connected: FakeGitHub, client: TestClient
) -> None:
    project_id = _make_project(client)
    body = client.post(
        f"/api/projects/{project_id}/repo",
        json={"repo_url": "git@github.com:octocat/widget.git", "branch": "main", "clone": False},
    ).json()

    assert body["repo_url"] == "https://github.com/octocat/widget"
    assert (body["owner"], body["name"]) == ("octocat", "widget")
    assert body["cloning"] is False
    # The link answers in the ProjectRepo shape the UI reads, status included.
    assert body["status"]["cloned"] is False and body["status"]["cloning"] is False
    assert body["html_url"] == "https://github.com/octocat/widget"
    expected = config.get_settings().resolved_workspace_root() / f"project-{project_id}" / "repo"
    assert Path(body["path"]) == expected

    project = client.get(f"/api/projects/{project_id}").json()
    assert project["repo_url"] == "https://github.com/octocat/widget"
    assert project["repo_branch"] == "main"
    assert project["repo_status"] == {}


def test_link_accepts_a_remote_github_does_not_know(connected: FakeGitHub, client: TestClient) -> None:
    project_id = _make_project(client)
    body = client.post(
        f"/api/projects/{project_id}/repo", json={"repo_url": "/srv/git/widget.git", "clone": False}
    ).json()
    assert body["repo_url"] == "/srv/git/widget.git" and body["owner"] == ""


def test_link_needs_a_url_and_a_real_project(connected: FakeGitHub, client: TestClient) -> None:
    project_id = _make_project(client)
    assert client.post(f"/api/projects/{project_id}/repo", json={"repo_url": ""}).status_code == 400
    assert client.post("/api/projects/9999/repo", json={"repo_url": "octocat/widget"}).status_code == 404


def test_relinking_drops_the_cached_status_and_moves_the_path(
    connected: FakeGitHub, client: TestClient
) -> None:
    project_id = _make_project(client)
    client.post(f"/api/projects/{project_id}/repo", json={"repo_url": "octocat/widget", "clone": False})
    db.with_session(store.set_repo_status, project_id, {"cloned": True, "branch": "main"})

    client.post(f"/api/projects/{project_id}/repo", json={"repo_url": "octocat/gadget", "clone": False})
    project = client.get(f"/api/projects/{project_id}").json()
    assert project["repo_url"] == "https://github.com/octocat/gadget"
    assert project["repo_status"] == {}


def test_get_repo_refreshes_the_status_and_adds_github_counts(
    connected: FakeGitHub, client: TestClient, data_dir: Path
) -> None:
    project_id = _make_project(client)
    client.post(f"/api/projects/{project_id}/repo", json={"repo_url": "octocat/widget", "clone": False})

    body = client.get(f"/api/projects/{project_id}/repo").json()
    assert body["linked"] is True
    assert body["html_url"] == "https://github.com/octocat/widget"
    assert body["status"]["cloned"] is False, "nothing is cloned yet"
    assert body["open_prs"] == 1 and body["open_issues"] == 1
    assert body["cloning"] is False


def test_get_repo_never_fails_when_github_does(connected: FakeGitHub, client: TestClient) -> None:
    connected.respond("GET", "/repos/octocat/widget/pulls", httpx.Response(500, json={"message": "boom"}))
    project_id = _make_project(client)
    client.post(f"/api/projects/{project_id}/repo", json={"repo_url": "octocat/widget", "clone": False})

    body = client.get(f"/api/projects/{project_id}/repo").json()
    assert body["linked"] is True
    assert body["open_prs"] is None and body["open_issues"] is None


def test_get_repo_of_an_unlinked_project(connected: FakeGitHub, client: TestClient) -> None:
    project_id = _make_project(client)
    assert client.get(f"/api/projects/{project_id}/repo").json() == {
        "linked": False,
        "project_id": project_id,
        "repo_url": "",
    }
    assert client.get("/api/projects/9999/repo").status_code == 404


def test_prs_and_issues_endpoints(connected: FakeGitHub, client: TestClient) -> None:
    project_id = _make_project(client)
    client.post(f"/api/projects/{project_id}/repo", json={"repo_url": "octocat/widget", "clone": False})

    prs = client.get(f"/api/projects/{project_id}/repo/prs").json()
    assert [row["number"] for row in prs] == [12]
    issues = client.get(f"/api/projects/{project_id}/repo/issues").json()
    assert [row["number"] for row in issues] == [7]


def test_prs_of_an_unlinked_or_non_github_project(connected: FakeGitHub, client: TestClient) -> None:
    unlinked = _make_project(client, "Unlinked")
    assert client.get(f"/api/projects/{unlinked}/repo/prs").status_code == 404

    local = _make_project(client, "Local")
    client.post(f"/api/projects/{local}/repo", json={"repo_url": "/srv/git/widget.git", "clone": False})
    response = client.get(f"/api/projects/{local}/repo/prs")
    assert response.status_code == 400 and "not a GitHub repository" in response.json()["detail"]


def test_unlink_forgets_the_repo(connected: FakeGitHub, client: TestClient) -> None:
    project_id = _make_project(client)
    client.post(f"/api/projects/{project_id}/repo", json={"repo_url": "octocat/widget", "clone": False})

    body = client.delete(f"/api/projects/{project_id}/repo").json()
    assert body["was_linked"] is True and body["deleted"] is False
    project = client.get(f"/api/projects/{project_id}").json()
    assert project["repo_url"] == "" and project["repo_path"] == ""

    again = client.delete(f"/api/projects/{project_id}/repo").json()
    assert again["was_linked"] is False
    assert client.delete("/api/projects/9999/repo").status_code == 404


def test_create_repo_creates_links_and_reports(connected: FakeGitHub, client: TestClient) -> None:
    connected.respond("POST", "/user/repos", httpx.Response(201, json=REPO))
    project_id = _make_project(client)

    body = client.post(
        f"/api/projects/{project_id}/repo/create",
        json={"name": "widget", "private": True, "description": "A thing", "clone": False},
    ).json()
    assert body["created"]["full_name"] == "octocat/widget"
    assert body["repo_url"] == "https://github.com/octocat/widget"
    assert body["branch"] == "main"
    assert json.loads(connected.requests[-1].content)["name"] == "widget"


def test_create_repo_defaults_the_name_to_the_project(connected: FakeGitHub, client: TestClient) -> None:
    connected.respond("POST", "/user/repos", httpx.Response(201, json=REPO))
    project_id = _make_project(client, "Widget Factory")
    client.post(f"/api/projects/{project_id}/repo/create", json={"clone": False})
    assert json.loads(connected.requests[-1].content)["name"] == "widget-factory"


def test_create_repo_reports_a_github_refusal(connected: FakeGitHub, client: TestClient) -> None:
    connected.respond(
        "POST", "/user/repos", httpx.Response(422, json={"message": "name already exists"})
    )
    project_id = _make_project(client)
    response = client.post(f"/api/projects/{project_id}/repo/create", json={"name": "widget"})
    assert response.status_code == 400 and "already exists" in response.json()["detail"]


def test_patching_a_project_can_relink_and_switch_branch(
    connected: FakeGitHub, client: TestClient
) -> None:
    project_id = _make_project(client)
    body = client.patch(
        f"/api/projects/{project_id}", json={"repo_url": "octocat/widget", "repo_branch": "develop"}
    ).json()
    assert body["repo_url"] == "https://github.com/octocat/widget"
    assert body["repo_branch"] == "develop"


# --------------------------------------------------------------------------- #
# Endpoints that touch a real clone (a local bare repo, no network)
# --------------------------------------------------------------------------- #


def _await_clone(client: TestClient, project_id: int) -> None:
    """Let the background clone the endpoint started actually finish.

    ``link_repo`` deliberately does not block the request (§25), so a test that wants to
    look at the working copy has to join the job first.
    """
    import asyncio

    async def wait() -> None:
        task = gitops._jobs.get(int(project_id))
        if task is not None:
            await asyncio.wait_for(asyncio.shield(task), 60)

    client.portal.call(wait)


def _seed_bare_repo(data_dir: Path, readme: str = "# Widget\n\nA thing that widgets.\n") -> Path:
    """A bare repository with one commit on ``main`` — a remote that needs no network."""
    import subprocess

    def run(*args: str, cwd: Path) -> None:
        subprocess.run(
            ["git", "-c", "user.name=Seed", "-c", "user.email=seed@example.com", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=True,
        )

    bare = data_dir / "remotes" / "widget.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    run("init", "--bare", "-b", "main", str(bare), cwd=data_dir)
    seed = data_dir / "seed"
    seed.mkdir()
    run("init", "-b", "main", cwd=seed)
    (seed / "README.md").write_text(readme)
    run("add", ".", cwd=seed)
    run("commit", "-m", "initial", cwd=seed)
    run("remote", "add", "origin", str(bare), cwd=seed)
    run("push", "-u", "origin", "main", cwd=seed)
    return bare


@pytest.fixture()
def local_origin(data_dir: Path) -> Path:
    return _seed_bare_repo(data_dir)


def test_linking_with_clone_true_clones_and_caches_the_status(
    connected: FakeGitHub, client: TestClient, local_origin: Path
) -> None:
    project_id = _make_project(client)
    body = client.post(
        f"/api/projects/{project_id}/repo", json={"repo_url": str(local_origin), "clone": True}
    ).json()
    assert body["cloning"] is True
    _await_clone(client, project_id)

    detail = client.get(f"/api/projects/{project_id}/repo").json()
    assert detail["status"]["cloned"] is True and detail["status"]["branch"] == "main"
    assert Path(detail["path"], "README.md").is_file()


def test_sync_pulls_and_log_lists_commits(
    connected: FakeGitHub, client: TestClient, local_origin: Path
) -> None:
    project_id = _make_project(client)
    client.post(f"/api/projects/{project_id}/repo", json={"repo_url": str(local_origin), "clone": True})
    _await_clone(client, project_id)

    synced = client.post(f"/api/projects/{project_id}/repo/sync").json()
    assert synced["ok"] is True and synced["cloned"] is False
    assert synced["status"]["behind"] == 0

    log = client.get(f"/api/projects/{project_id}/repo/log", params={"n": 5}).json()
    assert [c["message"] for c in log] == ["initial"]
    assert log[0]["sha"] and log[0]["author"]


def test_sync_clones_when_nothing_is_there_yet(
    connected: FakeGitHub, client: TestClient, local_origin: Path
) -> None:
    project_id = _make_project(client)
    client.post(f"/api/projects/{project_id}/repo", json={"repo_url": str(local_origin), "clone": False})

    body = client.post(f"/api/projects/{project_id}/repo/sync").json()
    assert body["ok"] is True and body["cloned"] is True
    assert body["status"]["branch"] == "main"


def test_sync_reports_a_broken_remote(connected: FakeGitHub, client: TestClient, data_dir: Path) -> None:
    project_id = _make_project(client)
    client.post(
        f"/api/projects/{project_id}/repo",
        json={"repo_url": str(data_dir / "missing.git"), "clone": False},
    )
    response = client.post(f"/api/projects/{project_id}/repo/sync")
    assert response.status_code == 400


def test_log_of_a_repo_that_is_not_cloned_yet(connected: FakeGitHub, client: TestClient) -> None:
    project_id = _make_project(client)
    client.post(f"/api/projects/{project_id}/repo", json={"repo_url": "octocat/widget", "clone": False})
    assert client.get(f"/api/projects/{project_id}/repo/log").json() == []


def test_unlink_with_delete_files_removes_the_clone(
    connected: FakeGitHub, client: TestClient, local_origin: Path
) -> None:
    project_id = _make_project(client)
    client.post(f"/api/projects/{project_id}/repo", json={"repo_url": str(local_origin), "clone": True})
    _await_clone(client, project_id)
    path = Path(client.get(f"/api/projects/{project_id}/repo").json()["path"])
    assert path.is_dir()

    body = client.delete(f"/api/projects/{project_id}/repo", params={"delete_files": 1}).json()
    assert body["deleted"] is True and not path.exists()


def test_unlink_never_deletes_a_folder_that_is_not_a_clone(
    connected: FakeGitHub, client: TestClient, data_dir: Path
) -> None:
    project_id = _make_project(client)
    client.post(f"/api/projects/{project_id}/repo", json={"repo_url": "octocat/widget", "clone": False})
    path = Path(client.get(f"/api/projects/{project_id}/repo").json()["path"])
    path.mkdir(parents=True, exist_ok=True)
    (path / "notes.txt").write_text("mine")

    body = client.delete(f"/api/projects/{project_id}/repo", params={"delete_files": 1}).json()
    assert body["deleted"] is False and (path / "notes.txt").is_file()


def test_creating_a_project_with_a_repo_clones_it_and_plans_from_it(
    connected: FakeGitHub, client: TestClient, local_origin: Path
) -> None:
    """§25: link + clone, and the planning instructions carry the repo context block."""
    response = client.post(
        "/api/projects",
        json={"name": "Widget", "goal": "Ship the widget", "repo_url": str(local_origin)},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["repo"]["cloned"] is True
    assert body["repo_url"] == str(local_origin)
    assert body["repo_status"]["branch"] == "main"
    assert Path(body["repo_path"], "README.md").is_file()

    task = db.with_session(store.get_task, body["task_id"])
    assert "Repository:" in task["instructions"]
    assert "Top-level files: README.md" in task["instructions"]
    assert "A thing that widgets" in task["instructions"]
    # The staged clone was moved into the workspace, not left in the data dir.
    assert _gone(config.data_dir() / "repo-staging")


def test_creating_a_project_without_a_repo_is_unchanged(connected: FakeGitHub, client: TestClient) -> None:
    body = client.post("/api/projects", json={"name": "Plain", "goal": "No repo"}).json()
    assert body["repo"] is None and body["repo_url"] == ""


def test_workers_created_for_a_repo_project_are_told_about_it(
    connected: FakeGitHub, client: TestClient, local_origin: Path
) -> None:
    from agentdesk.runtime import administrator, prompts

    project_id = _make_project(client)
    client.post(f"/api/projects/{project_id}/repo", json={"repo_url": str(local_origin), "clone": False})
    agent = client.portal.call(
        administrator.create_agent, project_id, "Dev", "Write the code"
    )
    assert prompts.WORKER_REPO_HINT in agent["system_prompt"]

    plain = _make_project(client, "Plain")
    other = client.portal.call(administrator.create_agent, plain, "Dev", "Write the code")
    assert prompts.WORKER_REPO_HINT not in other["system_prompt"]


def test_the_administrators_planning_prompt_mentions_branches_and_prs() -> None:
    from agentdesk.runtime import administrator, prompts

    assert prompts.ADMINISTRATOR_REPO_HINT in administrator.planning_system_prompt()
    assert "branches + PRs" in administrator.planning_system_prompt()
    assert prompts.repos_section({"kind": "worker"}) == prompts.WORKER_REPO_HINT
    assert prompts.repos_section({"kind": "concierge"}) == ""


def test_both_tool_descriptions_carry_the_worker_guidance() -> None:
    """So an agent whose stored prompt predates the repo link still knows what to do."""
    from agentdesk.runtime import prompts

    assert prompts.WORKER_REPO_HINT in github.DESCRIPTION
    assert prompts.WORKER_REPO_HINT in gitops.DESCRIPTION
    assert github.SCHEMA["description"] == github.DESCRIPTION
    assert gitops.SCHEMA["description"] == gitops.DESCRIPTION


# --------------------------------------------------------------------------- #
# operate_agentdesk repo actions (§25)
# --------------------------------------------------------------------------- #


async def test_operate_lists_the_repo_actions(fake: FakeGitHub) -> None:
    names = operate.action_names()
    for action in ("link_repo", "unlink_repo", "clone_repo", "repo_status", "create_repo"):
        assert action in names
        assert action in operate.ACTIONS
    assert "repos" in {item["area"] for item in operate.catalogue()}
    assert "link_repo" in operate.description()


async def test_operate_link_and_repo_status(fake: FakeGitHub, data_dir: Path) -> None:
    created = db.with_session(store.create_project, "Widget", "Ship it")
    ctx = _ctx(None, kind="administrator")

    linked = json.loads(
        await operate.run(
            ctx,
            {
                "action": "link_repo",
                "params": {"project_id": created["id"], "repo_url": "octocat/widget", "clone": False},
            },
        )
    )
    assert linked["ok"] is True and linked["repo_url"] == "https://github.com/octocat/widget"

    status = json.loads(
        await operate.run(ctx, {"action": "repo_status", "params": {"project_id": created["id"]}})
    )
    assert status["ok"] is True and status["linked"] is True
    assert status["open_prs"] == 1 and status["status"]["cloned"] is False


async def test_operate_repo_status_of_an_unlinked_project(fake: FakeGitHub, data_dir: Path) -> None:
    created = db.with_session(store.create_project, "Bare", "")
    payload = json.loads(
        await operate.run(
            _ctx(None, "administrator"), {"action": "repo_status", "params": {"project_id": created["id"]}}
        )
    )
    assert payload["ok"] is True and payload["linked"] is False


async def test_operate_clone_repo_and_unlink(fake: FakeGitHub, data_dir: Path) -> None:
    bare = _seed_bare_repo(data_dir)

    created = db.with_session(store.create_project, "Widget", "")
    db.with_session(store.set_project_repo, created["id"], repo_url=str(bare))
    ctx = _ctx(None, kind="administrator")

    cloned = json.loads(
        await operate.run(ctx, {"action": "clone_repo", "params": {"project_id": created["id"]}})
    )
    assert cloned["ok"] is True and cloned["status"]["branch"] == "main"
    path = Path(db.with_session(store.get_project_repo, created["id"])["path"])
    assert (path / "README.md").is_file()

    removed = json.loads(
        await operate.run(
            ctx,
            {"action": "unlink_repo", "params": {"project_id": created["id"], "delete_files": True}},
        )
    )
    assert removed["ok"] is True and removed["deleted"] is True
    assert _gone(path), "delete_files removed the clone"


async def test_operate_clone_repo_without_a_link_is_an_error(fake: FakeGitHub, data_dir: Path) -> None:
    created = db.with_session(store.create_project, "Bare", "")
    payload = json.loads(
        await operate.run(
            _ctx(None, "administrator"), {"action": "clone_repo", "params": {"project_id": created["id"]}}
        )
    )
    assert payload["ok"] is False and "link_repo" in payload["error"]


async def test_operate_create_repo(fake: FakeGitHub, data_dir: Path) -> None:
    fake.respond("POST", "/user/repos", httpx.Response(201, json=REPO))
    created = db.with_session(store.create_project, "Widget", "")
    payload = json.loads(
        await operate.run(
            _ctx(None, "administrator"),
            {"action": "create_repo", "params": {"project_id": created["id"], "name": "widget", "clone": False}},
        )
    )
    assert payload["ok"] is True and payload["created"]["full_name"] == "octocat/widget"


async def test_operate_repo_actions_refuse_a_project_that_does_not_exist(fake: FakeGitHub) -> None:
    for action, params in (
        ("link_repo", {"project_id": 9999, "repo_url": "octocat/widget"}),
        ("unlink_repo", {"project_id": 9999}),
        ("clone_repo", {"project_id": 9999}),
        ("repo_status", {"project_id": 9999}),
        ("create_repo", {"project_id": 9999, "name": "x"}),
    ):
        payload = json.loads(
            await operate.run(_ctx(None, "administrator"), {"action": action, "params": params})
        )
        assert payload["ok"] is False and "no project 9999" in payload["error"]


async def test_operate_link_repo_needs_a_url(fake: FakeGitHub, data_dir: Path) -> None:
    created = db.with_session(store.create_project, "Widget", "")
    payload = json.loads(
        await operate.run(
            _ctx(None, "administrator"), {"action": "link_repo", "params": {"project_id": created["id"]}}
        )
    )
    assert payload["ok"] is False and "repo_url is required" in payload["error"]


def test_only_unlink_with_delete_files_is_destructive() -> None:
    assert operate.is_destructive("unlink_repo", {"delete_files": True}) is True
    assert operate.is_destructive("unlink_repo", {}) is False
    assert operate.is_destructive("unlink_repo") is False
    assert operate.is_destructive("link_repo", {}) is False
    assert operate.is_destructive("create_repo", {}) is False
    assert operate.is_destructive("clone_repo", {}) is False
    assert operate.is_destructive("delete_project", {}) is True


def test_the_gate_only_stops_a_destructive_unlink(data_dir: Path) -> None:
    config.update_settings({"approval_mode": "risky"})
    hard = approvals.reason_for(
        "operate_agentdesk", {"action": "unlink_repo", "params": {"project_id": 1, "delete_files": True}}
    )
    assert hard is not None and "unlink_repo" in hard
    soft = approvals.reason_for("operate_agentdesk", {"action": "unlink_repo", "params": {"project_id": 1}})
    assert soft is None
    for action in ("link_repo", "clone_repo", "repo_status", "create_repo"):
        assert approvals.reason_for("operate_agentdesk", {"action": action, "params": {}}) is None


def test_the_gate_tolerates_stringified_params(data_dir: Path) -> None:
    config.update_settings({"approval_mode": "risky"})
    reason = approvals.reason_for(
        "operate_agentdesk",
        {"action": "unlink_repo", "params": json.dumps({"project_id": 1, "delete_files": True})},
    )
    assert reason is not None
    assert approvals.reason_for("operate_agentdesk", {"action": "unlink_repo", "params": "{oops"}) is None


# --------------------------------------------------------------------------- #
# Store helpers (§25)
# --------------------------------------------------------------------------- #


def test_create_project_can_link_a_repo_immediately(data_dir: Path) -> None:
    created = db.with_session(
        store.create_project, "Widget", "Ship it", "planning", "https://github.com/octocat/widget", "main"
    )
    assert created["repo_url"] == "https://github.com/octocat/widget"
    assert created["repo_branch"] == "main"
    assert Path(created["repo_path"]).name == "repo"
    assert Path(created["repo_path"]).parent == Path(created["workspace_path"])


def test_the_clone_root_setting_moves_the_clone_out_of_the_workspace(data_dir: Path) -> None:
    config.update_settings({"github_clone_root": str(data_dir / "checkouts")})
    created = db.with_session(
        store.create_project, "Widget", "", "planning", "https://github.com/octocat/widget"
    )
    assert Path(created["repo_path"]) == data_dir / "checkouts" / f"project-{created['id']}-widget"


def test_get_project_repo_and_projects_with_repos(data_dir: Path) -> None:
    linked = db.with_session(store.create_project, "Widget", "", "planning", "octocat/widget")
    db.with_session(store.create_project, "Plain", "")

    payload = db.with_session(store.get_project_repo, linked["id"])
    assert payload["repo_url"] == "octocat/widget" and payload["project_name"] == "Widget"
    assert payload["status"] == {}
    assert db.with_session(store.get_project_repo, 9999) is None

    every = db.with_session(store.projects_with_repos)
    assert [row["project_name"] for row in every] == ["Widget"]


def test_set_repo_status_is_what_the_project_event_carries(data_dir: Path) -> None:
    created = db.with_session(store.create_project, "Widget", "", "planning", "octocat/widget")
    status = {"cloned": True, "branch": "main", "ahead": 1, "behind": 0, "dirty": False}
    project = db.with_session(store.set_repo_status, created["id"], status)
    assert project["repo_status"] == status
    assert db.with_session(store.get_project, created["id"])["repo_status"] == status
    assert db.with_session(store.set_repo_status, 9999, status) is None


def test_clear_project_repo_empties_every_column(data_dir: Path) -> None:
    created = db.with_session(store.create_project, "Widget", "", "planning", "octocat/widget", "main")
    db.with_session(store.set_repo_status, created["id"], {"cloned": True})
    cleared = db.with_session(store.clear_project_repo, created["id"])
    assert cleared["repo_url"] == "" and cleared["repo_branch"] == ""
    assert cleared["repo_path"] == "" and cleared["repo_status"] == {}
    assert db.with_session(store.clear_project_repo, 9999) is None


def test_the_repo_columns_are_migrated_into_an_old_database(data_dir: Path, tmp_path: Path) -> None:
    """A pre-v3.3 ``projects`` table gains the four columns on init (``db._migrate``)."""
    from sqlalchemy import create_engine

    old = tmp_path / "pre-v33.db"
    setup = create_engine(f"sqlite:///{old}", future=True)
    with setup.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT NOT NULL, goal TEXT, "
            "status TEXT, workspace_path TEXT, budget_usd FLOAT, created_at DATETIME)"
        )
        conn.exec_driver_sql(
            "INSERT INTO projects (name, goal, status, workspace_path) VALUES ('Old', '', 'active', '')"
        )
    setup.dispose()

    try:
        engine = db.init(f"sqlite:///{old}")
        with engine.begin() as conn:
            columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(projects)")}
        assert {"repo_url", "repo_branch", "repo_path", "repo_status_json"} <= columns

        migrated = db.with_session(store.list_projects)[0]
        assert migrated["name"] == "Old"
        assert migrated["repo_url"] == "" and migrated["repo_branch"] == ""
        assert migrated["repo_path"] == "" and migrated["repo_status"] == {}
        assert db.with_session(store.get_project_repo, migrated["id"]) is None
    finally:
        db.reset()
        db.init()


# --------------------------------------------------------------------------- #
# The catalogue and the docs
# --------------------------------------------------------------------------- #


def test_both_tools_appear_in_the_catalogue_with_their_icons(
    connected: FakeGitHub, client: TestClient
) -> None:
    entries = {row["name"]: row for row in client.get("/api/tools").json()["builtin"]}
    assert entries["github"]["icon"] == {"emoji": "🐙"}
    assert entries["git"]["icon"] == {"emoji": "🌿"}
    for name in ("github", "git"):
        assert entries[name]["group"] == "github"
        assert entries[name]["kinds"] == ["worker", "lead", "administrator"]
        assert entries[name]["safe"] is False
        assert entries[name]["doc"].startswith("# ")

    doc = client.get("/api/tools/git/doc").json()
    assert doc["title"] == "Git" and "## Cautions" in doc["markdown"]


def test_the_github_group_is_a_workbench_group() -> None:
    from agentdesk.runtime import tooldocs, toolkit, tools

    assert "github" in toolkit.GROUPS
    assert tooldocs.GROUP_ICONS["github"] == "🐙"
    assert tools.group_of("github") == "github" and tools.group_of("git") == "github"
