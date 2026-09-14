"""MCP tool servers: status, restart and a config test."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException

from ..runtime import mcp as mcp_runtime

router = APIRouter(prefix="/api", tags=["mcp"])


@router.get("/mcp")
async def list_servers() -> list[dict[str, Any]]:
    return mcp_runtime.manager.payload()


@router.post("/mcp/test")
async def test_server(config: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
    payload = config.get("config") if isinstance(config.get("config"), dict) else config
    return await mcp_runtime.manager.test(payload)


@router.post("/mcp/{server_id}/restart")
async def restart_server(server_id: str) -> dict[str, Any]:
    result = await mcp_runtime.manager.restart(server_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"No MCP server '{server_id}'.")
    return result
