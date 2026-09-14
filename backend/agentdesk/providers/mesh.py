"""Runtime snapshots for pure route planning; never discovers or pings a model."""
from __future__ import annotations

from dataclasses import replace

from .. import config
from . import catalog, health, pricing, registry, route
from .base import ProviderError


def plan(spec: str | None, agent: dict | None = None) -> route.RoutePlan:
    from . import failover

    provider_name, account_name, model_name = registry.resolve_spec3(spec, agent)
    requested = route.parse_spec(registry.spec_label(provider_name, account_name, model_name))
    economy = config.get_settings().tier_models.get("economy")
    inventory = []
    health_rows = {(r["provider"], r["account"]): r for r in health.snapshot()}
    for provider in registry.provider_names():
        models = {str(m["id"]) for m in catalog.cached_models(provider) + catalog.static_models(provider)}
        if provider == requested.provider:
            models.add(requested.model)
        if economy:
            fallback = route.parse_spec(economy)
            if provider == fallback.provider:
                models.add(fallback.model)
        for account in registry.enabled_account_ids(provider):
            configured = catalog.is_configured(provider, account)
            state = health_rows.get((provider, account), {})
            status = "unhealthy" if health.remaining(provider, account) > 0 else (
                "degraded" if state.get("state") == "degraded" else "unknown")
            for model in sorted(models):
                inventory.append(route.RouteAvailability(
                    registry.spec_label(provider, account, model), configured=configured,
                    credential_available=configured, health=status))
    result = route.discover_candidates(requested.spec, inventory, economy_fallback=economy)
    if failover.strategy_for(requested.provider) == failover.DEFAULT_ONLY:
        result = replace(result, candidates=tuple(
            c if c.relation == "requested" else replace(c, eligible=False, reason=c.reason + "; account strategy disables fallback")
            for c in result.candidates))
    return result


def preflight() -> dict:
    rows = []
    settings = config.get_settings()
    for tier in dict.fromkeys((*catalog.TIERS, *settings.tier_models)):
        spec = registry.resolve_tier(tier)
        try:
            result = plan(spec)
            requested = route.parse_spec(result.requested)
            known = {str(m["id"]) for m in catalog.cached_models(requested.provider) + catalog.static_models(requested.provider)}
            prices = pricing.price_for(requested.provider, requested.model)
            input_price, output_price = prices if prices is not None else (None, None)
            rows.append({"tier": tier, "spec": result.requested, "ok": bool(result.eligible),
                         "credential_available": any(c.credential_available for c in result.candidates),
                         "model_known": requested.model in known,
                         "pricing": {"input_per_m": input_price, "output_per_m": output_price,
                                     "source": "unknown" if prices is None else "catalog"},
                         "route": result.as_dict()})
        except (ProviderError, ValueError):
            rows.append({"tier": tier, "spec": spec, "ok": False,
                         "error": "Invalid configured model route", "credential_available": False,
                         "model_known": False, "pricing": None, "route": None})
    return {"ok": all(row["ok"] for row in rows), "offline": True, "tiers": rows}
