"""Hermes (``~/.hermes`` / ``$HERMES_HOME``) — v4.1 §33.1.

A candidate is the main home (``main``) plus every ``profiles/<name>/`` folder, each
of which mirrors the layout: ``config.yaml`` (model, provider), ``SOUL.md``,
``memories/MEMORY.md`` + ``memories/USER.md``, ``skills/<name>/SKILL.md``,
``cron/jobs.json`` and the ``state.db`` SQLite store (``sessions`` + ``messages``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from . import base
from .base import Bundle, Candidate, ImportedCron, ImportedSession, ImportedSkill, Options, ScanResult

ID = "hermes"
NAME = "Hermes"
BLURB = "The main Hermes home and each profile: SOUL.md, memories, skills, cron jobs and the state.db sessions."

MAIN_ID = "main"
PROFILE_PREFIX = "profile:"


# --------------------------------------------------------------------------- #
# Home
# --------------------------------------------------------------------------- #


def default_home() -> Path:
    return Path.home() / ".hermes"


def home(override: str = "") -> Path:
    return base.resolve_home(ID, default_home(), "HERMES_HOME", override)


def _profiles(root: Path) -> list[Path]:
    return base.list_dirs(root / "profiles")


def _folder_for(root: Path, candidate_id: str) -> tuple[Path, str] | None:
    """``(folder, display name)`` for a candidate id, or ``None``."""
    ident = str(candidate_id or "").strip()
    if ident == MAIN_ID:
        return root, "Hermes"
    if ident.startswith(PROFILE_PREFIX):
        name = ident[len(PROFILE_PREFIX):].strip()
        folder = root / "profiles" / name
        if name and "/" not in name and ".." not in name and base.is_dir(folder):
            return folder, f"Hermes · {name}"
    return None


def available(override: str = "") -> dict[str, Any]:
    root = home(override)
    if not base.is_dir(root):
        return {"found": False, "home": str(root), "note": f"Not found at {base.display_path(root)}"}
    profiles = _profiles(root)
    count = 1 + len(profiles)
    note = f"main home · {base.display_path(root)}"
    if profiles:
        note = f"main home + {len(profiles)} profile{'s' if len(profiles) != 1 else ''} · {base.display_path(root)}"
    return {"found": True, "home": str(root), "note": note, "candidates": count}


# --------------------------------------------------------------------------- #
# config.yaml
# --------------------------------------------------------------------------- #


def _config(folder: Path, warnings: list[str] | None) -> dict[str, Any]:
    text = base.read_text(folder / "config.yaml", warnings) or base.read_text(folder / "config.yml", warnings)
    if not text.strip():
        return {}
    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        base.warn(warnings, f"could not parse {base.display_path(folder / 'config.yaml')}: {base.short(str(exc), 120)}")
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _model(config: dict[str, Any]) -> str:
    model = config.get("model")
    if isinstance(model, dict):
        model = model.get("default") or model.get("name") or model.get("id") or model.get("model")
    provider = str(config.get("provider") or config.get("model_provider") or "").strip()
    text = str(model or "").strip()
    return f"{provider}:{text}" if provider and text and ":" not in text else text


# --------------------------------------------------------------------------- #
# Scan
# --------------------------------------------------------------------------- #


def scan(path: str = "") -> ScanResult:
    root = home(path)
    result = ScanResult(source=ID, home=str(root), found=False)
    if not base.is_dir(root):
        result.note = f"Hermes was not found at {base.display_path(root)}."
        return result
    result.found = True
    result.candidates.append(_candidate(root, MAIN_ID, "Hermes", result.warnings))
    for profile in _profiles(root):
        result.candidates.append(_candidate(profile, f"{PROFILE_PREFIX}{profile.name}", f"Hermes · {profile.name}", result.warnings))
    base.stamp_candidates(result.candidates)
    return result


def _candidate(folder: Path, ident: str, name: str, warnings: list[str]) -> Candidate:
    db_path = folder / "state.db"
    sessions = _session_count(db_path, warnings)
    memories = [p for p in (folder / "memories" / "MEMORY.md", folder / "memories" / "USER.md") if p.is_file()]
    jobs = _jobs(folder, warnings)
    stamps = [base.file_stamp(db_path), base.file_stamp(folder / "SOUL.md"), base.file_stamp(folder / "memories" / "MEMORY.md")]
    notes = []
    if not (folder / "SOUL.md").is_file():
        notes.append("no SOUL.md")
    if base.is_file(db_path) and sessions is None:
        notes.append("state.db has no sessions table")
    return Candidate(
        id=ident,
        source=ID,
        name=name,
        path=str(folder),
        kind="profile",
        updated_at=base.latest(*stamps) or base.file_stamp(folder),
        counts={
            "sessions": int(sessions or 0),
            "agents": 1,
            "skills": len(base.skill_folders(folder / "skills")),
            "memories": len(memories),
            "cron": len(jobs),
            "mcp": 0,
        },
        note=" · ".join(notes),
    )


def _session_count(db_path: Path, warnings: list[str] | None) -> int | None:
    if not base.is_file(db_path):
        return 0
    tables = base.sqlite_tables(db_path, warnings)
    if "sessions" in tables:
        rows = base.sqlite_rows(db_path, "SELECT COUNT(*) AS n FROM sessions", (), warnings)
        return int((rows[0] or {}).get("n") or 0) if rows else 0
    if "messages" in tables and base.pick_column(tables["messages"], "session_id"):
        rows = base.sqlite_rows(db_path, "SELECT COUNT(DISTINCT session_id) AS n FROM messages", (), warnings)
        return int((rows[0] or {}).get("n") or 0) if rows else 0
    return None


# --------------------------------------------------------------------------- #
# Manifest / load
# --------------------------------------------------------------------------- #


def manifest(candidate_id: str, options: Options | None = None, path: str = "") -> dict[str, Any] | None:
    bundle = load(candidate_id, options, path)
    return bundle.manifest() if bundle else None


def load(candidate_id: str, options: Options | None = None, path: str = "") -> Bundle | None:
    opts = options or Options()
    root = home(path)
    if not base.is_dir(root):
        return None
    resolved = _folder_for(root, candidate_id)
    if resolved is None:
        return None
    folder, name = resolved
    bundle = Bundle(source=ID, candidate_id=str(candidate_id), name=name, path=str(folder), kind="profile", lead_name=name)
    warnings = bundle.warnings
    config = _config(folder, warnings)
    bundle.model = _model(config)

    # --- prompt: SOUL.md (+ memories/USER.md) ---
    chunks: list[str] = []
    soul = base.read_text(folder / "SOUL.md", warnings).strip()
    if soul:
        chunks.append(f"<!-- SOUL.md -->\n{soul}")
        bundle.instructions_from.append("SOUL.md")
        bundle.goal = base.first_paragraph(soul)
    user = base.read_text(folder / "memories" / "USER.md", warnings).strip()
    if user:
        chunks.append(f"<!-- memories/USER.md -->\n{user}")
        bundle.instructions_from.append("memories/USER.md")
    bundle.instructions = base.cap_text("\n\n".join(chunks), base.MAX_INSTRUCTIONS)

    # --- skills ---
    for skill_dir in base.skill_folders(folder / "skills"):
        bundle.skills.append(ImportedSkill(name=skill_dir.name, path=str(skill_dir), source_file=f"skills/{skill_dir.name}", slug_hint=skill_dir.name))

    # --- memory: memories/MEMORY.md per section (pinned) ---
    memory_text = base.read_text(folder / "memories" / "MEMORY.md", warnings)
    if memory_text.strip():
        bundle.memories += base.memories_from_markdown(memory_text, source_file="memories/MEMORY.md", pinned=True, fallback_key="MEMORY")

    # --- sessions: state.db ---
    sessions = _sessions(folder / "state.db", warnings)
    sessions.sort(key=lambda s: s.updated_at or "", reverse=True)
    bundle.sessions_total = len(sessions)
    bundle.sessions = sessions[: max(0, opts.sessions)]

    # --- cron/jobs.json ---
    for job in _jobs(folder, warnings):
        bundle.cron.append(_cron_from_job(job))

    bundle.workspace = base.folder_stats(folder)
    return bundle


# --------------------------------------------------------------------------- #
# state.db
# --------------------------------------------------------------------------- #

SESSION_COLUMNS = ("id", "source", "title", "started_at", "ended_at", "cwd", "model", "message_count")
MESSAGE_COLUMNS = ("session_id", "role", "content", "timestamp", "tool_calls", "tool_name")


def _sessions(db_path: Path, warnings: list[str]) -> list[ImportedSession]:  # noqa: C901
    if not base.is_file(db_path):
        return []
    tables = base.sqlite_tables(db_path, warnings)
    if not tables:
        return []
    if "messages" not in tables:
        base.warn(warnings, f"{base.display_path(db_path)}: no messages table — sessions skipped")
        return []
    message_cols = [c for c in MESSAGE_COLUMNS if base.pick_column(tables["messages"], c)]
    if "session_id" not in message_cols or "role" not in message_cols or "content" not in message_cols:
        base.warn(warnings, f"{base.display_path(db_path)}: the messages table lacks session_id/role/content — skipped")
        return []
    order = "timestamp, rowid" if "timestamp" in message_cols else "rowid"
    rows = base.sqlite_rows(db_path, f"SELECT {', '.join(message_cols)} FROM messages ORDER BY {order}", (), warnings)
    grouped: dict[str, list[dict[str, Any]]] = {}
    stamps: dict[str, str | None] = {}
    for row in rows:
        session_id = str(row.get("session_id") or "").strip()
        if not session_id:
            continue
        role = base.norm_role(row.get("role"))
        raw_role = str(row.get("role") or "").lower()
        content = row.get("content")
        text = base.text_of_content(_maybe_json(content))
        tool_name = str(row.get("tool_name") or "").strip()
        ts = row.get("timestamp")
        turns = grouped.setdefault(session_id, [])
        if raw_role == "tool" or (role is None and tool_name):
            # A tool row becomes a `[tool: name]` line on the assistant turn (unless that
            # turn already listed the call in its `tool_calls`).
            line = f"[tool: {tool_name or 'tool'}]"
            if turns and turns[-1]["role"] == "assistant" and line in turns[-1]["content"]:
                continue
            turns.append(base.message("assistant", line, ts))
            stamps[session_id] = base.latest(stamps.get(session_id), base.stamp(ts))
            continue
        if role not in ("user", "assistant"):
            continue
        lines = [text] if text else []
        lines += [f"[tool: {name}]" for name in _tool_calls(row.get("tool_calls"))]
        text = "\n".join(lines)
        if not text:
            continue
        turns.append(base.message(role, text, ts))
        stamps[session_id] = base.latest(stamps.get(session_id), base.stamp(ts))
    info = _session_info(db_path, tables)
    out: list[ImportedSession] = []
    for session_id, raw_messages in grouped.items():
        if not raw_messages:
            continue
        messages = base.merge_assistant_lines(raw_messages)
        meta = info.get(session_id) or {}
        title = str(meta.get("title") or "").strip() or base.first_user_line(messages) or session_id
        source = str(meta.get("source") or "").strip()
        if source:
            title = f"{title} ({source})"
        out.append(
            ImportedSession(
                id=session_id,
                title=base.short(title, 120),
                updated_at=base.stamp(meta.get("ended_at")) or stamps.get(session_id) or base.stamp(meta.get("started_at")) or base.file_stamp(db_path),
                messages=base.trim_messages(messages),
                source_file=str(db_path),
                model=str(meta.get("model") or ""),
                cwd=str(meta.get("cwd") or ""),
            )
        )
    return out


def _maybe_json(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str) and value.lstrip().startswith(("[", "{")):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _tool_calls(value: Any) -> list[str]:
    parsed = _maybe_json(value)
    names: list[str] = []
    if isinstance(parsed, list):
        for call in parsed:
            if isinstance(call, dict):
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                name = call.get("name") or function.get("name")
                if name:
                    names.append(str(name))
            elif isinstance(call, str) and call.strip():
                names.append(call.strip())
    elif isinstance(parsed, dict) and parsed.get("name"):
        names.append(str(parsed["name"]))
    return names


def _session_info(db_path: Path, tables: dict[str, list[str]]) -> dict[str, dict[str, Any]]:
    if "sessions" not in tables:
        return {}
    columns = [c for c in SESSION_COLUMNS if base.pick_column(tables["sessions"], c)]
    if "id" not in columns:
        return {}
    rows = base.sqlite_rows(db_path, f"SELECT {', '.join(columns)} FROM sessions", (), None)
    return {str(row.get("id")): row for row in rows if row.get("id") is not None}


# --------------------------------------------------------------------------- #
# cron/jobs.json
# --------------------------------------------------------------------------- #


def _jobs(folder: Path, warnings: list[str] | None) -> list[dict[str, Any]]:
    payload = base.read_json(folder / "cron" / "jobs.json", warnings)
    if isinstance(payload, dict):
        payload = payload.get("jobs")
    return [job for job in (payload or []) if isinstance(job, dict)] if isinstance(payload, list) else []


def _cron_from_job(job: dict[str, Any]) -> ImportedCron:
    prompt = str(job.get("prompt") or job.get("message") or job.get("instructions") or "").strip()
    raw = job.get("schedule")
    expr, note = base.cron_from_schedule(raw)
    name = str(job.get("name") or job.get("id") or base.short(prompt, 40) or "Hermes job").strip()
    return ImportedCron(
        name=name,
        schedule=expr,
        prompt=prompt or name,
        enabled=base.truthy(job.get("enabled", True)),
        raw_schedule=base.schedule_text(raw),
        note=note,
    )
