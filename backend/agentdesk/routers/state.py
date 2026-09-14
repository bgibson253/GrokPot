"""Health and aggregate state."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from .. import __version__, config, db, store
from ..providers import registry

router = APIRouter(prefix="/api", tags=["state"])


@router.get("/health")
async def health() -> dict[str, Any]:
    settings = config.get_settings()
    try:
        resolved = registry.resolved_label(settings.default_model)
    except Exception:
        resolved = settings.default_model
    return {
        "status": "ok" if db.schema_status()["ok"] else "error",
        "schema": db.schema_status(),
        "version": __version__,
        "data_dir": str(config.data_dir()),
        "default_model": resolved,
    }


@router.get("/state")
async def get_state() -> dict[str, Any]:
    return await db.run_db(store.build_state)


@router.get("/events")
async def event_history(since: int = 0, limit: int = 1000) -> dict[str, Any]:
    from ..runtime import journal
    return await db.run_db(journal.events_since, max(0, since), limit, write=False)
