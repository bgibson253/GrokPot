"""Shared pieces of the import adapters (v4.1 §33).

Everything here is a pure, tolerant read: a missing file is an empty string, a bad
JSON line is skipped, a locked SQLite database is a warning. Nothing raises past the
helpers, so an adapter's ``scan()`` / ``manifest()`` / ``load()`` cannot fail on a home
that is merely untidy — and no helper ever writes.

The records every adapter speaks in:

* :class:`Candidate` — one importable unit (a project directory, an agent, a profile);
* :class:`Bundle` — the full data behind a candidate: the instructions text, the
  agents, the skill folders, the memories, the sessions with their messages, the
  schedules and the MCP servers. :meth:`Bundle.manifest` renders the §33.2 ``Manifest``
  (what importing it would create) and the orchestrator
  (:mod:`agentdesk.runtime.importer`) turns the bundle into GrokPot rows;
* :class:`Options` — the ``options`` of a run, with their defaults.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import subprocess
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from ... import config

log = logging.getLogger("agentdesk.importers")

#: Caps. Instructions/prompts are capped so a 300 KB CLAUDE.md never becomes a prompt.
MAX_INSTRUCTIONS = 12_000
MAX_PROMPT = 12_000
MAX_MESSAGE_CHARS = 20_000
MAX_MEMORY_CHARS = 8_000
MAX_GOAL_CHARS = 600
#: A text file bigger than this is never read (it is not instructions, it is data).
MAX_TEXT_BYTES = 4 * 1024 * 1024
#: Session files newer than the rest are read first; never more than this many per candidate.
MAX_SESSION_FILES = 500
#: Messages kept per session (from the end) before the orchestrator's own cap applies.
MAX_SESSION_MESSAGES = 5_000
#: The workspace copy (§33.2.1): small text files only, never dependency folders.
#: Defaults for the "copy into GrokPot" limits; the live values come from the
#: ``import_copy_max_*`` settings (see :func:`copy_limits`).
COPY_MAX_FILE_BYTES = 100 * 1024 * 1024
COPY_MAX_FILES = 100_000
COPY_MAX_TOTAL_BYTES = 2048 * 1024 * 1024
#: Only files this small are sniffed for binary content; larger ones are judged by suffix.
TEXT_SNIFF_BYTES = 1024 * 1024
STATS_MAX_FILES = 20_000

SKIP_DIRS = frozenset(
    {
        "node_modules",
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "__pycache__",
        ".next",
        ".nuxt",
        ".cache",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        "target",
        ".turbo",
        ".DS_Store",
    }
)

#: Suffixes the workspace copy treats as text without sniffing.
TEXT_SUFFIXES = frozenset(
    {
        ".md", ".markdown", ".txt", ".rst", ".json", ".json5", ".jsonl", ".yaml", ".yml", ".toml",
        ".ini", ".cfg", ".conf", ".env.example", ".csv", ".tsv", ".xml", ".html", ".htm", ".css",
        ".scss", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".py", ".rb", ".go", ".rs", ".java",
        ".kt", ".swift", ".c", ".h", ".cpp", ".hpp", ".cs", ".php", ".sh", ".bash", ".zsh", ".fish",
        ".sql", ".graphql", ".proto", ".lock", ".gitignore", ".editorconfig", ".prettierrc",
    }
)

COUNT_KEYS: tuple[str, ...] = ("sessions", "agents", "skills", "memories", "cron", "mcp")

_FRONT_MATTER_RE = re.compile(r"\A\ufeff?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_MD_EMPHASIS_RE = re.compile(r"(\*\*|__|`|~~)")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_SECTION_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$", re.MULTILINE)
_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")
_IDENT_KEY_RE = re.compile(r"^[A-Za-z_$][\w$-]*$")

MARKERS_FILE = "imports.json"


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #


def empty_counts() -> dict[str, int]:
    return {key: 0 for key in COUNT_KEYS}


@dataclass
class Candidate:
    """One importable unit (§33.3 ``Candidate``)."""

    id: str
    source: str
    name: str
    path: str = ""
    kind: str = "project"  # project|agent|profile
    updated_at: str | None = None
    counts: dict[str, int] = field(default_factory=empty_counts)
    already_imported: dict[str, Any] | None = None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["counts"] = {**empty_counts(), **{k: int(v) for k, v in (self.counts or {}).items()}}
        return data


@dataclass
class ScanResult:
    source: str
    home: str | None
    found: bool
    candidates: list[Candidate] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "home": self.home,
            "found": bool(self.found),
            "candidates": [c.to_dict() for c in self.candidates],
            "warnings": list(self.warnings),
            "note": self.note,
        }


@dataclass
class ImportedAgent:
    name: str
    role: str = ""
    tier: str = "standard"
    prompt: str = ""
    source_file: str = ""
    tools: list[str] = field(default_factory=list)
    model: str = ""
    skills: list[str] = field(default_factory=list)


@dataclass
class ImportedSkill:
    """A SKILL.md folder (``path`` is the folder) or a single markdown file (``path`` is the file)."""

    name: str
    path: str
    source_file: str = ""
    slug_hint: str = ""


@dataclass
class ImportedMemory:
    key: str
    content: str
    pinned: bool = False
    source_file: str = ""


@dataclass
class ImportedSession:
    id: str
    title: str = ""
    updated_at: str | None = None
    messages: list[dict[str, Any]] = field(default_factory=list)
    source_file: str = ""
    model: str = ""
    cwd: str = ""


@dataclass
class ImportedCron:
    name: str
    schedule: str  # a 5-field cron expression, or "" when it could not be converted
    prompt: str
    enabled: bool = True
    raw_schedule: str = ""
    note: str = ""


@dataclass
class ImportedMcp:
    id: str
    name: str = ""
    transport: str = "stdio"
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class Bundle:
    """Everything an import of one candidate works from."""

    source: str
    candidate_id: str
    name: str
    path: str = ""
    kind: str = "project"
    goal: str = ""
    instructions: str = ""
    instructions_from: list[str] = field(default_factory=list)
    model: str = ""
    lead_name: str = ""
    agents: list[ImportedAgent] = field(default_factory=list)
    skills: list[ImportedSkill] = field(default_factory=list)
    memories: list[ImportedMemory] = field(default_factory=list)
    sessions: list[ImportedSession] = field(default_factory=list)
    sessions_total: int = 0
    cron: list[ImportedCron] = field(default_factory=list)
    mcp: list[ImportedMcp] = field(default_factory=list)
    workspace: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    note: str = ""

    @property
    def tier(self) -> str:
        return tier_for_model(self.model)

    def manifest(self) -> dict[str, Any]:
        """The §33.2 ``Manifest`` shape (``already_imported`` is filled by the orchestrator)."""
        return {
            "source": self.source,
            "candidate_id": self.candidate_id,
            "name": self.name,
            "path": self.path or None,
            "kind": self.kind,
            "goal": self.goal,
            "instructions_chars": len(self.instructions or ""),
            "instructions_from": list(self.instructions_from),
            "model": self.model,
            "agents": [
                {
                    "name": a.name,
                    "role": a.role,
                    "tier": a.tier,
                    "prompt_chars": len(a.prompt or ""),
                    "source_file": a.source_file,
                    "kind": "worker",
                }
                for a in self.agents
            ],
            "skills": [
                {"slug": slugify(s.slug_hint or s.name), "name": s.name, "path": s.path}
                for s in self.skills
            ],
            "memories": len(self.memories),
            "sessions": [
                {
                    "id": s.id,
                    "title": s.title,
                    "messages": len(s.messages),
                    "updated_at": s.updated_at,
                }
                for s in self.sessions
            ],
            "sessions_total": int(self.sessions_total or len(self.sessions)),
            "cron": [
                {
                    "name": c.name,
                    "schedule": c.schedule or c.raw_schedule,
                    "prompt": short(c.prompt, 200),
                    "enabled": bool(c.enabled),
                    "note": c.note,
                }
                for c in self.cron
            ],
            "mcp": [{"id": m.id, "transport": m.transport} for m in self.mcp],
            "workspace": dict(self.workspace) if self.workspace else None,
            "warnings": list(self.warnings),
            "already_imported": None,
            "note": self.note,
        }


@dataclass
class Options:
    """``options`` of ``POST /api/import/run`` (§33.3), with the defaults."""

    workspace: str = ""  # "link" | "copy" | "" = the source's default
    sessions: int = 20
    messages_per_session: int = 200
    memory: bool = True
    skills: bool = True
    cron: bool = True
    mcp: bool = True
    personal: bool = False

    @classmethod
    def from_dict(cls, raw: Any) -> Options:
        data = raw if isinstance(raw, dict) else {}
        out = cls()
        workspace = str(data.get("workspace") or "").strip().lower()
        out.workspace = workspace if workspace in ("link", "copy") else ""
        out.sessions = _clamp(data.get("sessions"), out.sessions, 0, 1000)
        out.messages_per_session = _clamp(data.get("messages_per_session"), out.messages_per_session, 0, 5000)
        for key in ("memory", "skills", "cron", "mcp", "personal"):
            if key in data and data[key] is not None:
                setattr(out, key, truthy(data[key]))
        return out

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _clamp(value: Any, default: int, low: int, high: int) -> int:
    if value in (None, ""):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(number, high))


def truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


# --------------------------------------------------------------------------- #
# Warnings, paths, homes
# --------------------------------------------------------------------------- #


def warn(warnings: list[str] | None, text: str) -> None:
    """Record a warning once (the same file failing twice reads as one line)."""
    if warnings is None:
        return
    message = str(text or "").strip()
    if message and message not in warnings:
        warnings.append(message)


def home_override(source_id: str) -> str:
    """The user's home override for a source (``settings.import_paths``), or ``""``."""
    try:
        paths = config.get_settings().import_paths or {}
    except Exception:  # noqa: BLE001 - settings must never break a scan
        return ""
    return str(paths.get(source_id) or "").strip()


def resolve_home(source_id: str, default: Path, env_var: str = "", override: str = "") -> Path:
    """Settings override → environment variable → the tool's default home."""
    for candidate in (override, home_override(source_id), os.environ.get(env_var, "") if env_var else ""):
        text = str(candidate or "").strip()
        if text:
            return Path(text).expanduser()
    return default


def display_path(path: Path | str | None) -> str:
    """``/Users/example/.claude`` -> ``~/.claude`` for the UI."""
    if not path:
        return ""
    text = str(path)
    home = str(Path.home())
    if home and text.startswith(home):
        return "~" + text[len(home):]
    return text


def is_dir(path: Path | str | None) -> bool:
    try:
        return bool(path) and Path(path).is_dir()
    except OSError:
        return False


def is_file(path: Path | str | None) -> bool:
    try:
        return bool(path) and Path(path).is_file()
    except OSError:
        return False


def list_dirs(path: Path | str | None) -> list[Path]:
    """Sorted sub-directories, ``[]`` for anything unreadable."""
    if not is_dir(path):
        return []
    try:
        return sorted(p for p in Path(path).iterdir() if p.is_dir() and not p.name.startswith("."))
    except OSError:
        return []


def list_files(path: Path | str | None, pattern: str = "*") -> list[Path]:
    """Sorted files matching ``pattern`` directly under ``path``."""
    if not is_dir(path):
        return []
    try:
        return sorted(p for p in Path(path).glob(pattern) if p.is_file())
    except OSError:
        return []


def newest_first(paths: list[Path]) -> list[Path]:
    def mtime(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0

    return sorted(paths, key=mtime, reverse=True)


def file_stamp(path: Path | str | None) -> str | None:
    """A file's modification time as an ISO timestamp (UTC), ``None`` when unreadable."""
    if not path:
        return None
    try:
        return datetime.fromtimestamp(Path(path).stat().st_mtime, tz=timezone.utc).isoformat()
    except OSError:
        return None


def stamp(value: Any) -> str | None:
    """Normalise a timestamp (ISO text, epoch seconds or milliseconds) to ISO text."""
    if value in (None, "", 0):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number > 1e12:  # milliseconds
            number /= 1000.0
        try:
            return datetime.fromtimestamp(number, tz=timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return stamp(int(text))
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text[:40]
    return parsed.isoformat()


def latest(*stamps: str | None) -> str | None:
    values = [s for s in stamps if s]
    return max(values) if values else None


# --------------------------------------------------------------------------- #
# Reading files
# --------------------------------------------------------------------------- #


def read_text(path: Path | str | None, warnings: list[str] | None = None, limit: int | None = None) -> str:
    """The file's text, ``""`` when it does not exist; unreadable files become a warning."""
    if not path:
        return ""
    target = Path(path)
    cap = MAX_TEXT_BYTES if limit is None else limit
    try:
        if not target.is_file():
            return ""
        size = target.stat().st_size
        if size > cap:
            warn(warnings, f"skipped {display_path(target)}: {size // 1024} KB is too large to read as text")
            return ""
        return target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        warn(warnings, f"could not read {display_path(target)}: {exc.strerror or exc}")
        return ""


def read_json(path: Path | str | None, warnings: list[str] | None = None) -> Any:
    """Parsed JSON (JSON5-tolerant), ``None`` when missing or unparsable (warned)."""
    text = read_text(path, warnings)
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    try:
        return json5_loads(text)
    except ValueError as exc:
        warn(warnings, f"could not parse {display_path(path)}: {exc}")
        return None


def json5_loads(text: str) -> Any:
    """``json.loads`` for the JSON5 people write by hand: comments, trailing commas,
    single-quoted strings and unquoted keys. Raises ``ValueError`` when still unparsable."""
    cleaned = _strip_json5(text)
    cleaned = _TRAILING_COMMA_RE.sub(r"\1", cleaned)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError(f"line {exc.lineno}: {exc.msg}") from exc


def _strip_json5(text: str) -> str:  # noqa: C901 - a small state machine
    """Drop comments, convert single-quoted strings and quote bare keys — outside strings only."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"' or ch == "'":
            quote = ch
            j = i + 1
            buf: list[str] = []
            while j < n and text[j] != quote:
                if text[j] == "\\" and j + 1 < n:
                    buf.append(text[j : j + 2])
                    j += 2
                    continue
                buf.append(text[j])
                j += 1
            inner = "".join(buf)
            if quote == "'":
                inner = inner.replace("\\'", "'").replace('"', '\\"')
            out.append('"' + inner + '"')
            i = j + 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if ch.isalpha() or ch in "_$":
            j = i
            while j < n and (text[j].isalnum() or text[j] in "_$-"):
                j += 1
            word = text[i:j]
            k = j
            while k < n and text[k] in " \t":
                k += 1
            if k < n and text[k] == ":" and _IDENT_KEY_RE.match(word):
                out.append('"' + word + '"')
            else:
                out.append(word)
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def iter_jsonl(path: Path | str | None, warnings: list[str] | None = None) -> Iterator[dict[str, Any]]:
    """Every JSON object line of a ``.jsonl`` file. Bad lines are counted into one warning."""
    if not path or not is_file(path):  # a missing file is simply empty
        return
    target = Path(path)
    bad = 0
    try:
        with target.open("r", encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                line = raw.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    bad += 1
                    continue
                if isinstance(parsed, dict):
                    yield parsed
                else:
                    bad += 1
    except OSError as exc:
        warn(warnings, f"could not read {display_path(target)}: {exc.strerror or exc}")
        return
    if bad:
        warn(warnings, f"{display_path(target)}: skipped {bad} line(s) that were not JSON objects")


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """``(meta, body)`` for a markdown file with YAML front-matter; ``({}, text)`` without."""
    raw = (text or "").replace("\r\n", "\n")
    match = _FRONT_MATTER_RE.match(raw)
    if not match:
        return {}, raw.strip()
    body = raw[match.end():].strip()
    block = match.group(1)
    try:
        parsed = yaml.safe_load(block)
    except yaml.YAMLError:
        parsed = None
    if isinstance(parsed, dict):
        return {str(k).strip().lower(): v for k, v in parsed.items()}, body
    from ..skills import _parse_yaml_block  # the deliberately small fallback parser

    return _parse_yaml_block(block), body


def as_list(value: Any) -> list[str]:
    """``"a, b"`` / ``["a", "b"]`` -> ``["a", "b"]``."""
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    text = str(value or "").strip()
    if not text:
        return []
    return [part.strip() for part in text.split(",") if part.strip()]


# --------------------------------------------------------------------------- #
# Text helpers
# --------------------------------------------------------------------------- #


def cap_text(text: str, limit: int, note: str = "\n\n[… truncated]") -> str:
    value = str(text or "")
    if len(value) <= limit:
        return value
    return value[: max(0, limit - len(note))].rstrip() + note


def short(text: Any, limit: int = 200) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def strip_markdown(text: str) -> str:
    value = _MD_LINK_RE.sub(r"\1", str(text or ""))
    value = _MD_EMPHASIS_RE.sub("", value)
    return " ".join(value.split())


def first_paragraph(text: str, limit: int = MAX_GOAL_CHARS) -> str:
    """The first paragraph of a markdown document that is not a heading, a comment,
    a code fence or a list — flattened to one line and capped."""
    _meta, body = parse_frontmatter(text or "")
    body = _HTML_COMMENT_RE.sub("", body)
    lines: list[str] = []
    in_fence = False
    for raw in body.split("\n"):
        line = raw.rstrip()
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not stripped:
            if lines:
                break
            continue
        if _HEADING_RE.match(line) or stripped.startswith(("<", "|", "---", "===")):
            if lines:
                break
            continue
        if stripped.startswith(("- ", "* ", "+ ", "> ")) or re.match(r"^\d+[.)]\s", stripped):
            if lines:
                break
            lines.append(stripped.lstrip("-*+> ").strip())
            continue
        lines.append(stripped)
    return short(strip_markdown(" ".join(lines)), limit)


def sections(markdown: str) -> list[tuple[str, str]]:
    """``[(heading, body)]`` split on ``#``/``##``/``###`` headings.

    Text before the first heading comes back under the heading ``""``.
    """
    text = (markdown or "").replace("\r\n", "\n")
    out: list[tuple[str, str]] = []
    matches = list(_SECTION_RE.finditer(text))
    if not matches:
        body = text.strip()
        return [("", body)] if body else []
    preamble = text[: matches[0].start()].strip()
    if preamble:
        out.append(("", preamble))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[match.end():end].strip()
        out.append((match.group(2).strip(), body))
    return out


def memories_from_markdown(
    text: str, *, source_file: str, key_prefix: str = "", pinned: bool = False, fallback_key: str = ""
) -> list[ImportedMemory]:
    """One memory per ``##`` section of a MEMORY.md; a file with no headings is one memory."""
    out: list[ImportedMemory] = []
    for heading, body in sections(text):
        content = cap_text(body, MAX_MEMORY_CHARS)
        if not content.strip():
            continue
        key = heading or fallback_key or Path(source_file).stem
        if key_prefix:
            key = f"{key_prefix}: {key}"
        out.append(ImportedMemory(key=key[:120], content=content, pinned=pinned, source_file=source_file))
    return out


def slugify(value: str) -> str:
    lowered = re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower())
    return re.sub(r"-{2,}", "-", lowered).strip("-")[:60].strip("-") or "skill"


def norm_role(value: Any) -> str | None:
    role = str(value or "").strip().lower()
    if role in ("user", "human"):
        return "user"
    if role in ("assistant", "ai", "model", "agent", "bot"):
        return "assistant"
    if role == "system":
        return "system"
    return None


def text_of_content(content: Any) -> str:
    """Flatten a message ``content`` — a string or a list of blocks — to text.

    ``tool_use``/``function_call`` blocks become ``[tool: name]`` lines, ``tool_result``
    blocks ``[tool result]`` and images ``[image]`` (§33.1); unknown blocks are ignored.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, dict):
        return text_of_content([content])
    if not isinstance(content, list):
        return str(content).strip()
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            if block.strip():
                parts.append(block.strip())
            continue
        if not isinstance(block, dict):
            continue
        kind = str(block.get("type") or "").lower()
        if kind in ("text", "input_text", "output_text", "markdown"):
            text = str(block.get("text") or block.get("content") or "").strip()
            if text:
                parts.append(text)
        elif kind in ("tool_use", "function_call", "tool_call"):
            name = str(block.get("name") or (block.get("function") or {}).get("name") or "tool").strip()
            parts.append(f"[tool: {name}]")
        elif kind in ("tool_result", "function_call_output", "function_result"):
            parts.append("[tool result]")
        elif kind in ("image", "input_image", "image_url"):
            parts.append("[image]")
        elif kind in ("thinking", "redacted_thinking", "reasoning"):
            continue
        elif "text" in block and isinstance(block["text"], str):
            if block["text"].strip():
                parts.append(block["text"].strip())
    return "\n".join(parts).strip()


def only_tool_results(content: Any) -> bool:
    """Whether a message's content is nothing but tool results (folded away, §33.1)."""
    if not isinstance(content, list) or not content:
        return False
    kinds = {str(b.get("type") or "").lower() for b in content if isinstance(b, dict)}
    return bool(kinds) and kinds <= {"tool_result", "function_call_output", "function_result"}


def trim_messages(messages: list[dict[str, Any]], limit: int = MAX_SESSION_MESSAGES) -> list[dict[str, Any]]:
    return messages[-limit:] if limit and len(messages) > limit else messages


def message(role: str, content: str, ts: Any = None) -> dict[str, Any]:
    return {"role": role, "content": cap_text(str(content or "").strip(), MAX_MESSAGE_CHARS), "ts": stamp(ts)}


def merge_assistant_lines(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold consecutive assistant entries into one turn.

    Claude Code writes one JSONL line per content block and Codex one ``response_item``
    per function call, so a single assistant turn arrives as several lines: the text,
    then ``[tool: …]`` for each call. One transcript entry per turn reads far better.
    """
    out: list[dict[str, Any]] = []
    for item in messages:
        if out and item.get("role") == "assistant" and out[-1].get("role") == "assistant":
            joined = f"{out[-1]['content']}\n{item['content']}".strip()
            out[-1]["content"] = cap_text(joined, MAX_MESSAGE_CHARS)
            out[-1]["ts"] = item.get("ts") or out[-1].get("ts")
            continue
        out.append(dict(item))
    return out


def first_user_line(messages: list[dict[str, Any]], limit: int = 80) -> str:
    for item in messages:
        if item.get("role") == "user" and str(item.get("content") or "").strip():
            text = str(item["content"]).strip()
            if text.startswith("[tool"):
                continue
            return short(text.split("\n", 1)[0], limit)
    return ""


def tier_for_model(model: str) -> str:
    """The GrokPot tier a source model maps to (§33.1): opus → frontier, sonnet →
    standard, haiku → fast; the obvious hints of every other vendor, else standard."""
    text = str(model or "").strip().lower()
    if not text or text in ("inherit", "default", "auto"):
        return "standard"
    if text.startswith(("local:", "ollama", "lmstudio", "llama", "llama.cpp")):
        return "local"
    if any(hint in text for hint in ("haiku", "mini", "nano", "flash", "lite", "-8b", "-7b", "-3b", "-1b")):
        return "fast"
    if any(hint in text for hint in ("opus", "gpt-5", "o3", "o1", "-pro", "ultra", "codex", "large")):
        return "frontier"
    return "standard"


# --------------------------------------------------------------------------- #
# Schedules
# --------------------------------------------------------------------------- #

_DOW = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}
_EVERY_RE = re.compile(r"^every\s+(\d+)?\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days|w|week|weeks)$")
_AT_RE = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$")


def cron_from_schedule(value: Any) -> tuple[str, str]:
    """``(cron_expr, note)`` for a schedule written any of the ways the tools write them.

    A 5-field cron string is kept, ``{kind: "cron", expr}`` unwrapped, ``{kind: "every",
    everyMs}`` and ``every 30m`` / ``hourly`` / ``daily 09:00`` / ``weekly mon 09:00``
    converted; anything else comes back as ``("", <why>)`` so the caller can warn.
    """
    if isinstance(value, dict):
        kind = str(value.get("kind") or value.get("type") or "").lower()
        if kind == "cron" or value.get("expr") or value.get("cron"):
            return cron_from_schedule(str(value.get("expr") or value.get("cron") or ""))
        if kind == "every" or value.get("everyMs") is not None or value.get("every_ms") is not None:
            raw = value.get("everyMs", value.get("every_ms"))
            try:
                millis = int(raw)
            except (TypeError, ValueError):
                return "", f"unusable interval {raw!r}"
            return _cron_from_minutes(millis // 60_000, f"every {millis} ms")
        if kind == "at" or value.get("at"):
            return "", f"one-off schedule ({value.get('at')}) is not a recurring job"
        return "", f"unrecognised schedule {short(json.dumps(value, default=str), 80)}"
    text = " ".join(str(value or "").strip().lower().split())
    if not text:
        return "", "no schedule"
    if len(text.split()) == 5 and _looks_like_cron(text):
        return text, ""
    if text in ("hourly", "every hour"):
        return "0 * * * *", ""
    if text in ("daily", "every day", "nightly"):
        return "0 9 * * *" if text != "nightly" else "0 0 * * *", ""
    if text in ("weekly", "every week"):
        return "0 9 * * 1", ""
    if text in ("monthly", "every month"):
        return "0 9 1 * *", ""
    every = _EVERY_RE.match(text)
    if every:
        amount = int(every.group(1) or 1)
        unit = every.group(2)
        if unit.startswith("m"):
            return _cron_from_minutes(amount, text)
        if unit.startswith("h"):
            return _cron_from_minutes(amount * 60, text)
        if unit.startswith("d"):
            return ("0 0 * * *", "") if amount == 1 else ("", f"'{text}' is not a cron-shaped interval")
        return ("0 9 * * 1", "") if amount == 1 else ("", f"'{text}' is not a cron-shaped interval")
    words = text.replace(",", " ").split()
    head = words[0]
    if head in ("daily", "every", "weekly", "weekdays", "at") or head in _DOW or head[:3] in _DOW:
        return _cron_from_words(words, text)
    return "", f"could not convert the schedule '{short(text, 60)}' to cron"


def schedule_text(value: Any) -> str:
    """A schedule as the user would write it, for notes and warnings."""
    if isinstance(value, dict):
        kind = str(value.get("kind") or value.get("type") or "").lower()
        if kind == "cron" or value.get("expr") or value.get("cron"):
            return str(value.get("expr") or value.get("cron") or "")
        raw = value.get("everyMs", value.get("every_ms"))
        if raw is not None:
            try:
                millis = int(raw)
            except (TypeError, ValueError):
                return json.dumps(value, default=str)
            return f"every {millis // 60_000} min" if millis and millis % 60_000 == 0 else f"every {millis} ms"
        if value.get("at"):
            return f"at {value['at']}"
        return json.dumps(value, default=str)
    return str(value or "").strip()


def _looks_like_cron(text: str) -> bool:
    return all(re.match(r"^[\d*,/\-A-Za-z?LW#]+$", part) for part in text.split())


def _cron_from_minutes(minutes: int, raw: str) -> tuple[str, str]:
    if minutes <= 0:
        return "", f"'{raw}' is too short for a cron schedule"
    if minutes < 60:
        return f"*/{minutes} * * * *", ""
    if minutes % 60 == 0:
        hours = minutes // 60
        if hours == 1:
            return "0 * * * *", ""
        if hours <= 23:
            return f"0 */{hours} * * *", ""
        if hours == 24:
            return "0 0 * * *", ""
        if hours % 24 == 0 and hours // 24 == 7:
            return "0 0 * * 1", ""
    return "", f"'{raw}' does not map onto a cron schedule — set it by hand"


def _cron_from_words(words: list[str], raw: str) -> tuple[str, str]:
    """``daily 09:00``, ``weekly mon 09:00``, ``weekdays 8am``, ``every monday at 9``."""
    hour, minute = 9, 0
    days: list[int] = []
    weekdays = False
    every_day = False
    for word in words:
        if word in ("every", "at", "on", "and", "daily", "day"):
            if word in ("daily", "day"):
                every_day = True
            continue
        if word == "weekdays":
            weekdays = True
            continue
        if word == "weekly":
            continue
        key = word[:3]
        if key in _DOW and word.startswith(key):
            days.append(_DOW[key])
            continue
        clock = _AT_RE.match(word)
        if clock:
            hour = int(clock.group(1))
            minute = int(clock.group(2) or 0)
            meridian = clock.group(3)
            if meridian == "pm" and hour < 12:
                hour += 12
            if meridian == "am" and hour == 12:
                hour = 0
            continue
        return "", f"could not convert the schedule '{short(raw, 60)}' to cron"
    if hour > 23 or minute > 59:
        return "", f"'{raw}' has an impossible time"
    if weekdays:
        return f"{minute} {hour} * * 1-5", ""
    if days:
        return f"{minute} {hour} * * {','.join(str(d) for d in sorted(set(days)))}", ""
    if every_day or "daily" in words or "every" in words:
        return f"{minute} {hour} * * *", ""
    return "", f"could not convert the schedule '{short(raw, 60)}' to cron"


# --------------------------------------------------------------------------- #
# SQLite (read-only, introspected)
# --------------------------------------------------------------------------- #


def sqlite_tables(path: Path | str | None, warnings: list[str] | None = None) -> dict[str, list[str]]:
    """``{table: [columns]}`` of a SQLite file, ``{}`` when it cannot be opened (warned)."""
    if not is_file(path):
        return {}
    out: dict[str, list[str]] = {}
    try:
        connection = sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error as exc:
        warn(warnings, f"could not open {display_path(path)}: {exc}")
        return {}
    try:
        names = [
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")
        ]
        for name in names:
            if name.startswith("sqlite_"):
                continue
            columns = [str(row[1]) for row in connection.execute(f'PRAGMA table_info("{name}")')]
            out[name] = columns
    except sqlite3.Error as exc:
        warn(warnings, f"could not inspect {display_path(path)}: {exc}")
    finally:
        connection.close()
    return out


def sqlite_rows(
    path: Path | str | None,
    sql: str,
    params: tuple[Any, ...] = (),
    warnings: list[str] | None = None,
    limit: int = 100_000,
) -> list[dict[str, Any]]:
    """Rows of one query as dicts; ``[]`` (warned) on any SQLite error."""
    if not is_file(path):
        return []
    try:
        connection = sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error as exc:
        warn(warnings, f"could not open {display_path(path)}: {exc}")
        return []
    try:
        connection.row_factory = sqlite3.Row
        cursor = connection.execute(sql, params)
        return [dict(row) for row in cursor.fetchmany(limit)]
    except sqlite3.Error as exc:
        warn(warnings, f"query on {display_path(path)} failed: {exc}")
        return []
    finally:
        connection.close()


def pick_column(columns: list[str], *wanted: str) -> str:
    """The first of ``wanted`` present in ``columns`` (case-insensitive), else ``""``."""
    lowered = {c.lower(): c for c in columns}
    for name in wanted:
        if name.lower() in lowered:
            return lowered[name.lower()]
    return ""


# --------------------------------------------------------------------------- #
# Git remotes and folders
# --------------------------------------------------------------------------- #

_REMOTE_SECTION_RE = re.compile(r'^\s*\[remote\s+"origin"\]\s*$')
_URL_LINE_RE = re.compile(r"^\s*url\s*=\s*(.+?)\s*$")


def git_remote(path: Path | str | None) -> dict[str, str]:
    """``{remote, branch, github_url}`` for a working copy; empty strings when it is not one.

    Reads ``.git/config`` and ``.git/HEAD`` directly (no subprocess); when ``.git`` is a
    file (a worktree) it asks ``git`` itself and tolerates git not being installed.
    """
    out = {"remote": "", "branch": "", "github_url": ""}
    if not path:
        return out
    root = Path(path)
    dot_git = root / ".git"
    try:
        exists = dot_git.exists()
    except OSError:
        return out
    if not exists:
        return out
    if dot_git.is_dir():
        out["remote"] = _origin_from_config(dot_git / "config")
        out["branch"] = _branch_from_head(dot_git / "HEAD")
    if not out["remote"] or not out["branch"]:
        out["remote"] = out["remote"] or _git_output(["git", "-C", str(root), "remote", "get-url", "origin"])
        out["branch"] = out["branch"] or _git_output(["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"])
    if out["remote"]:
        from ..github import html_url

        out["github_url"] = html_url(out["remote"])
    return out


def _origin_from_config(config_path: Path) -> str:
    text = read_text(config_path)
    in_origin = False
    for line in text.splitlines():
        if line.strip().startswith("["):
            in_origin = bool(_REMOTE_SECTION_RE.match(line))
            continue
        if in_origin:
            match = _URL_LINE_RE.match(line)
            if match:
                return match.group(1).strip()
    return ""


def _branch_from_head(head_path: Path) -> str:
    text = read_text(head_path).strip()
    if text.startswith("ref: refs/heads/"):
        return text[len("ref: refs/heads/"):].strip()
    return ""


def _git_output(argv: list[str]) -> str:
    try:
        completed = subprocess.run(argv, capture_output=True, text=True, timeout=5, check=False)  # noqa: S603
    except (OSError, subprocess.SubprocessError):
        return ""
    if completed.returncode != 0:
        return ""
    value = completed.stdout.strip()
    return "" if value == "HEAD" else value


def folder_stats(path: Path | str | None, max_files: int = STATS_MAX_FILES) -> dict[str, Any]:
    """``{path, files, bytes, large_files, exceeds_copy_limits, limits}`` of a folder
    (dependency folders skipped, walk bounded) — what the preview shows next to the
    "copy into GrokPot" option."""
    limits = copy_limits()
    out: dict[str, Any] = {"path": str(path or ""), "files": 0, "bytes": 0, "large_files": 0, "limits": limits}
    if not is_dir(path):
        out["exceeds_copy_limits"] = False
        return out
    files = 0
    total = 0
    large = 0
    capped = False
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            files += 1
            try:
                size = (Path(dirpath) / name).stat().st_size
            except OSError:
                continue
            total += size
            if size > limits["file_bytes"]:
                large += 1
            if files >= max_files:
                capped = True
                break
        if capped:
            break
    out["files"] = files
    out["bytes"] = total
    out["large_files"] = large
    if capped:
        out["capped"] = True
    out["exceeds_copy_limits"] = bool(
        capped or files > limits["files"] or total > limits["total_bytes"] or large > 0
    )
    return out


def copy_limits() -> dict[str, int]:
    """``{file_bytes, total_bytes, files}`` from the ``import_copy_max_*`` settings (0 = the default)."""
    from ... import config

    settings = config.get_settings()
    file_mb = int(getattr(settings, "import_copy_max_file_mb", 0) or 0)
    total_mb = int(getattr(settings, "import_copy_max_total_mb", 0) or 0)
    files = int(getattr(settings, "import_copy_max_files", 0) or 0)
    return {
        "file_bytes": file_mb * 1024 * 1024 if file_mb > 0 else COPY_MAX_FILE_BYTES,
        "total_bytes": total_mb * 1024 * 1024 if total_mb > 0 else COPY_MAX_TOTAL_BYTES,
        "files": files if files > 0 else COPY_MAX_FILES,
    }


def size_label(size_bytes: int | None) -> str:
    value = int(size_bytes or 0)
    if value >= 1024**3:
        return f"{value / 1024**3:.1f} GB"
    if value >= 1024**2:
        return f"{value / 1024**2:.0f} MB"
    return f"{max(0, value) // 1024} KB"


def looks_like_text(path: Path, limit: int = TEXT_SNIFF_BYTES) -> bool:
    """Whether a file is small text (by suffix, else by sniffing for NUL bytes)."""
    try:
        if path.stat().st_size > limit:
            return False
        if path.suffix.lower() in TEXT_SUFFIXES or path.name in TEXT_SUFFIXES:
            return True
        with path.open("rb") as handle:
            head = handle.read(4096)
    except OSError:
        return False
    return b"\x00" not in head


def skill_folders(root: Path | str | None) -> list[Path]:
    """Every ``<root>/<name>/SKILL.md`` folder."""
    return [entry for entry in list_dirs(root) if (entry / "SKILL.md").is_file()]


def mcp_from_mapping(prefix: str, servers: Any) -> list[ImportedMcp]:
    """``{name: {command, args, env} | {url, headers, type}}`` -> records (§33.1)."""
    out: list[ImportedMcp] = []
    if not isinstance(servers, dict):
        return out
    for name, spec in servers.items():
        if not isinstance(spec, dict):
            continue
        url = str(spec.get("url") or spec.get("serverUrl") or "").strip()
        command = str(spec.get("command") or "").strip()
        if not url and not command:
            continue
        kind = str(spec.get("type") or spec.get("transport") or "").lower()
        transport = "http" if url or kind in ("http", "sse", "streamable-http") else "stdio"
        args = spec.get("args")
        env = spec.get("env")
        headers = spec.get("headers")
        out.append(
            ImportedMcp(
                id=f"{prefix}-{slugify(str(name))}",
                name=str(name),
                transport=transport,
                command=command,
                args=[str(a) for a in args] if isinstance(args, list) else [],
                env={str(k): str(v) for k, v in env.items()} if isinstance(env, dict) else {},
                url=url,
                headers={str(k): str(v) for k, v in headers.items()} if isinstance(headers, dict) else {},
            )
        )
    return out


# --------------------------------------------------------------------------- #
# The "already imported" markers (<data_dir>/imports.json, §33.2.8)
# --------------------------------------------------------------------------- #


def markers_path() -> Path:
    return config.data_dir() / MARKERS_FILE


def read_markers() -> list[dict[str, Any]]:
    path = markers_path()
    try:
        if not path.is_file():
            return []
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("could not read %s: %s", path, exc)
        return []
    if isinstance(parsed, dict):
        parsed = parsed.get("imports")
    return [row for row in (parsed or []) if isinstance(row, dict)] if isinstance(parsed, list) else []


def write_markers(rows: list[dict[str, Any]]) -> None:
    path = markers_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(json.dumps(rows, indent=2, default=str), encoding="utf-8")
    temporary.replace(path)


def marker_for(source: str, candidate_id: str) -> dict[str, Any] | None:
    """``{project_id, at, name}`` of the latest import of this candidate, or ``None``."""
    latest_row: dict[str, Any] | None = None
    for row in read_markers():
        if str(row.get("source")) == source and str(row.get("candidate_id")) == str(candidate_id):
            latest_row = row
    if latest_row is None:
        return None
    return {
        "project_id": int(latest_row.get("project_id") or 0),
        "at": latest_row.get("imported_at"),
        "imported_at": latest_row.get("imported_at"),
        "name": latest_row.get("name"),
    }


def add_marker(source: str, candidate_id: str, project_id: int, name: str) -> dict[str, Any]:
    row = {
        "source": source,
        "candidate_id": str(candidate_id),
        "project_id": int(project_id),
        "name": name,
        "imported_at": datetime.now(timezone.utc).isoformat(),
    }
    rows = read_markers()
    rows.append(row)
    write_markers(rows)
    return row


def forget_marker(project_id: int) -> bool:
    rows = read_markers()
    kept = [row for row in rows if int(row.get("project_id") or 0) != int(project_id)]
    if len(kept) == len(rows):
        return False
    write_markers(kept)
    return True


def stamp_candidates(candidates: list[Candidate]) -> list[Candidate]:
    """Fill ``already_imported`` on every candidate from the markers file."""
    markers = read_markers()
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for row in markers:
        by_key[(str(row.get("source")), str(row.get("candidate_id")))] = row
    for candidate in candidates:
        row = by_key.get((candidate.source, candidate.id))
        candidate.already_imported = (
            {
                "project_id": int(row.get("project_id") or 0),
                "at": row.get("imported_at"),
                "imported_at": row.get("imported_at"),
                "name": row.get("name"),
            }
            if row
            else None
        )
    return candidates
