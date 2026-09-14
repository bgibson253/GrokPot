"""Model discovery, provider tests and the provider setup guides."""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, HTTPException

from .. import config, db, store
from ..providers import catalog, registry, tiers, mesh
from ..providers.base import ProviderError

router = APIRouter(prefix="/api", tags=["models"])


@router.get("/models")
async def get_models() -> dict[str, Any]:
    return await catalog.models_payload()


@router.get("/models/preflight")
async def models_preflight() -> dict[str, Any]:
    return mesh.preflight()


@router.get("/models/route")
async def model_route(spec: str = "default", agent: int | None = None) -> dict[str, Any]:
    row = await db.run_db(store.get_agent, agent, write=False) if agent is not None else None
    if agent is not None and row is None:
        raise HTTPException(status_code=404, detail="No such agent.")
    try:
        return mesh.plan(spec, row).as_dict()
    except (ProviderError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid model route configuration.") from exc


@router.post("/models/refresh")
async def refresh_models(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Force re-discovery for one provider (``{"provider": "groq"}``) or all of them."""
    provider_id = str((body or {}).get("provider") or "").strip().lower()
    if provider_id:
        if provider_id not in catalog.provider_ids():
            raise HTTPException(status_code=404, detail=f"Unknown provider '{provider_id}'.")
        entry = await catalog.discover_entry(provider_id, force=True)
        return {
            "provider": provider_id,
            "models": entry.get("models") or [],
            "error": entry.get("error"),
            "cached_at": entry.get("cached_at"),
        }
    return await catalog.models_payload(force=True)


@router.post("/models/test")
async def test_model(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Send a 1-token ping to check a key/endpoint works.

    v3.3 §24: the spec may name a subscription (``anthropic@work:claude-…``), or the
    body may carry ``account`` next to ``provider``/``model``.
    """
    payload = body or {}
    spec = await _spec_from_body(payload)
    started = time.perf_counter()
    try:
        provider_name, account, model, provider = registry.resolve_full(spec)
        reply = await provider.chat(
            model,
            "You are a connectivity check. Reply with the single word OK.",
            [{"role": "user", "content": "ping"}],
            [],
        )
    except ProviderError as exc:
        return {"ok": False, "model": spec, "latency_ms": _ms(started), "error": str(exc)}
    except Exception as exc:  # pragma: no cover - network dependent
        return {
            "ok": False,
            "model": spec,
            "latency_ms": _ms(started),
            "error": f"{type(exc).__name__}: {exc}",
        }
    return {
        "ok": True,
        "model": registry.spec_label(provider_name, account, model),
        "account": account,
        "latency_ms": _ms(started),
        "reply": reply.text[:200],
        "usage": reply.usage,
    }


@router.get("/models/vision")
async def vision_models() -> dict[str, Any]:
    """v3 §10: the models that can read images, and the one ``view_image`` defaults to.

    ``GET /api/models`` already tags each model (``vision: true`` plus a ``"vision"``
    tag); this is the small payload the Settings vision picker needs on its own.
    """
    from ..runtime import vision as vision_runtime

    specs = catalog.vision_specs()
    try:
        picked: str | None = vision_runtime.pick_model(None)
        reason = ""
    except vision_runtime.VisionError as exc:
        picked, reason = None, str(exc)
    return {
        "vision_models": specs,
        "default": picked,
        "reason": reason,
        "configured": config.get_settings().vision_model,
    }


@router.get("/providers/setup")
async def providers_setup() -> dict[str, Any]:
    return {"providers": catalog.setup_guides()}


@router.get("/models/suggest-tiers")
async def suggest_tiers() -> dict[str, Any]:
    payload = await catalog.models_payload()
    return {"tier_models": tiers.suggest_tier_models(payload)}


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


async def _spec_from_body(payload: dict[str, Any]) -> str:
    """Accept ``{provider, account?, model?}`` (v2/v3.3) or ``{model: "provider:model"}`` (v1)."""
    provider_id = str(payload.get("provider") or "").strip().lower()
    model = str(payload.get("model") or "").strip()
    account = registry.normalise_account(payload.get("account"))
    if model and ":" in model:
        return model
    if not provider_id:
        return model or "default"
    if model:
        return registry.spec_label(provider_id, account, model)
    catalog_default = (
        catalog.DEFAULT_CATALOG.get(provider_id, {}).get("standard")
        or catalog.DEFAULT_CATALOG.get(provider_id, {}).get("fast")
        or catalog.DEFAULT_CATALOG.get(provider_id, {}).get("frontier")
        or catalog.DEFAULT_CATALOG.get(provider_id, {}).get("local")
    )
    if catalog_default:
        return registry.spec_label(provider_id, account, catalog_default)
    models = catalog.cached_models(provider_id) or await catalog.discover(provider_id)
    if models:
        return registry.spec_label(provider_id, account, str(models[0]["id"]))
    return registry.spec_label(provider_id, account, "")
