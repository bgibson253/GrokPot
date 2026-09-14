"""Skills: instruction packs on disk, mirrored in the database.

A skill is a folder under :func:`skills_root` containing ``SKILL.md`` (YAML
front-matter ``name`` / ``description`` / optional ``tags`` and ``version``, then a
markdown body of instructions) plus any supporting files (``scripts/``,
``references/``, templates). The folder is the source of truth: :func:`scan` walks
it and upserts the ``skills`` table, so people can drop a folder in and press
Rescan.

Everything here is synchronous filesystem/HTTP work. Async callers wrap it with
``asyncio.to_thread`` (see :mod:`agentdesk.routers.skills`).
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlparse

import httpx
from sqlalchemy.orm import Session

from .. import config, db, store
from ..events import bus
from . import toolkit

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .tools import ToolContext

log = logging.getLogger("agentdesk.skills")

SKILL_FILE = "SKILL.md"
MAX_FILES = 50
MAX_IMPORT_BYTES = 2 * 1024 * 1024  # 2 MB across an imported skill
MAX_FILE_BYTES = 200 * 1024  # a single file served by the API
MAX_LISTED_FILES = 200
HTTP_TIMEOUT = 15.0
GITHUB_API = "https://api.github.com"

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_FRONT_MATTER_RE = re.compile(r"\A\ufeff?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_HEADING_RE = re.compile(r"^\s*(#|>|-|\*|\d+\.)")


class SkillError(ValueError):
    """A skill could not be created, found or read."""


class SkillPathError(SkillError):
    """A path would leave the skills folder (or is not a usable slug) — always refused."""


# --------------------------------------------------------------------------- #
# Slugs and paths
# --------------------------------------------------------------------------- #


def slugify(value: str) -> str:
    """``"Web Research!" -> "web-research"``. Raises when nothing usable is left."""
    lowered = re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower())
    slug = re.sub(r"-{2,}", "-", lowered).strip("-")[:60].strip("-")
    if not slug or not _SLUG_RE.match(slug):
        raise SkillPathError(f"'{value}' does not contain any letters or digits to make a slug from.")
    return slug


def valid_slug(value: str) -> str:
    """Accept an already-formed slug; reject anything that could escape the root."""
    slug = str(value or "").strip().lower()
    if not _SLUG_RE.match(slug):
        raise SkillPathError(f"'{value}' is not a valid skill slug (use lowercase letters, digits and '-').")
    return slug


def skills_root() -> Path:
    return config.get_settings().resolved_skills_root().resolve()


def _inside(root: Path, candidate: Path) -> bool:
    return candidate == root or root in candidate.parents


def skill_dir(slug: str) -> Path:
    """The folder for ``slug``, guaranteed to sit directly under the skills root."""
    root = skills_root()
    directory = (root / valid_slug(slug)).resolve()
    if not _inside(root, directory):  # pragma: no cover - valid_slug already blocks this
        raise SkillPathError(f"skill path '{slug}' escapes the skills folder.")
    return directory


def resolve_skill_dir(record: dict[str, Any]) -> Path:
    """The folder of a stored skill: its ``path`` when it is still under the root."""
    root = skills_root()
    raw = str(record.get("path") or "")
    if raw:
        candidate = Path(raw).expanduser().resolve()
        if _inside(root, candidate):
            return candidate
    return skill_dir(str(record.get("slug") or ""))


def skill_file_path(record: dict[str, Any], relative: str) -> Path:
    """Resolve ``relative`` inside a skill's folder, refusing to leave it."""
    directory = resolve_skill_dir(record)
    cleaned = str(relative or "").strip().lstrip("/\\")
    if not cleaned:
        raise SkillPathError("no file path given.")
    candidate = (directory / cleaned).resolve()
    if candidate == directory or not _inside(directory, candidate):
        raise SkillPathError(f"'{relative}' is outside the skill folder.")
    return candidate


def list_skill_files(record: dict[str, Any], limit: int = MAX_LISTED_FILES) -> list[str]:
    """Relative paths of every file in the skill folder (capped, sorted)."""
    directory = resolve_skill_dir(record)
    if not directory.is_dir():
        return []
    out: list[str] = []
    for path in sorted(directory.rglob("*")):
        if len(out) >= max(1, limit):
            break
        if path.is_file() and not path.is_symlink():
            out.append(path.relative_to(directory).as_posix())
    return out


def read_skill_file(record: dict[str, Any], relative: str, max_bytes: int = MAX_FILE_BYTES) -> str:
    path = skill_file_path(record, relative)
    if not path.is_file():
        raise SkillError(f"no file '{relative}' in skill '{record.get('slug')}'.")
    data = path.read_bytes()[: max(1024, max_bytes)]
    return data.decode("utf-8", "replace")


# --------------------------------------------------------------------------- #
# SKILL.md front-matter
# --------------------------------------------------------------------------- #


def parse_skill_md(text: str) -> tuple[dict[str, Any], str]:
    """``(meta, body)``. Missing or unparsable front-matter yields ``({}, text)``."""
    raw = (text or "").replace("\r\n", "\n")
    match = _FRONT_MATTER_RE.match(raw)
    if not match:
        return {}, raw.strip()
    return _parse_yaml_block(match.group(1)), raw[match.end() :].strip()


def _parse_yaml_block(block: str) -> dict[str, Any]:
    """A deliberately small YAML subset: ``key: value``, ``[a, b]`` and ``- item`` lists."""
    meta: dict[str, Any] = {}
    key: str | None = None
    for line in block.split("\n"):
        if not line.strip() or line.strip().startswith("#"):
            continue
        item = re.match(r"^\s+-\s*(.*)$", line)
        if item is not None and key is not None:
            value = _scalar(item.group(1))
            current = meta.get(key)
            if isinstance(current, list):
                current.append(value)
            else:
                meta[key] = [value] if str(current or "").strip() == "" else [current, value]
            continue
        pair = re.match(r"^([A-Za-z_][\w.-]*)\s*:\s*(.*)$", line)
        if pair is None:
            continue
        key = pair.group(1).strip().lower()
        rest = pair.group(2).strip()
        if rest.startswith("[") and rest.endswith("]"):
            inner = rest[1:-1].strip()
            meta[key] = [_scalar(part) for part in inner.split(",") if part.strip()] if inner else []
        elif rest == "":
            meta[key] = []
        else:
            meta[key] = _scalar(rest)
    return meta


def _scalar(value: str) -> str:
    text = str(value).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    return text.replace('\\"', '"').strip()


def _as_list(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    text = str(value or "").strip()
    if not text:
        return []
    return [part.strip() for part in text.split(",") if part.strip()]


def first_description(body: str) -> str:
    """First line of a body that is not a heading, quote or list item."""
    for line in (body or "").split("\n"):
        stripped = line.strip()
        if stripped and not _HEADING_RE.match(stripped):
            return stripped[:300]
    return ""


def skill_from_text(text: str, fallback_slug: str = "") -> dict[str, Any]:
    """Normalise a ``SKILL.md`` into ``{slug, name, description, tags, version, body}``.

    With no front-matter the name falls back to the folder name and the description
    to the first non-heading line of the body.
    """
    meta, body = parse_skill_md(text)
    name = str(meta.get("name") or "").strip()
    if not name:
        name = str(fallback_slug or "").replace("-", " ").strip().title() or "Skill"
    description = str(meta.get("description") or "").strip() or first_description(body)
    slug = slugify(str(meta.get("slug") or "").strip() or fallback_slug or name)
    return {
        "slug": slug,
        "name": name,
        "description": description,
        "tags": _as_list(meta.get("tags")),
        "version": str(meta.get("version") or "1").strip() or "1",
        "body": body,
    }


def render_skill_md(meta: dict[str, Any], body: str) -> str:
    """A ``SKILL.md`` with a proper ``---`` front-matter header."""
    lines = ["---", f"name: {_yaml_scalar(meta.get('name') or '')}"]
    lines.append(f"description: {_yaml_scalar(meta.get('description') or '')}")
    tags = _as_list(meta.get("tags"))
    if tags:
        lines.append("tags: [" + ", ".join(_yaml_scalar(tag) for tag in tags) + "]")
    version = str(meta.get("version") or "").strip()
    if version:
        lines.append(f"version: {_yaml_scalar(version)}")
    lines.append("---")
    return "\n".join(lines) + "\n\n" + (body or "").strip() + "\n"


def _yaml_scalar(value: Any) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        return '""'
    if re.search(r"[:#\[\]{}&*!|>%@`\"']", text) or text != text.strip():
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return text


def write_skill(slug: str, meta: dict[str, Any], body: str) -> Path:
    """Write ``<skills_root>/<slug>/SKILL.md`` and return the skill folder."""
    directory = skill_dir(slug)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / SKILL_FILE).write_text(render_skill_md(meta, body), encoding="utf-8")
    return directory


# --------------------------------------------------------------------------- #
# Create / update / delete (disk + database together)
# --------------------------------------------------------------------------- #


def create_skill(
    name: str,
    description: str = "",
    body: str = "",
    tags: list[str] | None = None,
    version: str = "1",
    scope: str = "assigned",
    enabled: bool = True,
    source: str = "local",
    source_url: str | None = None,
    slug: str | None = None,
) -> dict[str, Any]:
    """Write the folder and upsert the row. An existing slug is overwritten."""
    resolved = slugify(slug or name)
    label = name or resolved
    text = (body or DEFAULT_BODY.format(name=label)).strip()
    directory = write_skill(
        resolved,
        {"name": label, "description": description, "tags": tags or [], "version": version},
        text,
    )
    return db.with_session(
        store.upsert_skill,
        slug=resolved,
        name=label,
        description=description,
        body=text,
        tags=tags or [],
        version=version,
        source=source,
        source_url=source_url,
        path=str(directory),
        enabled=enabled,
        scope=scope,
    )


def update_skill(slug: str, **fields: Any) -> dict[str, Any] | None:
    """Patch a stored skill and rewrite its ``SKILL.md`` when the content changed."""
    existing = db.with_session(store.get_skill, slug)
    if existing is None:
        return None
    merged = {**existing, **{k: v for k, v in fields.items() if v is not None}}
    directory = resolve_skill_dir(existing)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / SKILL_FILE).write_text(
        render_skill_md(
            {
                "name": merged["name"],
                "description": merged["description"],
                "tags": merged.get("tags") or [],
                "version": merged.get("version") or "1",
            },
            merged.get("body") or "",
        ),
        encoding="utf-8",
    )
    return db.with_session(
        store.upsert_skill,
        slug=existing["slug"],
        name=merged["name"],
        description=merged["description"],
        body=(merged.get("body") or "").strip(),
        tags=merged.get("tags") or [],
        version=merged.get("version") or "1",
        enabled=bool(merged.get("enabled", True)),
        scope=merged.get("scope") or "assigned",
        path=str(directory),
    )


def remove_skill(slug: str, delete_files: bool = True) -> dict[str, Any] | None:
    """Delete the row (and, by default, the folder, so a rescan cannot resurrect it)."""
    existing = db.with_session(store.get_skill, slug)
    if existing is None:
        return None
    deleted = db.with_session(store.delete_skill, existing["slug"])
    if delete_files:
        directory = resolve_skill_dir(existing)
        root = skills_root()
        if directory.is_dir() and directory != root and _inside(root, directory):
            shutil.rmtree(directory, ignore_errors=True)
    return deleted


def open_folder(record: dict[str, Any]) -> dict[str, Any]:
    """Reveal a skill folder in the desktop file manager (``open`` on macOS)."""
    directory = resolve_skill_dir(record)
    directory.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        command = ["open", str(directory)]
    elif sys.platform.startswith("win"):  # pragma: no cover - platform dependent
        command = ["cmd", "/c", "start", "", str(directory)]
    else:
        command = ["xdg-open", str(directory)]
    try:
        subprocess.run(command, check=True, timeout=10, capture_output=True)  # noqa: S603
        return {"ok": True, "path": str(directory)}
    except Exception as exc:  # noqa: BLE001 - headless machines simply cannot open it
        log.info("could not open %s: %s", directory, exc)
        return {"ok": False, "path": str(directory), "detail": str(exc)}


# --------------------------------------------------------------------------- #
# Folder scan
# --------------------------------------------------------------------------- #


def scan() -> dict[str, Any]:
    from . import extension_import
    with extension_import.LOCK:
        extension_import.recover("skill")
        return _scan()


def _scan() -> dict[str, Any]:
    """Sync the DB with the folder: ``{added, updated, removed}`` (plus the slugs)."""
    root = skills_root()
    folders = sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    found: dict[str, dict[str, Any]] = {}
    for entry in folders:
        if ((entry / ".agentdesk-import-pending").exists() or
                (entry / ".agentdesk-import-pending").is_symlink()):
            continue
        md = entry / SKILL_FILE
        if not md.is_file():
            continue
        try:
            parsed = skill_from_text(md.read_text(encoding="utf-8", errors="replace"), entry.name)
        except (SkillError, OSError) as exc:
            log.warning("skipping %s: %s", md, exc)
            continue
        parsed["path"] = str(entry.resolve())
        found[parsed["slug"]] = parsed

    def sync(session: Session) -> dict[str, Any]:
        added: list[str] = []
        updated: list[str] = []
        removed: list[str] = []
        existing = {row["slug"]: row for row in store.list_skills(session)}
        for slug, parsed in found.items():
            current = existing.get(slug)
            if current is None:
                store.upsert_skill(
                    session,
                    slug=slug,
                    name=parsed["name"],
                    description=parsed["description"],
                    body=parsed["body"],
                    tags=parsed["tags"],
                    version=parsed["version"],
                    source="folder",
                    path=parsed["path"],
                )
                added.append(slug)
                continue
            changed = (
                current["name"] != parsed["name"]
                or current["description"] != parsed["description"]
                or (current["body"] or "").strip() != parsed["body"].strip()
                or current["tags"] != parsed["tags"]
                or str(current["version"]) != parsed["version"]
                or current["path"] != parsed["path"]
            )
            if changed:
                store.upsert_skill(
                    session,
                    slug=slug,
                    name=parsed["name"],
                    description=parsed["description"],
                    body=parsed["body"],
                    tags=parsed["tags"],
                    version=parsed["version"],
                    path=parsed["path"],
                )
                updated.append(slug)
        for slug, current in existing.items():
            if slug in found or current["source"] != "folder":
                continue
            store.delete_skill(session, slug)
            removed.append(slug)
        return {
            "added": len(added),
            "updated": len(updated),
            "removed": len(removed),
            "slugs": {"added": added, "updated": updated, "removed": removed},
            "root": str(root),
        }

    return db.with_session(sync)


def seed_starter_skills() -> list[dict[str, Any]]:
    """Write the built-in starter skills — only on a truly empty install."""
    root = skills_root()
    if any((entry / SKILL_FILE).is_file() for entry in root.iterdir() if entry.is_dir()):
        return []
    if db.with_session(store.list_skills):
        return []
    created: list[dict[str, Any]] = []
    for starter in STARTER_SKILLS:
        try:
            created.append(
                create_skill(
                    name=starter["name"],
                    description=starter["description"],
                    body=starter["body"],
                    tags=starter.get("tags", []),
                    scope="assigned",
                    source="local",
                    slug=starter["slug"],
                )
            )
        except Exception as exc:  # noqa: BLE001 - a bad starter must not stop startup
            log.warning("could not seed skill %s: %s", starter["slug"], exc)
    return created


def startup() -> dict[str, Any]:
    """Called from the app lifespan: seed on first run, then sync the folder."""
    try:
        seeded = seed_starter_skills()
        result = scan()
        if seeded:
            # Only initialize a fresh catalogue. Never reapply defaults on restart
            # or overwrite the user's existing per-agent skill choices.
            def attach_defaults(session):
                defaults = {
                    "concierge": ["writing-style"],
                    "administrator": ["project-brief", "web-research", "writing-style", "code-review"],
                }
                for agent in store.list_agents(session):
                    if agent["kind"] in defaults and not agent.get("skills"):
                        store.set_agent_skills(session, agent["id"], defaults[agent["kind"]])
            db.with_session(attach_defaults)
        result["seeded"] = len(seeded)
        return result
    except Exception as exc:  # noqa: BLE001 - skills are never worth failing startup for
        log.warning("skills startup failed: %s", exc)
        return {"added": 0, "updated": 0, "removed": 0, "seeded": 0, "error": str(exc)}


# --------------------------------------------------------------------------- #
# Self-improving skills: proposals with a review gate (v3 §2)
# --------------------------------------------------------------------------- #

MAX_PROPOSAL_BODY = 20_000


def proposals_enabled(settings: config.Settings | None = None) -> bool:
    return bool((settings or config.get_settings()).skill_proposals_enabled)


def _apply(slug: str, name: str, description: str, body: str, existing_slug: str | None) -> dict[str, Any]:
    """Write an accepted proposal to disk + database, updating in place when it is an update."""
    if existing_slug:
        updated = update_skill(existing_slug, name=name, description=description, body=body)
        if updated is not None:
            return updated
    return create_skill(
        name=name,
        description=description,
        body=body,
        scope="assigned",
        source="local",
        slug=slug,
    )


def accept_proposal(proposal_id: int, edits: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Create (or update) the skill a proposal describes. Returns ``{proposal, skill}``.

    Synchronous — it touches the filesystem, so callers wrap it in ``to_thread``.
    """
    proposal = db.with_session(store.get_proposal, int(proposal_id))
    if proposal is None:
        return None
    merged = {**proposal, **{k: v for k, v in (edits or {}).items() if v}}
    name = str(merged.get("name") or proposal["slug"])
    slug = proposal["existing_slug"] or proposal["slug"] or slugify(name)
    skill = _apply(
        slug=slug,
        name=name,
        description=str(merged.get("description") or ""),
        body=str(merged.get("body") or "")[:MAX_PROPOSAL_BODY],
        existing_slug=proposal["existing_slug"],
    )
    decided = db.with_session(store.set_proposal_status, int(proposal_id), "accepted")
    return {"proposal": decided or proposal, "skill": skill}


def reject_proposal(proposal_id: int) -> dict[str, Any] | None:
    return db.with_session(store.set_proposal_status, int(proposal_id), "rejected")


async def propose(
    *,
    name: str,
    description: str = "",
    body: str = "",
    rationale: str = "",
    agent: dict[str, Any] | None = None,
    project_id: int | None = None,
) -> dict[str, Any]:
    """Record a proposal (or write it straight away when auto-accept is on).

    Returns ``{"status": "pending"|"accepted", "proposal": …, "skill": …}``.
    """
    from . import notify

    settings = config.get_settings()
    slug = slugify(name)
    existing = await db.run_db(store.get_skill, slug)
    who = str((agent or {}).get("name") or "an agent")
    payload = {
        "slug": slug,
        "name": name,
        "description": description,
        "body": body[:MAX_PROPOSAL_BODY],
        "rationale": rationale,
        "proposed_by_agent_id": int((agent or {}).get("id") or 0) or None,
        "project_id": project_id,
        "existing_slug": existing["slug"] if existing else None,
    }

    if settings.auto_accept_skill_proposals:
        proposal = await db.run_db(store.create_proposal, status="accepted", **payload)
        skill = await asyncio.to_thread(
            _apply, slug, name, description, payload["body"], payload["existing_slug"]
        )
        bus.publish("skills_changed", skills=await db.run_db(store.skills_with_usage))
        await notify.notify(
            f"New skill: {skill['name']}",
            f"{who} added it automatically.",
            "info",
            {"type": "settings", "tab": "skills"},
        )
        return {"status": "accepted", "proposal": proposal, "skill": skill}

    proposal = await db.run_db(store.create_proposal, **payload)
    bus.publish("skill_proposal", proposal={**proposal, "proposed_by": who})
    await notify.notify(
        f"{who} proposed a skill: {proposal['name']}",
        description or rationale or "Review it in Settings → Skills.",
        "info",
        {"type": "proposal", "id": proposal["id"], "tab": "skills"},
    )
    return {"status": "pending", "proposal": proposal}


async def _propose_skill_tool(ctx: ToolContext, args: dict[str, Any]) -> str:
    name = str(args.get("name") or "").strip()
    body = str(args.get("body") or "").strip()
    if not name or not body:
        return "[error] propose_skill needs a name and a body (the SKILL.md instructions)."
    try:
        outcome = await propose(
            name=name,
            description=str(args.get("description") or "").strip(),
            body=body,
            rationale=str(args.get("rationale") or "").strip(),
            agent=ctx.agent,
            project_id=ctx.project_id,
        )
    except SkillError as exc:
        return f"[error] propose_skill: {exc}"
    if outcome["status"] == "accepted":
        return f"Added the skill '{outcome['skill']['name']}' ({outcome['skill']['slug']})."
    proposal = outcome["proposal"]
    verb = "update to" if proposal["existing_slug"] else "new skill"
    return (
        f"Proposed a {verb} '{proposal['name']}' ({proposal['slug']}) as proposal "
        f"#{proposal['id']}. The user reviews it before it becomes available."
    )


PROPOSE_SCHEMA: dict[str, Any] = {
    "name": "propose_skill",
    "description": (
        "Propose a reusable skill after finishing a task that needed a non-obvious, "
        "repeatable procedure. The user reviews it before it becomes available to other "
        "agents. Do not propose trivial or one-off procedures."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Short skill name, e.g. 'Release checklist'."},
            "description": {"type": "string", "description": "One line: when to use it."},
            "body": {
                "type": "string",
                "description": (
                    "The SKILL.md body in markdown: when to use this, how to do it "
                    "step by step, and a short checklist."
                ),
            },
            "rationale": {"type": "string", "description": "One line: why this is worth keeping."},
        },
        "required": ["name", "description", "body"],
    },
}

toolkit.register(
    PROPOSE_SCHEMA,
    _propose_skill_tool,
    kinds=toolkit.ALL_KINDS,
    enabled=proposals_enabled,
    safe=True,
    tags=("skills",),
)


# --------------------------------------------------------------------------- #
# Import
# --------------------------------------------------------------------------- #


def import_from_text(text: str, source_url: str | None = None, fallback_slug: str = "") -> dict[str, Any]:
    """Create a skill from the text of a ``SKILL.md``."""
    if not (text or "").strip():
        raise SkillError("nothing to import: the SKILL.md text is empty.")
    parsed = skill_from_text(text, fallback_slug)
    return create_skill(
        name=parsed["name"],
        description=parsed["description"],
        body=parsed["body"],
        tags=parsed["tags"],
        version=parsed["version"],
        source="import",
        source_url=source_url,
        slug=parsed["slug"],
    )


def import_folder(path: str | Path, *, name_hint: str = "") -> dict[str, Any]:
    """Copy a ``SKILL.md`` folder — or a single markdown file — into the skills root (v4.1 §33.2).

    The slug comes from the front-matter, else from ``name_hint`` (the source folder's
    name). A stored skill with that slug and the same text is reused as it is ("attach
    only"); a *different* skill that happens to share the slug gets ``<slug>-2``,
    ``<slug>-3``, … so an import never overwrites what the user already has. Supporting
    files (scripts, references) are copied alongside, within the usual size limits.
    """
    source = Path(path).expanduser()
    files: dict[str, bytes] = {}
    if source.is_dir():
        markdown = source / SKILL_FILE
        if not markdown.is_file():
            raise SkillError(f"{source} has no {SKILL_FILE}.")
        total = 0
        for file in sorted(source.rglob("*")):
            if not file.is_file() or file.is_symlink():
                continue
            relative = file.relative_to(source).as_posix()
            if _unsafe_member(relative) or len(files) >= MAX_FILES:
                continue
            payload = file.read_bytes()
            total += len(payload)
            if total > MAX_IMPORT_BYTES:
                raise SkillError(f"{source} is larger than {MAX_IMPORT_BYTES // 1024} KB.")
            files[relative] = payload
        text = files[SKILL_FILE].decode("utf-8", "replace")
        hint = name_hint or source.name
    elif source.is_file():
        text = source.read_text(encoding="utf-8", errors="replace")
        files[SKILL_FILE] = text.encode("utf-8")
        hint = name_hint or source.stem
    else:
        raise SkillError(f"{source} is neither a skill folder nor a markdown file.")
    if not text.strip():
        raise SkillError(f"{source} is empty.")
    parsed = skill_from_text(text, hint)
    slug, existing = _reusable_slug(parsed)
    if existing is not None:
        return existing
    record = create_skill(
        name=parsed["name"],
        description=parsed["description"],
        body=parsed["body"],
        tags=parsed["tags"],
        version=parsed["version"],
        source="import",
        source_url=str(source),
        slug=slug,
    )
    directory = resolve_skill_dir(record)
    for relative, payload in files.items():
        if relative == SKILL_FILE or _unsafe_member(relative):
            continue
        destination = (directory / relative).resolve()
        if not _inside(directory, destination):  # pragma: no cover - _unsafe_member covers it
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)
    return record


def _reusable_slug(parsed: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """``(slug to write, existing record to reuse)`` — see :func:`import_folder`."""
    base_slug = str(parsed["slug"])
    for attempt in range(1, 100):
        slug = base_slug if attempt == 1 else f"{base_slug}-{attempt}"
        existing = db.with_session(store.get_skill, slug)
        if existing is None:
            return slug, None
        same_body = (existing.get("body") or "").strip() == (parsed["body"] or "").strip()
        same_meta = (existing.get("description") or "").strip() == (parsed["description"] or "").strip()
        if same_body and same_meta:
            return slug, existing
    raise SkillError(f"could not find a free slug for '{base_slug}'.")


def import_from_zip(data: bytes) -> dict[str, Any]:
    """Import a zip holding ``SKILL.md`` at the root or inside one top-level folder."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SkillError("that file is not a readable zip archive.") from exc
    members = [n for n in archive.namelist() if not n.endswith("/")]
    prefix = _zip_prefix(members)
    files: dict[str, bytes] = {}
    total = 0
    for name in members:
        relative = name[len(prefix) :] if prefix and name.startswith(prefix) else name
        if not relative or _unsafe_member(relative):
            continue
        if len(files) >= MAX_FILES:
            break
        payload = archive.read(name)
        total += len(payload)
        if total > MAX_IMPORT_BYTES:
            raise SkillError(f"that skill is larger than {MAX_IMPORT_BYTES // 1024} KB.")
        files[relative] = payload
    if SKILL_FILE not in files:
        raise SkillError("the zip has no SKILL.md at its root or in a single top-level folder.")
    slug_hint = Path(prefix.rstrip("/")).name if prefix else ""
    return _materialise(files, source="import", source_url=None, slug_hint=slug_hint)


def _zip_prefix(members: list[str]) -> str:
    if any(name == SKILL_FILE for name in members):
        return ""
    tops = {name.split("/")[0] for name in members if "/" in name}
    if len(tops) == 1:
        top = f"{tops.pop()}/"
        if any(name == f"{top}{SKILL_FILE}" for name in members):
            return top
    return ""


def _unsafe_member(relative: str) -> bool:
    parts = Path(relative).parts
    return relative.startswith("/") or ".." in parts or any(part.startswith("__MACOSX") for part in parts)


def import_from_url(url: str) -> dict[str, Any]:
    """Import from a raw ``SKILL.md`` URL, a GitHub file URL, or a GitHub folder URL."""
    target = str(url or "").strip()
    if not target.lower().startswith(("http://", "https://")):
        raise SkillError("give an absolute http(s) URL.")
    folder = github_folder(target)
    if folder is not None:
        return _import_github_folder(target, *folder)
    if target.lower().endswith(".zip"):
        return import_from_zip(_http_bytes(target))
    raw = _raw_github_url(target)
    text = _http_text(raw)
    if not text.strip():
        raise SkillError(f"{raw} returned nothing.")
    slug_hint = Path(urlparse(raw).path).parent.name
    return import_from_text(text, source_url=target, fallback_slug=slug_hint)


def _raw_github_url(url: str) -> str:
    """``github.com/o/r/blob/ref/p/SKILL.md`` -> ``raw.githubusercontent.com/o/r/ref/p/SKILL.md``."""
    parsed = urlparse(url)
    if parsed.netloc.lower() not in ("github.com", "www.github.com"):
        return url
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) >= 5 and parts[2] == "blob":
        owner, repo, _, ref = parts[0], parts[1], parts[2], parts[3]
        rest = "/".join(parts[4:])
        return f"https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{rest}"
    return url


def github_folder(url: str) -> tuple[str, str, str, str] | None:
    """``(owner, repo, path, ref)`` for a GitHub folder URL, else ``None``.

    Accepts ``https://github.com/owner/repo/tree/main/skills/foo``, the same URL with
    a trailing slash, and a bare ``https://github.com/owner/repo``.
    """
    parsed = urlparse(url)
    if parsed.netloc.lower() not in ("github.com", "www.github.com"):
        return None
    parts = [unquote(p) for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1].removesuffix(".git")
    if len(parts) == 2:
        return owner, repo, "", ""
    if parts[2] not in ("tree", "blob"):
        return None
    if parts[2] == "blob":
        return None  # a single file: raw download, not the contents API
    ref = parts[3] if len(parts) > 3 else ""
    path = "/".join(parts[4:]) if len(parts) > 4 else ""
    return owner, repo, path, ref


def _import_github_folder(url: str, owner: str, repo: str, path: str, ref: str) -> dict[str, Any]:
    files: dict[str, bytes] = {}
    total = 0
    for relative, download_url in _github_tree(owner, repo, path, ref):
        if len(files) >= MAX_FILES:
            break
        payload = _http_bytes(download_url)
        total += len(payload)
        if total > MAX_IMPORT_BYTES:
            raise SkillError(f"that folder is larger than {MAX_IMPORT_BYTES // 1024} KB.")
        files[relative] = payload
    if SKILL_FILE not in files:
        raise SkillError(f"no {SKILL_FILE} in {url} — point at the folder that contains it.")
    slug_hint = Path(path).name or repo
    return _materialise(files, source="import", source_url=url, slug_hint=slug_hint)


def _github_tree(owner: str, repo: str, path: str, ref: str) -> list[tuple[str, str]]:
    """``[(relative path, download url)]`` for a folder, recursively."""
    out: list[tuple[str, str]] = []

    def walk(sub: str, prefix: str) -> None:
        if len(out) >= MAX_FILES:
            return
        endpoint = f"{GITHUB_API}/repos/{owner}/{repo}/contents/{sub.strip('/')}"
        payload = _http_json(f"{endpoint}?ref={ref}" if ref else endpoint)
        if isinstance(payload, dict):
            payload = [payload]
        if not isinstance(payload, list):
            raise SkillError(f"unexpected answer from {endpoint}.")
        for entry in payload:
            if not isinstance(entry, dict) or len(out) >= MAX_FILES:
                continue
            name = str(entry.get("name") or "")
            if entry.get("type") == "file" and entry.get("download_url"):
                out.append((f"{prefix}{name}", str(entry["download_url"])))
            elif entry.get("type") == "dir":
                walk(f"{sub}/{name}", f"{prefix}{name}/")

    walk(path, "")
    return out


def _materialise(
    files: dict[str, bytes], source: str, source_url: str | None, slug_hint: str = ""
) -> dict[str, Any]:
    """Write a downloaded file set as a skill folder and upsert its row."""
    parsed = skill_from_text(files[SKILL_FILE].decode("utf-8", "replace"), slug_hint)
    record = create_skill(
        name=parsed["name"],
        description=parsed["description"],
        body=parsed["body"],
        tags=parsed["tags"],
        version=parsed["version"],
        source=source,
        source_url=source_url,
        slug=parsed["slug"],
    )
    directory = resolve_skill_dir(record)
    for relative, payload in files.items():
        if relative == SKILL_FILE or _unsafe_member(relative):
            continue
        destination = (directory / relative).resolve()
        if not _inside(directory, destination):  # pragma: no cover - _unsafe_member covers it
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)
    return record


# -- HTTP (small seams so the tests can run offline) ------------------------- #


def _http_text(url: str) -> str:
    return _http_bytes(url).decode("utf-8", "replace")


def _http_bytes(url: str, limit: int = MAX_IMPORT_BYTES) -> bytes:
    """Fetch a URL, refusing to buffer more than ``limit`` bytes.

    The import limit used to be checked only after the whole body was in memory, so a
    single huge file could exhaust it before anyone objected.
    """
    try:
        with httpx.Client(follow_redirects=True, timeout=HTTP_TIMEOUT) as client:
            with client.stream("GET", url, headers={"User-Agent": "GrokPot/0.1"}) as response:
                response.raise_for_status()
                chunks: list[bytes] = []
                size = 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > limit:
                        raise SkillError(f"{url} is larger than {limit // 1024} KB.")
                    chunks.append(chunk)
                return b"".join(chunks)
    except httpx.HTTPStatusError as exc:
        raise SkillError(f"{url} returned HTTP {exc.response.status_code}.") from exc
    except httpx.HTTPError as exc:
        raise SkillError(f"could not fetch {url}: {exc}") from exc


def _http_json(url: str) -> Any:
    raw = _http_bytes(url)
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError as exc:
        raise SkillError(f"{url} did not return JSON.") from exc


# --------------------------------------------------------------------------- #
# Built-in starter skills
# --------------------------------------------------------------------------- #


DEFAULT_BODY = """## When to use this

{name} — describe the situation this skill is for.

## How to do it

1. First step.
2. Second step.

## Checklist

- [ ] Something to verify before you finish.
"""


STARTER_SKILLS: list[dict[str, Any]] = [
    {
        "slug": "web-research",
        "name": "Web research",
        "description": "How to search, cross-check and cite so a finding can be trusted.",
        "tags": ["research"],
        "body": """## When to use this

Any claim you did not produce yourself: prices, dates, versions, who owns what,
"is X still true".

## How to do it

1. Turn the question into 2-3 different queries — the words a person who already
   knows the answer would use, not the words in the request.
2. `web_search` each one, then `web_fetch` the two or three pages that look
   primary (vendor docs, the repo, the filing, the original announcement).
3. Cross-check every number and date against a second independent page. If the
   two disagree, say so and give both with their sources.
4. Prefer the primary source over anyone summarising it, and a dated page over an
   undated one.
5. Quote the exact sentence you are relying on when the wording matters.

## Reporting

- One line per finding, each ending with the URL it came from.
- Separate "confirmed by two sources", "one source only" and "could not verify".
- Say what you searched for and found nothing on — a gap is a finding.

## Checklist

- [ ] Every number, date and name has a URL next to it.
- [ ] Nothing is stated more confidently than its evidence.
- [ ] Anything time-sensitive says when it was checked.
""",
    },
    {
        "slug": "code-review",
        "name": "Code review",
        "description": "A review checklist that finds real defects instead of style nits.",
        "tags": ["engineering"],
        "body": """## When to use this

Before shipping your own change, and whenever you are asked to review someone
else's.

## Read in this order

1. The requirement — what should be true when this is done.
2. The public surface: signatures, schemas, endpoints, migrations.
3. The implementation, then the tests. Tests last: read them as evidence, not as
   the specification.

## What to look for

- **Correctness**: off-by-one, empty and single-element inputs, `None`/null,
  unicode, timezone-naive datetimes, integer division, mutable default arguments.
- **Error paths**: what happens when the network, disk or database fails halfway.
  Is partial state left behind?
- **Concurrency**: shared mutable state, blocking I/O in an async function, work
  that assumes it runs alone.
- **Boundaries**: untrusted input reaching a shell, a path join, SQL or HTML.
  Path traversal, injection, secrets in logs.
- **Compatibility**: added columns/fields with no migration or default; changed
  responses that existing callers still expect.
- **Tests**: does each new test fail if you break the behaviour it names?

## Reporting

Order findings by severity: bug, then risk, then improvement. For each give the
file and line, one sentence on what breaks, and a concrete fix. Say plainly when
a change looks correct — do not invent findings.

## Checklist

- [ ] Every finding names a failing input or sequence, not a preference.
- [ ] The change does what the requirement asked, and nothing extra.
""",
    },
    {
        "slug": "writing-style",
        "name": "Writing style",
        "description": "Write concise, structured deliverables a busy reader can act on.",
        "tags": ["writing"],
        "body": """## When to use this

Every report, summary, plan or hand-off you produce.

## Structure

1. **Answer first.** The first sentence is the conclusion or the result — never a
   restatement of the task.
2. **Then the detail**, in the order the reader needs it: what you did, what you
   produced (with paths), what you found.
3. **Open items last**, as a short list, each with who or what it is waiting on.

## Style

- Short sentences. One idea each. Cut every word that carries no information.
- Concrete nouns and numbers over adjectives: "3 of 12 endpoints" not "several".
- Active voice, present tense for what is true now, past for what you did.
- No filler openers, no "as an AI", no restating the question, no apologising.
- Headings and lists when there are genuinely parallel items; prose otherwise.
- Say "I could not" plainly, with the reason and what you tried.

## Checklist

- [ ] A reader who only reads the first two sentences knows the outcome.
- [ ] Every file you created is named with its path.
- [ ] No sentence could be deleted without losing information.
""",
    },
    {
        "slug": "project-brief",
        "name": "Project brief",
        "description": "How to write a plan or brief: goal, phases, owners, risks.",
        "tags": ["planning"],
        "body": """## When to use this

Before work starts, and whenever the goal or the roster changes.

## What a brief contains

1. **Goal** — one paragraph, in the user's terms, with the test for "done".
2. **Out of scope** — the two or three things people would otherwise assume.
3. **Phases** — 2-4 of them, each with concrete deliverables and one owner. A
   deliverable is a file, an endpoint or a decision, never "work on X".
4. **Roster** — one line per agent: what it owns, what it must not touch, who it
   asks when blocked. Ownership must not overlap.
5. **Risks** — what could make this fail, each with the early signal to watch and
   the fallback.
6. **First tasks** — the concrete first task for every agent that can start now.

## How to write it

- Prefer fewer, clearer agents over many narrow ones.
- Name the dependency when one phase cannot start before another finishes.
- If a decision is still open, list it as a question with a proposed default —
  never leave it implied.

## Checklist

- [ ] Every deliverable is something you could hand over or point at.
- [ ] Every agent has exactly one owner-level responsibility.
- [ ] The goal states how you will know it is done.
""",
    },
    {
        # v4.0 §32.3: what an agent needs to know before `vercel deploy`.
        "slug": "deploy-to-vercel",
        "name": "Deploy to Vercel",
        "description": "Ship a site or web app with the vercel tool: previews, production, env vars, domains.",
        "tags": ["deploy", "web"],
        "body": """## When to use this

The project produces a website or web app and is linked to Vercel (`vercel status`).

## What Vercel builds

- A `package.json` decides the framework: Next.js, Vite, Astro, Remix, SvelteKit, Nuxt,
  Gatsby, CRA — the build command and output dir are preset. Override with `vercel.json`
  (`buildCommand`, `outputDirectory`, `installCommand`, `rewrites`).
- No `package.json`: the folder is served as-is (static). Put `index.html` at the root
  or point the deploy root at the built output (`dist/`, `build/`).
- Framework builds happen on Vercel; do not commit `node_modules` or `.next`.

## Workflow

1. `vercel deploy` — a preview with its own URL. Check it (`web_fetch` or `browser`).
2. Iterate; every deploy is a new preview. Use `vercel logs` on a failure.
3. Production only when asked: `vercel deploy {production: true}` or
   `vercel promote {deployment_id}` on a good preview — both wait for the user.
4. `vercel rollback {deployment_id}` puts production back on an earlier deployment.

## Env vars and secrets

- `vercel env_set {key, value, targets}` — never commit secrets; never echo them back.
- Client-visible values need the framework prefix (`NEXT_PUBLIC_`, `VITE_`).

## Common build failures

- Missing dependency → it is in `devDependencies` but needed at build; move it.
- Wrong Node version → set `engines.node` in `package.json`.
- Type or lint errors fail the build → fix them, or run the check locally first.
- Empty deployment → wrong deploy root; a static site needs files at the root.

## Domains

`vercel add_domain {name}` once the user owns it; unverified means DNS is not pointed yet.
""",
    },
]
