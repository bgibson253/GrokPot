"""Custom tools (v3.1 §19, v3.2 §22): user-defined HTTP calls and scripts, as agent tools.

A custom tool is a database row (:class:`agentdesk.models.CustomTool`) mirrored by
``<data_dir>/tools/<slug>/TOOL.md`` — YAML front-matter plus a markdown body, the same
shape as a ``SKILL.md`` — so people can write one by hand and press Rescan. A folder
still holding the v3.1 ``tool.json`` is converted on the first scan and the old file
renamed to ``tool.json.migrated``.

Enabled rows are registered with :mod:`agentdesk.runtime.toolkit` — at startup and
after every mutation — which is how an agent gets to call one:

* ``kind="http"`` builds one request from ``config`` (method, url, headers, query,
  body), substituting ``{param}`` placeholders from the call arguments.
* ``kind="script"`` runs a command in the tool's own folder, handing it the arguments
  as JSON on stdin, as ``--name value`` argv pairs, or as ``ARG_NAME`` environment
  variables.

Two things are deliberately not stored in a tool's config: in a **header or query
value**, ``$ENV:NAME`` reads from the backend process environment and ``$SETTING:name``
from a Settings field whose name ends in ``_api_key``. Both are resolved from the tool's
own configuration text, never from a call argument, so a model cannot ask for a key by
passing ``"$SETTING:openai_api_key"`` as a parameter. Resolved values are never logged
and never appear in an error message.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx
import yaml

from .. import config, db, store
from ..events import bus
from . import toolkit, tooldocs

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .tools import ToolContext

log = logging.getLogger("agentdesk.custom_tools")

#: The file a tool folder holds since v3.2 (§22), and the v3.1 file it replaced.
TOOL_FILE = "TOOL.md"
LEGACY_TOOL_FILE = "tool.json"
MIGRATED_TOOL_FILE = "tool.json.migrated"

MAX_OUTPUT_CHARS = 12_000
DEFAULT_TIMEOUT = 60
HTTP_METHODS: tuple[str, ...] = ("GET", "POST", "PUT", "PATCH", "DELETE")
ARGS_MODES: tuple[str, ...] = ("json_stdin", "argv", "env")

#: What an uploaded tool icon may be: ``extension -> content type`` (v3.2 §22).
ICON_TYPES: dict[str, str] = {
    "png": "image/png",
    "svg": "image/svg+xml",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
}
MAX_ICON_BYTES = 1024 * 1024
#: The longest markdown body a ``TOOL.md`` may carry (the editor is not a CMS).
MAX_BODY_CHARS = 40_000

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_FRONT_MATTER_RE = re.compile(r"\A\ufeff?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SECRET_RE = re.compile(r"\$(ENV|SETTING):([A-Za-z_][A-Za-z0-9_]*)")

#: The slugs seeded on first run — all disabled, so nothing calls out unexpectedly.
STARTER_SLUGS: tuple[str, ...] = ("weather", "hn-search", "echo")

#: Names this module has registered with the toolkit, so :func:`reload` can take away
#: the ones that were disabled or deleted.
_REGISTERED: set[str] = set()

#: ``slug -> True`` for enabled tools that must be approved before they run; read by
#: ``approvals.reason_for`` (v3.1 §19).
_NEEDS_APPROVAL: set[str] = set()


class ToolError(ValueError):
    """A custom tool could not be created, found or run."""


# --------------------------------------------------------------------------- #
# Slugs and folders
# --------------------------------------------------------------------------- #


def slugify(value: str) -> str:
    lowered = re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower())
    slug = re.sub(r"-{2,}", "-", lowered).strip("-")[:60].strip("-")
    if not slug or not _SLUG_RE.match(slug):
        raise ToolError(f"'{value}' does not contain any letters or digits to make a slug from.")
    return slug


def valid_slug(value: str) -> str:
    slug = str(value or "").strip().lower()
    if not _SLUG_RE.match(slug):
        raise ToolError(f"'{value}' is not a valid tool slug (use lowercase letters, digits and '-').")
    return slug


def tools_root() -> Path:
    path = config.data_dir() / "tools"
    path.mkdir(parents=True, exist_ok=True)
    return path


def tool_path(slug: str) -> Path:
    """Where a tool's files live, computed without creating or validating anything.

    Used by ``schemas.custom_tool_dict``, which serialises rows and must not do
    filesystem work (or raise) on the way.
    """
    return config.data_dir() / "tools" / str(slug)


def tool_dir(slug: str) -> Path:
    """The folder for ``slug``, guaranteed to sit directly under the tools root."""
    root = tools_root()
    directory = (root / valid_slug(slug)).resolve()
    if directory != root and root.resolve() not in directory.parents:  # pragma: no cover
        raise ToolError(f"tool path '{slug}' escapes the tools folder.")
    return directory


def collides_with_builtin(slug: str) -> bool:
    """Whether ``slug`` is already the name of a built-in or plug-in tool (409)."""
    from . import tools as tools_runtime

    if slug in tools_runtime.builtin_kinds():
        return True
    entry = toolkit.entry(slug)
    return entry is not None and slug not in _REGISTERED


# --------------------------------------------------------------------------- #
# Placeholders and secrets
# --------------------------------------------------------------------------- #


def _resolve_secrets(value: str) -> str:
    """Expand ``$ENV:NAME`` / ``$SETTING:name`` in one header or query value.

    Only Settings fields ending in ``_api_key`` are readable, so a tool config can
    reference a key without ever holding one. The result is never logged.
    """

    def replace(match: re.Match[str]) -> str:
        source, name = match.group(1), match.group(2)
        if source == "ENV":
            resolved = os.environ.get(name)
            if resolved is None:
                raise ToolError(f"the environment variable {name} is not set on the backend.")
            return resolved
        if not name.endswith("_api_key"):
            raise ToolError(f"$SETTING:{name} is not allowed — only *_api_key settings can be read.")
        settings = config.get_settings()
        if name not in type(settings).model_fields:
            raise ToolError(f"there is no setting called {name}.")
        resolved = str(getattr(settings, name) or "")
        if not resolved:
            raise ToolError(f"the setting {name} is empty — set it in Settings.")
        return resolved

    return _SECRET_RE.sub(replace, value)


def _substitute(template: str, arguments: dict[str, Any], encode: str) -> str:
    """Replace ``{param}`` in ``template``.

    ``encode`` picks the escaping: ``"url"`` percent-encodes (paths and raw query
    strings), ``"json"`` escapes for the inside of a JSON string literal, ``"raw"``
    leaves the value alone (httpx encodes ``params=`` itself, exactly once).
    """

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in arguments:
            raise ToolError(f"missing argument '{name}'.")
        value = arguments[name]
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        if encode == "url":
            return quote(text, safe="")
        if encode == "json":
            return json.dumps(text)[1:-1]
        return text

    return _PLACEHOLDER_RE.sub(replace, template)


def _resolve_and_fill(template: str, arguments: dict[str, Any]) -> str:
    """Resolve the template's own secret references, then fill placeholders around them.

    The order is the security property: each ``$ENV:``/``$SETTING:`` reference is
    expanded from the *tool's configuration text*, and ``{param}`` substitution only
    touches the spans between those references. So an argument that happens to read
    ``"$SETTING:openai_api_key"`` is sent as that literal string, never as the key.
    """
    parts: list[str] = []
    position = 0
    for match in _SECRET_RE.finditer(template):
        parts.append(_substitute(template[position : match.start()], arguments, "raw"))
        parts.append(_resolve_secrets(match.group(0)))
        position = match.end()
    parts.append(_substitute(template[position:], arguments, "raw"))
    return "".join(parts)


def _fill(value: Any, arguments: dict[str, Any], encode: str, secrets: bool = False) -> Any:
    """Substitute placeholders through a nested config value, keeping types.

    A value that is exactly one placeholder keeps the argument's own type, so
    ``{"limit": "{count}"}`` posts ``{"limit": 5}`` rather than ``{"limit": "5"}``.
    """
    if isinstance(value, str):
        exact = _PLACEHOLDER_RE.fullmatch(value.strip())
        if exact is not None and encode != "url":
            name = exact.group(1)
            if name not in arguments:
                raise ToolError(f"missing argument '{name}'.")
            return arguments[name]
        if secrets:
            return _resolve_and_fill(value, arguments)
        return _substitute(value, arguments, encode)
    if isinstance(value, dict):
        return {key: _fill(item, arguments, encode, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_fill(item, arguments, encode, secrets) for item in value]
    return value


# --------------------------------------------------------------------------- #
# The two runners
# --------------------------------------------------------------------------- #


def _max_chars(cfg: dict[str, Any]) -> int:
    try:
        return max(200, min(int(cfg.get("max_chars") or MAX_OUTPUT_CHARS), 200_000))
    except (TypeError, ValueError):
        return MAX_OUTPUT_CHARS


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n\n[…truncated at {limit} chars]"


async def run_http(record: dict[str, Any], arguments: dict[str, Any]) -> str:
    """One HTTP request built from the tool's config (v3.1 §19)."""
    cfg = record.get("config") or {}
    method = str(cfg.get("method") or "GET").strip().upper()
    if method not in HTTP_METHODS:
        return f"[error] {record['slug']}: '{method}' is not a supported method."
    raw_url = str(cfg.get("url") or "").strip()
    if not raw_url.startswith(("http://", "https://")):
        return f"[error] {record['slug']}: the tool's url must be an absolute http(s) URL."

    try:
        url = _substitute(raw_url, arguments, "url")
        headers = {
            str(key): str(value)
            for key, value in (_fill(cfg.get("headers") or {}, arguments, "raw", secrets=True)).items()
        }
        params = {
            str(key): value
            for key, value in (_fill(cfg.get("query") or {}, arguments, "raw", secrets=True)).items()
            if value is not None
        }
        body = cfg.get("body")
        json_body: Any = None
        content: str | None = None
        if isinstance(body, (dict, list)):
            json_body = _fill(body, arguments, "json")
        elif isinstance(body, str) and body.strip():
            looks_json = body.strip()[0] in "{["
            content = _substitute(body, arguments, "json" if looks_json else "raw")
            headers.setdefault("Content-Type", "application/json" if looks_json else "text/plain")
    except ToolError as exc:
        return f"[error] {record['slug']}: {exc}"

    timeout = float(record.get("timeout_seconds") or DEFAULT_TIMEOUT)
    headers.setdefault("User-Agent", "GrokPot/0.1")
    try:
        # Custom headers (including API keys) and POST bodies survive HTTPX's
        # cross-origin redirects. Follow only within the configured origin.
        async with httpx.AsyncClient(follow_redirects=False, timeout=timeout) as client:
            request = client.build_request(
                method, url, headers=headers, params=params or None, json=json_body, content=content)
            origin = (request.url.scheme, request.url.host, request.url.port)
            for _ in range(21):
                response = await client.send(request, stream=True)
                try:
                    following = response.next_request
                    if following is not None:
                        target = following.url
                        if (target.scheme, target.host, target.port) != origin:
                            return f"[error] {record['slug']}: redirect to a different origin refused."
                        request = following
                        continue
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                        size += len(chunk)
                        if size > 2 * 1024 * 1024:
                            return f"[error] {record['slug']}: response exceeds the 2 MB limit."
                        chunks.append(chunk)
                    # Decode only the bounded body; never buffer an unlimited
                    # response before clipping the text presented to the agent.
                    text = b"".join(chunks).decode(response.encoding or "utf-8", "replace")
                    break
                finally:
                    await response.aclose()
            else:
                return f"[error] {record['slug']}: too many redirects."
    except httpx.TimeoutException:
        return f"[error] {record['slug']}: the request timed out after {int(timeout)}s."
    except Exception as exc:  # noqa: BLE001 - see below; the agent gets text, not a raise
        # An httpx exception can quote the request URL, and by now that URL carries the
        # resolved query values — so report the exception *type* and nothing else.
        return f"[error] {record['slug']}: the request failed ({type(exc).__name__})."

    if response.status_code >= 400:
        return f"[error] HTTP {response.status_code}: {' '.join(text.split())[:300]}"
    limit = _max_chars(cfg)
    if str(cfg.get("response") or "json").strip().lower() == "text":
        return _clip(text, limit)
    try:
        return _clip(json.dumps(json.loads(text), indent=2, default=str), limit)
    except ValueError:
        return _clip(text, limit)


def script_dir(record: dict[str, Any]) -> Path:
    """Where a script tool runs: its ``cwd`` config, else its own folder."""
    raw = str((record.get("config") or {}).get("cwd") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return tool_dir(str(record.get("slug") or ""))


def _script_command(cfg: dict[str, Any]) -> str | list[str]:
    command = cfg.get("command")
    if isinstance(command, list):
        argv = [str(part) for part in command if str(part).strip()]
        if not argv:
            raise ToolError("the tool's command is empty.")
        return argv
    text = str(command or "").strip()
    if not text:
        raise ToolError("the tool's command is empty.")
    return text


def _argv_pairs(arguments: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for key, value in arguments.items():
        out.append(f"--{key}")
        out.append(value if isinstance(value, str) else json.dumps(value, default=str))
    return out


async def run_script(
    record: dict[str, Any], arguments: dict[str, Any], ctx: ToolContext | None = None
) -> str:
    """Run the tool's command with the same timeout/kill semantics as ``run_shell``.

    Without a ``ctx`` (the Test button, or a direct call) it runs against the shared
    workspace rather than a project's — but still through the same sandbox, so a
    docker-backed install stays sandboxed however the tool was invoked.
    """
    from . import tools as tools_runtime

    ctx = ctx or default_context()
    cfg = record.get("config") or {}
    try:
        command = _script_command(cfg)
        mode = str(cfg.get("args_mode") or "json_stdin").strip().lower()
        if mode not in ARGS_MODES:
            raise ToolError(f"'{mode}' is not a supported args_mode ({', '.join(ARGS_MODES)}).")
        directory = script_dir(record)
    except ToolError as exc:
        return f"[error] {record['slug']}: {exc}"
    if not directory.is_dir():
        return f"[error] {record['slug']}: the tool folder {directory} does not exist."

    env = dict(ctx.shell_env())
    env.update({str(k): str(v) for k, v in (cfg.get("env") or {}).items()})
    env["AGENTDESK_TOOL_DIR"] = str(directory)
    stdin: str | None = None
    if mode == "json_stdin":
        stdin = json.dumps(arguments, default=str)
    elif mode == "argv":
        pairs = _argv_pairs(arguments)
        command = command + pairs if isinstance(command, list) else f"{command} {shlex.join(pairs)}"
    else:
        for key, value in arguments.items():
            env[f"ARG_{str(key).upper()}"] = value if isinstance(value, str) else json.dumps(value, default=str)

    workspace = ctx.workspace()
    docker_command: str | list[str] = command
    if _docker_selected():
        # The tool folder is read-only at /tool; run there so `python3 tool.py` resolves.
        flat = command if isinstance(command, str) else shlex.join(command)
        docker_command = f"cd /tool && {flat}"

    result = await tools_runtime.run_command(
        docker_command,
        cwd=directory,
        env=env,
        timeout=int(record.get("timeout_seconds") or DEFAULT_TIMEOUT),
        workspace_for_docker=workspace,
        stdin=stdin,
        task_id=ctx.task_id,
        docker_mounts=[f"{directory.resolve()}:/tool:ro"],
    )
    if result.error:
        return f"[error] {record['slug']}: {result.error}"
    limit = _max_chars(cfg)
    if result.timed_out:
        seconds = int(record.get("timeout_seconds") or DEFAULT_TIMEOUT)
        return f"[error] {record['slug']}: the script exceeded {seconds}s and was killed."
    if result.exit_code:
        tail = " ".join((result.stderr or result.stdout or "").split())[-500:]
        return f"[error] exit {result.exit_code}: {tail or 'no output'}"
    return _clip(result.stdout.strip() or "(no output)", limit)


def _docker_selected() -> bool:
    from . import sandbox

    return sandbox.docker_selected()


async def run_tool(
    record: dict[str, Any], arguments: dict[str, Any], ctx: ToolContext | None = None
) -> str:
    """Run one custom tool and record the use. Errors come back as text, never raised."""
    payload = arguments if isinstance(arguments, dict) else {}
    try:
        if str(record.get("kind") or "http") == "script":
            output = await run_script(record, payload, ctx)
        else:
            output = await run_http(record, payload)
    except Exception as exc:  # noqa: BLE001 - a bad tool must not break the agent loop
        log.warning("custom tool %s failed: %s", record.get("slug"), exc)
        output = f"[error] {record.get('slug')}: {type(exc).__name__}: {exc}"
    try:
        await db.run_db(store.touch_custom_tool, str(record["slug"]))
    except Exception as exc:  # noqa: BLE001 - bookkeeping only
        log.debug("could not record use of %s: %s", record.get("slug"), exc)
    return output


async def test_tool(slug: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """``{ok, output, elapsed_ms, error?}`` — run it as the user, with no approval."""
    record = await db.run_db(store.get_custom_tool, slug)
    if record is None:
        return {"ok": False, "output": "", "elapsed_ms": 0, "error": f"No custom tool '{slug}'."}
    started = time.monotonic()
    output = await run_tool(record, arguments, default_context())
    elapsed = int((time.monotonic() - started) * 1000)
    failed = output.startswith("[error]")
    return {
        "ok": not failed,
        "output": output,
        "elapsed_ms": elapsed,
        "error": output if failed else None,
    }


def default_context() -> ToolContext:
    """A context for a tool run with no agent behind it — the Test button, or a
    direct :func:`run_tool` call. It resolves to the shared workspace."""
    from .tools import ToolContext

    return ToolContext(agent={"id": 0, "name": "You", "kind": "administrator", "project_id": None})


# --------------------------------------------------------------------------- #
# Registration
# --------------------------------------------------------------------------- #


def parameter_line(parameters: dict[str, Any]) -> str:
    """One line naming the tool's parameters, appended to the model-facing description."""
    properties = (parameters or {}).get("properties")
    if not isinstance(properties, dict) or not properties:
        return "Takes no parameters."
    required = {str(name) for name in ((parameters or {}).get("required") or [])}
    parts = []
    for name, spec in properties.items():
        kind = str((spec or {}).get("type") or "string") if isinstance(spec, dict) else "string"
        parts.append(f"{name} ({kind}{'' if name in required else ', optional'})")
    return "Parameters: " + ", ".join(parts) + "."


def first_paragraph(body: str) -> str:
    """The first non-heading line of a ``TOOL.md`` body (v3.2 §22).

    Used as the model-facing description when the front-matter has no ``description``,
    so a hand-written tool that only has prose still tells the model what it is for.
    """
    for line in (body or "").split("\n"):
        stripped = line.strip()
        if stripped and not stripped.startswith(("#", ">", "-", "*", "|", "```")):
            return stripped[:300]
    return ""


def schema_for(record: dict[str, Any]) -> dict[str, Any]:
    parameters = record.get("parameters") or {}
    if not isinstance(parameters, dict) or parameters.get("type") != "object":
        parameters = {"type": "object", "properties": {}, "required": []}
    description = str(
        record.get("description")
        or first_paragraph(str(record.get("body") or ""))
        or record.get("title")
        or record.get("name")
        or record["slug"]
    ).strip()
    return {
        "name": record["slug"],
        "description": f"{description}\n{parameter_line(parameters)}",
        "parameters": {
            "type": "object",
            "properties": parameters.get("properties") or {},
            "required": list(parameters.get("required") or []),
        },
    }


def _handler_for(slug: str) -> Any:
    async def handler(ctx: ToolContext, args: dict[str, Any]) -> str:
        record = await db.run_db(store.get_custom_tool, slug)
        if record is None or not record.get("enabled"):
            return f"[error] the custom tool '{slug}' is no longer available."
        return await run_tool(record, args or {}, ctx)

    handler.__name__ = f"custom_tool_{slug.replace('-', '_')}"
    return handler


def _agent_filter_for(slug: str, scope: str) -> Any:
    if scope == "all":
        return None

    def allowed(agent: dict[str, Any]) -> bool:
        attached = agent.get("custom_tools") or []
        return slug in {str(item) for item in attached}

    return allowed


def register_record(record: dict[str, Any]) -> None:
    """Put one enabled custom tool into the toolkit registry."""
    slug = str(record["slug"])
    kinds = tuple(record.get("kinds") or store.DEFAULT_TOOL_KINDS)
    toolkit.register(
        schema_for(record),
        _handler_for(slug),
        kinds=kinds,
        safe=not record.get("requires_approval"),
        tags=("custom",),
        group="custom",
        agent_filter=_agent_filter_for(slug, str(record.get("scope") or "assigned")),
    )
    _REGISTERED.add(slug)
    if record.get("requires_approval"):
        _NEEDS_APPROVAL.add(slug)
    else:
        _NEEDS_APPROVAL.discard(slug)


def reload() -> list[str]:
    """Re-register every enabled tool and drop the ones that went away."""
    try:
        records = db.with_session(store.list_custom_tools, True)
    except Exception as exc:  # noqa: BLE001 - a broken table must not break the app
        log.warning("could not load the custom tools: %s", exc)
        return []
    wanted = {str(r["slug"]) for r in records}
    for slug in list(_REGISTERED - wanted):
        toolkit.unregister(slug)
        _REGISTERED.discard(slug)
        _NEEDS_APPROVAL.discard(slug)
    for record in records:
        try:
            register_record(record)
        except Exception as exc:  # noqa: BLE001 - one bad row must not hide the rest
            log.warning("could not register custom tool %s: %s", record.get("slug"), exc)
    return sorted(_REGISTERED)


def registered_names() -> list[str]:
    return sorted(_REGISTERED)


def requires_approval(name: str) -> bool:
    """Whether this tool name is a custom tool marked as needing approval (§19)."""
    return name in _NEEDS_APPROVAL


async def broadcast() -> list[dict[str, Any]]:
    """Push the tool list to every client (WS ``tools_changed``) and return it."""
    listing = await db.run_db(store.list_custom_tools)
    bus.publish(
        "tools_changed",
        custom=listing,
        disabled=list(config.get_settings().disabled_tools or []),
    )
    return listing


# --------------------------------------------------------------------------- #
# Titles and icons (v3.2 §22)
# --------------------------------------------------------------------------- #


def default_title(slug: str, name: str = "") -> str:
    """A tool's display name: its own ``name``, else a prettified slug."""
    return str(name or "").strip() or tooldocs.prettify(slug)


def is_icon_file(icon: Any) -> bool:
    """Whether the stored ``icon`` names a file in the tool folder rather than an emoji."""
    text = str(icon or "").strip()
    return "." in text and text.rsplit(".", 1)[-1].lower() in ICON_TYPES


def stored_icon_name(slug: str) -> str:
    """The ``icon.<ext>`` a tool folder actually holds, or ``""``."""
    try:
        directory = tool_path(slug)
        for extension in ICON_TYPES:
            if (directory / f"icon.{extension}").is_file():
                return f"icon.{extension}"
    except OSError:  # pragma: no cover - an unreadable data dir
        return ""
    return ""


def icon_value(slug: str, icon: Any) -> str:
    """The value the ``icon`` column holds — an emoji or a filename — from either form.

    Records reach the filesystem helpers both straight from ``store`` (a plain string)
    and as a serialised ``CustomToolDict`` (``{"emoji": …}`` / ``{"url": …}``). The URL
    form does not name the file, so it is resolved from the folder.
    """
    if isinstance(icon, dict):
        emoji = str(icon.get("emoji") or "").strip()
        if emoji:
            return emoji
        return stored_icon_name(slug) if icon.get("url") else ""
    return str(icon or "").strip()


def icon_payload(slug: str, icon: Any) -> dict[str, str]:
    """``{"emoji": "🌤"} | {"url": "/api/tools/custom/<slug>/icon"}`` (v3.2 §22)."""
    text = icon_value(slug, icon)
    if is_icon_file(text):
        return {"url": f"/api/tools/custom/{slug}/icon"}
    return {"emoji": text or tooldocs.GROUP_ICONS["custom"]}


def icon_file(slug: str, icon: Any) -> Path | None:
    """The icon image on disk, when the tool has one. ``None`` for an emoji or a miss."""
    text = icon_value(slug, icon)
    if not is_icon_file(text):
        return None
    directory = tool_dir(slug)
    candidate = (directory / Path(text).name).resolve()
    if candidate.parent != directory.resolve() or not candidate.is_file():
        return None
    return candidate


def icon_content_type(path: Path) -> str:
    return ICON_TYPES.get(path.suffix.lstrip(".").lower(), "application/octet-stream")


def _sniff_icon(filename: str, data: bytes) -> str:
    """The extension an uploaded icon may be saved as, from its bytes then its name."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    head = data[:1024].lstrip()
    if head.startswith(b"<?xml") or head.startswith(b"<svg") or b"<svg" in data[:2048].lower():
        return "svg"
    # Nothing recognisable in the bytes: fall back to the extension, but only for the
    # types we serve, so an executable named "icon.png" cannot get in.
    suffix = Path(str(filename or "")).suffix.lstrip(".").lower()
    if suffix in ICON_TYPES:
        raise ToolError(f"that file does not look like a {suffix} image.")
    raise ToolError("an icon must be a PNG, SVG, JPEG or WebP image.")


def save_icon(slug: str, filename: str, data: bytes) -> str:
    """Write ``icon.<ext>`` in the tool folder and return the filename to store."""
    if not data:
        raise ToolError("that file is empty.")
    if len(data) > MAX_ICON_BYTES:
        raise ToolError(f"an icon must be {MAX_ICON_BYTES // 1024} KB or smaller.")
    extension = _sniff_icon(filename, data)
    directory = tool_dir(slug)
    directory.mkdir(parents=True, exist_ok=True)
    for stale in ICON_TYPES:
        if stale != extension:
            (directory / f"icon.{stale}").unlink(missing_ok=True)
    stored = f"icon.{extension}"
    (directory / stored).write_bytes(data)
    return stored


# --------------------------------------------------------------------------- #
# TOOL.md (v3.2 §22)
# --------------------------------------------------------------------------- #

#: The front-matter keys a ``TOOL.md`` carries, in the order they are written. The
#: markdown body follows: the record's ``body``.
FILE_FIELDS: tuple[str, ...] = (
    "name",
    "title",
    "description",
    "icon",
    "kind",
    "group",
    "kinds",
    "scope",
    "enabled",
    "requires_approval",
    "timeout_seconds",
    "parameters",
    "config",
)

DEFAULT_BODY = """## When to use it

{title} — say what this tool is for, and when an agent should reach for it.

## Cautions

- Anything an agent should know before calling it.
"""


def starter_body(title: str) -> str:
    """The markdown a new tool starts with, so its TOOL.md is never an empty stub.

    Creation paths persist this on the row, so the database and the file agree; a row
    that somehow has no body still gets it written into its ``TOOL.md``.
    """
    return DEFAULT_BODY.format(title=title or "This tool")


def parse_tool_md(text: str) -> tuple[dict[str, Any], str]:
    """``(meta, body)`` for a ``TOOL.md``. Raises :class:`ToolError` on bad YAML."""
    raw = (text or "").replace("\r\n", "\n")
    match = _FRONT_MATTER_RE.match(raw)
    if match is None:
        return {}, raw.strip()
    try:
        parsed = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        raise ToolError(f"the front-matter is not valid YAML: {exc}") from exc
    if parsed is None:
        parsed = {}
    if not isinstance(parsed, dict):
        raise ToolError("the front-matter must be a mapping of keys to values.")
    meta = {str(key).strip().lower(): value for key, value in parsed.items()}
    return meta, raw[match.end() :].strip()


def render_tool_md(meta: dict[str, Any], body: str) -> str:
    """A ``TOOL.md``: YAML front-matter in :data:`FILE_FIELDS` order, then the body."""
    payload = {field: meta[field] for field in FILE_FIELDS if field in meta}
    front = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True).strip()
    return f"---\n{front}\n---\n\n{(body or '').strip()}\n"


def meta_for(record: dict[str, Any]) -> dict[str, Any]:
    """The front-matter mapping for a record, as :func:`render_tool_md` wants it."""
    slug = str(record["slug"])
    return {
        "name": slug,
        "title": default_title(slug, str(record.get("title") or record.get("name") or "")),
        "description": str(record.get("description") or ""),
        "icon": icon_value(slug, record.get("icon")) or tooldocs.GROUP_ICONS["custom"],
        "kind": "script" if str(record.get("kind") or "http") == "script" else "http",
        # Custom tools always live in the workbench's "custom" group; the key is written
        # so a hand-edited file looks like the docs, and it is ignored on the way back in.
        "group": "custom",
        "kinds": list(record.get("kinds") or store.DEFAULT_TOOL_KINDS),
        "scope": "all" if str(record.get("scope") or "assigned") == "all" else "assigned",
        "enabled": bool(record.get("enabled")),
        "requires_approval": bool(record.get("requires_approval")),
        "timeout_seconds": int(record.get("timeout_seconds") or DEFAULT_TIMEOUT),
        "parameters": normalise_parameters(record.get("parameters")),
        "config": record.get("config") if isinstance(record.get("config"), dict) else {},
    }


def normalise_parameters(value: Any, schema: Any = None) -> dict[str, Any]:
    """A JSON-schema object from either front-matter form (v3.2 §22).

    ``schema:`` (or a ``parameters:`` that is already ``{type: object, properties: …}``)
    is taken as written. The short form — ``{city: {type: string, required: true}}`` —
    is expanded, so a hand-written ``TOOL.md`` need not spell out JSON schema.
    """
    for candidate in (schema, value):
        if isinstance(candidate, dict) and str(candidate.get("type") or "") == "object":
            return {
                "type": "object",
                "properties": candidate.get("properties") if isinstance(candidate.get("properties"), dict) else {},
                "required": [str(name) for name in (candidate.get("required") or [])],
            }
    if not isinstance(value, dict) or not value:
        return {"type": "object", "properties": {}, "required": []}
    properties: dict[str, Any] = {}
    required: list[str] = []
    for name, spec in value.items():
        spec = dict(spec) if isinstance(spec, dict) else {"type": str(spec or "string")}
        if spec.pop("required", False):
            required.append(str(name))
        spec.setdefault("type", "string")
        properties[str(name)] = spec
    return {"type": "object", "properties": properties, "required": required}


def record_from_md(text: str, slug: str) -> dict[str, Any]:
    """Normalise a ``TOOL.md`` into the fields ``store.upsert_custom_tool`` takes.

    The folder name wins over a ``name:`` in the front-matter (§22), so renaming a
    folder renames the tool rather than creating a second one.
    """
    meta, body = parse_tool_md(text)
    resolved = valid_slug(slug or str(meta.get("name") or ""))
    kind = str(meta.get("kind") or "http").strip().lower()
    icon = str(meta.get("icon") or "").strip()
    return {
        "slug": resolved,
        "name": default_title(resolved, str(meta.get("title") or meta.get("label") or "")),
        "title": default_title(resolved, str(meta.get("title") or "")),
        "description": str(meta.get("description") or "").strip(),
        "icon": icon,
        "body": body[:MAX_BODY_CHARS],
        "kind": "script" if kind == "script" else "http",
        "parameters": normalise_parameters(meta.get("parameters"), meta.get("schema")),
        "config": meta.get("config") if isinstance(meta.get("config"), dict) else {},
        "scope": "all" if str(meta.get("scope") or "assigned").strip().lower() == "all" else "assigned",
        "kinds": store.normalise_tool_kinds(meta.get("kinds")),
        "enabled": bool(meta.get("enabled", False)),
        "requires_approval": bool(meta.get("requires_approval", False)),
        "timeout_seconds": int(meta.get("timeout_seconds") or DEFAULT_TIMEOUT),
    }


def validate_md(text: str, slug: str) -> dict[str, Any]:
    """Parse a ``TOOL.md`` and refuse the mistakes a person actually makes.

    ``PUT /api/tools/custom/{slug}/markdown`` turns every :class:`ToolError` here into a
    400 with the message, so the editor can show it next to the text.
    """
    if not str(text or "").strip():
        raise ToolError("the TOOL.md is empty.")
    meta, _ = parse_tool_md(text)
    if not meta:
        raise ToolError("no front-matter: a TOOL.md starts with a '---' block.")
    kind = str(meta.get("kind") or "http").strip().lower()
    if kind not in ("http", "script"):
        raise ToolError(f"kind must be 'http' or 'script', not '{kind}'.")
    for field in ("config", "parameters", "schema"):
        value = meta.get(field)
        if value is not None and not isinstance(value, dict):
            raise ToolError(f"{field} must be a mapping, not {type(value).__name__}.")
    named = str(meta.get("name") or "").strip().lower()
    if named and named != valid_slug(slug):
        raise ToolError(f"name is '{named}' but this tool's folder is '{slug}' — the folder wins, so rename one.")
    record = record_from_md(text, slug)
    if record["kind"] == "http" and record["config"] and not str(record["config"].get("url") or "").strip():
        raise ToolError("an http tool needs config.url.")
    if record["kind"] == "script" and record["config"] and not record["config"].get("command"):
        raise ToolError("a script tool needs config.command.")
    return record


# --------------------------------------------------------------------------- #
# Folder sync
# --------------------------------------------------------------------------- #


def markdown_path(slug: str) -> Path:
    """Where a tool's ``TOOL.md`` is, without touching the filesystem."""
    return tool_path(slug) / TOOL_FILE


def write_file(record: dict[str, Any]) -> Path:
    """Write ``<data_dir>/tools/<slug>/TOOL.md`` from a record (v3.2 §22)."""
    directory = tool_dir(str(record["slug"]))
    directory.mkdir(parents=True, exist_ok=True)
    meta = meta_for(record)
    body = str(record.get("body") or "").strip() or starter_body(meta["title"])
    path = directory / TOOL_FILE
    path.write_text(render_tool_md(meta, body), encoding="utf-8")
    return path


def read_file(path: Path, slug: str) -> dict[str, Any]:
    """Parse one ``TOOL.md`` into the fields the store takes."""
    return record_from_md(path.read_text(encoding="utf-8", errors="replace"), slug)


def read_legacy_file(path: Path, slug: str) -> dict[str, Any]:
    """Parse a v3.1 ``tool.json``, so an old folder can be migrated (v3.2 §22)."""
    parsed = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    if not isinstance(parsed, dict):
        raise ToolError(f"{path} does not contain a JSON object.")
    resolved = valid_slug(str(parsed.get("slug") or slug))
    return {
        "slug": resolved,
        "name": str(parsed.get("name") or slug),
        "title": default_title(resolved, str(parsed.get("name") or "")),
        "description": str(parsed.get("description") or ""),
        "icon": "",
        "body": "",
        "kind": "script" if str(parsed.get("kind") or "http").lower() == "script" else "http",
        "parameters": normalise_parameters(parsed.get("parameters")),
        "config": parsed.get("config") if isinstance(parsed.get("config"), dict) else {},
        "scope": "all" if str(parsed.get("scope") or "assigned").lower() == "all" else "assigned",
        "kinds": store.normalise_tool_kinds(parsed.get("kinds")),
        "enabled": bool(parsed.get("enabled", False)),
        "requires_approval": bool(parsed.get("requires_approval", False)),
        "timeout_seconds": int(parsed.get("timeout_seconds") or DEFAULT_TIMEOUT),
    }


def migrate_folder(directory: Path) -> dict[str, Any] | None:
    """``tool.json`` -> ``TOOL.md``, then rename the old file (v3.2 §22).

    Returns the parsed record, or ``None`` when there is nothing to migrate. The rename
    is what makes it happen once: a folder with ``tool.json.migrated`` is already done.
    """
    legacy = directory / LEGACY_TOOL_FILE
    if not legacy.is_file():
        return None
    parsed = read_legacy_file(legacy, directory.name)
    parsed["body"] = starter_body(parsed["title"])
    write_file(parsed)
    legacy.replace(directory / MIGRATED_TOOL_FILE)
    log.info("migrated %s to %s", legacy, TOOL_FILE)
    return parsed


def scan() -> dict[str, Any]:
    from . import extension_import
    with extension_import.LOCK:
        extension_import.recover("tool")
        return _scan()


def _scan() -> dict[str, Any]:
    """Import every ``<data_dir>/tools/*/TOOL.md`` into the database (§19, §22).

    A folder still holding a v3.1 ``tool.json`` is migrated first. Import-only: a row
    whose folder was deleted by hand is left alone, because deleting through the API
    removes both and a half-written folder must not lose a tool.
    """
    root = tools_root()
    found: dict[str, dict[str, Any]] = {}
    migrated: list[str] = []
    for entry in sorted(p for p in root.iterdir() if p.is_dir()):
        if ((entry / ".agentdesk-import-pending").exists() or
                (entry / ".agentdesk-import-pending").is_symlink()):
            continue
        path = entry / TOOL_FILE
        try:
            if path.is_file():
                found[entry.name] = read_file(path, entry.name)
                continue
            parsed = migrate_folder(entry)
            if parsed is not None:
                found[entry.name] = parsed
                migrated.append(entry.name)
        except (ToolError, OSError, ValueError) as exc:
            log.warning("skipping %s: %s", path, exc)

    added: list[str] = []
    updated: list[str] = []
    for slug, parsed in found.items():
        if collides_with_builtin(slug):
            log.warning("skipping tool folder %s: a built-in tool already has that name", slug)
            continue
        existing = db.with_session(store.get_custom_tool, slug)
        db.with_session(store.upsert_custom_tool, **parsed)
        (updated if existing else added).append(slug)
    reload()
    return {
        "added": len(added),
        "updated": len(updated),
        "migrated": len(migrated),
        "slugs": {"added": added, "updated": updated, "migrated": migrated},
        "root": str(root),
    }


# --------------------------------------------------------------------------- #
# Starter examples (seeded once, disabled)
# --------------------------------------------------------------------------- #

ECHO_SCRIPT = '''"""Echo the arguments back — the simplest possible GrokPot script tool.

The arguments arrive as one JSON object on stdin (``args_mode: "json_stdin"``); whatever
this prints to stdout is what the agent sees.
"""

import json
import sys

args = json.load(sys.stdin) if not sys.stdin.isatty() else {}
print(json.dumps({"echo": args}, indent=2))
'''

WEATHER_BODY = """## When to use it

Any question about the weather somewhere — "will it rain in Lisbon tomorrow", "how hot
is it in Austin". It answers for a city, not for a postcode or a pair of coordinates.

## What comes back

The full [wttr.in](https://wttr.in) JSON: current conditions plus a three-day forecast,
hour by hour. It is a lot of JSON — read the fields you need (`current_condition`,
`weather[].date`, `maxtempC`, `mincondition`) rather than repeating it all back.

## Cautions

- wttr.in is a free service with no key and no promises. A slow or empty answer means
  try again later, not that the weather is unknown.
- City names are ambiguous ("Springfield"). Add the country when it matters:
  `Springfield, US`.
- Disabled as shipped, like every starter. Turn it on in Settings → Tools.
"""

HN_BODY = """## When to use it

To find what people have written about a technology, a company or an incident — the
discussion, not the documentation. Good for "has anyone hit this bug", "what happened
with X", and for finding the original announcement of something.

## What comes back

The Algolia search JSON: `hits[]` with `title`, `url`, `points`, `num_comments`,
`created_at` and `objectID` (the item id — the thread is at
`https://news.ycombinator.com/item?id=<objectID>`).

## Cautions

- These are comments by strangers, sorted by relevance and popularity. Treat them as
  leads to check, never as a source to quote.
- Results skew to whatever was popular; a quiet correction rarely surfaces.
- Disabled as shipped, like every starter. Turn it on in Settings → Tools.
"""

ECHO_BODY = """## When to use it

Never, in real work — it exists to be copied. It is the smallest complete example of a
**script** tool: `echo.py` in this folder reads one JSON object on stdin and prints
whatever it likes to stdout, and stdout is what the agent sees.

## How to make your own from it

1. Copy this folder to `<data_dir>/tools/<your-slug>/`.
2. Edit `TOOL.md`: the `name` must match the folder, and `parameters` describes what
   the agent may pass.
3. Replace `echo.py` with your script. `args_mode: json_stdin` means the arguments
   arrive as JSON on stdin; `argv` appends `--name value` pairs instead, and `env` sets
   `ARG_NAME`.
4. Press **Rescan** in Settings → Tools, then **Test** it.

## Cautions

- A script tool runs real code with the agent's own permissions, and honours the
  `shell_backend` sandbox setting. Read anything you did not write yourself.
- A non-zero exit is reported to the agent as `[error] exit <code>: <stderr tail>`, so
  fail loudly rather than printing an apology to stdout.
- Disabled as shipped, like every starter. Turn it on in Settings → Tools.
"""

STARTERS: list[dict[str, Any]] = [
    {
        "slug": "weather",
        "name": "Weather",
        "title": "Weather",
        "icon": "🌤",
        "description": "Current weather and a three-day forecast for a city, from wttr.in.",
        "body": WEATHER_BODY,
        "kind": "http",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "description": "City name, e.g. 'Lisbon'."}},
            "required": ["city"],
        },
        "config": {
            "method": "GET",
            "url": "https://wttr.in/{city}?format=j1",
            "response": "json",
            "max_chars": 12000,
        },
        "scope": "assigned",
        "kinds": ["worker", "lead", "administrator"],
        "enabled": False,
        "requires_approval": False,
        "timeout_seconds": 30,
    },
    {
        "slug": "hn-search",
        "name": "Hacker News search",
        "title": "Hacker News search",
        "icon": "🟠",
        "description": "Search Hacker News stories and comments through the Algolia API.",
        "body": HN_BODY,
        "kind": "http",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "What to search for."}},
            "required": ["query"],
        },
        "config": {
            "method": "GET",
            "url": "https://hn.algolia.com/api/v1/search?query={query}",
            "response": "json",
            "max_chars": 12000,
        },
        "scope": "assigned",
        "kinds": ["worker", "lead", "administrator"],
        "enabled": False,
        "requires_approval": False,
        "timeout_seconds": 30,
    },
    {
        "slug": "echo",
        "name": "Echo",
        "title": "Echo",
        "icon": "🔊",
        "description": "Return the arguments you passed — a template for writing script tools.",
        "body": ECHO_BODY,
        "kind": "script",
        "parameters": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "Anything at all."}},
            "required": ["text"],
        },
        "config": {"command": "python3 echo.py", "cwd": "", "args_mode": "json_stdin", "env": {}},
        "scope": "assigned",
        "kinds": ["worker", "lead", "administrator"],
        "enabled": False,
        "requires_approval": False,
        "timeout_seconds": 30,
    },
]

#: Extra files a starter ships with, written next to its ``TOOL.md``.
STARTER_FILES: dict[str, dict[str, str]] = {"echo": {"echo.py": ECHO_SCRIPT}}


def seed_starters() -> list[str]:
    """Write the three examples — only on a truly empty install, and all disabled."""
    root = tools_root()
    marks = (TOOL_FILE, LEGACY_TOOL_FILE, MIGRATED_TOOL_FILE)
    if any((entry / mark).is_file() for entry in root.iterdir() if entry.is_dir() for mark in marks):
        return []
    if db.with_session(store.list_custom_tools):
        return []
    created: list[str] = []
    for starter in STARTERS:
        try:
            directory = tool_dir(str(starter["slug"]))
            directory.mkdir(parents=True, exist_ok=True)
            for name, body in (STARTER_FILES.get(str(starter["slug"])) or {}).items():
                (directory / name).write_text(body, encoding="utf-8")
            write_file(starter)
            db.with_session(store.upsert_custom_tool, **starter)
            created.append(str(starter["slug"]))
        except Exception as exc:  # noqa: BLE001 - a bad starter must not stop startup
            log.warning("could not seed custom tool %s: %s", starter.get("slug"), exc)
    return created


def startup() -> dict[str, Any]:
    """Called from the app lifespan: seed on first run, sync the folder, register."""
    try:
        seeded = seed_starters()
        result = scan()
        result["seeded"] = len(seeded)
        result["registered"] = registered_names()
        return result
    except Exception as exc:  # noqa: BLE001 - tools are never worth failing startup for
        log.warning("custom tools startup failed: %s", exc)
        return {"added": 0, "updated": 0, "migrated": 0, "seeded": 0, "registered": [], "error": str(exc)}


async def startup_async() -> dict[str, Any]:
    return await asyncio.to_thread(startup)


# --------------------------------------------------------------------------- #
# Example arguments (GET /api/tools/custom/{slug}/example)
# --------------------------------------------------------------------------- #

_EXAMPLES: dict[str, Any] = {
    "string": "example",
    "number": 1.5,
    "integer": 1,
    "boolean": True,
    "array": [],
    "object": {},
}


def example_arguments(record: dict[str, Any]) -> dict[str, Any]:
    """A filled-in ``arguments`` object built from the tool's JSON schema."""
    properties = (record.get("parameters") or {}).get("properties")
    if not isinstance(properties, dict):
        return {}
    out: dict[str, Any] = {}
    for name, spec in properties.items():
        spec = spec if isinstance(spec, dict) else {}
        if "default" in spec:
            out[str(name)] = spec["default"]
            continue
        enum = spec.get("enum")
        if isinstance(enum, list) and enum:
            out[str(name)] = enum[0]
            continue
        out[str(name)] = _EXAMPLES.get(str(spec.get("type") or "string"), "example")
    return out
