"""v4.1 §33.3: import projects from Claude Code, Codex, OpenClaw, Hermes (and a description).

Every endpoint is a thin wrapper over :mod:`agentdesk.runtime.importer`, which is also
what ``operate_agentdesk``'s ``import_*`` actions call. The mapping is uniform: an
unknown source or candidate, a missing path or empty text is a 400, an unknown job a
404, and the scans themselves never fail — an unreadable home comes back as
``found: false`` plus ``warnings``.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..runtime import importer

router = APIRouter(prefix="/api/import", tags=["import"])


class ScanIn(BaseModel):
    source: str
    #: The folder for ``folder``; a home override (saved to ``settings.import_paths``) otherwise.
    path: str = ""


class PreviewIn(BaseModel):
    source: str
    candidate_id: str = ""
    path: str = ""


class RunIn(BaseModel):
    source: str
    candidate_ids: list[str] = Field(default_factory=list)
    options: dict[str, Any] = Field(default_factory=dict)
    path: str = ""


class DescribeIn(BaseModel):
    text: str
    name: str = ""


def _bad_request(exc: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


@router.get("/sources")
async def list_sources() -> list[dict[str, Any]]:
    return await asyncio.to_thread(importer.sources)


@router.post("/scan")
async def scan(payload: ScanIn) -> dict[str, Any]:
    try:
        importer.adapter_for(payload.source)
        path = importer.remember_home(payload.source, payload.path)
        return await asyncio.to_thread(importer.scan, payload.source, path)
    except importer.ImporterError as exc:
        raise _bad_request(exc) from exc


@router.post("/preview")
async def preview(payload: PreviewIn) -> dict[str, Any]:
    try:
        importer.adapter_for(payload.source)
        path = importer.remember_home(payload.source, payload.path)
        return await asyncio.to_thread(importer.preview, payload.source, payload.candidate_id, path)
    except importer.ImporterError as exc:
        raise _bad_request(exc) from exc


@router.post("/run")
async def run(payload: RunIn) -> dict[str, Any]:
    try:
        importer.adapter_for(payload.source)
        path = importer.remember_home(payload.source, payload.path)
        job_id = await importer.run(payload.source, payload.candidate_ids, payload.options, path)
    except importer.ImporterError as exc:
        raise _bad_request(exc) from exc
    return {"job_id": job_id}


@router.get("/jobs/{job_id}")
async def get_job(job_id: str) -> dict[str, Any]:
    record = importer.job(job_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"No import job {job_id}.")
    return record


@router.post("/describe")
async def describe(payload: DescribeIn) -> dict[str, Any]:
    try:
        return await importer.describe(payload.text, payload.name)
    except importer.ImporterError as exc:
        raise _bad_request(exc) from exc


@router.get("/history")
async def history() -> list[dict[str, Any]]:
    return await asyncio.to_thread(importer.history)


@router.delete("/history/{project_id}")
async def forget(project_id: int) -> dict[str, Any]:
    return {"ok": await asyncio.to_thread(importer.forget, project_id), "project_id": project_id}
