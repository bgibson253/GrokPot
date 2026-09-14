"""Small adapters for established CLIs, using the normal command sandbox."""
from __future__ import annotations

import json
from typing import Any

from . import toolkit
from .tools import ToolContext, _resolve, _schema, _truncate, run_command

CLI_VERSIONS = {"rg": "--version", "jq": "--version", "ffprobe": "-version"}
MAX_OUTPUT = 16000


async def _run(ctx: ToolContext, argv: list[str], stdin: str = ""):
    # Relative file arguments work on both the host and the Docker workspace mount.
    return await run_command(argv, cwd=ctx.workspace(), env=ctx.shell_env(),
                             timeout=30, workspace_for_docker=ctx.workspace(),
                             stdin=stdin, task_id=ctx.task_id)


def _output(result, binary: str, *, no_matches: bool = False) -> str:
    if result.error:
        return f"[error] {result.error}"
    if result.timed_out:
        return f"[error] {binary} exceeded 30 seconds and was killed."
    if no_matches and result.exit_code == 1:
        return "No matches."
    if result.exit_code:
        detail = _truncate(result.stderr or result.stdout, 2000, "error")
        return f"[error] {binary} exited {result.exit_code}: {detail}"
    return _truncate(result.stdout or "(no output)", MAX_OUTPUT, binary)


def _path(ctx: ToolContext, value: Any, *, directory: bool = False) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("path must be a nonempty workspace-relative path")
    path = _resolve(ctx, value)
    if not path.is_file() and not (directory and path.is_dir()):
        raise ValueError(f"No such {'file or directory' if directory else 'file'}: {value}")
    return "./" + path.relative_to(ctx.workspace().resolve()).as_posix()


async def _status(ctx: ToolContext, args: dict[str, Any]) -> str:
    entries = []
    for binary, flag in CLI_VERSIONS.items():
        try:
            result = await _run(ctx, [binary, flag])
            available = not result.error and not result.timed_out and result.exit_code == 0
            entries.append({"binary": binary, "available": bool(available),
                            "detail": ((result.stdout or result.stderr).splitlines() or [""])[0][:300]
                            if available else _output(result, binary)})
        except FileNotFoundError:
            entries.append({"binary": binary, "available": False,
                            "detail": "Not installed on the execution PATH."})
    return json.dumps({"tools": entries, "note": "Checks the configured shell backend; host installations do not imply Docker availability."})


async def _search(ctx: ToolContext, args: dict[str, Any]) -> str:
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("pattern must be a nonempty string")
    path = _path(ctx, args.get("path", "."), directory=True)
    argv = ["rg", "--no-config", "--color", "never", "--line-number", "--with-filename",
            "--max-count", "100", "--max-columns", "500", "--max-filesize", "2M"]
    if args.get("literal", False):
        argv.append("--fixed-strings")
    if args.get("ignore_case", False):
        argv.append("--ignore-case")
    argv += ["--", pattern, path]
    return _output(await _run(ctx, argv), "rg", no_matches=True)


async def _json(ctx: ToolContext, args: dict[str, Any]) -> str:
    query = args.get("filter")
    if not isinstance(query, str) or not query:
        raise ValueError("filter must be a nonempty jq expression")
    has_path, has_data = "path" in args, "data" in args
    if has_path == has_data:
        raise ValueError("Provide exactly one of path or data")
    argv = ["jq", "--monochrome-output", "--", query]
    stdin = ""
    if has_path:
        argv.append(_path(ctx, args["path"]))
    else:
        stdin = json.dumps(args["data"], allow_nan=False)
    return _output(await _run(ctx, argv, stdin), "jq")


async def _media(ctx: ToolContext, args: dict[str, Any]) -> str:
    path = _path(ctx, args.get("path"))
    argv = ["ffprobe", "-v", "error", "-protocol_whitelist", "file",
            "-show_format", "-show_streams", "-of", "json", path]
    return _output(await _run(ctx, argv), "ffprobe")


def _register(name, description, properties, required, handler):
    async def wrapped(ctx, args):
        try:
            return await handler(ctx, args)
        except FileNotFoundError:
            return "[error] Required CLI is unavailable on the execution PATH. Use cli_status; install it in the configured host or Docker environment."
        except (ValueError, TypeError) as exc:
            return f"[error] {exc}"
    # Preserve normal approval policy: jq expressions and media parsers are programs.
    toolkit.register(_schema(name, description, properties, required), wrapped,
                     kinds=("worker", "lead", "administrator"), group="shell")


_register("cli_status", "Check availability and versions of ripgrep, jq and ffprobe in the configured shell backend.", {}, [], _status)
_register("search_files", "Search workspace files using ripgrep. Respects ignore files, skips hidden files and does not follow directory symlinks. Output is capped.",
          {"pattern": {"type": "string"}, "path": {"type": "string"},
           "literal": {"type": "boolean"}, "ignore_case": {"type": "boolean"}}, ["pattern"], _search)
_register("query_json", "Query JSON with jq. Supply filter and exactly one of a workspace file path or inline JSON data. Output is capped; execution times out after 30 seconds.",
          {"filter": {"type": "string"}, "path": {"type": "string"}, "data": {}}, ["filter"], _json)
_register("media_info", "Inspect a workspace media file using ffprobe; returns JSON format and stream metadata. Network protocols are disabled. Output is capped.",
          {"path": {"type": "string"}}, ["path"], _media)
