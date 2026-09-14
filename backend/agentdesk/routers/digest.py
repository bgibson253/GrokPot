"""Daily digest endpoints (v3 §13)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from ..runtime import digest

router = APIRouter(prefix="/api", tags=["digest"])


@router.get("/digest")
async def get_digest() -> dict[str, Any]:
    return digest.info()


@router.post("/digest/sync")
async def sync_digest() -> dict[str, Any]:
    """Re-read the settings and move the ``__digest__`` job to match.

    The settings PUT lives in another stream's router, so the UI calls this straight
    after saving; the app lifespan calls it once at startup.
    """
    return await digest.sync_async()


@router.post("/digest/run")
async def run_digest(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run the digest now, whatever the schedule says."""
    channel = str((body or {}).get("channel") or "").strip() or None
    try:
        return await digest.run_now(channel)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
