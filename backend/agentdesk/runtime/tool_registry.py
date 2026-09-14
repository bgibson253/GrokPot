"""Public tool registries for Tools ▸ Import ▸ *Search registries*.

Two sources, one list ranked by GitHub stars:

* **GitHub** — ``GET /search/repositories`` for the query (plus ``mcp`` unless the
  user typed it), sorted by stars.
* **mcp.so** — has no public API and its search pages are disallowed by its
  ``robots.txt``. Its sitemap (allowed, popularity-ordered) is the index and each
  server page (allowed) yields the description and the GitHub repository; the
  stars then come from GitHub, so every result is ranked the same way.

Nothing here runs or installs code. A *preview* reads the repository's manifest
(``package.json`` / ``pyproject.toml``) to derive the launch command an MCP client
would use (``npx -y <package>`` / ``uvx <package>``); an *install* appends that
server to ``settings.mcp_servers`` **disabled** for the user to review in
Settings ▸ MCP. Repositories that ship a ``TOOL.md`` go through the review-first
extension importer instead, so custom tools keep their existing guarantees.

Every network call is bounded (size, timeout, page count) and cached; the single
HTTP seam :func:`_http` is what the tests replace.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import httpx

from .. import config

try:  # 3.11+; the regex fallback below keeps 3.10 working
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - depends on the interpreter
    tomllib = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"
GITHUB_RAW = "https://raw.githubusercontent.com"
MCPSO = "https://mcp.so"
USER_AGENT = "GrokPot-registry/1"
HTTP_TIMEOUT = 15.0
MAX_BODY = 1024 * 1024
MAX_SITEMAP = 2 * 1024 * 1024
MAX_MANIFEST = 256 * 1024
MAX_RESULTS = 30
DEFAULT_LIMIT = 20
#: Sitemap pages hold 1000 servers each, most popular first; three cover the head.
MCPSO_SITEMAP_PAGES = 3
#: Server pages fetched per search (each is ~100 KB).
MCPSO_CANDIDATES = 10
INDEX_TTL = 24 * 3600
PAGE_TTL = 24 * 3600
SEARCH_TTL = 600
PREVIEW_TTL = 600
SOURCES = ("github", "mcp.so")

_LOCK = threading.RLock()
_INDEX: dict[str, Any] = {"fetched": 0.0, "slugs": []}
_PAGES: dict[str, tuple[float, dict[str, Any]]] = {}
_SEARCHES: dict[tuple[str, str, int, str], tuple[float, dict[str, Any]]] = {}
_PENDING: dict[str, dict[str, Any]] = {}


class RegistryError(ValueError):
    """Every failure surfaces as one of these, with a stable ``code``."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code, self.status = code, status

    def detail(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": str(self),
            "retryable": self.code in {"network_failed", "upstream_failed", "rate_limited", "preview_expired"},
        }


def fail(code: str, message: str, status: int = 400) -> None:
    raise RegistryError(code, message, status)


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #


def _http(url: str, headers: dict[str, str] | None = None, limit: int = MAX_BODY) -> tuple[int, bytes]:
    """``(status, body)`` — the one seam the tests replace. Never raises an httpx error."""
    host = urlsplit(url).hostname or url
    try:
        with httpx.Client(follow_redirects=True, timeout=HTTP_TIMEOUT) as client:
            with client.stream("GET", url, headers={"User-Agent": USER_AGENT, **(headers or {})}) as response:
                chunks: list[bytes] = []
                size = 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > limit:
                        fail("upstream_failed", f"{host} returned more than {limit // 1024} KB.", 502)
                    chunks.append(chunk)
                return response.status_code, b"".join(chunks)
    except httpx.HTTPError as exc:
        raise RegistryError("network_failed", f"could not reach {host}: {exc.__class__.__name__}", 502) from exc


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8", "replace")) if raw else {}
    except ValueError:
        return {}


def _github_token() -> str:
    try:
        return str(config.get_settings().github_token or "").strip()
    except Exception as exc:  # noqa: BLE001 - search must work without settings
        log.debug("could not read the GitHub token: %s", exc)
        return ""


def _github_headers() -> dict[str, str]:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    token = _github_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _github_get(path: str, params: dict[str, Any] | None = None) -> tuple[int, Any]:
    url = f"{GITHUB_API}{path}" + (f"?{urlencode(params)}" if params else "")
    status, raw = _http(url, _github_headers())
    return status, _json(raw)


def _github_message(status: int, data: Any) -> str:
    message = str(data.get("message") or "") if isinstance(data, dict) else ""
    if status == 401:
        return "GitHub rejected the token (401) — reconnect GitHub in Settings."
    if status in (403, 429) and "rate limit" in message.lower():
        return (
            "GitHub search rate limit reached — wait a minute, or connect a GitHub token in "
            "Settings for a higher limit."
        )
    return f"GitHub returned {status}: {message or 'no details'}"[:300]


def _github_fail(status: int, data: Any) -> None:
    message = str(data.get("message") or "") if isinstance(data, dict) else ""
    code = "rate_limited" if status in (403, 429) and "rate limit" in message.lower() else "github_failed"
    fail(code, _github_message(status, data), 502)


# --------------------------------------------------------------------------- #
# GitHub
# --------------------------------------------------------------------------- #

_PART_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _summary(item: Any) -> dict[str, Any] | None:
    """The fields a result row shows, from a search item or a ``/repos`` payload."""
    if not isinstance(item, dict):
        return None
    full = str(item.get("full_name") or "")
    owner, _, name = full.partition("/")
    if not (owner and name and _PART_RE.match(owner) and _PART_RE.match(name)):
        return None
    licence = item.get("license") if isinstance(item.get("license"), dict) else {}
    spdx = str(licence.get("spdx_id") or "")
    return {
        "full_name": full,
        "name": str(item.get("name") or name),
        "description": " ".join(str(item.get("description") or "").split()),
        "repo_url": f"https://github.com/{full}",
        "stars": int(item.get("stargazers_count") or 0),
        "language": str(item["language"]) if item.get("language") else None,
        "license": spdx if spdx and spdx != "NOASSERTION" else None,
        "topics": [str(topic) for topic in (item.get("topics") or []) if topic][:8],
        "updated_at": item.get("pushed_at") or item.get("updated_at") or None,
        "archived": bool(item.get("archived")),
        "default_branch": str(item.get("default_branch") or "main"),
    }


def _github_search(query: str, limit: int, kind: str = "tool") -> list[dict[str, Any]]:
    if not query:
        terms = '"agent skills"' if kind == "skill" else "mcp"
    elif kind == "skill":
        terms = query if re.search(r"\bskills?\b", query, re.IGNORECASE) else f"{query} skill"
    else:
        terms = query if re.search(r"\bmcp\b", query, re.IGNORECASE) else f"{query} mcp"
    status, data = _github_get(
        "/search/repositories",
        {"q": f"{terms} in:name,description,topics" + (" archived:false" if not query else ""), "sort": "stars", "order": "desc", "per_page": limit},
    )
    if status >= 400:
        _github_fail(status, data)
    items = data.get("items") if isinstance(data, dict) else None
    out = []
    for item in items if isinstance(items, list) else []:
        summary = _summary(item)
        if summary is not None:
            out.append(summary)
    return out


def _github_repos(full_names: list[str]) -> dict[str, dict[str, Any]]:
    """Summaries for many repositories in as few calls as possible, keyed by lower-case name.

    ``repo:`` qualifiers batch into one search; a renamed or deleted repository makes
    GitHub reject the whole batch (422), so that batch falls back to ``/repos/{name}``
    one by one — which also follows renames.
    """
    out: dict[str, dict[str, Any]] = {}
    wanted = [name for name in dict.fromkeys(full_names) if name]
    chunks: list[list[str]] = []
    for name in wanted:
        if chunks and len(chunks[-1]) < 20 and sum(len(n) + 6 for n in chunks[-1]) + len(name) + 6 <= 200:
            chunks[-1].append(name)
        else:
            chunks.append([name])
    for chunk in chunks:
        query = " ".join(f"repo:{name}" for name in chunk) + " fork:true"
        status, data = _github_get("/search/repositories", {"q": query, "per_page": len(chunk)})
        items = data.get("items") if status < 400 and isinstance(data, dict) else None
        found: set[str] = set()
        for item in items if isinstance(items, list) else []:
            summary = _summary(item)
            if summary is not None:
                out[summary["full_name"].lower()] = summary
                found.add(summary["full_name"].lower())
        if status >= 400 and status != 422:
            _github_fail(status, data)
        for name in chunk:
            if name.lower() in found:
                continue
            single, payload = _github_get(f"/repos/{name}")
            summary = _summary(payload) if single < 400 else None
            if summary is not None:
                out[name.lower()] = summary
    return out


# --------------------------------------------------------------------------- #
# mcp.so
# --------------------------------------------------------------------------- #

_SLUG_RE = re.compile(r"^[A-Za-z0-9._~-]+$")
_LOC_RE = re.compile(r"<loc>https://mcp\.so/servers/([A-Za-z0-9._~-]+)</loc>")
_LD_RE = re.compile(r'<script type="application/ld\+json">(.*?)</script>', re.DOTALL)
_META_RE = re.compile(r'<meta (?:name|property)="(description|og:title|og:description)" content="([^"]*)"')
_ANCHOR_RE = re.compile(r'<a\s[^>]*?href="https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_-][A-Za-z0-9_.-]*?)(?:\.git)?[/"?#]')
_ANY_RE = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_-][A-Za-z0-9_.-]*?)(?:\.git)?(?=[^A-Za-z0-9_.-])")
#: GitHub paths that look like ``owner/repo`` but are not repositories, plus mcp.so's own repo.
_NOT_OWNERS = {
    "chatmcp", "sponsors", "topics", "features", "orgs", "login", "marketplace", "apps", "settings",
    "site", "about", "pricing", "security", "enterprise", "collections", "trending", "search",
    "explore", "readme", "contact", "team", "new", "join", "notifications", "issues", "pulls",
    "codespaces", "events", "customer-stories", "resources", "solutions", "mobile",
}


def _index_path() -> Path:
    return config.data_dir() / "cache" / "mcpso-index.json"


def _read_index_file() -> tuple[float, list[str]]:
    try:
        cached = json.loads(_index_path().read_text("utf-8"))
        slugs = [str(slug) for slug in cached.get("slugs") or [] if _SLUG_RE.match(str(slug))]
        return float(cached.get("fetched") or 0.0), slugs
    except (OSError, ValueError, TypeError, AttributeError):
        return 0.0, []


def _fetch_index() -> list[str]:
    slugs: list[str] = []
    seen: set[str] = set()
    for page in range(1, MCPSO_SITEMAP_PAGES + 1):
        status, raw = _http(f"{MCPSO}/sitemap.xml?section=servers&page={page}", {"Accept": "application/xml"}, MAX_SITEMAP)
        if status != 200:
            if page == 1:
                fail("upstream_failed", f"mcp.so's server sitemap returned HTTP {status}.", 502)
            break
        found = _LOC_RE.findall(raw.decode("utf-8", "replace"))
        for slug in found:
            if slug not in seen:
                seen.add(slug)
                slugs.append(slug)
        if not found:
            break
    if not slugs:
        fail("upstream_failed", "mcp.so's server sitemap listed no servers.", 502)
    return slugs


def _mcpso_index() -> list[str]:
    """Every server slug mcp.so lists on its first sitemap pages, most popular first."""
    now = time.time()
    with _LOCK:
        if _INDEX["slugs"] and now - _INDEX["fetched"] < INDEX_TTL:
            return list(_INDEX["slugs"])
        fetched, slugs = _read_index_file()
        if slugs and now - fetched < INDEX_TTL:
            _INDEX.update(fetched=fetched, slugs=slugs)
            return list(slugs)
        try:
            fresh = _fetch_index()
        except RegistryError:
            stale = slugs or list(_INDEX["slugs"])
            if not stale:
                raise
            log.warning("mcp.so index refresh failed; using the cached copy")
            _INDEX.update(fetched=now - INDEX_TTL + 3600, slugs=stale)  # retry in an hour
            return list(stale)
        _INDEX.update(fetched=now, slugs=fresh)
        try:
            path = _index_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"fetched": now, "slugs": fresh}), "utf-8")
        except OSError as exc:
            log.debug("could not cache the mcp.so index: %s", exc)
        return list(fresh)


def _tokens(text: str) -> list[str]:
    return [token for token in re.split(r"[^a-z0-9]+", text.lower()) if token]


def _mcpso_match(query: str, slugs: list[str], limit: int) -> list[str]:
    """Slugs matching every query token, exact and whole-word matches first, then by popularity."""
    tokens = _tokens(query)
    if not tokens:
        return slugs[:limit]
    joined = "-".join(tokens)
    scored: list[tuple[int, int, str]] = []
    for position, slug in enumerate(slugs):
        low = slug.lower()
        if low == joined:
            score = 0
        elif f"-{joined}-" in f"-{low}-":
            score = 1
        elif all(token in low for token in tokens):
            score = 2
        else:
            continue
        scored.append((score, position, slug))
    scored.sort()
    return [slug for _, _, slug in scored[:limit]]


def _parse_server_page(slug: str, text: str) -> dict[str, Any]:
    name = description = category = author = ""
    for block in _LD_RE.findall(text):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("@type") == "SoftwareApplication":
            name = str(data.get("name") or "")
            description = str(data.get("description") or "")
            category = str(data.get("applicationCategory") or "")
            creator = data.get("author")
            author = str(creator.get("name") or "") if isinstance(creator, dict) else ""
            break
    meta = {key: unescape(value) for key, value in _META_RE.findall(text)}
    name = name or meta.get("og:title", "").split(" | ")[0]
    description = description or meta.get("description") or meta.get("og:description", "")
    # The page's first GitHub link is the listing's own repository; the rest are the
    # README's. Most-frequent is the fallback for a page without that anchor.
    repo = None
    for match in _ANCHOR_RE.finditer(text):
        if match.group(1).lower() not in _NOT_OWNERS:
            repo = f"{match.group(1)}/{match.group(2)}"
            break
    if repo is None:
        counts: dict[str, int] = {}
        for match in _ANY_RE.finditer(text):
            if match.group(1).lower() not in _NOT_OWNERS:
                key = f"{match.group(1)}/{match.group(2)}"
                counts[key] = counts.get(key, 0) + 1
        repo = max(counts, key=lambda key: counts[key]) if counts else None
    return {
        "slug": slug,
        "name": " ".join(name.split()) or slug,
        "description": " ".join(description.split()),
        "category": category.strip() or None,
        "author": author.strip() or None,
        "repo": repo,
        "page_url": f"{MCPSO}/servers/{slug}",
    }


def _mcpso_server(slug: str) -> dict[str, Any]:
    now = time.time()
    with _LOCK:
        hit = _PAGES.get(slug)
        if hit and now - hit[0] < PAGE_TTL:
            return hit[1]
    status, raw = _http(f"{MCPSO}/servers/{quote(slug, safe='')}", {"Accept": "text/html"})
    if status != 200:
        fail("upstream_failed", f"mcp.so returned HTTP {status} for '{slug}'.", 502)
    entry = _parse_server_page(slug, raw.decode("utf-8", "replace"))
    with _LOCK:
        if len(_PAGES) >= 2000:
            _PAGES.clear()
        _PAGES[slug] = (now, entry)
    return entry


def _mcpso_servers(slugs: list[str], warnings: list[str]) -> list[dict[str, Any]]:
    if not slugs:
        return []
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcpso") as pool:
        outcomes = list(pool.map(lambda slug: _try_server(slug), slugs))
    pages = [entry for entry in outcomes if isinstance(entry, dict)]
    failed = len(outcomes) - len(pages)
    if failed:
        warnings.append(f"mcp.so: {failed} server page{'s' if failed > 1 else ''} could not be read.")
    return pages


def _try_server(slug: str) -> dict[str, Any] | None:
    try:
        return _mcpso_server(slug)
    except RegistryError as exc:
        log.debug("mcp.so page %s: %s", slug, exc)
        return None


# --------------------------------------------------------------------------- #
# Search
# --------------------------------------------------------------------------- #


def _row(summary: dict[str, Any] | None, source: str, page: dict[str, Any] | None = None) -> dict[str, Any]:
    repo = (page or {}).get("repo")
    full = (summary or {}).get("full_name") or repo
    return {
        "id": full.lower() if full else f"mcp.so:{(page or {}).get('slug', '')}",
        "sources": [source],
        "name": (summary or {}).get("name") or (page or {}).get("name") or (full or "").split("/")[-1],
        "full_name": full,
        "description": (summary or {}).get("description") or (page or {}).get("description") or "",
        "repo_url": (summary or {}).get("repo_url") or (f"https://github.com/{repo}" if repo else None),
        "page_url": (page or {}).get("page_url"),
        "stars": (summary or {}).get("stars"),
        "language": (summary or {}).get("language"),
        "license": (summary or {}).get("license"),
        "topics": (summary or {}).get("topics") or [],
        "updated_at": (summary or {}).get("updated_at"),
        "archived": bool((summary or {}).get("archived")),
        "category": (page or {}).get("category"),
    }


def _merge(into: dict[str, dict[str, Any]], row: dict[str, Any]) -> None:
    current = into.get(row["id"])
    if current is None:
        into[row["id"]] = row
        return
    for source in row["sources"]:
        if source not in current["sources"]:
            current["sources"].append(source)
    for key in ("description", "page_url", "category", "stars", "language", "license", "updated_at"):
        if current.get(key) in (None, "", []) and row.get(key) not in (None, "", []):
            current[key] = row[key]
    if not current.get("topics"):
        current["topics"] = row.get("topics") or []


def _rank(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda row: (-(row["stars"] if row["stars"] is not None else -1), row["name"].lower()))


def search(query: str, source: str = "all", limit: int = DEFAULT_LIMIT, kind: str = "tool") -> dict[str, Any]:
    """Ranked results from the chosen source(s); a failed source becomes a warning when both were asked.

    ``kind="skill"`` searches GitHub for agent skill repositories instead of MCP
    servers; mcp.so only lists servers, so it is not consulted for skills.
    """
    query = " ".join(str(query or "").split())[:120]
    source = str(source or "all").strip().lower()
    kind = str(kind or "tool").strip().lower()
    if kind not in ("tool", "skill"):
        fail("invalid_request", "kind must be tool or skill.")
    if source not in ("all", *SOURCES):
        fail("invalid_request", "source must be all, github or mcp.so.")
    if kind == "skill":
        source = "github"
    if query and len(query) < 2:
        fail("invalid_request", "Type at least two characters to search, or leave it empty to browse popular repositories.")
    try:
        limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_RESULTS))
    except (TypeError, ValueError):
        limit = DEFAULT_LIMIT
    key = (query.lower(), source, limit, kind)
    now = time.time()
    with _LOCK:
        hit = _SEARCHES.get(key)
        if hit and now - hit[0] < SEARCH_TTL:
            return hit[1]

    warnings: list[str] = []
    merged: dict[str, dict[str, Any]] = {}
    if source in ("all", "github"):
        try:
            for summary in _github_search(query, limit, kind):
                _merge(merged, _row(summary, "github"))
        except RegistryError as exc:
            if source == "github":
                raise
            warnings.append(f"GitHub: {exc}")
    if source in ("all", "mcp.so"):
        try:
            slugs = _mcpso_match(query, _mcpso_index(), MCPSO_CANDIDATES)
            pages = _mcpso_servers(slugs, warnings)
            repos: dict[str, dict[str, Any]] = {}
            names = [page["repo"] for page in pages if page.get("repo")]
            if names:
                try:
                    repos = _github_repos(names)
                except RegistryError as exc:
                    warnings.append(f"GitHub stars unavailable for mcp.so results: {exc}")
            for page in pages:
                repo = page.get("repo")
                _merge(merged, _row(repos.get(repo.lower()) if repo else None, "mcp.so", page))
        except RegistryError as exc:
            if source == "mcp.so":
                raise
            warnings.append(f"mcp.so: {exc}")

    payload = {
        "contract_version": 1,
        "query": query,
        "source": source,
        "kind": kind,
        "results": _rank(list(merged.values()))[:limit],
        "warnings": warnings,
        "github_connected": bool(_github_token()),
    }
    if not warnings:
        with _LOCK:
            if len(_SEARCHES) >= 200:
                _SEARCHES.clear()
            _SEARCHES[key] = (now, payload)
    return payload


# --------------------------------------------------------------------------- #
# Preview & install
# --------------------------------------------------------------------------- #


def parse_repo_url(value: str) -> tuple[str, str]:
    """``https://github.com/owner/repo[/…]`` or ``owner/repo`` → ``(owner, repo)``."""
    text = str(value or "").strip()
    if "://" in text:
        parsed = urlsplit(text)
        if parsed.scheme != "https" or (parsed.hostname or "").lower().removeprefix("www.") != "github.com":
            fail("invalid_request", "Only https://github.com repository URLs can be imported.")
        parts = [part for part in parsed.path.split("/") if part]
    else:
        parts = [part for part in text.split("/") if part]
    if len(parts) < 2:
        fail("invalid_request", "Give a GitHub repository as https://github.com/owner/repo.")
    owner, repo = parts[0], parts[1].removesuffix(".git")
    if not (_PART_RE.match(owner) and _PART_RE.match(repo)) or owner.lower() in _NOT_OWNERS or repo in (".", ".."):
        fail("invalid_request", "That is not a GitHub repository path.")
    return owner, repo


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "server"


def _raw_file(full: str, branch: str, path: str) -> bytes:
    try:
        status, raw = _http(f"{GITHUB_RAW}/{full}/{quote(branch, safe='')}/{path}", limit=MAX_MANIFEST)
    except RegistryError:
        return b""
    return raw if status == 200 else b""


def _pyproject(raw: bytes) -> tuple[str, list[str]]:
    """``(project name, console script names)`` from ``pyproject.toml``."""
    text = raw.decode("utf-8", "replace")
    if tomllib is not None:
        try:
            data = tomllib.loads(text)
            project = data.get("project") if isinstance(data.get("project"), dict) else {}
            scripts = project.get("scripts") if isinstance(project.get("scripts"), dict) else {}
            return str(project.get("name") or ""), [str(key) for key in scripts]
        except (ValueError, TypeError):
            pass
    name_match = re.search(r'^\[project\][^\[]*?^name\s*=\s*"([^"]+)"', text, re.MULTILINE | re.DOTALL)
    scripts_match = re.search(r"^\[project\.scripts\]\s*$(.*?)(?=^\[|\Z)", text, re.MULTILINE | re.DOTALL)
    scripts = re.findall(r'^\s*"?([A-Za-z0-9_.-]+)"?\s*=', scripts_match.group(1), re.MULTILINE) if scripts_match else []
    return (name_match.group(1) if name_match else ""), scripts


def _derive_server(full: str, branch: str, names: set[str], path: str = "") -> tuple[dict[str, Any] | None, list[str]]:
    """The MCP server config a client would use for this repository, from its manifest."""
    notes: list[str] = []
    server_id = _slug(full.split("/", 1)[1] + ("-" + path if path else ""))
    prefix = path + "/" if path else ""
    base = {"id": server_id, "transport": "stdio", "env": {}, "enabled": False, "requires_approval": True, "agents": "all"}
    if "package.json" in names:
        package = _json(_raw_file(full, branch, prefix + "package.json"))
        package = package if isinstance(package, dict) else {}
        pkg_name = str(package.get("name") or "").strip()
        if pkg_name and package.get("bin") and not package.get("private"):
            return {**base, "name": pkg_name, "command": "npx", "args": ["-y", pkg_name]}, notes
        notes.append("package.json declares no executable (bin) or is private, so it cannot be started with npx.")
    if "pyproject.toml" in names:
        pkg_name, scripts = _pyproject(_raw_file(full, branch, prefix + "pyproject.toml"))
        if pkg_name and scripts:
            args = [pkg_name] if pkg_name in scripts else ["--from", pkg_name, scripts[0]]
            return {**base, "name": pkg_name, "command": "uvx", "args": args}, notes
        notes.append("pyproject.toml declares no console script, so it cannot be started with uvx.")
    if not notes:
        notes.append("No package.json or pyproject.toml at the repository root, so no launch command could be derived.")
    notes.append("Add this server by hand in Settings ▸ MCP, following the repository's README.")
    return None, notes


_ENV_BLOCK_RE = re.compile(r'"env"\s*:\s*\{([^{}]*)\}')
_ENV_KEY_RE = re.compile(r'"([A-Z][A-Z0-9_]{2,})"\s*:')


def _env_keys(full: str) -> list[str]:
    """Environment variable names the README's MCP config snippets set, in order of appearance."""
    try:
        status, data = _github_get(f"/repos/{full}/readme")
    except RegistryError:
        return []
    if status != 200 or not isinstance(data, dict):
        return []
    try:
        text = base64.b64decode(str(data.get("content") or ""), validate=False).decode("utf-8", "replace")
    except (ValueError, TypeError):
        return []
    keys: list[str] = []
    for block in _ENV_BLOCK_RE.findall(text):
        for key in _ENV_KEY_RE.findall(block):
            if key not in keys:
                keys.append(key)
    return keys[:12]


def _prune() -> None:
    cutoff = time.time() - PREVIEW_TTL
    for token in [token for token, entry in _PENDING.items() if entry["created"] < cutoff]:
        _PENDING.pop(token, None)


def _safe_folder(path: Any) -> str:
    if not isinstance(path, str) or len(path) > 500:
        fail("invalid_request", "Choose a repository folder.")
    if path and any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part) for part in path.split("/")):
        fail("invalid_request", "Invalid repository folder.")
    return path


def _collection(full: str, branch: str, kind: str) -> list[dict[str, str]]:
    status, tree = _github_get(f"/repos/{full}/git/trees/{quote(branch, safe='')}", {"recursive": "1"})
    if status >= 400:
        _github_fail(status, tree)
    if not isinstance(tree, dict) or not isinstance(tree.get("tree"), list) or tree.get("truncated"):
        fail("upstream_failed", "Repository is too large to browse. Paste an individual folder URL instead.", 502)
    markers = {"SKILL.md"} if kind == "skill" else {"TOOL.md", "package.json", "pyproject.toml"}
    folders: dict[str, dict[str, str]] = {}
    for entry in tree["tree"]:
        if not isinstance(entry, dict) or entry.get("type") != "blob" or entry.get("mode") not in (None, "100644", "100755"):
            continue
        path, _, filename = str(entry.get("path", "")).rpartition("/")
        if not path or filename not in markers or len(path.split("/")) > 8:
            continue
        try:
            _safe_folder(path)
        except RegistryError:
            continue
        if any(part in {"node_modules", "tests", "test", "fixtures", "examples", "vendor"} for part in path.split("/")):
            continue
        folders[path] = {"path": path, "name": path.rsplit("/", 1)[-1], "kind": "skill" if filename == "SKILL.md" else "tool" if filename == "TOOL.md" else "mcp"}
    return sorted(folders.values(), key=lambda row: row["path"])[:100]


def preview(repo_url: str, path: str = "", kind: str = "tool") -> dict[str, Any]:
    """Inspect one repository: a ``TOOL.md`` goes to the extension importer, else derive an MCP server."""
    path = _safe_folder(path)
    if kind not in ("tool", "skill"):
        fail("invalid_request", "kind must be tool or skill.")
    owner, repo = parse_repo_url(repo_url)
    status, data = _github_get(f"/repos/{owner}/{repo}")
    if status == 404:
        fail("not_found", f"GitHub has no repository {owner}/{repo}.", 404)
    if status >= 400:
        _github_fail(status, data)
    summary = _summary(data)
    if summary is None:
        fail("upstream_failed", "GitHub returned an unexpected repository payload.", 502)
    full, branch = summary["full_name"], summary["default_branch"]
    status, listing = _github_get(f"/repos/{full}/contents/{quote(path, safe='/')}", {"ref": branch})
    if status >= 400:
        _github_fail(status, listing)
    names = {str(entry.get("name")) for entry in listing if isinstance(entry, dict)} if isinstance(listing, list) else set()
    warnings: list[str] = []
    if summary["archived"]:
        warnings.append("This repository is archived on GitHub and no longer maintained.")

    if ("SKILL.md" in names if kind == "skill" else "TOOL.md" in names or "SKILL.md" in names):
        from . import extension_import

        try:
            result = extension_import.preview(body={"url": summary["repo_url"] + (f"/tree/{quote(branch, safe='')}/{quote(path, safe='/')}" if path else "")})
        except extension_import.ImportError as exc:
            raise RegistryError(exc.code, str(exc), exc.status) from exc
        install = "skill" if result.get("kind") == "skill" else "tool"
        return {**result, "install": install, "repo": summary, "warnings": [*(result.get("warnings") or []), *warnings]}

    server, notes = _derive_server(full, branch, names, path) if kind == "tool" else (None, [])
    if server is None and not path and any(isinstance(entry, dict) and entry.get("type") == "dir" for entry in listing):
        candidates = _collection(full, branch, kind)
        if candidates:
            return {"contract_version": 1, "kind": "collection", "install": "collection", "name": summary["name"], "description": "Choose an item from this repository.", "repo": summary, "candidates": candidates, "warnings": warnings, "can_install": False}
    if kind == "skill":
        fail("not_found", "No SKILL.md found here. Choose a skill folder or paste its GitHub URL.", 404)
    warnings.extend(notes)
    token = None
    if server is not None:
        server["env"] = {key: "" for key in _env_keys(full)}
        if server["env"]:
            warnings.append(
                "The README's configuration sets " + ", ".join(server["env"]) + " — fill those in before enabling the server."
            )
        token = secrets.token_urlsafe(24)
        with _LOCK:
            _prune()
            _PENDING[token] = {"created": time.time(), "server": server, "repo": summary}
    return {
        "contract_version": 1,
        "kind": "mcp",
        "install": "mcp",
        "name": server["name"] if server else summary["name"],
        "description": summary["description"],
        "repo": summary,
        "server": server,
        "warnings": warnings,
        "can_install": server is not None,
        "preview_token": token,
    }


def install(token: Any, approved: Any) -> dict[str, Any]:
    """Append the previewed server to ``settings.mcp_servers`` — disabled, once per preview."""
    if approved is not True:
        fail("invalid_request", "Approve the reviewed server to install it.")
    with _LOCK:
        _prune()
        pending = _PENDING.pop(str(token or ""), None) if isinstance(token, str) else None
    if pending is None:
        fail("preview_expired", "This preview expired or was already used. Review the server again.", 409)
    server = dict(pending["server"])
    settings = config.get_settings()
    existing = [entry.model_dump() for entry in settings.mcp_servers]
    if any(entry.get("id") == server["id"] for entry in existing):
        fail("duplicate", f"An MCP server '{server['id']}' already exists — edit it in Settings ▸ MCP.", 409)
    config.update_settings({"mcp_servers": [*existing, server]})
    return {
        "contract_version": 1,
        "kind": "mcp",
        "status": "installed",
        "enabled": False,
        "record": server,
        "repo": pending["repo"],
    }


def reset() -> None:
    """Forget every cache and pending preview (tests)."""
    with _LOCK:
        _INDEX.update(fetched=0.0, slugs=[])
        _PAGES.clear()
        _SEARCHES.clear()
        _PENDING.clear()
