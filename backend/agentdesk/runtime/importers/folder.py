"""Any folder (the user types a path) — v4.1 §33.1.

The candidate is that folder: its name becomes the project's, the first of
``AGENTS.md`` / ``CLAUDE.md`` / ``SOUL.md`` / ``README.md`` gives the goal and the lead's
instructions, ``skills/`` (plus the ``.claude``/``.codex``/``.agents`` skill folders),
``MEMORY.md`` + ``memory/*.md`` and ``.mcp.json`` are read the same way the tool
adapters read them. No sessions, no schedules.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import base
from .base import Bundle, Candidate, ImportedMemory, ImportedSkill, Options, ScanResult

ID = "folder"
NAME = "Any folder"
BLURB = "A project folder on this machine: its AGENTS.md/CLAUDE.md/README.md, skills, memory files and .mcp.json."

INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md", "SOUL.md", "README.md")
SKILL_ROOTS = ("skills", ".claude/skills", ".codex/skills", ".agents/skills")


def default_home() -> Path | None:
    return None


def home(override: str = "") -> Path | None:
    text = str(override or "").strip() or base.home_override(ID)
    return Path(text).expanduser() if text else None


def available(override: str = "") -> dict[str, Any]:
    root = home(override)
    if root is not None and base.is_dir(root):
        return {"found": True, "home": str(root), "note": f"Ready · {base.display_path(root)}", "candidates": 1}
    return {"found": False, "home": str(root) if root else None, "note": "Type the path of a folder to import."}


def _resolve(candidate_id: str) -> Path | None:
    text = str(candidate_id or "").strip()
    if not text:
        return None
    path = Path(text).expanduser()
    return path if base.is_dir(path) else None


def scan(path: str = "") -> ScanResult:
    root = home(path)
    result = ScanResult(source=ID, home=str(root) if root else None, found=False)
    if root is None:
        result.note = "Type the path of a folder to import."
        return result
    if not base.is_dir(root):
        result.note = f"{base.display_path(root)} is not a folder on this machine."
        return result
    result.found = True
    skills = [d for relative in SKILL_ROOTS for d in base.skill_folders(root / relative)]
    memories = base.list_files(root / "memory", "*.md") + ([root / "MEMORY.md"] if (root / "MEMORY.md").is_file() else [])
    mcp = base.mcp_from_mapping(ID, (base.read_json(root / ".mcp.json", result.warnings) or {}).get("mcpServers"))
    result.candidates.append(
        Candidate(
            id=str(root),
            source=ID,
            name=root.name or str(root),
            path=str(root),
            kind="project",
            updated_at=base.file_stamp(root),
            counts={"sessions": 0, "agents": 0, "skills": len(skills), "memories": len(memories), "cron": 0, "mcp": len(mcp)},
            note=next((f for f in INSTRUCTION_FILES if (root / f).is_file()), "no instructions file"),
        )
    )
    base.stamp_candidates(result.candidates)
    return result


def manifest(candidate_id: str, options: Options | None = None, path: str = "") -> dict[str, Any] | None:
    bundle = load(candidate_id, options, path)
    return bundle.manifest() if bundle else None


def load(candidate_id: str, options: Options | None = None, path: str = "") -> Bundle | None:
    root = _resolve(candidate_id) or _resolve(path)
    if root is None:
        return None
    bundle = Bundle(source=ID, candidate_id=str(root), name=root.name or str(root), path=str(root))
    warnings = bundle.warnings
    for file_name in INSTRUCTION_FILES:
        text = base.read_text(root / file_name, warnings).strip()
        if text:
            bundle.instructions = base.cap_text(f"<!-- {file_name} -->\n{text}", base.MAX_INSTRUCTIONS)
            bundle.instructions_from.append(file_name)
            bundle.goal = base.first_paragraph(text)
            break
    for relative in SKILL_ROOTS:
        for skill_dir in base.skill_folders(root / relative):
            bundle.skills.append(
                ImportedSkill(name=skill_dir.name, path=str(skill_dir), source_file=f"{relative}/{skill_dir.name}", slug_hint=skill_dir.name)
            )
    memory_text = base.read_text(root / "MEMORY.md", warnings)
    if memory_text.strip():
        bundle.memories += base.memories_from_markdown(memory_text, source_file="MEMORY.md", pinned=True, fallback_key="MEMORY")
    for file in base.list_files(root / "memory", "*.md"):
        text = base.read_text(file, warnings)
        if text.strip():
            bundle.memories.append(
                ImportedMemory(key=file.stem[:120], content=base.cap_text(text.strip(), base.MAX_MEMORY_CHARS), source_file=f"memory/{file.name}")
            )
    bundle.mcp = base.mcp_from_mapping(ID, (base.read_json(root / ".mcp.json", warnings) or {}).get("mcpServers"))
    bundle.workspace = base.folder_stats(root)
    return bundle
