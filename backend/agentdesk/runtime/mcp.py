"""MCP tool servers.

Each enabled server runs in one asyncio task that owns the client session for its
whole lifetime; tool calls are handed to it over a queue. Tools are exposed to
agents as ``mcp__<server>__<tool>``.

The ``mcp`` package is imported lazily inside the runner, so a missing or broken
install shows up as one server in an error state instead of breaking the app.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import AsyncExitStack, suppress
from typing import Any

from .. import config
from ..config import McpServer
from ..events import bus

log = logging.getLogger("agentdesk.mcp")

PREFIX = "mcp__"
SEPARATOR = "__"
START_TIMEOUT = 30.0
CALL_TIMEOUT = 120.0


def tool_name_for(server_id: str, tool: str) -> str:
    return f"{PREFIX}{server_id}{SEPARATOR}{tool}"


def server_id_for(full_name: str) -> str | None:
    """``mcp__files__read_file`` → ``files`` (``None`` when it is not an MCP tool)."""
    if not full_name.startswith(PREFIX):
        return None
    rest = full_name[len(PREFIX) :]
    server_id, separator, _ = rest.partition(SEPARATOR)
    return server_id if separator else None


def split_tool(full_name: str) -> tuple[str, str] | None:
    if not full_name.startswith(PREFIX):
        return None
    rest = full_name[len(PREFIX) :]
    server_id, separator, tool = rest.partition(SEPARATOR)
    return (server_id, tool) if separator and tool else None


class ServerRunner:
    """One MCP server: its session task, discovered tools and status."""

    def __init__(self, cfg: McpServer) -> None:
        self.cfg = cfg
        self.status = "stopped"
        self.last_error: str | None = None
        self.tools: list[dict[str, Any]] = []
        self._task: asyncio.Task[None] | None = None
        self._queue: asyncio.Queue[tuple[str, dict[str, Any], asyncio.Future[str]]] = asyncio.Queue()
        self._ready = asyncio.Event()

    # -- status ------------------------------------------------------------ #

    def set_status(self, status: str, last_error: str | None = None) -> None:
        self.status = status
        self.last_error = last_error
        bus.publish(
            "mcp_status",
            server_id=self.cfg.id,
            status=status,
            tools_count=len(self.tools),
            last_error=last_error,
        )

    def payload(self) -> dict[str, Any]:
        return {
            "id": self.cfg.id,
            "name": self.cfg.name or self.cfg.id,
            "transport": self.cfg.transport,
            "enabled": bool(self.cfg.enabled),
            "requires_approval": bool(self.cfg.requires_approval),
            "agents": self.cfg.agents,
            "status": self.status,
            "last_error": self.last_error,
            "tools": [{"name": t["name"], "description": t["description"]} for t in self.tools],
            "tools_count": len(self.tools),
        }

    # -- lifecycle --------------------------------------------------------- #

    async def start(self, timeout: float = START_TIMEOUT) -> None:
        if self._task is not None and not self._task.done():
            return
        self._ready = asyncio.Event()
        self.set_status("starting")
        self._task = asyncio.create_task(self._run(), name=f"mcp-{self.cfg.id}")
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
        except (asyncio.TimeoutError, TimeoutError):
            self.set_status("error", f"server did not start within {int(timeout)}s")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with suppress(BaseException):  # draining on shutdown
                await task
        self.tools = []
        self.set_status("stopped")

    async def call(self, tool: str, arguments: dict[str, Any], timeout: float = CALL_TIMEOUT) -> str:
        if self.status != "running":
            return f"[error] mcp server {self.cfg.id}: not running ({self.last_error or self.status})."
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        await self._queue.put((tool, arguments or {}, future))
        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout)
        except (asyncio.TimeoutError, TimeoutError):
            return f"[error] mcp server {self.cfg.id}: {tool} timed out after {int(timeout)}s."

    # -- the session task -------------------------------------------------- #

    async def _run(self) -> None:
        try:
            from mcp import ClientSession

            async with AsyncExitStack() as stack:
                read, write = await self._connect(stack)
                session = await stack.enter_async_context(ClientSession(read, write))
                await session.initialize()
                listed = await session.list_tools()
                self.tools = [
                    {
                        "name": tool.name,
                        "description": (tool.description or "").strip(),
                        "schema": _schema_of(tool),
                    }
                    for tool in listed.tools
                ]
                self.set_status("running")
                self._ready.set()
                await self._serve(session)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced as server state
            log.warning("mcp server %s failed (%s)", self.cfg.id, type(exc).__name__)
            self.tools = []
            self.set_status("error", f"MCP connection failed ({type(exc).__name__}). Check the server configuration.")
            self._ready.set()

    async def _connect(self, stack: AsyncExitStack) -> tuple[Any, Any]:
        cfg = self.cfg
        if (cfg.transport or "stdio") == "stdio":
            from mcp import StdioServerParameters
            from mcp.client.stdio import stdio_client

            if not cfg.command:
                raise ValueError("a stdio MCP server needs a command")
            params = StdioServerParameters(
                command=cfg.command,
                args=list(cfg.args or []),
                env={**os.environ, **(cfg.env or {})},
            )
            return await stack.enter_async_context(stdio_client(params))

        if not cfg.url:
            raise ValueError("an http MCP server needs a url")
        headers = dict(cfg.headers or {}) or None
        if cfg.url.rstrip("/").endswith("/sse"):
            from mcp.client.sse import sse_client

            return await stack.enter_async_context(sse_client(cfg.url, headers=headers))

        from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

        http_client = await stack.enter_async_context(create_mcp_http_client(headers=headers))
        return await stack.enter_async_context(streamable_http_client(cfg.url, http_client=http_client))

    async def _serve(self, session: Any) -> None:
        while True:
            tool, arguments, future = await self._queue.get()
            try:
                result = await session.call_tool(tool, arguments)
                text = _render(result)
            except asyncio.CancelledError:
                if not future.done():
                    future.set_result(f"[error] mcp server {self.cfg.id}: shutting down.")
                raise
            except Exception as exc:  # noqa: BLE001 - reported to the agent
                text = f"[error] mcp server {self.cfg.id}: request failed ({type(exc).__name__})."
            if not future.done():
                future.set_result(text)


class McpManager:
    """Owns one :class:`ServerRunner` per configured server."""

    def __init__(self) -> None:
        self._servers: dict[str, ServerRunner] = {}
        #: v5.2: server ids that already have a ``tracked_since`` row (see :meth:`sync`).
        self._tracked: set[str] = set()

    def get(self, server_id: str) -> ServerRunner | None:
        return self._servers.get(server_id)

    def payload(self) -> list[dict[str, Any]]:
        configured = {s.id: s for s in config.get_settings().mcp_servers if s.id}
        out: list[dict[str, Any]] = []
        for server_id, cfg in configured.items():
            runner = self._servers.get(server_id)
            if runner is not None:
                out.append(runner.payload())
            else:
                out.append(
                    {
                        "id": cfg.id,
                        "name": cfg.name or cfg.id,
                        "transport": cfg.transport,
                        "enabled": bool(cfg.enabled),
                        "requires_approval": bool(cfg.requires_approval),
                        "agents": cfg.agents,
                        "status": "stopped",
                        "last_error": None,
                        "tools": [],
                        "tools_count": 0,
                    }
                )
        return out

    async def sync(self) -> None:
        """Start newly enabled servers, stop the ones that went away."""
        every = config.get_settings().mcp_servers
        configured = {s.id: s for s in every if s.id and s.enabled}
        for server_id in list(self._servers):
            if server_id not in configured:
                await self.stop(server_id)
        for server_id, cfg in configured.items():
            runner = self._servers.get(server_id)
            if runner is None:
                runner = ServerRunner(cfg)
                self._servers[server_id] = runner
                await runner.start()
            elif runner.cfg.model_dump() != cfg.model_dump():
                await self.restart(server_id)
        # v5.2: a configured server (enabled or not) gets a "first seen" stamp once, so
        # the stale-candidate query has a floor for it even before its first call.
        unseen = {s.id for s in every if s.id} - self._tracked
        if unseen:
            from . import tool_usage  # local: tool_usage must not import this module

            await tool_usage.track_mcp_servers(unseen)
            self._tracked |= unseen

    async def start_all(self) -> None:
        await self.sync()

    async def stop_all(self) -> None:
        for server_id in list(self._servers):
            await self.stop(server_id)

    async def stop(self, server_id: str) -> None:
        runner = self._servers.pop(server_id, None)
        if runner is not None:
            await runner.stop()

    async def restart(self, server_id: str) -> dict[str, Any] | None:
        cfg = next((s for s in config.get_settings().mcp_servers if s.id == server_id), None)
        if cfg is None:
            return None
        await self.stop(server_id)
        if not cfg.enabled:
            return {**ServerRunner(cfg).payload(), "status": "stopped"}
        runner = ServerRunner(cfg)
        self._servers[server_id] = runner
        await runner.start()
        return runner.payload()

    # -- tools ------------------------------------------------------------- #

    def tools_for(self, agent: dict[str, Any]) -> list[dict[str, Any]]:
        """Neutral tool schemas for every running server this agent may use."""
        agent_id = agent.get("id")
        schemas: list[dict[str, Any]] = []
        for runner in self._servers.values():
            if runner.status != "running" or not _agent_allowed(runner.cfg, agent_id):
                continue
            for tool in runner.tools:
                schemas.append(
                    {
                        "name": tool_name_for(runner.cfg.id, tool["name"]),
                        "description": (
                            tool["description"] or f"{tool['name']} on the {runner.cfg.id} MCP server."
                        )[:900],
                        "parameters": tool["schema"],
                    }
                )
        return schemas

    async def call(self, full_name: str, arguments: dict[str, Any]) -> str:
        parts = split_tool(full_name)
        if parts is None:
            return f"[error] '{full_name}' is not an MCP tool name."
        server_id, tool = parts
        runner = self._servers.get(server_id)
        if runner is None:
            return f"[error] mcp server {server_id}: not running."
        return await runner.call(tool, arguments)

    async def test(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Start a server from a config payload, list its tools, stop it again."""
        try:
            cfg = McpServer.model_validate(config.merge_mcp_server(payload or {}))
        except Exception as exc:  # noqa: BLE001 - user input
            # Validation messages can quote the submitted credentials.
            return {"ok": False, "error": f"invalid config ({type(exc).__name__})", "tools": []}
        cfg.id = cfg.id or "test"
        runner = ServerRunner(cfg)
        try:
            await runner.start()
            ok = runner.status == "running"
            return {
                "ok": ok,
                "error": runner.last_error,
                "tools": [{"name": t["name"], "description": t["description"]} for t in runner.tools],
            }
        finally:
            await runner.stop()


def _agent_allowed(cfg: McpServer, agent_id: Any) -> bool:
    scope = cfg.agents
    if scope in (None, "", "all"):
        return True
    if isinstance(scope, list):
        return any(str(entry) == str(agent_id) for entry in scope)
    return False


def _schema_of(tool: Any) -> dict[str, Any]:
    # mcp 1.x exposes ``inputSchema``, 2.x renamed it to ``input_schema``.
    schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None) or {}
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return {"type": "object", "properties": {}, "required": []}
    return {
        "type": "object",
        "properties": schema.get("properties") or {},
        "required": list(schema.get("required") or []),
    }


def _render(result: Any) -> str:
    """Flatten a CallToolResult into text for the agent."""
    parts: list[str] = []
    for item in getattr(result, "content", None) or []:
        text = getattr(item, "text", None)
        if text:
            parts.append(str(text))
            continue
        data = getattr(item, "data", None)
        if data:
            parts.append(f"[{getattr(item, 'mimeType', 'binary')} content omitted]")
        elif item is not None:
            parts.append(str(item))
    structured = getattr(result, "structured_content", None)
    if not parts and structured:
        parts.append(json.dumps(structured, default=str))
    body = "\n".join(parts).strip() or "(no output)"
    if getattr(result, "is_error", False):
        return f"[error] {body}"
    return body


manager = McpManager()

SYNC_INTERVAL = 20.0


async def sync_loop(interval: float = SYNC_INTERVAL) -> None:
    """Reconcile running servers with ``settings.mcp_servers`` (picks up edits)."""
    while True:
        await asyncio.sleep(interval)
        try:
            await manager.sync()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - never kill the loop
            log.warning("mcp sync failed: %s", exc)
