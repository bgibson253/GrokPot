"""The ``chatgpt`` provider — **ChatGPT (Codex)** (SPEC-v3 §34.3).

The user's ChatGPT Plus/Pro/Business subscription as a model provider, reached through
OpenAI's own Codex app-server (:mod:`agentdesk.runtime.codexserver`). No API key is
pasted and no credentials are read: the sign-in lives in Codex's store, GrokPot only
drives the flow.

This provider is shaped differently from the other ten, and deliberately so. Codex is
not a chat completion endpoint — it is an agent. So:

* the whole conversation is rendered into **one Codex turn**: the system prompt as a
  leading ``<instructions>`` block, then the transcript, capped at
  :data:`PROMPT_CHARS` characters (the oldest turns drop first, the instructions never);
* GrokPot tools are registered as Codex dynamic tools. Calls run through the
  agent runner's existing dispatcher, with its task context and approval gates;
* the reply is the final agent message as :attr:`LLMReply.text` with no pending
  ``tool_calls``: dynamic tool calls have already executed during the Codex turn;
* every command Codex wants to run goes through :func:`approvals.gate_raw` first, with
  the ids from :mod:`agentdesk.runtime.agent_context`;
* it is a subscription, not metered, so usage rows carry ``cost_usd = 0`` and whatever
  token counts the turn reported.
"""

from __future__ import annotations

import logging
import hashlib
import re
import shutil
import tempfile
from base64 import b64decode
from contextlib import suppress
from pathlib import Path
from typing import Any

from .. import config
from ..runtime import agent_context, approvals, codexserver, text_stream
from .errors import from_exception
from . import effort as effort_mod
from datetime import datetime, timezone
from .base import (
    LLMProvider,
    LLMReply,
    ProviderError,
    ensure_can_see,
    is_part_list,
    messages_have_images,
    parts_of,
)

log = logging.getLogger("agentdesk.providers.chatgpt")

LABEL = "ChatGPT (Codex)"

#: How much of the conversation one Codex turn carries (§34.3). Not a setting: there is
#: nothing useful for a user to tune here, and Codex compacts its own context anyway.
PROMPT_CHARS = 80_000

#: The roles the transcript renders, and how each line is prefixed.
ROLE_PREFIX: dict[str, str] = {"user": "user", "assistant": "assistant", "system": "system"}

#: Extensions by media type, so ``localImage`` files look like what they are.
IMAGE_SUFFIX: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}


class ChatGPTProvider(LLMProvider):
    """Answer with the user's ChatGPT subscription, through the Codex app-server."""

    name = "chatgpt"
    label = LABEL
    #: There is no key to require and no base URL to configure — one sign-in per machine.
    requires_key = False

    def api_key(self) -> str:
        """Always empty: the catalog asks every provider for one, and there is none here."""
        return ""

    def base_url(self) -> str:
        """Not an HTTP provider — the app-server speaks JSON-RPC over a pipe."""
        return ""

    def configured(self) -> bool:
        """Codex is installed **and** ``account/read`` has reported an account. Never raises.

        Synchronous, so it reads only what the last ``account/read`` cached — the status
        endpoint and model discovery both refresh that, which is every path the UI takes.
        """
        try:
            return codexserver.installed() and codexserver.signed_in()
        except Exception as exc:  # noqa: BLE001 - "not configured" is the honest answer
            log.debug("could not tell whether ChatGPT is signed in: %s", exc)
            return False

    async def chat(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMReply:
        """One Codex turn in the calling agent's workspace; its agent message is the reply."""
        if messages_have_images(messages) and not codexserver.model_ids():
            # Only ``model/list`` knows which models read images (§34.3), and a fresh
            # backend may not have asked yet — learn before refusing.
            with suppress(codexserver.CodexError):
                await codexserver.models()
        ensure_can_see(self.name, model, messages)
        exhausted = quota_error(codexserver.rate_limits())
        if exhausted is not None:
            raise exhausted
        call = agent_context.get_call()
        prompt = render_prompt(system, messages)
        workspace = str(call.get("workspace") or "")
        dynamic_tools, tool_callback = _dynamic_tools(tools or [], agent_context.get_tool_executor())
        if dynamic_tools:
            prompt = (
                "GrokPot tools are available with the agentdesk_ prefix. Use these tools for "
                "projects, plans, agents, memory and other GrokPot operations. Tool results are "
                "authoritative; do not edit GrokPot's database or invent completed actions.\n\n" + prompt
            )
        folder: str | None = None
        try:
            images, folder = _write_images(messages)
            result = await codexserver.run_turn(
                prompt,
                model=model,
                cwd=workspace,
                effort=effort_mod.for_codex(effort_mod.current()) or str(config.get_settings().codex_effort or ""),
                images=images,
                approvals=_bridge(call),
                dynamic_tools=dynamic_tools,
                tool_callback=tool_callback,
                on_text=text_stream.callback(),
            )
        except codexserver.CodexTurnTimeout as exc:
            # Do not replay an entire agent turn automatically: its tools may have
            # already changed files or external state before the deadline.
            raise ProviderError(
                "GrokPot stopped the Codex task at its execution time limit. "
                "Completed work may be saved; ask the agent to inspect it and continue.",
                kind="turn_timeout", status=504, raw=str(exc),
            ) from exc
        except codexserver.CodexError as exc:
            raise from_exception(exc, opaque=True) from exc
        finally:
            if folder:
                shutil.rmtree(folder, ignore_errors=True)
        if result.status != "completed":
            raise ProviderError("Codex did not complete this turn. Check the account and retry.", kind="unknown")
        if re.match(r"^\s*(?:you(?:\'ve| have) (?:hit|reached|exceeded) (?:your |the )?usage limit|usage limit (?:reached|exceeded))\b", result.text, re.I):
            raise ProviderError("ChatGPT usage limit reached. Wait for the subscription limit to reset, then retry.", kind="quota")
        note = f"Codex ran: {', '.join(result.items[:5])}" if result.items else ""
        return LLMReply(text=result.text, tool_calls=[], raw=result, note=note, usage=result.usage)


def _dynamic_tools(schemas: list[dict[str, Any]], executor: agent_context.ToolExecutor | None) -> tuple[list[dict[str, Any]], Any]:
    if not schemas:
        return [], None
    if executor is None:
        raise ProviderError("GrokPot tool execution context is missing for the ChatGPT adapter.")
    names: dict[str, str] = {}
    specs = []
    for schema in schemas:
        name = str(schema.get("name") or "")
        if not name:
            continue
        wire = "agentdesk_" + name
        if len(wire) > 64 or not re.fullmatch(r"[A-Za-z0-9_-]+", wire):
            wire = re.sub(r"[^A-Za-z0-9_-]", "_", wire)[:51] + "_" + hashlib.sha256(name.encode()).hexdigest()[:12]
        if wire in names:
            continue
        names[wire] = name
        specs.append({"type": "function", "name": wire,
                      "description": str(schema.get("description") or name),
                      "inputSchema": schema.get("parameters") or {"type": "object", "properties": {}}})

    async def invoke(request: dict[str, Any]) -> str:
        return await executor(names[request["tool"]], request["arguments"], request["callId"])

    return specs, invoke


# --------------------------------------------------------------------------- #
# The prompt
# --------------------------------------------------------------------------- #


def render_prompt(system: str, messages: list[dict[str, Any]]) -> str:
    """The conversation as one Codex prompt (§34.3).

    ``<instructions>`` first — it is who the agent is, and it must survive the cap —
    then the transcript oldest-last-in, with tool results folded in as
    ``[tool <name>] …`` because Codex has no tool-result role to put them in.
    """
    head = f"<instructions>\n{str(system or '').strip()}\n</instructions>" if str(system or "").strip() else ""
    lines = [line for line in (_render(message) for message in messages or []) if line]
    budget = max(0, PROMPT_CHARS - len(head) - 2)
    kept: list[str] = []
    used = 0
    for line in reversed(lines):  # the oldest turns are the ones to drop
        cost = len(line) + 2
        if used + cost > budget and kept:
            kept.append("[earlier turns omitted]")
            break
        used += cost
        kept.append(line)
    body = "\n\n".join(reversed(kept))
    return "\n\n".join(part for part in (head, body) if part)


def _render(message: dict[str, Any]) -> str:
    """One transcript line: ``user: …`` / ``assistant: …`` / ``[tool x] …``."""
    role = str(message.get("role") or "user").strip().lower()
    text = _text_of(message.get("content"))
    if role == "tool":
        name = str(message.get("name") or "tool").strip() or "tool"
        return f"[tool {name}] {text}".strip() if text else ""
    calls = message.get("tool_calls") or []
    if role == "assistant" and calls and not text:
        # An assistant turn that only called tools: name them, so the story reads.
        named = ", ".join(str(call.get("name") or "?") for call in calls if isinstance(call, dict))
        return f"assistant: (used {named})" if named else ""
    if not text:
        return ""
    return f"{ROLE_PREFIX.get(role, role)}: {text}"


def _text_of(content: Any) -> str:
    """The text of a message; an image part becomes a marker (the file goes separately)."""
    if not is_part_list(content):
        return str(content or "").strip()
    chunks: list[str] = []
    for part in parts_of(content):
        if part.get("type") == "text" and str(part.get("text") or "").strip():
            chunks.append(str(part["text"]).strip())
        elif part.get("type") == "image":
            chunks.append("[image attached]")
    return "\n".join(chunks)


# --------------------------------------------------------------------------- #
# Images (§34.3): Codex reads them from disk, not from base64
# --------------------------------------------------------------------------- #


def _write_images(messages: list[dict[str, Any]]) -> tuple[list[str], str | None]:
    """Every image in the conversation as a temp file, plus the folder to delete after."""
    images: list[tuple[str, str]] = []
    for message in messages or []:
        content = message.get("content")
        if not is_part_list(content):
            continue
        for part in parts_of(content):
            if part.get("type") == "image" and part.get("data"):
                images.append((str(part.get("media_type") or "image/png"), str(part["data"])))
    if not images:
        return [], None
    folder = tempfile.mkdtemp(prefix="agentdesk-codex-")
    paths: list[str] = []
    for index, (media_type, data) in enumerate(images, start=1):
        suffix = IMAGE_SUFFIX.get(media_type.lower(), ".png")
        path = Path(folder) / f"image-{index}{suffix}"
        try:
            path.write_bytes(b64decode(data, validate=False))
        except (ValueError, OSError) as exc:
            shutil.rmtree(folder, ignore_errors=True)
            raise ProviderError(f"Could not hand the image to Codex: {exc}") from exc
        paths.append(str(path))
    return paths, folder


# --------------------------------------------------------------------------- #
# The approval bridge (§34.2/§34.3)
# --------------------------------------------------------------------------- #

#: ``*/requestApproval`` methods that are about running something, rather than writing.
RUN_METHODS: tuple[str, ...] = ("commandExecution",)


def _bridge(call: dict[str, Any]) -> Any:
    """The callback :func:`codexserver.run_turn` answers approval requests with.

    ``accept`` when the user approves (or ``approval_mode`` is ``off``, where
    :func:`approvals.reason_for` gates nothing), ``decline`` otherwise — a denial, a
    timeout, or an agent-less call that has nobody to ask.
    """

    async def decide(request: dict[str, Any]) -> str:
        arguments = _request_arguments(request)
        agent_id = call.get("agent_id")
        project = await _project_name(call.get("project_id"))
        reason = approvals.reason_for(approvals.CODEX_TOOL, arguments, project)
        if reason is None:
            return codexserver.ACCEPT
        if not agent_id:
            # A bare ping (``/api/models/test``) has no agent to attach an approval to,
            # and inventing one would be worse than saying no.
            log.info("declining a Codex approval request with no agent: %s", reason)
            return codexserver.DECLINE
        blocked = await approvals.gate_raw(
            agent_id=int(agent_id),
            agent_name=str(call.get("agent_name") or ""),
            project_id=call.get("project_id"),
            task_id=call.get("task_id"),
            tool=approvals.CODEX_TOOL,
            arguments=arguments,
            reason=reason,
        )
        return codexserver.ACCEPT if blocked is None else codexserver.DECLINE

    return decide


def _request_arguments(request: dict[str, Any]) -> dict[str, Any]:
    """``{action, command|path, cwd}`` — what the approval row shows the user."""
    method = str(request.get("method") or "")
    action = "run" if any(kind in method for kind in RUN_METHODS) else "write"
    command = request.get("command")
    if isinstance(command, list):
        command = " ".join(str(part) for part in command)
    arguments: dict[str, Any] = {"action": action, "cwd": str(request.get("cwd") or "")}
    if command:
        arguments["command"] = str(command)
    path = request.get("path") or _changed_path(request)
    if path:
        arguments["path"] = str(path)
    if not command and not path:
        arguments["detail"] = str(request.get("reason") or method or "something")
    return arguments


def _changed_path(request: dict[str, Any]) -> str:
    """The file a ``fileChange`` request is about, wherever this Codex version puts it."""
    for key in ("file", "filePath", "file_path"):
        if request.get(key):
            return str(request[key])
    changes = request.get("changes") or request.get("fileChanges")
    if isinstance(changes, dict) and changes:
        return str(next(iter(changes)))
    if isinstance(changes, list):
        for change in changes:
            if isinstance(change, dict):
                for key in ("path", "file", "filePath"):
                    if change.get(key):
                        return str(change[key])
            elif change:
                return str(change)
    return ""


async def _project_name(project_id: Any) -> str:
    """The project's name for the approval reason ("" when there is no project)."""
    if not project_id:
        return ""
    from .. import db, store

    try:
        project = await db.run_db(store.get_project, int(project_id))
    except Exception as exc:  # noqa: BLE001 - the reason reads fine without a name
        log.debug("could not read project %s for the Codex approval: %s", project_id, exc)
        return ""
    return str((project or {}).get("name") or "")


def quota_error(limits: dict[str, Any] | None) -> ProviderError | None:
    """Only unexpired reported windows block a new turn; consuming the last token is success."""
    delays = []
    now = datetime.now(timezone.utc)
    for key in ("primary", "secondary"):
        window = (limits or {}).get(key) or {}
        try:
            if float(window.get("used_percent", 0)) < 100:
                continue
            reset = window.get("resets_at")
            delay = (datetime.fromisoformat(reset.replace("Z", "+00:00")) - now).total_seconds() if reset else 60
            if delay > 0:
                delays.append(delay)
        except (TypeError, ValueError, OverflowError):
            continue
    if delays:
        return ProviderError("ChatGPT usage limit reached. Wait for the subscription limit to reset, then retry.",
                             kind="quota", retry_after=max(delays))
    return None
