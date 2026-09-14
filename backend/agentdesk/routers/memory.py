"""Durable memory: list, add, edit, delete, and the scopes the UI offers (v3 §1)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from .. import db, store
from ..runtime import memory as memory_runtime
from ..schemas import MemoryCreate, MemoryUpdate

router = APIRouter(prefix="/api", tags=["memory"])

MAX_LIMIT = 500


@router.get("/memory")
async def list_memories(
    scope: str | None = None, q: str | None = None, limit: int = 200
) -> list[dict[str, Any]]:
    """Pinned first, then most recently used. ``scope`` omitted (or ``all``) = everything."""
    return await db.run_db(store.list_memories, scope, max(1, min(limit, MAX_LIMIT)), q)


# Declared before "/memory/{memory_id}" so the literal path always wins.
@router.get("/memory/scopes")
async def memory_scopes() -> list[dict[str, Any]]:
    return await db.run_db(store.memory_scopes)


@router.post("/memory")
async def create_memory(payload: MemoryCreate) -> dict[str, Any]:
    if not payload.content.strip():
        raise HTTPException(status_code=400, detail="A memory needs some content.")
    return await memory_runtime.api_upsert(payload.model_dump())


@router.get("/memory/{memory_id}")
async def get_memory(memory_id: int) -> dict[str, Any]:
    record = await db.run_db(store.get_memory, memory_id)
    if record is None:
        raise HTTPException(status_code=404, detail="No such memory.")
    return record


@router.put("/memory/{memory_id}")
async def update_memory(memory_id: int, payload: MemoryUpdate) -> dict[str, Any]:
    existing = await db.run_db(store.get_memory, memory_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="No such memory.")
    fields = payload.model_dump(exclude_unset=True)
    merged = {
        "scope": fields.get("scope", existing["scope"]),
        "key": fields.get("key", existing["key"]),
        "content": fields.get("content", existing["content"]),
        "tags": fields.get("tags", existing["tags"]),
        "pinned": fields.get("pinned", existing["pinned"]),
    }
    if not str(merged["content"] or "").strip():
        raise HTTPException(status_code=400, detail="A memory needs some content.")
    return await memory_runtime.api_upsert(merged, memory_id=memory_id)


@router.delete("/memory/{memory_id}")
async def delete_memory(memory_id: int) -> dict[str, Any]:
    removed = await db.run_db(store.delete_memory, memory_id)
    if removed is None:
        raise HTTPException(status_code=404, detail="No such memory.")
    memory_runtime.broadcast(removed["scope"])
    return {"deleted": memory_id, "memory": removed}
