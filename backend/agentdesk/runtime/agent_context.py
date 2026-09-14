"""Who is calling the provider right now (SPEC-v3 §34.3).

Almost every provider needs nothing but the messages. The ``chatgpt`` provider needs
more: Codex works *in a folder*, with its own shell and file tools, and every command it
wants to run has to go through GrokPot's approval gates — which are attached to an
agent, a project and a task. None of that fits into :meth:`LLMProvider.chat`, and
threading it through every provider signature would change an interface eleven providers
share for the sake of one.

So :mod:`agentdesk.runtime.agent_runner` publishes it here for the duration of the call::

    with agent_context.calling(agent=agent, task_id=..., workspace=...):
        reply, account, switched = await failover.chat_with_failover(...)

A :class:`~contextvars.ContextVar` is exactly the right shape for that: it follows the
``await`` chain into the provider, and two agents running concurrently never see each
other's context. **An unset var is a normal, working case** — a bare
``POST /api/models/test`` ping has no agent, and :func:`get_call` then returns ``{}``.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Any

log = logging.getLogger("agentdesk.agent_context")

#: ``{agent_id, agent_name, project_id, task_id, workspace}`` — every key optional.
current_call: ContextVar[dict[str, Any]] = ContextVar("agentdesk_current_call")
ToolExecutor = Callable[[str, dict[str, Any], str], Awaitable[str]]
current_tool_executor: ContextVar[ToolExecutor | None] = ContextVar("agentdesk_tool_executor", default=None)

#: The keys :func:`set_call` stores, in the order the docstring lists them.
KEYS: tuple[str, ...] = ("agent_id", "agent_name", "project_id", "task_id", "workspace", "effort")


def set_call(
    *,
    agent_id: int | None = None,
    agent_name: str = "",
    project_id: int | None = None,
    task_id: int | None = None,
    workspace: str = "",
    effort: str = "",
) -> Token[dict[str, Any]]:
    """Publish the call context; hand the token to :func:`clear_call` afterwards."""
    return current_call.set(
        {
            "agent_id": int(agent_id) if agent_id else None,
            "agent_name": str(agent_name or ""),
            "project_id": int(project_id) if project_id else None,
            "task_id": int(task_id) if task_id else None,
            "workspace": str(workspace or ""),
            # v5.1: the agent's reasoning effort, read by providers that have such a dial.
            "effort": str(effort or "").strip().lower(),
        }
    )


def clear_call(token: Token[dict[str, Any]] | None = None) -> None:
    """Undo :func:`set_call`. Without a token the var is simply emptied."""
    if token is not None:
        try:
            current_call.reset(token)
            return
        except ValueError:
            # The token belongs to another context (a task boundary): fall through.
            log.debug("the call-context token no longer belongs to this context")
    current_call.set({})


def get_call() -> dict[str, Any]:
    """The current call context, or ``{}`` when nothing set one (the normal bare case)."""
    return current_call.get({}) or {}


def get_tool_executor() -> ToolExecutor | None:
    return current_tool_executor.get()


def workspace_of(ctx: Any) -> str:
    """The folder a provider should work in for this tool context (v4.1 linked workspaces).

    Resolved exactly the way the file tools do it — ``ToolContext.workspace()``, which
    follows a project whose ``workspace_path`` points at a folder the user already had —
    so an agent on ``chatgpt:…`` and the same agent's ``write_file`` land in one place.
    """
    resolver = getattr(ctx, "workspace", None)
    if not callable(resolver):
        return ""
    try:
        return str(resolver())
    except Exception as exc:  # noqa: BLE001 - a provider call is never worth a crash
        log.warning("could not resolve the workspace for the call context: %s", exc)
        return ""


@contextmanager
def calling(
    *,
    agent: dict[str, Any] | None = None,
    agent_id: int | None = None,
    agent_name: str = "",
    project_id: int | None = None,
    task_id: int | None = None,
    workspace: str = "",
    tool_executor: ToolExecutor | None = None,
    effort: str = "",
) -> Iterator[dict[str, Any]]:
    """Set the call context for the block and clear it again, however the block ends.

    ``agent`` is the convenience form: its ``id``, ``name`` and ``project_id`` fill in
    whatever was not passed explicitly.
    """
    row = agent or {}
    token = set_call(
        agent_id=agent_id if agent_id is not None else row.get("id"),
        agent_name=agent_name or str(row.get("name") or ""),
        project_id=project_id if project_id is not None else row.get("project_id"),
        task_id=task_id,
        workspace=workspace,
        effort=effort or str(row.get("effort") or ""),
    )
    executor_token = current_tool_executor.set(tool_executor)
    try:
        yield get_call()
    finally:
        current_tool_executor.reset(executor_token)
        clear_call(token)
