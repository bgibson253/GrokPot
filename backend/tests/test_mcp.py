"""MCP servers: discovery, dispatch as ``mcp__<server>__<tool>``, and the endpoints."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from agentdesk import config, db, store
from agentdesk.runtime import mcp as mcp_runtime
from agentdesk.runtime import tools

pytest.importorskip("mcp", reason="the mcp package is not installed")

ECHO_SERVER = '''
from mcp.server.mcpserver import MCPServer

server = MCPServer("echo")


@server.tool()
def shout(text: str) -> str:
    """Upper-case the text."""
    return text.upper()


if __name__ == "__main__":
    server.run()
'''


@pytest.fixture()
def echo_server(data_dir: Path, tmp_path: Path) -> dict[str, Any]:
    import importlib

    try:
        importlib.import_module("mcp.server.mcpserver")
    except Exception as exc:  # pragma: no cover - depends on the installed version
        pytest.skip(f"this mcp build cannot host a test server: {exc}")
    script = tmp_path / "echo_server.py"
    script.write_text(ECHO_SERVER)
    return {
        "id": "echo",
        "name": "Echo",
        "transport": "stdio",
        "command": sys.executable,
        "args": [str(script)],
        "enabled": True,
        "requires_approval": False,
        "agents": "all",
    }


def test_tool_name_helpers() -> None:
    assert mcp_runtime.tool_name_for("files", "read") == "mcp__files__read"
    assert mcp_runtime.server_id_for("mcp__files__read") == "files"
    assert mcp_runtime.server_id_for("run_shell") is None
    assert mcp_runtime.split_tool("mcp__files__read") == ("files", "read")
    assert mcp_runtime.split_tool("run_shell") is None


async def test_server_tools_are_exposed_and_callable(echo_server: dict[str, Any]) -> None:
    config.update_settings({"approval_mode": "off", "mcp_servers": [echo_server]})
    manager = mcp_runtime.McpManager()
    try:
        await manager.start_all()
        payload = manager.payload()
        assert payload[0]["status"] == "running"
        assert [t["name"] for t in payload[0]["tools"]] == ["shout"]

        agent = db.with_session(
            store.create_agent, name="Mcpy", role="Tools", system_prompt="You are Mcpy."
        )
        schemas = manager.tools_for(agent)
        assert [s["name"] for s in schemas] == ["mcp__echo__shout"]
        assert schemas[0]["parameters"]["properties"]["text"]["type"] == "string"

        assert await manager.call("mcp__echo__shout", {"text": "hi"}) == "HI"
        assert "not running" in await manager.call("mcp__other__x", {})
        assert "not an MCP tool" in await manager.call("plain", {})

        # …and through the normal tool dispatcher, with the MCP tool in scope.
        original, mcp_runtime.manager = mcp_runtime.manager, manager
        try:
            ctx = tools.ToolContext(agent=agent)
            assert "mcp__echo__shout" in {t["name"] for t in tools.tools_for(agent)}
            assert await tools.execute(ctx, "mcp__echo__shout", {"text": "again"}) == "AGAIN"
        finally:
            mcp_runtime.manager = original
    finally:
        await manager.stop_all()
    assert manager.payload()[0]["status"] == "stopped"


async def test_a_denied_mcp_tool_is_never_dispatched(echo_server: dict[str, Any]) -> None:
    """The approval gate has to run *before* the MCP call, not around its result."""
    import asyncio

    from agentdesk.runtime import approvals

    guarded = {**echo_server, "requires_approval": True}
    config.update_settings(
        {"approval_mode": "risky", "approval_timeout_seconds": 20, "mcp_servers": [guarded]}
    )
    manager = mcp_runtime.McpManager()
    original, mcp_runtime.manager = mcp_runtime.manager, manager
    try:
        await manager.start_all()
        agent = db.with_session(store.create_agent, name="Gated", system_prompt="You are Gated.")
        ctx = tools.ToolContext(agent=agent)

        running = asyncio.create_task(tools.execute(ctx, "mcp__echo__shout", {"text": "secret"}))
        deadline = asyncio.get_running_loop().time() + 5
        pending: list[dict[str, Any]] = []
        while asyncio.get_running_loop().time() < deadline and not pending:
            await asyncio.sleep(0.02)
            pending = await db.run_db(store.list_approvals, "pending")
        assert pending, "the MCP call did not ask for approval"
        assert pending[0]["tool"] == "mcp__echo__shout"
        assert "requires approval" in pending[0]["reason"]

        assert await approvals.decide(pending[0]["id"], "denied", "test") is not None
        result = await running
        assert result == approvals.DENIED
        assert "SECRET" not in result  # the server was never asked
    finally:
        mcp_runtime.manager = original
        await manager.stop_all()


async def test_mcp_endpoints(client: Any, echo_server: dict[str, Any]) -> None:
    assert client.get("/api/mcp").json() == []

    tested = client.post("/api/mcp/test", json={"config": echo_server}).json()
    assert tested["ok"] is True
    assert [t["name"] for t in tested["tools"]] == ["shout"]

    broken = client.post("/api/mcp/test", json={"id": "nope", "transport": "stdio"}).json()
    assert broken["ok"] is False and broken["error"]

    client.put("/api/settings", json={"mcp_servers": [echo_server]})
    listed = client.get("/api/mcp").json()
    assert listed[0]["id"] == "echo" and listed[0]["tools_count"] == 0  # not started yet

    restarted = client.post("/api/mcp/echo/restart").json()
    try:
        assert restarted["status"] == "running"
        assert restarted["tools_count"] == 1
    finally:
        await mcp_runtime.manager.stop_all()
    assert client.post("/api/mcp/missing/restart").status_code == 404
