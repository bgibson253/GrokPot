"""Cron jobs (the purple badge)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from .. import db, store
from ..runtime import scheduler
from ..runtime.inbox import publish_state
from ..schemas import CronCreate, CronPatch

router = APIRouter(prefix="/api", tags=["cron"])

PRESETS: list[dict[str, str]] = [
    {"label": "every 5 min", "cron_expr": "*/5 * * * *"},
    {"label": "every 15 min", "cron_expr": "*/15 * * * *"},
    {"label": "hourly", "cron_expr": "0 * * * *"},
    {"label": "daily at 09:00", "cron_expr": "0 9 * * *"},
    {"label": "weekly Mon 09:00", "cron_expr": "0 9 * * 1"},
]


@router.get("/cron")
async def list_all_cron() -> dict[str, Any]:
    return {"cron": await db.run_db(store.list_cron), "presets": PRESETS}


@router.get("/agents/{agent_id}/cron")
async def list_agent_cron(agent_id: int) -> list[dict[str, Any]]:
    if await db.run_db(store.get_agent, agent_id) is None:
        raise HTTPException(status_code=404, detail="No such agent.")
    return await db.run_db(store.list_cron, agent_id)


@router.post("/agents/{agent_id}/cron")
async def create_agent_cron(agent_id: int, payload: CronCreate) -> dict[str, Any]:
    if await db.run_db(store.get_agent, agent_id) is None:
        raise HTTPException(status_code=404, detail="No such agent.")
    try:
        job = await scheduler.add_cron(agent_id, payload.cron_expr, payload.instructions)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await publish_state()
    return job


@router.patch("/cron/{cron_id}")
async def patch_cron(cron_id: int, payload: CronPatch) -> dict[str, Any]:
    fields = payload.model_dump(exclude_none=True)
    if not fields:
        raise HTTPException(status_code=400, detail="Nothing to update.")
    try:
        job = await scheduler.update_cron(cron_id, **fields)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if job is None:
        raise HTTPException(status_code=404, detail="No such cron job.")
    await publish_state()
    return job


@router.delete("/cron/{cron_id}")
async def delete_cron(cron_id: int) -> dict[str, Any]:
    if not await scheduler.remove_cron(cron_id):
        raise HTTPException(status_code=404, detail="No such cron job.")
    await publish_state()
    return {"deleted": cron_id}
