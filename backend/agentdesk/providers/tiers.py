"""Suggest a tier → model mapping from whatever providers are actually configured."""

from __future__ import annotations

from typing import Any

from .. import config
from .catalog import DEFAULT_CATALOG, TIERS

#: Never suggested unless the user has explicitly chosen it as their default model:
#: the mock provider answers with canned text, so silently mapping a tier to it would
#: make agents look like they are working while producing nothing real.
OFFLINE_ONLY: tuple[str, ...] = ("mock",)

#: Preference order for the cloud tiers (frontier/standard/fast).
CLOUD_PREFERENCE: tuple[str, ...] = (
    # v5.1: a Claude subscription the user already pays for beats the metered key.
    "claude",
    "anthropic",
    # v5.0 §34.3: a subscription the user already pays for beats metered keys — but not
    # Claude, which is still the best default for planning and long-running agents.
    "chatgpt",
    "openai",
    "openrouter",
    # v4.0 §32.4: the AI Gateway, right after OpenRouter — the same "one key, every vendor" shape.
    "vercel",
    "gemini",
    "groq",
    "xai",
    "mistral",
    "deepseek",
)

#: Preference order for the local tier. v3.8 §30.1: the built-in llama.cpp provider
#: comes first — it is the one GrokPot can set up by itself.
LOCAL_PREFERENCE: tuple[str, ...] = ("local", "ollama", "lmstudio")


def _explicitly_chosen(provider_id: str, models_payload: dict[str, Any]) -> bool:
    """True when the user has themselves pointed the default model at this provider."""
    default = str(models_payload.get("default_model") or "")
    if not default:
        default = str(config.get_settings().default_model or "")
    head = default.strip().lower().partition(":")[0]
    # v3.3 §24: the spec may name a subscription — "mock@work:mock" is still "mock".
    return head.partition("@")[0] == provider_id


def _spec(provider_id: str, model_id: str) -> str:
    """``provider:model``, or ``provider@account:model`` when only an extra account is keyed."""
    from . import catalog, registry

    return registry.spec_label(provider_id, catalog.first_configured_account(provider_id), model_id)


def suggest_tier_models(models_payload: dict[str, Any]) -> dict[str, str]:
    """Pick sensible ``tier -> "provider:model"`` defaults from a ``/api/models`` payload."""
    providers = {
        str(p.get("id") or p.get("provider")): p
        for p in models_payload.get("providers") or []
        if isinstance(p, dict)
    }
    usable = {
        pid: p
        for pid, p in providers.items()
        if p.get("configured")
        and (p.get("models") or DEFAULT_CATALOG.get(pid))
        and (pid not in OFFLINE_ONLY or _explicitly_chosen(pid, models_payload))
    }

    suggestions: dict[str, str] = {}
    for tier in TIERS:
        pick = _local_pick(usable) if tier == "local" else _cloud_pick(usable, tier)
        if pick:
            suggestions[tier] = pick
    return suggestions


def _model_ids(provider: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for model in provider.get("models") or []:
        if isinstance(model, dict) and model.get("id"):
            out.append(str(model["id"]))
        elif isinstance(model, str):
            out.append(model)
    return out


def _cloud_pick(usable: dict[str, dict[str, Any]], tier: str) -> str | None:
    order = [pid for pid in CLOUD_PREFERENCE if pid in usable]
    order += [pid for pid in usable if pid not in CLOUD_PREFERENCE and pid not in LOCAL_PREFERENCE]
    for provider_id in order:
        candidate = DEFAULT_CATALOG.get(provider_id, {}).get(tier)
        available = _model_ids(usable[provider_id])
        if candidate and (not available or candidate in available):
            return _spec(provider_id, candidate)
        if candidate:
            # The catalog default is gone from this account; fall back to a live id.
            near = _closest(available, candidate)
            if near:
                return _spec(provider_id, near)
        if available:
            return _spec(provider_id, available[0])
    return None


def _tool_capable(provider: dict[str, Any]) -> str | None:
    """The first model tagged ``tools`` — the ones that work as agents (v3.8 §30.1)."""
    for model in provider.get("models") or []:
        if isinstance(model, dict) and model.get("id") and "tools" in (model.get("tags") or []):
            return str(model["id"])
    return None


def _local_pick(usable: dict[str, dict[str, Any]]) -> str | None:
    for provider_id in LOCAL_PREFERENCE:
        provider = usable.get(provider_id)
        if not provider:
            continue
        available = _model_ids(provider)
        if available:
            preferred = _tool_capable(provider) if provider_id == "local" else None
            return _spec(provider_id, preferred or available[0])
    for provider_id in usable:
        local = DEFAULT_CATALOG.get(provider_id, {}).get("local")
        if local:
            return _spec(provider_id, local)
    return None


def _closest(available: list[str], wanted: str) -> str | None:
    """Cheap similarity: the first id sharing the wanted id's leading token."""
    stem = wanted.split("-")[0].split("/")[-1].lower()
    for model_id in available:
        if stem and stem in model_id.lower():
            return model_id
    return available[0] if available else None
