"""OpenAI Codex CLI (``~/.codex``) — v4.1 §33.1.

A candidate is a project directory: every ``[projects."<path>"]`` table of
``config.toml`` plus every distinct ``payload.cwd`` a ``session_meta`` line names in
``sessions/**/rollout-*.jsonl`` — existing directories only.

``config.toml`` is read with :mod:`tomllib` (Python 3.11+); on an older interpreter the
projects and MCP servers of the config are skipped with a warning and the sessions are
still scanned.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import base
from .base import Bundle, Candidate, ImportedMemory, ImportedMcp, ImportedSession, ImportedSkill, Options, ScanResult

try:  # pragma: no cover - the interpreter decides
    import tomllib
except ImportError:  # pragma: no cover - Python 3.10
    tomllib = None  # type: ignore[assignment]

ID = "codex"
NAME = "Codex"
BLURB = "Projects from config.toml and the session rollouts, with AGENTS.md, skills, memories and MCP servers."

#: ``rollout-*.jsonl`` message lines whose first user turn is really Codex's own context.
CONTEXT_PREFIXES = ("<user_instructions>", "<environment_context>", "<permissions", "<turn_aborted", "<system")
#: How many session files to open when scanning (the first line of each; newest first).
SCAN_MAX_FILES = 2_000


# --------------------------------------------------------------------------- #
# Home
# --------------------------------------------------------------------------- #


def default_home() -> Path:
    return Path.home() / ".codex"


def home(override: str = "") -> Path:
    return base.resolve_home(ID, default_home(), "CODEX_HOME", override)


def available(override: str = "") -> dict[str, Any]:
    root = home(override)
    if not base.is_dir(root):
        return {"found": False, "home": str(root), "note": f"Not found at {base.display_path(root)}"}
    config = _config(root, None)
    projects = _config_projects(config)
    count = len(projects)
    note = f"{count} project{'s' if count != 1 else ''} in config.toml · {base.display_path(root)}"
    if base.is_dir(root / "sessions"):
        note += " · sessions present"
    return {"found": True, "home": str(root), "note": note, "candidates": count or None}


# --------------------------------------------------------------------------- #
# config.toml
# --------------------------------------------------------------------------- #


def _config(root: Path, warnings: list[str] | None) -> dict[str, Any]:
    path = root / "config.toml"
    if not base.is_file(path):
        return {}
    if tomllib is None:  # pragma: no cover - Python 3.10
        base.warn(warnings, "config.toml needs Python 3.11+ to be read (tomllib) — its projects and MCP servers were skipped")
        return {}
    text = base.read_text(path, warnings)
    if not text.strip():
        return {}
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        base.warn(warnings, f"could not parse {base.display_path(path)}: {exc}")
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _config_projects(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    projects = config.get("projects")
    if not isinstance(projects, dict):
        return {}
    return {str(k): (v if isinstance(v, dict) else {}) for k, v in projects.items() if str(k).strip()}


def _config_mcp(config: dict[str, Any]) -> list[ImportedMcp]:
    servers = config.get("mcp_servers")
    if not isinstance(servers, dict):
        return []
    return base.mcp_from_mapping(ID, servers)


def _model(config: dict[str, Any]) -> str:
    model = str(config.get("model") or "").strip()
    provider = str(config.get("model_provider") or "").strip()
    return f"{provider}:{model}" if provider and model and provider.lower() not in ("openai",) else model


# --------------------------------------------------------------------------- #
# Session files
# --------------------------------------------------------------------------- #


def _session_files(root: Path) -> list[Path]:
    sessions = root / "sessions"
    if not base.is_dir(sessions):
        return []
    try:
        files = [p for p in sessions.rglob("rollout-*.jsonl") if p.is_file()]
    except OSError:
        return []
    return base.newest_first(files)


def _session_meta(file: Path) -> dict[str, Any]:
    """The ``session_meta`` payload of a rollout (the first line, in practice)."""
    for index, line in enumerate(base.iter_jsonl(file, None)):
        if str(line.get("type") or "") == "session_meta":
            payload = line.get("payload")
            return payload if isinstance(payload, dict) else {}
        if index >= 5:  # not at the top: an older file with another shape
            break
    return {}


def _sessions_by_cwd(root: Path) -> dict[str, list[Path]]:
    out: dict[str, list[Path]] = {}
    for file in _session_files(root)[:SCAN_MAX_FILES]:
        cwd = str(_session_meta(file).get("cwd") or "").strip()
        if cwd:
            out.setdefault(cwd, []).append(file)
    return out


def _history_titles(root: Path, warnings: list[str] | None) -> dict[str, str]:
    """``session_id -> first text`` from ``history.jsonl`` (fallback titles)."""
    titles: dict[str, str] = {}
    for line in base.iter_jsonl(root / "history.jsonl", warnings):
        session_id = str(line.get("session_id") or "").strip()
        text = str(line.get("text") or "").strip()
        if session_id and text and session_id not in titles:
            titles[session_id] = text
    return titles


# --------------------------------------------------------------------------- #
# Scan
# --------------------------------------------------------------------------- #


def scan(path: str = "") -> ScanResult:
    root = home(path)
    result = ScanResult(source=ID, home=str(root), found=False)
    if not base.is_dir(root):
        result.note = f"Codex was not found at {base.display_path(root)}."
        return result
    result.found = True
    config = _config(root, result.warnings)
    by_cwd = _sessions_by_cwd(root)
    paths = set(_config_projects(config)) | set(by_cwd)
    mcp_count = len(_config_mcp(config))
    memory_count = len(_memory_files(root))
    for project_path in sorted(paths):
        if not base.is_dir(project_path):
            base.warn(result.warnings, f"{project_path} no longer exists — skipped")
            continue
        project = Path(project_path)
        sessions = by_cwd.get(project_path, [])
        skills = base.skill_folders(project / ".codex" / "skills") + base.skill_folders(project / ".agents" / "skills")
        updated = base.latest(*[base.file_stamp(f) for f in sessions]) or base.file_stamp(project)
        result.candidates.append(
            Candidate(
                id=project_path,
                source=ID,
                name=project.name or project_path,
                path=project_path,
                kind="project",
                updated_at=updated,
                counts={
                    "sessions": len(sessions),
                    "agents": 0,
                    "skills": len(skills),
                    "memories": memory_count,
                    "cron": 0,
                    "mcp": mcp_count,
                },
                note="from config.toml" if project_path in _config_projects(config) else "seen in sessions",
            )
        )
    base.stamp_candidates(result.candidates)
    return result


def _memory_files(root: Path) -> list[Path]:
    memories = root / "memories"
    if not base.is_dir(memories):
        return []
    try:
        return sorted(p for p in memories.rglob("*.md") if p.is_file())
    except OSError:
        return []


# --------------------------------------------------------------------------- #
# Manifest / load
# --------------------------------------------------------------------------- #


def manifest(candidate_id: str, options: Options | None = None, path: str = "") -> dict[str, Any] | None:
    bundle = load(candidate_id, options, path)
    return bundle.manifest() if bundle else None


def load(candidate_id: str, options: Options | None = None, path: str = "") -> Bundle | None:
    opts = options or Options()
    root = home(path)
    project_path = str(candidate_id or "").strip()
    if not project_path or not base.is_dir(project_path):
        return None
    project = Path(project_path)
    bundle = Bundle(source=ID, candidate_id=project_path, name=project.name or project_path, path=project_path)
    warnings = bundle.warnings
    config = _config(root, warnings)
    bundle.model = _model(config)

    # --- instructions: AGENTS.md (+ AGENTS.override.md), ~/.codex/AGENTS.md as global ---
    chunks: list[str] = []
    for relative in ("AGENTS.md", "AGENTS.override.md"):
        text = base.read_text(project / relative, warnings).strip()
        if text:
            chunks.append(f"<!-- {relative} -->\n{text}")
            bundle.instructions_from.append(relative)
            if not bundle.goal:
                bundle.goal = base.first_paragraph(text)
    global_text = base.read_text(root / "AGENTS.md", warnings).strip()
    if global_text:
        chunks.append(f"<!-- global instructions (~/.codex/AGENTS.md) -->\n{global_text}")
        bundle.instructions_from.append("~/.codex/AGENTS.md (global instructions)")
        if not bundle.goal:
            bundle.goal = base.first_paragraph(global_text)
    bundle.instructions = base.cap_text("\n\n".join(chunks), base.MAX_INSTRUCTIONS)

    # --- skills ---
    for relative in (".codex/skills", ".agents/skills"):
        for skill_dir in base.skill_folders(project / relative):
            bundle.skills.append(
                ImportedSkill(name=skill_dir.name, path=str(skill_dir), source_file=f"{relative}/{skill_dir.name}", slug_hint=skill_dir.name)
            )
    if opts.personal:
        for skill_dir in base.skill_folders(root / "skills"):
            bundle.skills.append(
                ImportedSkill(name=skill_dir.name, path=str(skill_dir), source_file=f"~/.codex/skills/{skill_dir.name}", slug_hint=skill_dir.name)
            )

    # --- memories: ~/.codex/memories/**/*.md ---
    for file in _memory_files(root):
        text = base.read_text(file, warnings)
        if not text.strip():
            continue
        label = f"~/.codex/memories/{file.relative_to(root / 'memories').as_posix()}"
        if file.name.upper() == "MEMORY.MD":
            bundle.memories += base.memories_from_markdown(text, source_file=label, pinned=True, fallback_key=file.stem)
        else:
            bundle.memories.append(
                ImportedMemory(key=file.stem[:120], content=base.cap_text(text.strip(), base.MAX_MEMORY_CHARS), source_file=label)
            )

    # --- sessions: rollouts whose session_meta.cwd is this project ---
    files = [f for f in _session_files(root) if str(_session_meta(f).get("cwd") or "").strip() == project_path]
    bundle.sessions_total = len(files)
    titles = _history_titles(root, warnings) if files else {}
    for file in files[: max(0, opts.sessions)]:
        session = _session_from_file(file, titles, warnings)
        if session is not None:
            bundle.sessions.append(session)

    bundle.mcp = _config_mcp(config)
    bundle.workspace = base.folder_stats(project)
    return bundle


def _session_from_file(file: Path, titles: dict[str, str], warnings: list[str]) -> ImportedSession | None:  # noqa: C901
    """One rollout -> messages; ``response_item`` first, ``event_msg`` as the fallback."""
    meta: dict[str, Any] = {}
    items: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    last_stamp: str | None = None
    for line in base.iter_jsonl(file, warnings):
        kind = str(line.get("type") or "")
        payload = line.get("payload")
        stamp = line.get("timestamp")
        if kind == "session_meta" and isinstance(payload, dict):
            meta = payload
            continue
        if not isinstance(payload, dict):
            continue  # older ``record_type`` shapes and anything else unknown
        if kind == "response_item":
            item_type = str(payload.get("type") or "")
            if item_type == "message":
                role = base.norm_role(payload.get("role"))
                if role not in ("user", "assistant"):
                    continue
                text = base.text_of_content(payload.get("content"))
                if not text or (role == "user" and text.lstrip().startswith(CONTEXT_PREFIXES)):
                    continue
                items.append(base.message(role, text, stamp))
            elif item_type == "function_call":
                name = str(payload.get("name") or "tool").strip()
                items.append(base.message("assistant", f"[tool: {name}]", stamp))
            # function_call_output, reasoning and the rest carry nothing for a transcript
            last_stamp = base.latest(last_stamp, base.stamp(stamp))
        elif kind == "event_msg":
            event_type = str(payload.get("type") or "")
            text = str(payload.get("message") or payload.get("text") or "").strip()
            if event_type == "user_message" and text:
                events.append(base.message("user", text, stamp))
            elif event_type == "agent_message" and text:
                events.append(base.message("assistant", text, stamp))
            last_stamp = base.latest(last_stamp, base.stamp(stamp))
    messages = base.merge_assistant_lines(items if items else events)
    if not messages:
        return None
    session_id = str(meta.get("id") or file.stem)
    title = base.first_user_line(messages) or titles.get(session_id, "")
    if not title:
        instructions = str(meta.get("instructions") or "").strip()
        title = base.short(instructions.split("\n", 1)[0], 80) if instructions else file.stem
    return ImportedSession(
        id=session_id,
        title=base.short(title, 120),
        updated_at=last_stamp or base.stamp(meta.get("timestamp")) or base.file_stamp(file),
        messages=base.trim_messages(messages),
        source_file=str(file),
        model=str(meta.get("model") or ""),
        cwd=str(meta.get("cwd") or ""),
    )
