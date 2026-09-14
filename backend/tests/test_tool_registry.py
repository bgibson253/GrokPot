"""Tools ▸ Import ▸ Search registries: GitHub + mcp.so, ranked by stars. Offline only."""

from __future__ import annotations

import base64
import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentdesk import config
from agentdesk.routers.tools import router
from agentdesk.runtime import extension_import
from agentdesk.runtime import tool_registry as reg


def _page(name: str, repo: str, description: str = "Does things.") -> str:
    ld = json.dumps({"@context": "https://schema.org", "@type": "SoftwareApplication", "name": name,
                     "description": description, "applicationCategory": "Developer Tools",
                     "author": {"@type": "Person", "name": repo.split("/")[0]}})
    return (
        f'<html><head><title>{name} | MCP Server</title><meta name="description" content="{description}"/>'
        f'<script type="application/ld+json">{ld}</script></head><body>'
        f'<a href="https://github.com/chatmcp/mcp-directory">directory</a>'
        f'<a href="https://github.com/{repo}" target="_blank">GitHub</a>'
        f'<p>See https://github.com/{repo.split("/")[0]}/other-thing and https://github.com/{repo.split("/")[0]}/other-thing</p>'
        "</body></html>"
    )


def _repo(full: str, stars: int, **extra: Any) -> dict[str, Any]:
    owner, name = full.split("/")
    return {"full_name": full, "name": name, "description": f"{name} description", "html_url": f"https://github.com/{full}",
            "stargazers_count": stars, "language": "TypeScript", "license": {"spdx_id": "MIT"}, "topics": ["mcp"],
            "pushed_at": "2026-09-01T00:00:00Z", "archived": False, "default_branch": "main", **extra}


SITEMAP = "".join(f"<url><loc>https://mcp.so/servers/{slug}</loc></url>"
                  for slug in ["firecrawl", "playwright-microsoft", "github-mcp-server", "weather-mcp"])

REPOS = {
    "github/github-mcp-server": _repo("github/github-mcp-server", 20000),
    "someone/github-tools": _repo("someone/github-tools", 50),
    "firecrawl/firecrawl": _repo("firecrawl/firecrawl", 60000),
    "acme/weather-mcp": _repo("acme/weather-mcp", 10, language="Python"),
    "acme/plain": _repo("acme/plain", 1),
    "acme/tooling": _repo("acme/tooling", 2),
}
PAGES = {
    "firecrawl": _page("Firecrawl", "mendableai/firecrawl", "Scrape the web."),
    "playwright-microsoft": _page("Playwright", "microsoft/playwright"),
    "github-mcp-server": _page("GitHub MCP", "github/github-mcp-server", "Official GitHub server."),
    "weather-mcp": _page("Weather", "acme/weather-mcp"),
}
CONTENTS = {
    "github/github-mcp-server": ["package.json", "README.md"],
    "acme/weather-mcp": ["pyproject.toml", "README.md"],
    "acme/plain": ["README.md"],
    "acme/tooling": ["TOOL.md", "README.md"],
}
FILES = {
    "github/github-mcp-server/main/package.json": json.dumps({"name": "@github/mcp-server", "bin": {"github-mcp": "dist/index.js"}}),
    "acme/weather-mcp/main/pyproject.toml": '[project]\nname = "weather-mcp"\n\n[project.scripts]\nweather-mcp = "weather_mcp:main"\n',
}
README = '```json\n{"mcpServers": {"github": {"command": "npx", "env": {"GITHUB_TOKEN": "<token>", "GITHUB_HOST": ""}}}}\n```'


class Fake:
    """Answers every URL the registry may ask for; records them so tests can assert the footprint."""

    def __init__(self) -> None:
        self.urls: list[str] = []
        self.github_status = 200
        self.renamed = {"mendableai/firecrawl": "firecrawl/firecrawl"}

    def __call__(self, url: str, headers: dict[str, str] | None = None, limit: int = 0) -> tuple[int, bytes]:
        self.urls.append(url)
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        path = parts.path
        if parts.hostname == "mcp.so":
            if path == "/sitemap.xml":
                return (200, SITEMAP.encode()) if query.get("page") == ["1"] else (404, b"Not found")
            slug = path.removeprefix("/servers/")
            return (200, PAGES[slug].encode()) if slug in PAGES else (404, b"")
        if parts.hostname == "raw.githubusercontent.com":
            body = FILES.get(path.strip("/"))
            return (200, body.encode()) if body else (404, b"")
        assert parts.hostname == "api.github.com", url
        if self.github_status != 200:
            return self.github_status, json.dumps({"message": "API rate limit exceeded for 1.2.3.4"}).encode()
        if path == "/search/repositories":
            q = query["q"][0]
            if q.startswith("repo:"):
                names = [term[5:] for term in q.split() if term.startswith("repo:")]
                if any(name not in REPOS for name in names):
                    return 422, json.dumps({"message": "The listed users and repositories cannot be searched"}).encode()
                return 200, json.dumps({"items": [REPOS[name] for name in names]}).encode()
            items = [REPOS["github/github-mcp-server"], REPOS["someone/github-tools"]] if "github" in q else []
            return 200, json.dumps({"items": items}).encode()
        segments = path.strip("/").split("/")
        full = "/".join(segments[1:3])
        full = self.renamed.get(full, full)
        if full not in REPOS:
            return 404, json.dumps({"message": "Not Found"}).encode()
        if len(segments) == 3:
            return 200, json.dumps(REPOS[full]).encode()
        if segments[3] == "contents":
            return 200, json.dumps([{"name": name, "type": "file"} for name in CONTENTS.get(full, [])]).encode()
        if segments[3] == "readme":
            return 200, json.dumps({"content": base64.b64encode(README.encode()).decode()}).encode()
        raise AssertionError(url)


@pytest.fixture()
def fake(data_dir, monkeypatch) -> Fake:
    reg.reset()
    fake = Fake()
    monkeypatch.setattr(reg, "_http", fake)
    yield fake
    reg.reset()


@pytest.fixture()
def api(fake, monkeypatch) -> TestClient:
    app = FastAPI()
    app.include_router(router)

    async def noop() -> None:
        pass

    monkeypatch.setattr("agentdesk.routers.tools.publish_state", noop)
    with TestClient(app) as client:
        yield client


# --------------------------------------------------------------------------- #
# search
# --------------------------------------------------------------------------- #


def test_search_merges_sources_and_ranks_by_stars(fake: Fake) -> None:
    payload = reg.search("github", "all")
    ids = [row["id"] for row in payload["results"]]
    assert ids == ["github/github-mcp-server", "someone/github-tools"]
    top = payload["results"][0]
    assert top["sources"] == ["github", "mcp.so"]
    assert top["stars"] == 20000 and top["page_url"] == "https://mcp.so/servers/github-mcp-server"
    assert top["category"] == "Developer Tools" and top["repo_url"] == "https://github.com/github/github-mcp-server"
    assert payload["warnings"] == [] and payload["github_connected"] is False
    # Robots compliance: only the sitemap and server pages of mcp.so are ever fetched.
    mcpso = [url for url in fake.urls if "mcp.so" in url]
    assert mcpso and all("/sitemap.xml?section=servers" in url or "/servers/" in url for url in mcpso)
    assert not any("q=" in url for url in mcpso)


def test_mcpso_only_ranks_and_follows_renamed_repositories(fake: Fake) -> None:
    payload = reg.search("firecrawl", "mcp.so")
    assert [row["full_name"] for row in payload["results"]] == ["firecrawl/firecrawl"]
    row = payload["results"][0]
    assert row["stars"] == 60000 and row["sources"] == ["mcp.so"] and row["description"] == "firecrawl description"
    # The batch search rejected the renamed repo (422), so /repos/{name} was consulted once.
    assert sum("/repos/mendableai/firecrawl" in url for url in fake.urls) == 1


@pytest.mark.parametrize('kind', ['tool', 'skill'])
def test_popular_repositories_need_no_query_and_use_star_sort(fake, api, monkeypatch, kind):
    original = reg._github_get
    seen = []
    def github(path, params=None):
        if path == '/search/repositories':
            seen.append(params)
            return 200, {'items': [REPOS['acme/plain'], REPOS['github/github-mcp-server']]}
        return original(path, params)
    monkeypatch.setattr(reg, '_github_get', github)
    response = api.get('/api/tools/registry/search', params={'kind': kind, 'source': 'github'})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload['query'] == '' and payload['kind'] == kind
    assert [row['stars'] for row in payload['results']] == [20000, 1]
    assert seen[0]['sort'] == 'stars' and seen[0]['order'] == 'desc'
    assert 'archived:false' in seen[0]['q']
    assert ('"agent skills"' if kind == 'skill' else 'mcp') in seen[0]['q']
    assert reg.search('  ', 'github', kind=kind) == payload
    assert len(seen) == 1  # popular results share the existing bounded cache
    assert not any('/contents/' in url or 'raw.githubusercontent.com' in url for url in fake.urls)


def test_popular_mcpso_results_rank_known_stars_first(fake):
    result = reg.search('', 'mcp.so')
    assert result['results'][0]['full_name'] == 'firecrawl/firecrawl'
    assert result['results'][0]['stars'] == 60000
    assert result['results'][-1]['stars'] is None


def test_popular_skills_never_contact_mcpso_and_report_rate_limits(fake, api):
    fake.github_status = 403
    response = api.get('/api/tools/registry/search', params={'kind': 'skill'})
    assert response.status_code == 502
    assert response.json()['detail']['code'] == 'rate_limited'
    assert all('mcp.so' not in url for url in fake.urls)


def test_mcpso_match_prefers_exact_then_whole_word_then_popularity() -> None:
    slugs = ["playwright-microsoft", "weather-mcp", "mcp-weather-pro", "weather", "openweather"]
    assert reg._mcpso_match("weather", slugs, 10) == ["weather", "weather-mcp", "mcp-weather-pro", "openweather"]
    assert reg._mcpso_match("weather mcp", slugs, 10) == ["weather-mcp", "mcp-weather-pro"]
    assert reg._mcpso_match("", slugs, 2) == ["playwright-microsoft", "weather-mcp"]


def test_github_failure_is_a_warning_when_both_sources_are_asked(fake: Fake, api: TestClient) -> None:
    fake.github_status = 403
    payload = reg.search("weather", "all")
    assert [row["full_name"] for row in payload["results"]] == ["acme/weather-mcp"]
    assert payload["results"][0]["stars"] is None
    assert any("rate limit" in warning for warning in payload["warnings"])
    response = api.get("/api/tools/registry/search", params={"q": "weather", "source": "github"})
    assert response.status_code == 502 and response.json()["detail"]["code"] == "rate_limited"
    assert api.get("/api/tools/registry/search", params={"q": "x"}).status_code == 400
    assert api.get("/api/tools/registry/search", params={"q": "weather", "source": "npm"}).status_code == 400


def test_index_is_cached_on_disk_and_results_in_memory(fake: Fake, data_dir) -> None:
    reg.search("weather", "mcp.so")
    assert (data_dir / "cache" / "mcpso-index.json").is_file()
    sitemaps = sum("sitemap.xml" in url for url in fake.urls)
    reg.search("weather", "mcp.so")
    assert sum("sitemap.xml" in url for url in fake.urls) == sitemaps  # cached search
    reg.reset()
    reg.search("weather", "mcp.so")
    assert sum("sitemap.xml" in url for url in fake.urls) == sitemaps  # disk index survives a restart


def test_server_page_parser_picks_the_listing_repository() -> None:
    entry = reg._parse_server_page("firecrawl", PAGES["firecrawl"])
    assert entry["repo"] == "mendableai/firecrawl" and entry["name"] == "Firecrawl"
    assert entry["description"] == "Scrape the web." and entry["author"] == "mendableai"
    bare = '<html><head><meta property="og:title" content="Bare | MCP Server"/></head>' \
           '<body>https://github.com/chatmcp/mcp-directory https://github.com/acme/tool/ and https://github.com/acme/tool.git</body></html>'
    assert reg._parse_server_page("bare", bare) == {
        "slug": "bare", "name": "Bare", "description": "", "category": None, "author": None,
        "repo": "acme/tool", "page_url": "https://mcp.so/servers/bare",
    }


# --------------------------------------------------------------------------- #
# preview & install
# --------------------------------------------------------------------------- #


def test_preview_derives_npx_and_install_adds_a_disabled_server(api: TestClient) -> None:
    response = api.post("/api/tools/registry/preview", json={"repo_url": "https://github.com/github/github-mcp-server"})
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["install"] == "mcp" and preview["can_install"] is True and preview["preview_token"]
    server = preview["server"]
    assert server["command"] == "npx" and server["args"] == ["-y", "@github/mcp-server"]
    assert server["env"] == {"GITHUB_TOKEN": "", "GITHUB_HOST": ""}
    assert server["enabled"] is False and server["requires_approval"] is True and server["id"] == "github-mcp-server"
    assert preview["repo"]["stars"] == 20000
    assert any("GITHUB_TOKEN" in warning for warning in preview["warnings"])

    denied = api.post("/api/tools/registry/install", json={"preview_token": preview["preview_token"], "approved": False})
    assert denied.status_code == 400
    installed = api.post("/api/tools/registry/install", json={"preview_token": preview["preview_token"], "approved": True})
    assert installed.status_code == 200, installed.text
    outcome = installed.json()
    assert outcome["status"] == "installed" and outcome["enabled"] is False and outcome["record"]["id"] == "github-mcp-server"
    stored = config.get_settings().mcp_servers
    assert [entry.id for entry in stored] == ["github-mcp-server"]
    assert stored[0].enabled is False and stored[0].command == "npx" and stored[0].env == {"GITHUB_TOKEN": "", "GITHUB_HOST": ""}

    # A token is single-use, and a second copy of the same server is refused.
    again = api.post("/api/tools/registry/install", json={"preview_token": preview["preview_token"], "approved": True})
    assert again.status_code == 409 and again.json()["detail"]["code"] == "preview_expired"
    fresh = api.post("/api/tools/registry/preview", json={"repo_url": "github/github-mcp-server"}).json()
    duplicate = api.post("/api/tools/registry/install", json={"preview_token": fresh["preview_token"], "approved": True})
    assert duplicate.status_code == 409 and duplicate.json()["detail"]["code"] == "duplicate"
    assert len(config.get_settings().mcp_servers) == 1


def test_preview_pyproject_uses_uvx(api: TestClient) -> None:
    preview = api.post("/api/tools/registry/preview", json={"repo_url": "https://github.com/acme/weather-mcp/tree/main"}).json()
    assert preview["server"]["command"] == "uvx" and preview["server"]["args"] == ["weather-mcp"]
    assert preview["can_install"] is True


def test_preview_without_a_manifest_cannot_install(api: TestClient) -> None:
    preview = api.post("/api/tools/registry/preview", json={"repo_url": "https://github.com/acme/plain"}).json()
    assert preview["can_install"] is False and preview["preview_token"] is None and preview["server"] is None
    assert any("Settings ▸ MCP" in warning for warning in preview["warnings"])
    missing = api.post("/api/tools/registry/preview", json={"repo_url": "https://github.com/acme/nope"})
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "not_found"


def test_preview_tool_md_repository_delegates_to_the_extension_importer(api: TestClient, monkeypatch) -> None:
    seen: list[dict[str, Any]] = []

    def fake_preview(body=None, raw=None, filename=None):
        seen.append(body)
        return {"contract_version": 1, "kind": "tool", "name": "tooling", "can_import": True,
                "preview_token": "tok", "warnings": ["Review it."], "errors": [], "descriptor": "---"}

    monkeypatch.setattr(extension_import, "preview", fake_preview)
    preview = api.post("/api/tools/registry/preview", json={"repo_url": "https://github.com/acme/tooling"}).json()
    assert seen == [{"url": "https://github.com/acme/tooling"}]
    assert preview["install"] == "tool" and preview["kind"] == "tool" and preview["preview_token"] == "tok"
    assert preview["repo"]["full_name"] == "acme/tooling" and preview["warnings"] == ["Review it."]


def test_parse_repo_url_rejects_anything_but_github_repositories() -> None:
    assert reg.parse_repo_url("https://github.com/acme/tool.git") == ("acme", "tool")
    assert reg.parse_repo_url("https://www.github.com/acme/tool/tree/main/x") == ("acme", "tool")
    for bad in ("https://gitlab.com/acme/tool", "http://github.com/acme/tool", "https://github.com/acme", "https://github.com/topics/mcp", "acme"):
        with pytest.raises(reg.RegistryError):
            reg.parse_repo_url(bad)


def test_pyproject_fallback_parser_matches_tomllib() -> None:
    raw = FILES["acme/weather-mcp/main/pyproject.toml"].encode()
    assert reg._pyproject(raw) == ("weather-mcp", ["weather-mcp"])
    assert reg._pyproject(b"[tool.poetry]\nname = 'x'\n") == ("", [])


def test_browse_skill_collection_then_preview_exact_folder(fake, monkeypatch):
    original = reg._github_get
    def github(path, params=None):
        if '/contents/' in path:
            if path.endswith('/skills/writing'):
                return 200, [{'name': 'SKILL.md', 'type': 'file'}]
            return 200, [{'name': 'skills', 'type': 'dir'}]
        if '/git/trees/' in path:
            return 200, {'tree': [
                {'path': 'skills/writing/SKILL.md', 'type': 'blob', 'mode': '100644'},
                {'path': '.hidden/SKILL.md', 'type': 'blob'},
                {'path': 'skills/link/SKILL.md', 'type': 'blob', 'mode': '120000'},
            ]}
        return original(path, params)
    monkeypatch.setattr(reg, '_github_get', github)
    collection = reg.preview('https://github.com/acme/plain', kind='skill')
    assert collection['install'] == 'collection'
    assert collection['candidates'] == [{'path': 'skills/writing', 'name': 'writing', 'kind': 'skill'}]
    seen = []
    def preview(*, body):
        seen.append(body['url'])
        return {'contract_version': 1, 'kind': 'skill', 'can_import': True, 'preview_token': 'reviewed'}
    monkeypatch.setattr(extension_import, 'preview', preview)
    result = reg.preview('https://github.com/acme/plain', path='skills/writing', kind='skill')
    assert result['install'] == 'skill'
    assert seen == ['https://github.com/acme/plain/tree/main/skills/writing']


def test_selected_mcp_subfolder_derives_its_manifest(fake, monkeypatch):
    original = reg._github_get
    monkeypatch.setattr(reg, '_github_get', lambda path, params=None: (200, [{'name': 'package.json', 'type': 'file'}]) if '/contents/' in path else original(path, params))
    seen = []
    def raw(full, branch, path):
        seen.append(path)
        return b'{"name":"@acme/filesystem","bin":{"filesystem":"dist/index.js"}}'
    monkeypatch.setattr(reg, '_raw_file', raw)
    result = reg.preview('https://github.com/acme/plain', path='src/filesystem')
    assert seen == ['src/filesystem/package.json']
    assert result['server']['args'] == ['-y', '@acme/filesystem']
    assert result['server']['enabled'] is False
    assert result['server']['id'] == 'plain-src-filesystem'


def test_skill_search_never_installs_an_mcp_server(fake):
    with pytest.raises(reg.RegistryError, match='No SKILL.md'):
        reg.preview('https://github.com/acme/weather-mcp', kind='skill')
    for path in ['../secret', 'skills//foo', '/abs', 'a/../../b', 'a?ref=x']:
        with pytest.raises(reg.RegistryError, match='folder'):
            reg.preview('https://github.com/acme/plain', path=path)
