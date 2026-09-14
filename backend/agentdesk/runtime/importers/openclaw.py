"""OpenClaw (``~/.openclaw``) — v4.1 §33.1.

A candidate is one OpenClaw agent: every entry of ``agents.entries[]`` / ``agents.list[]``
in ``openclaw.json`` (JSON5 — comments and trailing commas are stripped before parsing),
or the single default agent when that list is empty. Each agent has a workspace folder
(``SOUL.md``, ``IDENTITY.md``, ``AGENTS.md``, ``USER.md``, ``MEMORY.md``, ``memory/``,
``skills/``), a sessions folder (legacy JSONL + ``sessions.json``), an optional SQLite
store that is read **defensively**, and its share of ``cron/jobs.json``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import base
from .base import (
    Bundle,
    Candidate,
    ImportedCron,
    ImportedMemory,
    ImportedSession,
    ImportedSkill,
    Options,
    ScanResult,
)

ID = "openclaw"
NAME = "OpenClaw"
BLURB = "One project per OpenClaw agent: its SOUL/IDENTITY/AGENTS files, memory, skills, sessions and cron jobs."

CONFIG_FILE = "openclaw.json"
DEFAULT_AGENT_ID = "main"
#: The lead's system prompt is these, in this order (§33.1), capped.
PROMPT_FILES = ("SOUL.md", "IDENTITY.md", "AGENTS.md", "USER.md", "TOOLS.md", "HEARTBEAT.md")
SESSION_COLUMNS = ("session_id", "sessionId", "session_key", "sessionKey", "session", "conversation_id", "conversationId", "thread_id", "threadId", "parent_id", "parentId", "chat_id", "chatId", "run_id")
STAMP_COLUMNS = ("timestamp", "created_at", "createdAt", "ts", "time", "created", "updated_at")
JSON_COLUMNS = ("json", "payload", "data", "message", "body", "entry")


# --------------------------------------------------------------------------- #
# Home + config
# --------------------------------------------------------------------------- #


def default_home() -> Path:
    return Path.home() / ".openclaw"


def home(override: str = "") -> Path:
    return base.resolve_home(ID, default_home(), "OPENCLAW_HOME", override)


def _config(root: Path, warnings: list[str] | None) -> dict[str, Any]:
    payload = base.read_json(root / CONFIG_FILE, warnings)
    if payload is None and base.is_file(root / CONFIG_FILE):
        base.warn(warnings, f"{CONFIG_FILE} could not be parsed — using the default agent and workspace")
    return payload if isinstance(payload, dict) else {}


def _agent_entries(config: dict[str, Any]) -> list[dict[str, Any]]:
    agents = config.get("agents")
    if not isinstance(agents, dict):
        return []
    for key in ("entries", "list", "items"):
        entries = agents.get(key)
        if isinstance(entries, list):
            return [e for e in entries if isinstance(e, dict)]
        if isinstance(entries, dict):  # {id: {...}}
            return [{"id": k, **v} for k, v in entries.items() if isinstance(v, dict)]
    return []


def _defaults_workspace(root: Path, config: dict[str, Any]) -> Path:
    agents = config.get("agents") if isinstance(config.get("agents"), dict) else {}
    defaults = agents.get("defaults") if isinstance(agents.get("defaults"), dict) else {}
    raw = str(defaults.get("workspace") or "").strip()
    return Path(raw).expanduser() if raw else root / "workspace"


def _agent_id(entry: dict[str, Any]) -> str:
    return str(entry.get("id") or entry.get("agentId") or entry.get("name") or "").strip()


def _agent_model(entry: dict[str, Any]) -> str:
    model = entry.get("model")
    if isinstance(model, dict):
        model = model.get("primary") or model.get("default") or model.get("model") or model.get("id")
    return str(model or "").strip()


def _agents(root: Path, config: dict[str, Any]) -> list[dict[str, Any]]:
    """``[{id, name, workspace, model, entry}]`` — the default agent when the list is empty."""
    defaults = _defaults_workspace(root, config)
    entries = _agent_entries(config)
    if not entries:
        return [{"id": DEFAULT_AGENT_ID, "name": "", "workspace": defaults, "model": "", "entry": {}}]
    out: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        agent_id = _agent_id(entry) or f"agent-{index + 1}"
        identity = entry.get("identity") if isinstance(entry.get("identity"), dict) else {}
        name = str(entry.get("name") or identity.get("name") or "").strip()
        raw_workspace = str(entry.get("workspace") or "").strip()
        if raw_workspace:
            workspace = Path(raw_workspace).expanduser()
        elif index == 0 or agent_id == DEFAULT_AGENT_ID:
            workspace = defaults
        else:
            workspace = _guess_workspace(root, defaults, agent_id)
        out.append({"id": agent_id, "name": name, "workspace": workspace, "model": _agent_model(entry), "entry": entry})
    return out


def _guess_workspace(root: Path, defaults: Path, agent_id: str) -> Path:
    for candidate in (root / f"workspace-{agent_id}", defaults / agent_id, defaults.parent / f"{defaults.name}-{agent_id}"):
        if base.is_dir(candidate):
            return candidate
    return defaults / agent_id


def _bindings(config: dict[str, Any], agent_id: str) -> list[str]:
    channels: list[str] = []
    for binding in config.get("bindings") or []:
        if not isinstance(binding, dict) or str(binding.get("agentId") or "").strip() != agent_id:
            continue
        match = binding.get("match") if isinstance(binding.get("match"), dict) else {}
        channel = str(match.get("channel") or binding.get("channel") or "").strip()
        if channel and channel not in channels:
            channels.append(channel)
    return channels


def available(override: str = "") -> dict[str, Any]:
    root = home(override)
    if not base.is_dir(root):
        return {"found": False, "home": str(root), "note": f"Not found at {base.display_path(root)}"}
    agents = _agents(root, _config(root, None))
    count = len(agents)
    return {
        "found": True,
        "home": str(root),
        "note": f"{count} agent{'s' if count != 1 else ''} · {base.display_path(root)}",
        "candidates": count,
    }


# --------------------------------------------------------------------------- #
# Scan
# --------------------------------------------------------------------------- #


def scan(path: str = "") -> ScanResult:
    root = home(path)
    result = ScanResult(source=ID, home=str(root), found=False)
    if not base.is_dir(root):
        result.note = f"OpenClaw was not found at {base.display_path(root)}."
        return result
    result.found = True
    config = _config(root, result.warnings)
    jobs = _jobs(root, result.warnings)
    shared_skills = base.skill_folders(root / "skills")
    for index, agent in enumerate(_agents(root, config)):
        workspace: Path = agent["workspace"]
        sessions_dir = root / "agents" / agent["id"] / "sessions"
        session_files = base.list_files(sessions_dir, "*.jsonl")
        sqlite_path = _sqlite_path(root, agent["id"])
        memories = base.list_files(workspace / "memory", "*.md") + ([workspace / "MEMORY.md"] if (workspace / "MEMORY.md").is_file() else [])
        skills = base.skill_folders(workspace / "skills") + shared_skills
        cron = [job for job in jobs if _job_belongs(job, agent["id"], index == 0)]
        channels = _bindings(config, agent["id"])
        notes = []
        if channels:
            notes.append("channels: " + ", ".join(channels))
        if not base.is_dir(workspace):
            notes.append(f"workspace {base.display_path(workspace)} not found")
        if sqlite_path is not None:
            notes.append("sqlite session store")
        updated = base.latest(*[base.file_stamp(f) for f in session_files]) or base.file_stamp(workspace)
        result.candidates.append(
            Candidate(
                id=agent["id"],
                source=ID,
                name=_display_name(agent, workspace),
                path=str(workspace),
                kind="agent",
                updated_at=updated,
                counts={
                    "sessions": len(session_files) + (_sqlite_session_count(sqlite_path) if sqlite_path else 0),
                    "agents": 1,
                    "skills": len(skills),
                    "memories": len(memories),
                    "cron": len(cron),
                    "mcp": 0,
                },
                note=" · ".join(notes),
            )
        )
    base.stamp_candidates(result.candidates)
    return result


def _display_name(agent: dict[str, Any], workspace: Path) -> str:
    if agent.get("name"):
        return str(agent["name"])
    identity = base.read_text(workspace / "IDENTITY.md")
    meta, body = base.parse_frontmatter(identity)
    if meta.get("name"):
        return str(meta["name"]).strip()
    for heading, _body in base.sections(body):
        if heading:
            return base.short(heading, 60)
    return "OpenClaw" if agent["id"] == DEFAULT_AGENT_ID else f"OpenClaw · {agent['id']}"


def _sqlite_path(root: Path, agent_id: str) -> Path | None:
    folder = root / "agents" / agent_id / "agent"
    preferred = folder / "openclaw-agent.sqlite"
    if preferred.is_file():
        return preferred
    for file in base.list_files(folder, "*.sqlite") + base.list_files(folder, "*.db"):
        return file
    return None


def _sqlite_session_count(path: Path) -> int:
    table = _transcript_table(base.sqlite_tables(path, None))
    if table is None:
        return 0
    name, columns = table
    session_col = base.pick_column(columns, *SESSION_COLUMNS)
    if not session_col:
        return 0
    rows = base.sqlite_rows(path, f'SELECT COUNT(DISTINCT "{session_col}") AS n FROM "{name}"', (), None)
    return int((rows[0] or {}).get("n") or 0) if rows else 0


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
    warnings: list[str] = []
    config = _config(root, warnings)
    agents = _agents(root, config)
    agent = next((a for a in agents if a["id"] == str(candidate_id or "").strip()), None)
    if agent is None:
        return None
    is_default = agents[0] is agent
    workspace: Path = agent["workspace"]
    name = _display_name(agent, workspace)
    bundle = Bundle(
        source=ID,
        candidate_id=agent["id"],
        name=name,
        path=str(workspace),
        kind="agent",
        model=agent["model"],
        lead_name=name,
        warnings=warnings,
    )
    if not base.is_dir(workspace):
        base.warn(warnings, f"the workspace {base.display_path(workspace)} does not exist — no instructions, memory or skills")

    # --- prompt: SOUL + IDENTITY + AGENTS + USER (then TOOLS, HEARTBEAT), capped ---
    chunks: list[str] = []
    for file_name in PROMPT_FILES:
        text = base.read_text(workspace / file_name, warnings).strip()
        if text:
            chunks.append(f"<!-- {file_name} -->\n{text}")
            bundle.instructions_from.append(file_name)
    bundle.instructions = base.cap_text("\n\n".join(chunks), base.MAX_INSTRUCTIONS)
    for file_name in ("IDENTITY.md", "SOUL.md"):
        goal = base.first_paragraph(base.read_text(workspace / file_name))
        if goal:
            bundle.goal = goal
            break
    channels = _bindings(config, agent["id"])
    if channels:
        bundle.note = "channels: " + ", ".join(channels)

    # --- skills: <workspace>/skills/*/SKILL.md + ~/.openclaw/skills/* ---
    for skill_dir in base.skill_folders(workspace / "skills"):
        bundle.skills.append(ImportedSkill(name=skill_dir.name, path=str(skill_dir), source_file=f"skills/{skill_dir.name}", slug_hint=skill_dir.name))
    for skill_dir in base.skill_folders(root / "skills"):
        bundle.skills.append(
            ImportedSkill(name=skill_dir.name, path=str(skill_dir), source_file=f"~/.openclaw/skills/{skill_dir.name}", slug_hint=skill_dir.name)
        )

    # --- memory: MEMORY.md (one per ## section, pinned) + memory/*.md (one per file) ---
    memory_text = base.read_text(workspace / "MEMORY.md", warnings)
    if memory_text.strip():
        bundle.memories += base.memories_from_markdown(memory_text, source_file="MEMORY.md", pinned=True, fallback_key="MEMORY")
    for file in base.list_files(workspace / "memory", "*.md"):
        text = base.read_text(file, warnings)
        if text.strip():
            bundle.memories.append(
                ImportedMemory(key=file.stem[:120], content=base.cap_text(text.strip(), base.MAX_MEMORY_CHARS), source_file=f"memory/{file.name}")
            )

    # --- sessions: legacy JSONL (+ sessions.json) and the SQLite store ---
    sessions = _legacy_sessions(root / "agents" / agent["id"] / "sessions", warnings)
    sqlite_path = _sqlite_path(root, agent["id"])
    if sqlite_path is not None:
        sessions += _sqlite_sessions(sqlite_path, warnings)
    sessions.sort(key=lambda s: s.updated_at or "", reverse=True)
    bundle.sessions_total = len(sessions)
    bundle.sessions = sessions[: max(0, opts.sessions)]

    # --- cron: ~/.openclaw/cron/jobs.json for this agent ---
    for job in _jobs(root, warnings):
        if _job_belongs(job, agent["id"], is_default):
            bundle.cron.append(_cron_from_job(job))

    bundle.workspace = base.folder_stats(workspace) if base.is_dir(workspace) else {"path": str(workspace), "files": 0, "bytes": 0}
    return bundle


# --------------------------------------------------------------------------- #
# Sessions — legacy JSONL
# --------------------------------------------------------------------------- #


def _sessions_index(folder: Path, warnings: list[str]) -> dict[str, dict[str, Any]]:
    """``sessions.json`` as ``{sessionId: entry}`` whether it is a map or a list."""
    payload = base.read_json(folder / "sessions.json", warnings)
    entries: list[dict[str, Any]] = []
    if isinstance(payload, dict):
        if isinstance(payload.get("sessions"), (list, dict)):
            payload = payload["sessions"]
    if isinstance(payload, dict):
        for key, value in payload.items():
            if isinstance(value, dict):
                entries.append({"sessionId": value.get("sessionId") or key, **value})
    elif isinstance(payload, list):
        entries = [e for e in payload if isinstance(e, dict)]
    out: dict[str, dict[str, Any]] = {}
    for entry in entries:
        session_id = str(entry.get("sessionId") or entry.get("id") or "").strip()
        if session_id:
            out[session_id] = entry
    return out


def _legacy_sessions(folder: Path, warnings: list[str]) -> list[ImportedSession]:
    if not base.is_dir(folder):
        return []
    index = _sessions_index(folder, warnings)
    files: dict[str, Path] = {}
    for session_id, entry in index.items():
        raw = str(entry.get("sessionFile") or "").strip()
        file = Path(raw).expanduser() if raw else folder / f"{session_id}.jsonl"
        if not file.is_absolute():
            file = folder / file
        if file.is_file():
            files[session_id] = file
    for file in base.list_files(folder, "*.jsonl"):
        files.setdefault(file.stem, file)
    out: list[ImportedSession] = []
    for session_id, file in files.items():
        entry = index.get(session_id) or {}
        session = _session_from_jsonl(file, session_id, entry, warnings)
        if session is not None:
            out.append(session)
    return out


def _session_from_jsonl(file: Path, session_id: str, entry: dict[str, Any], warnings: list[str]) -> ImportedSession | None:
    messages: list[dict[str, Any]] = []
    last_stamp: str | None = None
    for line in base.iter_jsonl(file, warnings):
        kind = str(line.get("type") or "").lower()
        if kind in ("session", "header", "meta"):
            continue
        payload = line.get("message") if isinstance(line.get("message"), dict) else line
        if kind and kind not in ("message", "msg", "turn", "chat"):
            continue
        role = base.norm_role(payload.get("role"))
        if role not in ("user", "assistant"):
            continue
        content = payload.get("content")
        if role == "user" and base.only_tool_results(content):
            continue
        text = base.text_of_content(content if content is not None else payload.get("text"))
        if not text:
            continue
        ts = line.get("timestamp") or line.get("ts") or payload.get("timestamp")
        messages.append(base.message(role, text, ts))
        last_stamp = base.latest(last_stamp, base.stamp(ts))
    if not messages:
        return None
    messages = base.merge_assistant_lines(messages)
    title = str(entry.get("label") or entry.get("title") or "").strip() or base.first_user_line(messages) or session_id
    channel = str(entry.get("channel") or entry.get("origin") or "").strip()
    if channel:
        title = f"{title} ({channel})"
    return ImportedSession(
        id=session_id,
        title=base.short(title, 120),
        updated_at=base.stamp(entry.get("updatedAt")) or last_stamp or base.file_stamp(file),
        messages=base.trim_messages(messages),
        source_file=str(file),
    )


# --------------------------------------------------------------------------- #
# Sessions — the SQLite store (read defensively)
# --------------------------------------------------------------------------- #


def _transcript_table(tables: dict[str, list[str]]) -> tuple[str, list[str]] | None:
    """The table that holds ``role`` + ``content`` (or a JSON column) plus a session column."""
    scored: list[tuple[int, str, list[str]]] = []
    for name, columns in tables.items():
        lowered = {c.lower() for c in columns}
        session_col = base.pick_column(columns, *SESSION_COLUMNS)
        if not session_col:
            continue
        if "role" in lowered and "content" in lowered:
            scored.append((2, name, columns))
        elif base.pick_column(columns, *JSON_COLUMNS):
            scored.append((1, name, columns))
    if not scored:
        return None
    scored.sort(key=lambda item: (-item[0], item[1]))
    _score, name, columns = scored[0]
    return name, columns


def _sqlite_sessions(path: Path, warnings: list[str]) -> list[ImportedSession]:
    tables = base.sqlite_tables(path, warnings)
    if not tables:
        return []
    table = _transcript_table(tables)
    if table is None:
        base.warn(warnings, f"{base.display_path(path)}: no table with role/content (or json) and a session id column — skipped")
        return []
    name, columns = table
    session_col = base.pick_column(columns, *SESSION_COLUMNS)
    stamp_col = base.pick_column(columns, *STAMP_COLUMNS)
    order = f'"{stamp_col}", rowid' if stamp_col else "rowid"
    rows = base.sqlite_rows(path, f'SELECT rowid AS _rowid, * FROM "{name}" ORDER BY {order}', (), warnings)
    titles = _sqlite_titles(path, tables)
    grouped: dict[str, list[dict[str, Any]]] = {}
    stamps: dict[str, str | None] = {}
    lowered = {c.lower(): c for c in columns}
    for row in rows:
        session_id = str(row.get(session_col) or "").strip()
        if not session_id:
            continue
        role, content, ts = _row_message(row, lowered, stamp_col)
        if role not in ("user", "assistant") or not content:
            continue
        grouped.setdefault(session_id, []).append(base.message(role, content, ts))
        stamps[session_id] = base.latest(stamps.get(session_id), base.stamp(ts))
    out: list[ImportedSession] = []
    for session_id, raw_messages in grouped.items():
        messages = base.merge_assistant_lines(raw_messages)
        out.append(
            ImportedSession(
                id=session_id,
                title=base.short(titles.get(session_id) or base.first_user_line(messages) or session_id, 120),
                updated_at=stamps.get(session_id) or base.file_stamp(path),
                messages=base.trim_messages(messages),
                source_file=str(path),
            )
        )
    return out


def _row_message(row: dict[str, Any], lowered: dict[str, str], stamp_col: str) -> tuple[str | None, str, Any]:
    ts = row.get(stamp_col) if stamp_col else None
    if "role" in lowered and "content" in lowered:
        raw = row.get(lowered["content"])
        content = raw
        if isinstance(raw, str) and raw.lstrip().startswith(("[", "{")):
            try:
                content = json.loads(raw)
            except json.JSONDecodeError:
                content = raw
        return base.norm_role(row.get(lowered["role"])), base.text_of_content(content), ts
    json_col = base.pick_column(list(lowered.values()), *JSON_COLUMNS)
    raw = row.get(json_col) if json_col else None
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str):
        return None, "", ts
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None, "", ts
    if isinstance(payload, dict) and isinstance(payload.get("message"), dict):
        payload = payload["message"]
    if not isinstance(payload, dict):
        return None, "", ts
    return base.norm_role(payload.get("role")), base.text_of_content(payload.get("content")), ts or payload.get("timestamp")


def _sqlite_titles(path: Path, tables: dict[str, list[str]]) -> dict[str, str]:
    for name, columns in tables.items():
        if name.lower() not in ("sessions", "conversations", "threads", "chats"):
            continue
        id_col = base.pick_column(columns, "id", "session_id", "sessionId", "key")
        title_col = base.pick_column(columns, "title", "label", "name", "summary")
        if not id_col or not title_col:
            continue
        rows = base.sqlite_rows(path, f'SELECT "{id_col}" AS id, "{title_col}" AS title FROM "{name}"', (), None)
        return {str(r.get("id")): str(r.get("title") or "") for r in rows if r.get("id") is not None}
    return {}


# --------------------------------------------------------------------------- #
# Cron
# --------------------------------------------------------------------------- #


def _jobs(root: Path, warnings: list[str] | None) -> list[dict[str, Any]]:
    payload = base.read_json(root / "cron" / "jobs.json", warnings)
    if isinstance(payload, dict):
        payload = payload.get("jobs")
    return [job for job in (payload or []) if isinstance(job, dict)] if isinstance(payload, list) else []


def _job_agent(job: dict[str, Any]) -> str:
    return str(job.get("agentId") or job.get("agent_id") or job.get("agent") or "").strip()


def _job_belongs(job: dict[str, Any], agent_id: str, is_default: bool) -> bool:
    """A job names its agent; one that names none belongs to the default agent."""
    owner = _job_agent(job)
    return owner == agent_id or (not owner and is_default)


def _cron_from_job(job: dict[str, Any]) -> ImportedCron:
    payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
    prompt = str(payload.get("message") or payload.get("text") or payload.get("prompt") or job.get("message") or job.get("prompt") or "").strip()
    raw = job.get("schedule")
    expr, note = base.cron_from_schedule(raw)
    name = str(job.get("name") or job.get("id") or base.short(prompt, 40) or "OpenClaw job").strip()
    return ImportedCron(
        name=name,
        schedule=expr,
        prompt=prompt or name,
        enabled=base.truthy(job.get("enabled", True)),
        raw_schedule=base.schedule_text(raw),
        note=note,
    )
