"""Markdown docs for the tools GrokPot ships (v3.2 §22).

Every built-in, plug-in and control tool has a file at ``agentdesk/tooldocs/<name>.md``
with the same shape as a ``SKILL.md`` or a ``TOOL.md``: YAML front-matter
(``name``, ``title``, ``icon``, ``group``, ``kind: builtin``) then a markdown body
explaining what the tool does, when to use it, its parameters, an example call and its
cautions. The docs are package data, read once and cached — they never change at
runtime, so nothing here writes.

The catalogue (``tools.catalogue``) and ``GET /api/tools/{name}/doc`` read this module
for a tool's display title, its icon and its doc body. A tool with no file still gets a
usable title and an icon: :data:`GROUP_ICONS` gives every workbench group one, so custom
and MCP tools (which have no shipped doc) render like everything else.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger("agentdesk.tooldocs")

#: Where the shipped docs live. The app runs from source and the wheel carries the
#: folder as package data (``pyproject.toml`` ``[tool.setuptools.package-data]``).
DOCS_DIR = Path(__file__).resolve().parent.parent / "tooldocs"

#: One icon per workbench group, used when a tool has no doc of its own (v3.2 §22).
GROUP_ICONS: dict[str, str] = {
    "web": "🌐",
    "files": "📁",
    "shell": "🖥️",
    "agents": "🤝",
    "planning": "🗺️",
    "skills": "🎓",
    "memory": "🧠",
    "vision": "👁️",
    "browser": "🧭",
    "messaging": "📣",
    "control": "🎛️",
    #: v3.3 §25 repos: 🐙 for the ``github`` group, and ``git.md`` carries 🌿 itself.
    "github": "🐙",
    #: v4.0 §32 deploy: 🔺 for the ``vercel`` tool.
    "deploy": "🔺",
    "mcp": "🔌",
    "custom": "🧩",
}

#: When even the group is unknown.
FALLBACK_ICON = "🧩"

_FRONT_MATTER_RE = re.compile(r"\A\ufeff?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)

_cache: dict[str, dict[str, Any]] | None = None


def prettify(name: str) -> str:
    """``"web_search" -> "Web search"`` — the title a tool gets without a doc."""
    text = str(name or "").replace("_", " ").replace("-", " ").strip()
    return text[:1].upper() + text[1:] if text else "Tool"


def _parse(text: str, stem: str) -> dict[str, Any]:
    """One doc file as ``{name, title, icon, group, markdown}``."""
    raw = (text or "").replace("\r\n", "\n")
    match = _FRONT_MATTER_RE.match(raw)
    meta: dict[str, Any] = {}
    body = raw.strip()
    if match is not None:
        parsed = yaml.safe_load(match.group(1))
        if isinstance(parsed, dict):
            meta = {str(key).strip().lower(): value for key, value in parsed.items()}
        body = raw[match.end() :].strip()
    name = str(meta.get("name") or stem).strip() or stem
    group = str(meta.get("group") or "").strip()
    icon = str(meta.get("icon") or "").strip() or GROUP_ICONS.get(group, FALLBACK_ICON)
    return {
        "name": name,
        "title": str(meta.get("title") or "").strip() or prettify(name),
        "icon": {"emoji": icon},
        "group": group,
        "markdown": body,
    }


def load(refresh: bool = False) -> dict[str, dict[str, Any]]:
    """``name -> doc`` for every shipped doc, parsed once and cached."""
    global _cache
    if _cache is not None and not refresh:
        return _cache
    docs: dict[str, dict[str, Any]] = {}
    try:
        paths = sorted(DOCS_DIR.glob("*.md")) if DOCS_DIR.is_dir() else []
    except OSError as exc:  # pragma: no cover - an unreadable package dir
        log.warning("could not list %s: %s", DOCS_DIR, exc)
        paths = []
    for path in paths:
        try:
            docs[path.stem] = _parse(path.read_text(encoding="utf-8", errors="replace"), path.stem)
        except (OSError, yaml.YAMLError) as exc:  # pragma: no cover - a broken shipped doc
            log.warning("could not read the tool doc %s: %s", path, exc)
    _cache = docs
    return docs


def reset_cache() -> None:
    """Forget the parsed docs (tests, and anyone editing them in place)."""
    global _cache
    _cache = None


def names() -> list[str]:
    """Every tool that ships a doc."""
    return sorted(load())


def doc_for(name: str) -> dict[str, Any] | None:
    """``{name, title, icon, group, markdown}`` for a shipped doc, else ``None``.

    ``icon`` is already in the wire shape the UI reads (``{"emoji": "🔎"}``), so the
    catalogue and ``GET /api/tools/{name}/doc`` can hand it straight out.
    """
    return load().get(str(name or "").strip())


def icon_for(name: str, group: str | None = None) -> str:
    """The emoji for a tool: its doc's, else its group's, else :data:`FALLBACK_ICON`."""
    doc = doc_for(name)
    if doc is not None:
        return str(doc["icon"].get("emoji") or FALLBACK_ICON)
    return GROUP_ICONS.get(str(group or "").strip(), FALLBACK_ICON)


def icon_payload(name: str, group: str | None = None) -> dict[str, str]:
    """:func:`icon_for` as the ``ToolIcon`` the API returns (``{"emoji": …}``)."""
    return {"emoji": icon_for(name, group)}


def title_for(name: str) -> str:
    """The display title for a tool: its doc's, else a prettified name."""
    doc = doc_for(name)
    return str(doc["title"]) if doc is not None else prettify(name)


def markdown_for(name: str) -> str:
    """The doc body for a tool, or ``""`` when it ships none."""
    doc = doc_for(name)
    return str(doc["markdown"]) if doc is not None else ""


def fallback_markdown(name: str, title: str, description: str = "") -> str:
    """A minimal doc for a tool with no file — an MCP tool, or a custom tool with no body."""
    lines = [f"# {title}"]
    if description.strip():
        lines += ["", description.strip()]
    lines += ["", f"No documentation ships for `{name}`."]
    return "\n".join(lines)
