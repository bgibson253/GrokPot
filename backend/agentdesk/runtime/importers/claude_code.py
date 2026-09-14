"""Claude Code (``~/.claude`` + ``~/.claude.json``) — v4.1 §33.1.

A candidate is a project directory: every key of ``~/.claude.json``'s ``projects`` map
plus every ``~/.claude/projects/<encoded>/`` folder that decodes to an existing
directory. The encoded name replaces every ``/`` and ``.`` (in practice every
non-alphanumeric character) with ``-``, so decoding is ambiguous: the known keys are
encoded and matched first, leftovers are tried as ``-`` → ``/``.

Only ``projects`` (its keys and each project's ``mcpServers``) is read out of
``~/.claude.json``; ``oauthAccount`` and every other field are never touched.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import base
from .base import (
    Bundle,
    Candidate,
    ImportedAgent,
    ImportedMemory,
    ImportedSession,
    ImportedSkill,
    Options,
    ScanResult,
)

ID = "claude_code"
NAME = "Claude Code"
BLURB = "Projects with their CLAUDE.md, subagents, skills, commands, memory, sessions and MCP servers."

CONFIG_FILE = ".claude.json"
INSTRUCTION_FILES = ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md")
#: Session line types that carry conversation; everything else is skipped (§33.1).
CONVERSATION_TYPES = frozenset({"user", "assistant"})
TITLE_KEYS = ("customTitle", "custom_title", "ai-title", "aiTitle", "ai_title")

_ENCODE_RE = re.compile(r"[^A-Za-z0-9]")
_SPEC_ENCODE_RE = re.compile(r"[/.]")


# --------------------------------------------------------------------------- #
# Home
# --------------------------------------------------------------------------- #


def default_home() -> Path:
    return Path.home() / ".claude"


def home(override: str = "") -> Path:
    return base.resolve_home(ID, default_home(), "CLAUDE_CONFIG_DIR", override)


def config_path(root: Path) -> Path:
    """``~/.claude.json`` sits next to ``~/.claude``; a custom config dir keeps it inside."""
    inside = root / CONFIG_FILE
    if inside.is_file():
        return inside
    return root.parent / CONFIG_FILE


def available(override: str = "") -> dict[str, Any]:
    root = home(override)
    found = base.is_dir(root) or base.is_file(config_path(root))
    if not found:
        return {"found": False, "home": str(root), "note": f"Not found at {base.display_path(root)}"}
    # The same set `scan()` ends up with (known keys + decodable session folders), so
    # the card's count never disagrees with the list behind it.
    count = len(_candidate_paths(root, None))
    return {
        "found": True,
        "home": str(root),
        "note": f"{count} project{'s' if count != 1 else ''} · {base.display_path(root)}",
        "candidates": count,
    }


# --------------------------------------------------------------------------- #
# Encoding of project folders
# --------------------------------------------------------------------------- #


def encode_path(path: str) -> str:
    """``/Users/example/code/my.app`` -> ``-Users-example-code-my-app`` (every non-alphanumeric)."""
    return _ENCODE_RE.sub("-", str(path))


def encode_path_spec(path: str) -> str:
    """The §33.1 wording: only ``/`` and ``.`` become ``-``."""
    return _SPEC_ENCODE_RE.sub("-", str(path))


def decode_folder(name: str, known: dict[str, str]) -> str:
    """The project path an encoded folder name stands for, or ``""``.

    Known keys of ``~/.claude.json`` win. A leftover is tried as ``-`` → ``/`` first and,
    when that is not a directory, walked against the real filesystem one segment at a
    time (``-Users-example-my-app`` may be ``/Users/example/my-app`` or ``/Users/example/my.app`` —
    only the one that exists is right). Nothing that does not exist is ever returned.
    """
    if name in known:
        return known[name]
    if not name.startswith("-"):
        return ""
    guess = "/" + name[1:].replace("-", "/")
    if base.is_dir(guess):
        return guess
    return _walk_decode(Path("/"), name[1:])


def _walk_decode(current: Path, rest: str, depth: int = 0) -> str:
    if not rest:
        return str(current)
    if depth > 48:
        return ""
    try:
        entries = [entry for entry in current.iterdir() if entry.is_dir()]
    except OSError:
        return ""
    matches: list[tuple[Path, str]] = []
    for entry in entries:
        encoded = encode_path(entry.name)
        if rest == encoded:
            matches.append((entry, ""))
        elif rest.startswith(encoded + "-"):
            matches.append((entry, rest[len(encoded) + 1 :]))
    for entry, remainder in sorted(matches, key=lambda item: -len(item[0].name)):
        found = _walk_decode(entry, remainder, depth + 1)
        if found:
            return found
    return ""


def _known_projects(root: Path, warnings: list[str] | None) -> dict[str, dict[str, Any]]:
    """``{path: {mcpServers}}`` from ``~/.claude.json`` — only the fields we need."""
    payload = base.read_json(config_path(root), warnings)
    if not isinstance(payload, dict):
        return {}
    projects = payload.get("projects")
    if not isinstance(projects, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, value in projects.items():
        path = str(key or "").strip()
        if not path:
            continue
        servers = value.get("mcpServers") if isinstance(value, dict) else None
        out[path] = {"mcpServers": servers if isinstance(servers, dict) else {}}
    return out


def _session_folder(root: Path, project_path: str) -> Path | None:
    """The ``~/.claude/projects/<encoded>/`` folder of a project, if any."""
    projects = root / "projects"
    for encoded in (encode_path(project_path), encode_path_spec(project_path)):
        folder = projects / encoded
        if folder.is_dir():
            return folder
    return None


# --------------------------------------------------------------------------- #
# Scan
# --------------------------------------------------------------------------- #


def scan(path: str = "") -> ScanResult:
    root = home(path)
    result = ScanResult(source=ID, home=str(root), found=False)
    if not (base.is_dir(root) or base.is_file(config_path(root))):
        result.note = f"Claude Code was not found at {base.display_path(root)}."
        return result
    result.found = True
    known = _known_projects(root, result.warnings)
    paths = _candidate_paths(root, result.warnings, known)
    for project_path in sorted(paths):
        folder = paths[project_path] or _session_folder(root, project_path)
        result.candidates.append(_candidate(root, project_path, folder, known.get(project_path) or {}))
    base.stamp_candidates(result.candidates)
    return result


def _candidate_paths(
    root: Path, warnings: list[str] | None, known: dict[str, dict[str, Any]] | None = None
) -> dict[str, Path | None]:
    """``{project path: session folder|None}`` — the keys of ``~/.claude.json`` plus every
    ``projects/<encoded>`` folder that decodes to a real directory."""
    if known is None:
        known = _known_projects(root, warnings)
    encoded_to_path: dict[str, str] = {}
    for project_path in known:
        encoded_to_path[encode_path(project_path)] = project_path
        encoded_to_path[encode_path_spec(project_path)] = project_path
    paths: dict[str, Path | None] = {p: None for p in known}
    for folder in base.list_dirs(root / "projects"):
        decoded = decode_folder(folder.name, encoded_to_path)
        if not decoded:
            if warnings is not None:
                base.warn(warnings, f"could not decode {base.display_path(folder)} to a project folder — skipped")
            continue
        paths[decoded] = folder
    return paths


def _candidate(root: Path, project_path: str, folder: Path | None, known: dict[str, Any]) -> Candidate:
    project = Path(project_path)
    exists = base.is_dir(project)
    sessions = base.list_files(folder, "*.jsonl") if folder else []
    memories = base.list_files(folder / "memory", "*.md") if folder else []
    memories += [p for p in base.list_dirs(project / ".claude" / "agent-memory") if (p / "MEMORY.md").is_file()]
    agents = base.list_files(project / ".claude" / "agents", "*.md")
    skills = base.skill_folders(project / ".claude" / "skills") + base.list_files(project / ".claude" / "commands", "*.md")
    mcp = base.mcp_from_mapping(ID, (base.read_json(project / ".mcp.json") or {}).get("mcpServers"))
    mcp += base.mcp_from_mapping(ID, known.get("mcpServers"))
    stamps = [base.file_stamp(p) for p in sessions]
    updated = base.latest(*stamps) or base.file_stamp(folder) or (base.file_stamp(project) if exists else None)
    note = "" if exists else "folder not found — sessions and memory only"
    return Candidate(
        id=project_path,
        source=ID,
        name=project.name or project_path,
        path=project_path,
        kind="project",
        updated_at=updated,
        counts={
            "sessions": len(sessions),
            "agents": len(agents),
            "skills": len(skills),
            "memories": len(memories),
            "cron": 0,
            "mcp": len(mcp),
        },
        note=note,
    )


# --------------------------------------------------------------------------- #
# Manifest / load
# --------------------------------------------------------------------------- #


def manifest(candidate_id: str, options: Options | None = None, path: str = "") -> dict[str, Any] | None:
    bundle = load(candidate_id, options, path)
    return bundle.manifest() if bundle else None


def load(candidate_id: str, options: Options | None = None, path: str = "") -> Bundle | None:  # noqa: C901
    """Everything importable for one project directory; ``None`` for an unknown candidate."""
    opts = options or Options()
    root = home(path)
    project_path = str(candidate_id or "").strip()
    if not project_path:
        return None
    known = _known_projects(root, None)
    folder = _session_folder(root, project_path)
    if project_path not in known and folder is None and not base.is_dir(project_path):
        return None
    project = Path(project_path)
    bundle = Bundle(source=ID, candidate_id=project_path, name=project.name or project_path, path=project_path)
    warnings = bundle.warnings
    exists = base.is_dir(project)
    if not exists:
        base.warn(warnings, f"the project folder {project_path} no longer exists — nothing to link or copy")

    # --- instructions: CLAUDE.md, .claude/CLAUDE.md, CLAUDE.local.md (appended, capped) ---
    chunks: list[str] = []
    for relative in INSTRUCTION_FILES:
        text = base.read_text(project / relative, warnings).strip()
        if text:
            chunks.append(f"<!-- {relative} -->\n{text}")
            bundle.instructions_from.append(relative)
            if not bundle.goal:
                bundle.goal = base.first_paragraph(text)
    bundle.instructions = base.cap_text("\n\n".join(chunks), base.MAX_INSTRUCTIONS)

    # --- subagents: .claude/agents/*.md (+ ~/.claude/agents/*.md when personal) ---
    agent_files = [(p, str(p.relative_to(project))) for p in base.list_files(project / ".claude" / "agents", "*.md")]
    if opts.personal:
        agent_files += [(p, f"~/.claude/agents/{p.name}") for p in base.list_files(root / "agents", "*.md")]
    for file, label in agent_files:
        agent = _agent_from_file(file, label, warnings)
        if agent is not None:
            bundle.agents.append(agent)

    # --- skills: .claude/skills/*/SKILL.md, .claude/commands/*.md, ~/.claude/skills (personal) ---
    for skill_dir in base.skill_folders(project / ".claude" / "skills"):
        bundle.skills.append(
            ImportedSkill(name=skill_dir.name, path=str(skill_dir), source_file=f".claude/skills/{skill_dir.name}", slug_hint=skill_dir.name)
        )
    for command in base.list_files(project / ".claude" / "commands", "*.md"):
        bundle.skills.append(
            ImportedSkill(name=command.stem, path=str(command), source_file=f".claude/commands/{command.name}", slug_hint=command.stem)
        )
    if opts.personal:
        for skill_dir in base.skill_folders(root / "skills"):
            bundle.skills.append(
                ImportedSkill(name=skill_dir.name, path=str(skill_dir), source_file=f"~/.claude/skills/{skill_dir.name}", slug_hint=skill_dir.name)
            )

    # --- memory: <encoded>/memory/MEMORY.md + topic files, .claude/agent-memory/<agent>/MEMORY.md ---
    if folder is not None:
        memory_dir = folder / "memory"
        for file in base.list_files(memory_dir, "*.md"):
            text = base.read_text(file, warnings)
            if not text.strip():
                continue
            label = f"{base.display_path(folder)}/memory/{file.name}"
            if file.name.upper() == "MEMORY.MD":
                bundle.memories += base.memories_from_markdown(text, source_file=label, pinned=True, fallback_key="MEMORY")
            else:
                bundle.memories.append(
                    ImportedMemory(key=file.stem[:120], content=base.cap_text(text.strip(), base.MAX_MEMORY_CHARS), pinned=False, source_file=label)
                )
    for agent_dir in base.list_dirs(project / ".claude" / "agent-memory"):
        text = base.read_text(agent_dir / "MEMORY.md", warnings)
        if text.strip():
            bundle.memories += base.memories_from_markdown(
                text, source_file=f".claude/agent-memory/{agent_dir.name}/MEMORY.md", key_prefix=agent_dir.name, pinned=True, fallback_key="MEMORY"
            )

    # --- sessions: <encoded>/*.jsonl, newest first ---
    files = base.newest_first(base.list_files(folder, "*.jsonl")) if folder is not None else []
    bundle.sessions_total = len(files)
    for file in files[: max(0, opts.sessions)]:
        session = _session_from_file(file, warnings)
        if session is not None:
            bundle.sessions.append(session)

    # --- MCP: .mcp.json + ~/.claude.json projects[path].mcpServers ---
    bundle.mcp = base.mcp_from_mapping(ID, (base.read_json(project / ".mcp.json", warnings) or {}).get("mcpServers"))
    seen = {m.id for m in bundle.mcp}
    for server in base.mcp_from_mapping(ID, (known.get(project_path) or {}).get("mcpServers")):
        if server.id not in seen:
            bundle.mcp.append(server)
            seen.add(server.id)

    bundle.workspace = base.folder_stats(project) if exists else {"path": project_path, "files": 0, "bytes": 0}
    return bundle


def _agent_from_file(file: Path, label: str, warnings: list[str]) -> ImportedAgent | None:
    text = base.read_text(file, warnings)
    if not text.strip():
        return None
    meta, body = base.parse_frontmatter(text)
    name = str(meta.get("name") or file.stem).strip() or file.stem
    tools = base.as_list(meta.get("tools"))
    model = str(meta.get("model") or "").strip()
    prompt = base.cap_text(body, base.MAX_PROMPT)
    if tools:
        prompt = f"{prompt}\n\nIn Claude Code this subagent had these tools: {', '.join(tools)}.".strip()
    skills = base.as_list(meta.get("skills"))
    return ImportedAgent(
        name=name,
        role=base.short(str(meta.get("description") or ""), 300) or "Imported subagent",
        tier=base.tier_for_model(model),
        prompt=prompt,
        source_file=label,
        tools=tools,
        model=model,
        skills=skills,
    )


def _session_from_file(file: Path, warnings: list[str]) -> ImportedSession | None:
    """One Claude Code session JSONL -> messages, title and last timestamp (§33.1)."""
    messages: list[dict[str, Any]] = []
    summary = ""
    custom = ""
    last_stamp: str | None = None
    model = ""
    cwd = ""
    for line in base.iter_jsonl(file, warnings):
        for key in TITLE_KEYS:
            if line.get(key):
                custom = custom or str(line[key]).strip()
        kind = str(line.get("type") or "")
        if kind == "summary":
            summary = summary or str(line.get("summary") or "").strip()
            continue
        if kind not in CONVERSATION_TYPES:
            continue
        if line.get("isSidechain") or line.get("isMeta"):
            continue
        payload = line.get("message")
        if not isinstance(payload, dict):
            continue
        role = base.norm_role(payload.get("role") or kind)
        if role not in ("user", "assistant"):
            continue
        content = payload.get("content")
        if role == "user" and base.only_tool_results(content):
            continue
        text = base.text_of_content(content)
        if not text:
            continue
        cwd = cwd or str(line.get("cwd") or "")
        model = model or str(payload.get("model") or "")
        messages.append(base.message(role, text, line.get("timestamp")))
        last_stamp = base.latest(last_stamp, base.stamp(line.get("timestamp")))
    if not messages:
        return None
    messages = base.merge_assistant_lines(messages)
    title = custom or summary or base.first_user_line(messages) or file.stem
    return ImportedSession(
        id=file.stem,
        title=base.short(title, 120),
        updated_at=last_stamp or base.file_stamp(file),
        messages=base.trim_messages(messages),
        source_file=str(file),
        model=model,
        cwd=cwd,
    )
