"""v3.8 §30 + v3.9 §31: built-in local models (llama.cpp) — engine, downloads, the server pool.

Every endpoint is a thin call into :mod:`agentdesk.runtime.localengine` (the router
and the ``local`` provider share that one singleton); a ``LocalError`` carries the
HTTP status it should become. Long-running work — an engine install, a model
download — returns at once and reports progress over the websocket
(``engine_install`` / ``model_download`` / ``local_server`` / ``local_pool`` events).
"""

from __future__ import annotations

from typing import Any, NoReturn

from fastapi import APIRouter, HTTPException

from ..runtime import localengine

router = APIRouter(prefix="/api/local", tags=["local"])


def _refuse(exc: localengine.LocalError) -> NoReturn:
    raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


def _flag(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


# --------------------------------------------------------------------------- #
# Status, hardware, engine
# --------------------------------------------------------------------------- #


@router.get("")
async def local_status() -> dict[str, Any]:
    """``LocalStatus``: engine, server (summary), servers, pool, hardware, models, downloads, catalog, settings."""
    return localengine.status()


@router.get("/hardware")
async def local_hardware() -> dict[str, Any]:
    return localengine.hardware()


@router.get("/engine")
async def local_engine() -> dict[str, Any]:
    return localengine.engine_status()


@router.post("/engine/install")
async def install_engine(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Start downloading llama-server for this machine; returns the ``EngineStatus`` at once.

    ``{url}`` installs a release asset verbatim (the escape hatch for CUDA/Vulkan
    builds or a renamed asset); ``{version}`` picks a release tag instead of ``latest``.
    409 while another install runs.
    """
    payload = body or {}
    try:
        return await localengine.install_engine(
            url=str(payload.get("url") or "").strip() or None,
            version=str(payload.get("version") or "").strip() or None,
        )
    except localengine.LocalError as exc:
        _refuse(exc)


@router.delete("/engine")
async def remove_engine() -> dict[str, Any]:
    """Delete the downloaded engine (never a PATH or setting binary)."""
    try:
        return await localengine.remove_engine()
    except localengine.LocalError as exc:
        _refuse(exc)


# --------------------------------------------------------------------------- #
# Catalog, models, downloads
# --------------------------------------------------------------------------- #


@router.get("/catalog")
async def local_catalog() -> list[dict[str, Any]]:
    return localengine.catalog_payload()


@router.get("/models")
async def local_models() -> list[dict[str, Any]]:
    return localengine.list_models()


@router.post("/models/download")
async def download_model(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Queue a download: ``{catalog_id}`` | ``{repo, file}`` | ``{url}`` → ``Download``.

    400 when nothing identifies a file, 409 when that file is already downloading.
    """
    payload = body or {}
    try:
        return localengine.start_download(
            catalog_id=str(payload.get("catalog_id") or "").strip() or None,
            repo=str(payload.get("repo") or "").strip() or None,
            file=str(payload.get("file") or "").strip() or None,
            url=str(payload.get("url") or "").strip() or None,
        )
    except localengine.LocalError as exc:
        _refuse(exc)


@router.post("/models/import")
async def import_model(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Bring a ``.gguf`` from elsewhere on disk: ``{path, mode?: link|copy|move}``."""
    payload = body or {}
    path = str(payload.get("path") or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="Give the path of an existing .gguf file.")
    try:
        return await localengine.import_model(path, str(payload.get("mode") or "link"))
    except localengine.LocalError as exc:
        _refuse(exc)


@router.delete("/models/{model_id}")
async def delete_model(model_id: str, force: str = "0") -> dict[str, Any]:
    """Remove a model from disk. 404 unknown; 409 while its instance runs unless ``?force=1``."""
    try:
        return await localengine.delete_model(model_id, force=_flag(force))
    except localengine.LocalError as exc:
        _refuse(exc)


@router.post("/models/{model_id}/pin")
async def pin_model(model_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """``{pinned: bool}`` — keep the model loaded (exempt from idle stop and eviction, started at startup).

    Returns the instance's ``LocalServer`` when one runs, else ``{model, pinned, running: false}``.
    """
    payload = body or {}
    if "pinned" not in payload:
        raise HTTPException(status_code=400, detail="Give pinned: true or false.")
    try:
        return localengine.set_pinned(model_id, _flag(payload.get("pinned")))
    except localengine.LocalError as exc:
        _refuse(exc)


@router.get("/downloads")
async def local_downloads() -> list[dict[str, Any]]:
    return localengine.downloads()


@router.delete("/downloads/{download_id}")
async def cancel_download(download_id: str) -> dict[str, Any]:
    """Cancel a download; its ``.part`` stays so a retry resumes."""
    try:
        return await localengine.cancel_download(download_id)
    except localengine.LocalError as exc:
        _refuse(exc)


# --------------------------------------------------------------------------- #
# The server pool (§31.4)
# --------------------------------------------------------------------------- #


@router.post("/server/start")
async def start_server(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Start an instance for ``{model, pin?}`` (or return the running one) → ``LocalServer``.

    400 unknown model, 409 no engine / port trouble / too big for the budget, 502 when
    it fails to come up, 503 when every loaded model is busy and it does not fit.
    ``pin`` sets the keep-loaded flag when given.
    """
    payload = body or {}
    model = str(payload.get("model") or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail="Give the id of a downloaded model.")
    pin = _flag(payload.get("pin")) if payload.get("pin") is not None else None
    try:
        return await localengine.start_server(model, pin=pin)
    except localengine.LocalError as exc:
        _refuse(exc)


@router.post("/server/stop")
async def stop_server(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Stop ``{model}``'s instance — or every instance when no model is given → ``{ok, stopped}``."""
    model = str((body or {}).get("model") or "").strip() or None
    return {"ok": True, "stopped": await localengine.stop_server(model)}


@router.get("/servers")
async def local_servers() -> list[dict[str, Any]]:
    """One ``LocalServer`` per instance the pool holds, by ``started_at``."""
    return localengine.servers()


@router.get("/pool")
async def local_pool() -> dict[str, Any]:
    """``LocalPool``: budget, usage, running and pinned models."""
    return localengine.pool_state()


@router.get("/server/log")
async def server_log(n: int = 100, model: str = "") -> dict[str, Any]:
    """The last ``n`` lines of one instance's output (``model`` omitted = the most recently used)."""
    return {"lines": localengine.server_log(model.strip() or None, n)}


@router.post("/test")
async def test_model(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Ping one local model (``{model?}``) — the same reply shape as ``POST /api/models/test``."""
    return await localengine.test_model(str((body or {}).get("model") or "").strip() or None)
