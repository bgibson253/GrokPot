"""Cross-entity search for the command palette (v3 §6)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from .. import db, store

router = APIRouter(prefix="/api", tags=["search"])


@router.get("/search")
async def search(q: str = "", limit: int = 20, types: str = "") -> dict[str, Any]:
    """``{results: [{type, id, title, snippet, …, score}]}``, best match first.

    ``types`` is a comma-separated subset of
    ``traces,messages,skills,memory,agents,projects``; anything unknown is ignored.
    """
    wanted = [part.strip() for part in (types or "").split(",") if part.strip()]
    query = (q or "").strip()
    if not query:
        return {"results": [], "query": "", "types": wanted or list(store.SEARCH_TYPES)}
    results = await db.run_db(store.search_all, query, max(1, min(limit, 100)), wanted or None)
    return {"results": results, "query": query, "types": wanted or list(store.SEARCH_TYPES)}
