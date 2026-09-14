"""Skills: CRUD on disk + database, folder rescan, import, and file reads."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse

from .. import db, store
from ..events import bus
from ..runtime import skills as skills_runtime
from ..runtime.inbox import publish_state
from ..schemas import ProposalAccept, SkillCreate, SkillUpdate

router = APIRouter(prefix="/api", tags=["skills"])

MAX_UPLOAD_BYTES = 8 * 1024 * 1024


async def _broadcast() -> list[dict[str, Any]]:
    """Push the new skill list to every client (the UI reloads on this)."""
    listing = await db.run_db(store.skills_with_usage)
    bus.publish("skills_changed", skills=listing)
    await publish_state()
    return listing


async def _require(slug: str) -> dict[str, Any]:
    record = await db.run_db(store.get_skill, slug)
    if record is None:
        available = await db.run_db(store.list_skills)
        names = ", ".join(s["slug"] for s in available) or "none yet"
        raise HTTPException(status_code=404, detail=f"No skill '{slug}'. Available: {names}.")
    return record


def _bad_request(exc: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


# --------------------------------------------------------------------------- #
# Collection
# --------------------------------------------------------------------------- #


@router.get("/skills")
async def list_skills() -> list[dict[str, Any]]:
    return await db.run_db(store.skills_with_usage)


@router.post("/skills")
async def create_skill(payload: SkillCreate) -> dict[str, Any]:
    try:
        slug = skills_runtime.slugify(payload.name)
    except skills_runtime.SkillError as exc:
        raise _bad_request(exc) from exc
    if await db.run_db(store.get_skill, slug) is not None:
        raise HTTPException(
            status_code=409,
            detail=f"A skill '{slug}' already exists — edit that one instead (PUT /api/skills/{slug}).",
        )
    try:
        record = await asyncio.to_thread(
            skills_runtime.create_skill,
            name=payload.name,
            description=payload.description,
            body=payload.body,
            tags=payload.tags,
            version=payload.version,
            scope=payload.scope,
            enabled=payload.enabled,
        )
    except skills_runtime.SkillError as exc:
        raise _bad_request(exc) from exc
    await _broadcast()
    return record


# Declared before "/skills/{slug}" so these literal paths always win.
@router.post("/skills/rescan")
async def rescan_skills() -> dict[str, Any]:
    result = await asyncio.to_thread(skills_runtime.scan)
    await _broadcast()
    return result


@router.post("/skills/import")
async def import_skill(request: Request) -> dict[str, Any]:
    """``{url}``, ``{text}`` or a multipart ``file`` holding a zipped skill folder."""
    content_type = (request.headers.get("content-type") or "").lower()
    try:
        if content_type.startswith("multipart/form-data"):
            form = await request.form()
            upload = form.get("file")
            if upload is None or isinstance(upload, str):
                raise skills_runtime.SkillError("attach the skill's zip file as 'file'.")
            data = await upload.read()
            if len(data) > MAX_UPLOAD_BYTES:
                raise skills_runtime.SkillError(f"that file is larger than {MAX_UPLOAD_BYTES // 1024} KB.")
            record = await asyncio.to_thread(skills_runtime.import_from_zip, data)
        else:
            body = await request.json() if await request.body() else {}
            if not isinstance(body, dict):
                raise skills_runtime.SkillError("send a JSON object with 'url' or 'text'.")
            url = str(body.get("url") or "").strip()
            text = str(body.get("text") or "")
            if url:
                record = await asyncio.to_thread(skills_runtime.import_from_url, url)
            elif text.strip():
                record = await asyncio.to_thread(skills_runtime.import_from_text, text)
            else:
                raise skills_runtime.SkillError(
                    "give a 'url' (raw SKILL.md, a GitHub file or folder link), 'text', or a zip file."
                )
    except skills_runtime.SkillError as exc:
        raise _bad_request(exc) from exc
    except ValueError as exc:  # malformed JSON body
        raise _bad_request(exc) from exc
    await _broadcast()
    return record


# Additive unified extension import. Existing /skills/import remains unchanged.
@router.post("/skills/import/preview")
async def preview_extension(request: Request) -> dict[str, Any]:
    from ..runtime import extension_import as imports
    try:
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > imports.MAX_REQUEST:
                imports.fail("too_large", "The request must be at most 3 MiB.", 413)
            chunks.append(chunk)
        raw = b"".join(chunks)
        content_type = request.headers.get("content-type", "").split(";")[0].lower()
        if content_type == "application/json":
            import json
            body = json.loads(raw)
            return await asyncio.to_thread(imports.preview, body=body)
        if content_type not in {"application/octet-stream", "application/zip", "text/markdown"}:
            imports.fail("invalid_request", "Send JSON or an octet-stream upload with X-Import-Filename.", 415)
        return await asyncio.to_thread(imports.preview, raw=raw, filename=request.headers.get("x-import-filename"))
    except imports.ImportError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail()) from exc
    except (ValueError, TypeError, RecursionError):
        raise HTTPException(status_code=400, detail={"code": "invalid_request", "message": "Provide valid JSON and supported descriptor fields.", "retryable": False})


@router.post("/skills/import/commit")
async def commit_extension(request: Request) -> dict[str, Any]:
    from ..runtime import extension_import as imports
    try:
        import json
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 4096:
                imports.fail("too_large", "Commit requests must be at most 4 KiB.", 413)
        payload = json.loads(raw)
        if not isinstance(payload, dict) or set(payload) != {"preview_token", "approved"}:
            imports.fail("invalid_request", "Send preview_token and approved only.")
        outcome = await asyncio.to_thread(imports.commit, payload["preview_token"], payload["approved"])
    except imports.ImportError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail()) from exc
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail={"code": "invalid_request", "message": "Provide valid commit JSON.", "retryable": False})
    # Installation is durable before notification; a notification failure must not imply rollback.
    try:
        if outcome["kind"] == "skill":
            await _broadcast()
        else:
            await publish_state()
    except Exception:
        outcome["notification_pending"] = True
    return outcome


# --------------------------------------------------------------------------- #
# Proposals (v3 §2) — declared before "/skills/{slug}" so these literal paths win
# --------------------------------------------------------------------------- #


@router.get("/skills/proposals")
async def list_proposals(status: str = "pending") -> list[dict[str, Any]]:
    return await db.run_db(store.list_proposals, status)


async def _require_proposal(proposal_id: int) -> dict[str, Any]:
    proposal = await db.run_db(store.get_proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail=f"No skill proposal #{proposal_id}.")
    return proposal


@router.post("/skills/proposals/{proposal_id}/accept")
async def accept_proposal(proposal_id: int, payload: ProposalAccept | None = None) -> dict[str, Any]:
    """Write the proposed skill (with the reviewer's edits, if any) and mark it accepted."""
    proposal = await _require_proposal(proposal_id)
    if proposal["status"] != "pending":
        raise HTTPException(status_code=409, detail=f"That proposal is already {proposal['status']}.")
    edits = (payload.edits.model_dump(exclude_none=True) if payload and payload.edits else {})
    try:
        outcome = await asyncio.to_thread(skills_runtime.accept_proposal, proposal_id, edits)
    except skills_runtime.SkillError as exc:
        raise _bad_request(exc) from exc
    if outcome is None:  # pragma: no cover - _require_proposal already resolved it
        raise HTTPException(status_code=404, detail=f"No skill proposal #{proposal_id}.")
    await _broadcast()
    return outcome


@router.post("/skills/proposals/{proposal_id}/reject")
async def reject_proposal(proposal_id: int) -> dict[str, Any]:
    proposal = await _require_proposal(proposal_id)
    if proposal["status"] != "pending":
        raise HTTPException(status_code=409, detail=f"That proposal is already {proposal['status']}.")
    decided = await asyncio.to_thread(skills_runtime.reject_proposal, proposal_id)
    await publish_state()
    return decided or proposal


# --------------------------------------------------------------------------- #
# One skill
# --------------------------------------------------------------------------- #


@router.get("/skills/{slug}")
async def get_skill(slug: str) -> dict[str, Any]:
    record = await _require(slug)
    files = await asyncio.to_thread(skills_runtime.list_skill_files, record)
    usage = await db.run_db(store.skills_with_usage)
    used_by = next((s["used_by"] for s in usage if s["slug"] == record["slug"]), [])
    return {**record, "files": files, "used_by": used_by}


@router.put("/skills/{slug}")
async def update_skill(slug: str, payload: SkillUpdate) -> dict[str, Any]:
    record = await _require(slug)
    fields = payload.model_dump(exclude_none=True)
    try:
        updated = await asyncio.to_thread(skills_runtime.update_skill, record["slug"], **fields)
    except skills_runtime.SkillError as exc:
        raise _bad_request(exc) from exc
    if updated is None:  # pragma: no cover - _require already resolved it
        raise HTTPException(status_code=404, detail=f"No skill '{slug}'.")
    await _broadcast()
    return updated


@router.delete("/skills/{slug}")
async def delete_skill(slug: str, keep_files: bool = False) -> dict[str, Any]:
    record = await _require(slug)
    deleted = await asyncio.to_thread(skills_runtime.remove_skill, record["slug"], not keep_files)
    await _broadcast()
    return {"deleted": record["slug"], "skill": deleted}


@router.post("/skills/{slug}/open")
async def open_skill_folder(slug: str) -> dict[str, Any]:
    record = await _require(slug)
    return await asyncio.to_thread(skills_runtime.open_folder, record)


@router.get("/skills/{slug}/files/{path:path}", response_class=PlainTextResponse)
async def read_skill_file(slug: str, path: str) -> PlainTextResponse:
    record = await _require(slug)
    try:
        content = await asyncio.to_thread(skills_runtime.read_skill_file, record, path)
    except skills_runtime.SkillPathError as exc:
        raise _bad_request(exc) from exc
    except skills_runtime.SkillError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return PlainTextResponse(content)
