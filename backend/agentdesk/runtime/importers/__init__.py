"""Import adapters — one per source tool (v4.1 §33.1).

Every adapter is a module with the same interface::

    ID, NAME, BLURB
    default_home() -> Path | None
    home(override="") -> Path | None      # settings.import_paths override → env → default
    available(override="") -> {found, home, note, candidates?}
    scan(path="") -> ScanResult           # the candidates (never raises)
    manifest(candidate_id, options=None, path="") -> dict | None   # §33.2 Manifest
    load(candidate_id, options=None, path="") -> Bundle | None      # the full data

``path`` is the folder for ``folder`` and a home override for the tool adapters. Every
call is a pure read: unreadable files become ``warnings``, nothing raises past the
adapter, and nothing in the source tool is ever modified.

:data:`SOURCES` is the registry the orchestrator and the router dispatch on; the
shared records and text/JSONL/SQLite helpers live in :mod:`.base` and are re-exported
here.
"""

from __future__ import annotations

from types import ModuleType

from . import base, claude_code, codex, describe, folder, hermes, openclaw
from .base import (
    Bundle,
    Candidate,
    ImportedAgent,
    ImportedCron,
    ImportedMcp,
    ImportedMemory,
    ImportedSession,
    ImportedSkill,
    Options,
    ScanResult,
    add_marker,
    cap_text,
    cron_from_schedule,
    first_paragraph,
    folder_stats,
    forget_marker,
    git_remote,
    iter_jsonl,
    json5_loads,
    marker_for,
    parse_frontmatter,
    read_json,
    read_markers,
    read_text,
    sections,
    sqlite_rows,
    sqlite_tables,
    text_of_content,
    tier_for_model,
)

#: Adapters are modules; ``Adapter`` names the interface documented above.
Adapter = ModuleType

#: ``source id -> adapter``, in the order the UI shows them (§33.5).
SOURCES: dict[str, Adapter] = {
    claude_code.ID: claude_code,
    codex.ID: codex,
    openclaw.ID: openclaw,
    hermes.ID: hermes,
    folder.ID: folder,
    describe.ID: describe,
}

#: Sources whose ``path`` is a home override worth remembering in ``settings.import_paths``.
HOME_SOURCES: frozenset[str] = frozenset({claude_code.ID, codex.ID, openclaw.ID, hermes.ID})

#: The default of ``options.workspace`` per source (§33.2.1): coding tools are used in
#: place, the assistants' workspaces are copied into GrokPot.
DEFAULT_WORKSPACE_MODE: dict[str, str] = {
    claude_code.ID: "link",
    codex.ID: "link",
    folder.ID: "link",
    openclaw.ID: "copy",
    hermes.ID: "copy",
}


def get(source: str) -> Adapter | None:
    return SOURCES.get(str(source or "").strip().lower())


__all__ = [
    "Adapter",
    "Bundle",
    "Candidate",
    "DEFAULT_WORKSPACE_MODE",
    "HOME_SOURCES",
    "ImportedAgent",
    "ImportedCron",
    "ImportedMcp",
    "ImportedMemory",
    "ImportedSession",
    "ImportedSkill",
    "Options",
    "SOURCES",
    "ScanResult",
    "add_marker",
    "base",
    "cap_text",
    "claude_code",
    "codex",
    "cron_from_schedule",
    "describe",
    "first_paragraph",
    "folder",
    "folder_stats",
    "forget_marker",
    "get",
    "git_remote",
    "hermes",
    "iter_jsonl",
    "json5_loads",
    "marker_for",
    "openclaw",
    "parse_frontmatter",
    "read_json",
    "read_markers",
    "read_text",
    "sections",
    "sqlite_rows",
    "sqlite_tables",
    "text_of_content",
    "tier_for_model",
]
