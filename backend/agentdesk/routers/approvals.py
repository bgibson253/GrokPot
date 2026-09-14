"""Approval gates: list pending requests and decide them."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from .. import db, store
from ..runtime import approvals
from ..schemas import ApprovalDecision

router = APIRouter(prefix="/api", tags=["approvals"])


@router.get("/approvals")
async def list_approvals(status: str | None = None, agent_id: int | None = None) -> list[dict[str, Any]]:
    return await db.run_db(store.list_approvals, status, agent_id)


@router.post("/approvals/{approval_id}/approve")
async def approve(approval_id: int, payload: ApprovalDecision | None = None) -> dict[str, Any]:
    return await _decide(approval_id, "approved", payload)


@router.post("/approvals/{approval_id}/deny")
async def deny(approval_id: int, payload: ApprovalDecision | None = None) -> dict[str, Any]:
    return await _decide(approval_id, "denied", payload)


async def _decide(approval_id: int, status: str, payload: ApprovalDecision | None) -> dict[str, Any]:
    note = (payload.note if payload else "") or ""
    approval = await approvals.decide(approval_id, status, decided_via="ui", note=note)
    if approval is None:
        raise HTTPException(status_code=404, detail="No such approval.")
    if approval["status"] != status:
        raise HTTPException(status_code=409, detail=f"Approval is already {approval['status']}.")
    return approval
