"""Settings and the model catalog."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from .. import config
from ..providers import catalog, registry
from ..providers.base import ProviderError
from ..runtime.inbox import publish_state
from ..schemas import SettingsPatch

router = APIRouter(prefix="/api", tags=["settings"])


@router.get("/settings")
async def get_settings() -> dict[str, Any]:
    settings = config.get_settings()
    return {
        **settings.redacted(),
        "workspace_root_resolved": str(settings.resolved_workspace_root()),
        "data_dir": str(config.data_dir()),
    }


@router.put("/settings")
async def put_settings(payload: SettingsPatch) -> dict[str, Any]:
    patch = payload.model_dump(exclude_none=True)
    if patch.get("default_model"):
        try:
            registry.resolve_spec(patch["default_model"])
        except ProviderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    for tier, spec in (patch.get("tier_models") or {}).items():
        if not spec:
            continue
        try:
            registry.resolve_spec(spec)
        except ProviderError as exc:
            raise HTTPException(status_code=400, detail=f"tier '{tier}': {exc}") from exc
    settings = config.update_settings(patch)
    catalog.reset_cache()
    await publish_state()
    return {
        **settings.redacted(),
        "workspace_root_resolved": str(settings.resolved_workspace_root()),
        "data_dir": str(config.data_dir()),
    }


# /api/models, /api/models/refresh, /api/models/test and /api/providers/setup live in
# routers/models.py.
