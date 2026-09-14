"""The ``claude`` provider — **Claude (subscription)** through the Claude Code CLI.

The user's Claude Pro/Max subscription as a model provider. Anthropic's subscriptions
carry no API key; the sanctioned way to run on one from another program is the Claude
Code CLI and its Agent SDK, which own the OAuth sign-in
(:mod:`agentdesk.runtime.claudecode`). This is the Claude twin of the ``chatgpt``
provider and is shaped the same way:

* the whole conversation becomes **one Claude Code turn** (the system prompt as the
  CLI's system prompt, the transcript rendered as the user message — the same
  :func:`chatgpt_provider.render_prompt` and its character cap);
* GrokPot's tools are offered as an in-process MCP server (``mcp__agentdesk__*``);
  calls run through the agent runner's dispatcher with its task context and gates;
* Claude Code's own Bash/Edit/Write ask the user through the approval bridge, under
  the ``claude`` pseudo-tool — the same rows the Codex bridge files;
* it is a subscription: usage rows carry ``cost_usd = 0`` and the token counts the
  turn reported.
"""

from __future__ import annotations

import logging
import shutil
from typing import Any

from ..runtime import agent_context, approvals, claudecode
from .base import LLMProvider, LLMReply, ProviderError
from .errors import from_exception
from .chatgpt_provider import _project_name, _write_images, render_prompt

log = logging.getLogger("agentdesk.providers.claude")

LABEL = "Claude (subscription)"


class ClaudeProvider(LLMProvider):
    """Answer with the user's Claude subscription, through Claude Code."""

    name = "claude"
    label = LABEL
    requires_key = False

    def api_key(self) -> str:
        return ""

    def base_url(self) -> str:
        return ""

    def configured(self) -> bool:
        """Claude Code is installed **and** a sign-in (or a setup-token) is in effect."""
        try:
            return claudecode.installed() and claudecode.signed_in()
        except Exception as exc:  # noqa: BLE001 - "not configured" is the honest answer
            log.debug("could not tell whether Claude Code is signed in: %s", exc)
            return False

    async def chat(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMReply:
        call = agent_context.get_call()
        workspace = str(call.get("workspace") or "")
        prompt = render_prompt("", messages)
        executor = agent_context.get_tool_executor()
        specs = list(tools or [])
        if specs and executor is None:
            raise ProviderError("GrokPot tool execution context is missing for the Claude adapter.")
        if specs:
            prompt = (
                "GrokPot tools are available as mcp__agentdesk__* tools. Use them for projects, "
                "plans, agents, memory and other GrokPot operations. Tool results are authoritative; "
                "do not edit GrokPot's database or invent completed actions.\n\n" + prompt
            )

        async def invoke(request: dict[str, Any]) -> str:
            assert executor is not None
            return await executor(request["tool"], request["arguments"], request["callId"])

        folder: str | None = None
        try:
            images, folder = _write_images(messages)
            if images:
                listed = "\n".join(f"- {path}" for path in images)
                prompt += f"\n\n[Images attached — open them with the Read tool:]\n{listed}"
            result = await claudecode.run_turn(
                prompt,
                model=model,
                cwd=workspace,
                system=system,
                tools=specs,
                tool_callback=invoke if specs else None,
                approvals=_bridge(call),
            )
        except claudecode.ClaudeError as exc:
            raise from_exception(exc, opaque=True) from exc
        finally:
            if folder:
                shutil.rmtree(folder, ignore_errors=True)
        note = f"Claude Code ran: {', '.join(result.items[:5])}" if result.items else ""
        return LLMReply(text=result.text, tool_calls=[], raw=result, note=note, usage=result.usage)


def _bridge(call: dict[str, Any]) -> Any:
    """Answer Claude Code's permission questions with GrokPot approvals (the Codex shape)."""

    async def decide(request: dict[str, Any]) -> str:
        arguments: dict[str, Any] = {"action": request.get("action") or "run", "cwd": str(request.get("cwd") or "")}
        if request.get("command"):
            arguments["command"] = str(request["command"])
        if request.get("path"):
            arguments["path"] = str(request["path"])
        if not request.get("command") and not request.get("path"):
            arguments["detail"] = str(request.get("description") or request.get("tool") or "something")
        agent_id = call.get("agent_id")
        project = await _project_name(call.get("project_id"))
        reason = approvals.reason_for(approvals.CLAUDE_TOOL, arguments, project)
        if reason is None:
            return claudecode.ACCEPT
        if not agent_id:
            log.info("declining a Claude Code permission request with no agent: %s", reason)
            return claudecode.DECLINE
        blocked = await approvals.gate_raw(
            agent_id=int(agent_id),
            agent_name=str(call.get("agent_name") or ""),
            project_id=call.get("project_id"),
            task_id=call.get("task_id"),
            tool=approvals.CLAUDE_TOOL,
            arguments=arguments,
            reason=reason,
        )
        return claudecode.ACCEPT if blocked is None else claudecode.DECLINE

    return decide
