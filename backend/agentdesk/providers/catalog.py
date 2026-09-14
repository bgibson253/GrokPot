"""Provider metadata, live model discovery with an on-disk cache, and setup guides.

``discover(provider_id)`` asks each provider what models it has (10-minute in-memory
cache, mirrored to ``<data_dir>/models_cache.json`` so the picker is instant after a
restart). Nothing here raises for an unreachable provider: it returns an empty list
and the error text ends up in the payload.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from .. import config
from . import pricing

TIERS: tuple[str, ...] = ("frontier", "standard", "fast", "local")

CACHE_TTL_SECONDS = 600
DISCOVERY_TIMEOUT = 5.0

DEFAULT_CATALOG: dict[str, dict[str, str]] = {
    # v5.0 §34.3: derived at runtime from whatever ``model/list`` calls the default
    # model (Codex advertises exactly one), never hard-coded — see
    # :func:`set_default_catalog`, which ``codexserver.models()`` calls.
    "chatgpt": {},
    # v5.1: Claude Code's aliases always mean the newest model of each family.
    "claude": {"frontier": "opus", "standard": "sonnet", "fast": "haiku"},
    "anthropic": {
        "frontier": "claude-opus-4-5",
        "standard": "claude-sonnet-4-5",
        "fast": "claude-haiku-4-5",
    },
    "openai": {
        "frontier": "gpt-5",
        "standard": "gpt-5-mini",
        "fast": "gpt-5-nano",
    },
    "gemini": {
        "frontier": "gemini-2.5-pro",
        "standard": "gemini-2.5-flash",
        "fast": "gemini-2.5-flash-lite",
    },
    "groq": {
        "standard": "openai/gpt-oss-120b",
        "fast": "llama-3.1-8b-instant",
    },
    "xai": {
        "frontier": "grok-4",
        "standard": "grok-3",
        "fast": "grok-3-mini",
    },
    "mistral": {
        "frontier": "mistral-large-latest",
        "standard": "mistral-medium-latest",
        "fast": "mistral-small-latest",
    },
    "deepseek": {
        "frontier": "deepseek-reasoner",
        "standard": "deepseek-chat",
        "fast": "deepseek-chat",
    },
    "openrouter": {
        "frontier": "anthropic/claude-opus-4.5",
        "standard": "anthropic/claude-sonnet-4.5",
        "fast": "openai/gpt-5-mini",
    },
    # v4.0 §32.4: Vercel AI Gateway ids are ``vendor/model``.
    "vercel": {
        "frontier": "anthropic/claude-opus-4.5",
        "standard": "anthropic/claude-sonnet-4.5",
        "fast": "openai/gpt-5-mini",
    },
    "local": {},
    "ollama": {},
    "lmstudio": {},
    "mock": {
        "frontier": "mock",
        "standard": "mock",
        "fast": "mock",
        "local": "mock",
    },
}

#: Fallback lists used when a provider cannot be reached (all overridable by discovery).
STATIC_MODELS: dict[str, list[str]] = {
    "anthropic": [
        "claude-opus-4-5",
        "claude-opus-4-1",
        "claude-sonnet-4-5",
        "claude-haiku-4-5",
        "claude-3-7-sonnet-latest",
        "claude-3-5-haiku-latest",
    ],
    "openai": [
        "gpt-5",
        "gpt-5-mini",
        "gpt-5-nano",
        "gpt-4.1",
        "gpt-4.1-mini",
        "gpt-4o",
        "gpt-4o-mini",
        "o3",
        "o4-mini",
    ],
    "gemini": [
        "gemini-2.5-pro",
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
        "gemini-2.0-flash",
    ],
    "groq": [
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "llama-3.3-70b-versatile",
        "llama-3.1-8b-instant",
        "moonshotai/kimi-k2-instruct",
        "qwen/qwen3-32b",
    ],
    "xai": ["grok-4", "grok-3", "grok-3-mini", "grok-code-fast-1"],
    "mistral": [
        "mistral-large-latest",
        "mistral-medium-latest",
        "mistral-small-latest",
        "magistral-medium-latest",
        "codestral-latest",
    ],
    "deepseek": ["deepseek-chat", "deepseek-reasoner"],
    # v4.0 §32.4: a handful across vendors; discovery (``GET /v1/models``) lists the rest.
    "vercel": [
        "anthropic/claude-opus-4.5",
        "anthropic/claude-sonnet-4.5",
        "openai/gpt-5-mini",
        "google/gemini-2.5-flash",
        "xai/grok-4",
        "deepseek/deepseek-v3.2",
    ],
    "mock": ["mock"],
}

#: Last connectivity check per provider account — keyed by :func:`health_key`, i.e. the
#: bare provider id for its default account and ``provider@account`` for an extra one
#: (v3.3 §24). Written by the connect router through
#: :func:`set_health`: ``{"ok": bool, "error": str|None, "at": iso}``. Surfaces as
#: ``verified`` in the payload and is persisted in ``models_cache.json`` under
#: :data:`HEALTH_KEY`, so a key the provider rejected still shows as rejected after a
#: restart instead of silently looking untested.
health: dict[str, dict[str, Any]] = {}

#: Key the health map is stored under inside ``models_cache.json``.
HEALTH_KEY = "__health__"

#: Everything the UI needs to show, configure and test a provider.
PROVIDER_META: dict[str, dict[str, Any]] = {
    "chatgpt": {
        # v5.0 §34: the only provider you *sign in* to. OpenAI has no OAuth that mints an
        # API key, but Codex owns the ChatGPT sign-in — so the subscription becomes a
        # provider without a key ever being pasted.
        "name": "ChatGPT (Codex)",
        "kind": "cloud",
        "connect": "signin",
        "needs": None,
        "key_field": "",
        "free_tier": False,
        "signup_url": "https://chatgpt.com",
        "docs_url": "https://developers.openai.com/codex/app-server",
        "key_hint": "",
        "notes": (
            "Uses your ChatGPT Plus/Pro subscription through OpenAI's Codex — sign in once "
            "in the browser, no API key. Agents can use GrokPot's project, planning and "
            "agent tools with the existing permissions and approval settings, alongside Codex's "
            "shell and file tools inside the project workspace."
        ),
        "steps": [
            "Press Install Codex if GrokPot says it is missing (it runs `npm install -g @openai/codex`).",
            "Press Sign in with ChatGPT — your browser opens; approve there and it comes back here.",
            "Pick a model: use chatgpt:<model> anywhere a model is chosen (the default is marked).",
            "Agents on these models work through Codex in the project's workspace — its commands still ask you.",
        ],
    },
    "claude": {
        # v5.1: the Claude twin of the ChatGPT card — a sign-in, not a key. Claude
        # Code owns the OAuth sign-in for Pro/Max; GrokPot drives the CLI.
        "name": "Claude (subscription)",
        "kind": "cloud",
        "connect": "signin",
        "needs": None,
        "key_field": "",
        "free_tier": False,
        "signup_url": "https://claude.ai",
        "docs_url": "https://docs.claude.com/en/docs/claude-code/overview",
        "key_hint": "",
        "notes": (
            "Uses your Claude Pro/Max subscription through Anthropic's Claude Code CLI — "
            "sign in once, no API key. Agents can use GrokPot's project, planning and agent "
            "tools with the existing permissions and approval settings, alongside Claude Code's "
            "shell and file tools inside the project workspace."
        ),
        "steps": [
            "Press Install Claude Code if GrokPot says it is missing (it runs `npm install -g @anthropic-ai/claude-code`).",
            "Open a terminal, run `claude`, then `/login` — approve in the browser. Or run `claude setup-token` and paste the token here.",
            "Press Recheck; pick a model: use claude:sonnet, claude:opus or claude:haiku anywhere a model is chosen.",
            "Agents on these models work through Claude Code in the project's workspace — its commands still ask you.",
        ],
    },
    "anthropic": {
        "name": "Anthropic",
        "kind": "cloud",
        "key_url": "https://console.anthropic.com/settings/keys",
        "connect": "paste",
        "key_field": "anthropic_api_key",
        "needs": "api_key",
        "signup_url": "https://console.anthropic.com",
        "docs_url": "https://docs.anthropic.com",
        "key_hint": "sk-ant-…",
        "free_tier": False,
        "notes": "Claude models. Best default for planning and long-running agents.",
        "steps": [
            "Open console.anthropic.com and sign in (or create an account).",
            "Add a payment method or credits under Billing — there is no free tier.",
            "Go to API Keys → Create Key, name it 'GrokPot', and copy it.",
            "Paste the key here (it starts with sk-ant-) and press Test.",
        ],
    },
    "openai": {
        "name": "OpenAI",
        "kind": "cloud",
        "key_url": "https://platform.openai.com/api-keys",
        "connect": "paste",
        "key_field": "openai_api_key",
        "needs": "api_key",
        "signup_url": "https://platform.openai.com/api-keys",
        "docs_url": "https://platform.openai.com/docs",
        "key_hint": "sk-…",
        "free_tier": False,
        # v5.0 §34.5: say the honest thing about OAuth right on the card.
        "notes": (
            "GPT-5 family. Requires prepaid credits on the platform account. "
            "OpenAI has no OAuth for API keys — paste one here, or sign in with ChatGPT "
            "to use your subscription instead."
        ),
        "steps": [
            "Open platform.openai.com/api-keys and sign in.",
            "Add credit under Billing (a new project needs at least $5).",
            "Click Create new secret key, scope it to your project, and copy it.",
            "Paste it here and press Test.",
        ],
    },
    "openrouter": {
        "name": "OpenRouter",
        "kind": "cloud",
        "key_url": "https://openrouter.ai/settings/keys",
        "connect": "oauth",
        "key_field": "openrouter_api_key",
        "needs": "api_key",
        "signup_url": "https://openrouter.ai/keys",
        "docs_url": "https://openrouter.ai/docs",
        "key_hint": "sk-or-v1-…",
        "free_tier": True,
        "notes": (
            "One key for hundreds of models across vendors, with live prices. "
            "Model ids ending in ':free' cost nothing (rate-limited)."
        ),
        "steps": [
            "Open openrouter.ai/keys and sign in with Google/GitHub.",
            "Click Create Key, name it 'GrokPot', and copy the sk-or-v1-… value.",
            "Optional: add credits under Credits — free models work without any.",
            "Paste the key here and press Test. Prices come back live with the model list.",
        ],
    },
    "vercel": {
        # v4.0 §32.4: the AI Gateway — paste-and-go like every other cloud key.
        "name": "Vercel AI Gateway",
        "kind": "cloud",
        "key_url": "https://vercel.com/d?to=%2F%5Bteam%5D%2F%7E%2Fai-gateway%2Fapi-keys&title=AI+Gateway+API+Keys",
        "connect": "paste",
        "key_field": "vercel_ai_gateway_api_key",
        "needs": "api_key",
        "signup_url": "https://vercel.com/signup",
        "docs_url": "https://vercel.com/docs/ai-gateway",
        "key_hint": "vck_…",
        "free_tier": False,
        "notes": "One key for 200+ models from every vendor with usage in your Vercel dashboard; BYOK supported.",
        "steps": [
            "Open the AI Gateway → API Keys page of your Vercel team (the button opens it).",
            "Click Create key, name it 'GrokPot', and copy the vck_… value.",
            "Paste it here and press Test — the model list comes back live with ids like anthropic/claude-sonnet-4.5.",
            "Usage and spend show up in the Vercel dashboard; add your own vendor keys there (BYOK) to bill them directly.",
        ],
    },
    "gemini": {
        "name": "Google Gemini",
        "kind": "cloud",
        "key_url": "https://aistudio.google.com/apikey",
        "connect": "paste",
        "key_field": "gemini_api_key",
        "needs": "api_key",
        "signup_url": "https://aistudio.google.com/apikey",
        "docs_url": "https://ai.google.dev/gemini-api/docs/openai",
        "key_hint": "AIza…",
        "free_tier": True,
        "notes": "Has a genuinely usable free tier (rate-limited) — good for a cheap 'fast' tier.",
        "steps": [
            "Open aistudio.google.com/apikey and sign in with a Google account.",
            "Click Create API key and pick a project (a new one is fine).",
            "Copy the AIza… key and paste it here.",
            "Press Test. The free tier needs no billing; add billing later for higher limits.",
        ],
    },
    "groq": {
        "name": "Groq",
        "kind": "cloud",
        "key_url": "https://console.groq.com/keys",
        "connect": "paste",
        "key_field": "groq_api_key",
        "needs": "api_key",
        "signup_url": "https://console.groq.com/keys",
        "docs_url": "https://console.groq.com/docs/openai",
        "key_hint": "gsk_…",
        "free_tier": True,
        "notes": "Very fast open-weight models with a free tier — a strong 'fast' tier choice.",
        "steps": [
            "Open console.groq.com/keys and sign in.",
            "Click Create API Key, name it 'GrokPot', and copy the gsk_… value.",
            "Paste it here and press Test.",
            "The free tier is rate-limited per minute; upgrade to Dev Tier for more.",
        ],
    },
    "xai": {
        "name": "xAI (Grok)",
        "kind": "cloud",
        "key_url": "https://console.x.ai/",
        "connect": "paste",
        "key_field": "xai_api_key",
        "needs": "api_key",
        "signup_url": "https://console.x.ai",
        "docs_url": "https://docs.x.ai",
        "key_hint": "xai-…",
        "free_tier": False,
        "notes": "Grok models over an OpenAI-compatible endpoint.",
        "steps": [
            "Open console.x.ai and sign in.",
            "Create a team if prompted, then add credits under Billing.",
            "Go to API Keys → Create API Key and copy the xai-… value.",
            "Paste it here and press Test.",
        ],
    },
    "mistral": {
        "name": "Mistral",
        "kind": "cloud",
        "key_url": "https://console.mistral.ai/api-keys",
        "connect": "paste",
        "key_field": "mistral_api_key",
        "needs": "api_key",
        "signup_url": "https://console.mistral.ai/api-keys",
        "docs_url": "https://docs.mistral.ai",
        "key_hint": "…32-char key",
        "free_tier": True,
        "notes": "Free experiment tier available after phone verification; cheap small models.",
        "steps": [
            "Open console.mistral.ai/api-keys and sign in.",
            "Verify your phone number to unlock the free experiment plan.",
            "Click Create new key, copy it, and paste it here.",
            "Press Test. Switch to a paid plan for production rate limits.",
        ],
    },
    "deepseek": {
        "name": "DeepSeek",
        "kind": "cloud",
        "key_url": "https://platform.deepseek.com/api_keys",
        "connect": "paste",
        "key_field": "deepseek_api_key",
        "needs": "api_key",
        "signup_url": "https://platform.deepseek.com/api_keys",
        "docs_url": "https://api-docs.deepseek.com",
        "key_hint": "sk-…",
        "free_tier": False,
        "notes": "Very cheap chat and reasoning models; off-peak discounts apply.",
        "steps": [
            "Open platform.deepseek.com/api_keys and sign in.",
            "Top up a small balance under Billing (a few dollars lasts a long time).",
            "Create an API key and copy the sk-… value.",
            "Paste it here and press Test.",
        ],
    },
    "local": {
        # v3.8 §30: GGUF models served by GrokPot's own llama-server — set up in-app.
        "name": "Built-in (llama.cpp)",
        "kind": "local",
        "key_url": "https://github.com/ggml-org/llama.cpp/releases",
        "connect": "builtin",
        "key_field": "",
        "needs": None,
        "signup_url": None,
        "docs_url": "https://github.com/ggml-org/llama.cpp/tree/master/tools/server",
        "key_hint": "",
        "free_tier": True,
        "notes": (
            "Runs GGUF models on this machine with llama.cpp — no Ollama, no key, and "
            "nothing leaves the computer. Several models can be loaded at once (one server "
            "each, within a memory budget); they start on demand and stop when idle unless "
            "you keep them loaded."
        ),
        "steps": [
            "Press Set up — GrokPot downloads llama-server for this machine (or point it at one you built).",
            "Pick a model from the library, paste a Hugging Face repo + file, or import a .gguf from disk.",
            "Use local:<model> anywhere a model is chosen — each model starts its own server on first use.",
            "Tick Keep loaded on the models your projects rely on so they stay warm and start with GrokPot.",
        ],
    },
    "ollama": {
        "name": "Ollama (local)",
        "kind": "local",
        "key_url": "https://ollama.com/download",
        "connect": "install",
        "recommended_models": ["llama3.2", "qwen2.5:7b", "gemma3", "phi4-mini", "deepseek-r1:8b"],
        "key_field": "",
        "base_url_field": "ollama_base_url",
        "needs": "base_url",
        "signup_url": "https://ollama.com/download",
        "docs_url": "https://github.com/ollama/ollama/blob/main/docs/api.md",
        "key_hint": "",
        "free_tier": True,
        "notes": "Runs models on this machine — free and private. Use tool-capable models for agents.",
        "steps": [
            "Install Ollama from ollama.com/download and launch it.",
            "Pull a tool-capable model, e.g. `ollama pull qwen3:8b` or `ollama pull llama3.1:8b`.",
            "Leave the base URL at http://localhost:11434 unless you changed the port.",
            "Press Refresh models — pulled models appear immediately.",
        ],
    },
    "lmstudio": {
        "name": "LM Studio (local)",
        "kind": "local",
        "key_url": "https://lmstudio.ai/download",
        "connect": "install",
        "key_field": "",
        "base_url_field": "lmstudio_base_url",
        "needs": "base_url",
        "signup_url": "https://lmstudio.ai",
        "docs_url": "https://lmstudio.ai/docs/app/api",
        "key_hint": "",
        "free_tier": True,
        "notes": "Local GGUF models with an OpenAI-compatible server — free and private.",
        "steps": [
            "Install LM Studio from lmstudio.ai and download a model in the Discover tab.",
            "Open the Developer tab and press Start Server (default port 1234).",
            "Leave the base URL at http://localhost:1234/v1.",
            "Press Refresh models — loaded models appear immediately.",
        ],
    },
    "mock": {
        "name": "Mock (offline)",
        "kind": "local",
        "key_field": "",
        "needs": None,
        "signup_url": None,
        "docs_url": None,
        "key_hint": "",
        "free_tier": True,
        "notes": "Deterministic offline provider used by the tests and for demos.",
        "steps": ["Nothing to configure — select mock:mock as the default model."],
    },
}

CUSTOM_META: dict[str, Any] = {
    "kind": "custom",
    "needs": "base_url",
    "signup_url": None,
    "docs_url": None,
    "key_hint": "provider-specific",
    "free_tier": False,
    "notes": "Any OpenAI-compatible server: vLLM, llama.cpp, Together, Fireworks, a proxy…",
    "steps": [
        "Enter a short id (slug), a display name and the base URL ending in /v1.",
        "Add an API key if the server needs one; leave it blank for a local server.",
        "Press Refresh models — the list comes from GET <base_url>/models.",
    ],
}

_lock = threading.RLock()
_cache: dict[str, dict[str, Any]] = {}
_cache_loaded = False
_cache_key: str | None = None

# --------------------------------------------------------------------------- #
# Tier helpers (kept from v1)
# --------------------------------------------------------------------------- #


def tier_map(provider: str) -> dict[str, str]:
    return dict(DEFAULT_CATALOG.get(provider, {}))


def set_default_catalog(provider_id: str, mapping: dict[str, str]) -> None:
    """Point one provider's tier defaults at models only known at runtime (v5.0 §34.3).

    ``chatgpt`` has no fixed model list to hard-code: Codex reports what this
    subscription may use and which of those is the default, so
    ``codexserver.models()`` writes the tiers here instead.
    """
    with _lock:
        DEFAULT_CATALOG[provider_id] = {
            str(tier): str(model) for tier, model in (mapping or {}).items() if model
        }


def model_for_tier(provider: str, tier: str) -> str | None:
    return DEFAULT_CATALOG.get(provider, {}).get(tier)


# --------------------------------------------------------------------------- #
# Provider listing
# --------------------------------------------------------------------------- #


def provider_ids() -> list[str]:
    """Built-in providers plus the user's custom ones, in display order."""
    ids = [
        # v5.0 §34.3: first, because signing in beats pasting a key — it is the one
        # provider a user can connect without leaving GrokPot.
        "chatgpt",
        "claude",  # v5.1
        "anthropic",
        "openai",
        "openrouter",
        "vercel",  # v4.0 §32.4
        "gemini",
        "groq",
        "xai",
        "mistral",
        "deepseek",
        "local",
        "ollama",
        "lmstudio",
    ]
    ids += [str(p.id) for p in config.get_settings().custom_providers if p.id]
    ids.append("mock")
    return ids


def provider_meta(provider_id: str) -> dict[str, Any]:
    if provider_id in PROVIDER_META:
        return dict(PROVIDER_META[provider_id])
    custom = config.get_settings().custom_provider(provider_id)
    meta = dict(CUSTOM_META)
    meta["name"] = (custom.name if custom and custom.name else provider_id) or provider_id
    meta["key_field"] = ""
    return meta


def is_configured(provider_id: str, account: str = "default") -> bool:
    """Whether one account of a provider has everything it needs to make a call (v3.3 §24)."""
    from . import registry  # local import: registry imports this module lazily too

    try:
        return registry.get_provider(provider_id, account).configured()
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# Accounts (v3.3 §24)
# --------------------------------------------------------------------------- #


def mask_key(key: str | None) -> str:
    """``"sk-ant-api03-abc…wxyz"`` → ``"sk-…wxyz"``; empty for no key."""
    value = str(key or "").strip()
    if not value:
        return ""
    if len(value) <= 6:
        return "…" + value[-2:]
    head = value.split("-")[0]
    prefix = f"{head}-" if head and len(head) <= 6 and "-" in value else value[:4]
    return f"{prefix}…{value[-4:]}"


def account_key_field(provider_id: str) -> str:
    """The settings field holding the ``default`` account's key ("" when there is none)."""
    return str(provider_meta(provider_id).get("key_field") or "")


def default_account_key(provider_id: str) -> str:
    field = account_key_field(provider_id)
    if field:
        return str(getattr(config.get_settings(), field, "") or "")
    custom = config.get_settings().custom_provider(provider_id)
    return str(custom.api_key or "") if custom else ""


def health_key(provider_id: str, account: str = "default") -> str:
    """``provider`` for the default account, ``provider@account`` for an extra one.

    The default account keeps the bare provider id so a verdict written by an earlier
    version (and the ``models_cache.json`` it left behind) is still read back.
    """
    from . import registry

    account_id = registry.normalise_account(account)
    return provider_id if account_id == registry.DEFAULT_ACCOUNT else f"{provider_id}@{account_id}"


def strategy_of(provider_id: str) -> str:
    """``"failover"`` | ``"round_robin"`` | ``"default"`` for one provider."""
    from . import failover

    return failover.strategy_for(provider_id)


def account_entry(provider_id: str, account: str = "default") -> dict[str, Any]:
    """One entry of the ``accounts`` list in ``GET /api/models`` (v3.3 §24)."""
    from . import registry

    account_id = registry.normalise_account(account)
    is_default = account_id == registry.DEFAULT_ACCOUNT
    stored = None if is_default else config.get_settings().account(provider_id, account_id)
    verdict = health_of(health_key(provider_id, account_id))
    key = default_account_key(provider_id) if is_default else (stored.api_key if stored else "")
    return {
        "id": account_id,
        "label": "Default" if is_default else ((stored.label if stored else "") or account_id),
        "configured": is_configured(provider_id, account_id),
        "verified": verdict.get("ok"),
        "verify_error": verdict.get("error"),
        "is_default": is_default,
        "enabled": True if is_default else bool(stored.enabled if stored else False),
        "masked_key": mask_key(key),
        "base_url": (stored.base_url if stored else "") or "",
        "org_id": (stored.org_id if stored else "") or "",
    }


def accounts_payload(provider_id: str) -> list[dict[str, Any]]:
    """Every account of a provider, ``default`` first — even when it has no key yet."""
    from . import registry

    return [account_entry(provider_id, account) for account in registry.account_ids(provider_id)]


def configured_accounts(provider_id: str) -> list[str]:
    """Enabled accounts of a provider that have everything they need, ``default`` first."""
    from . import registry

    return [a for a in registry.enabled_account_ids(provider_id) if is_configured(provider_id, a)]


def first_configured_account(provider_id: str) -> str | None:
    """The account discovery and the model picker use for a provider (``None`` = none usable)."""
    accounts = configured_accounts(provider_id)
    return accounts[0] if accounts else None


# --------------------------------------------------------------------------- #
# Cache
# --------------------------------------------------------------------------- #


def cache_path() -> str:
    return str(config.data_dir() / "models_cache.json")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_current_data_dir() -> None:
    """Drop the in-memory cache when the data directory changed (CLI flag, tests)."""
    global _cache_key, _cache_loaded
    path = cache_path()
    with _lock:
        if _cache_key == path:
            return
        _cache_key = path
        _cache.clear()
        health.clear()
        _cache_loaded = False


def _load_cache() -> None:
    global _cache_loaded
    _ensure_current_data_dir()
    with _lock:
        if _cache_loaded:
            return
        _cache_loaded = True
        try:
            raw = json.loads(Path(cache_path()).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return
        for key, value in raw.items():
            if key == HEALTH_KEY:
                if isinstance(value, dict):
                    health.update(
                        {str(name): entry for name, entry in value.items() if isinstance(entry, dict)}
                    )
                continue
            if isinstance(value, dict) and isinstance(value.get("models"), list):
                _cache[str(key)] = value


def _save_cache() -> None:
    with _lock:
        snapshot = json.dumps({**_cache, HEALTH_KEY: dict(health)}, indent=2, default=str)
    path = Path(cache_path())
    try:  # written via a temp file so a crash cannot leave a half-written cache
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(snapshot, encoding="utf-8")
        temporary.replace(path)
    except OSError:  # pragma: no cover - read-only data dir
        pass


def set_health(provider_id: str, ok: bool, error: str | None = None) -> dict[str, Any]:
    """Record (and persist) the result of a live connectivity check.

    ``provider_id`` is a health key: a bare provider id for its default account, or
    ``provider@account`` for an extra one — see :func:`health_key` (v3.3 §24).
    """
    _load_cache()
    entry = {"ok": bool(ok), "error": error, "at": _now().isoformat()}
    with _lock:
        health[provider_id] = entry
    _save_cache()
    return entry


def forget_health(provider_id: str) -> None:
    """Forget a stale verdict — the key or base URL just changed (a :func:`health_key`)."""
    _load_cache()
    with _lock:
        existed = health.pop(provider_id, None) is not None
    if existed:
        _save_cache()


def health_of(provider_id: str) -> dict[str, Any]:
    _load_cache()
    with _lock:
        return dict(health.get(provider_id) or {})


def reset_cache() -> None:
    """Drop the in-memory model cache (settings changed, or a test wants a clean slate).

    The health verdicts are deliberately kept: a rejected key stays rejected until it
    is replaced (``forget_health``) or checked again (``set_health``).
    """
    global _cache_loaded, _cache_key
    _load_cache()
    with _lock:
        _cache.clear()
        _cache_loaded = True
        _cache_key = cache_path()


def _cached(provider_id: str) -> dict[str, Any] | None:
    _load_cache()
    with _lock:
        entry = _cache.get(provider_id)
    if not entry:
        return None
    stamp = entry.get("cached_at")
    try:
        age = (_now() - datetime.fromisoformat(str(stamp))).total_seconds()
    except (TypeError, ValueError):
        return None
    return entry if age < CACHE_TTL_SECONDS else None


def cached_models(provider_id: str) -> list[dict[str, Any]]:
    """Whatever is in the cache right now (fresh or stale), without any network call."""
    _load_cache()
    with _lock:
        entry = _cache.get(provider_id) or {}
    models = entry.get("models")
    return list(models) if isinstance(models, list) else []


def _store(provider_id: str, models: list[dict[str, Any]], error: str | None) -> dict[str, Any]:
    _ensure_current_data_dir()
    entry = {
        "models": models,
        "error": error,
        "cached_at": _now().isoformat(),
        "reachable": error is None,
    }
    with _lock:
        _cache[provider_id] = entry
    _save_cache()
    return entry


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# Vision capability (v3 §10)
# --------------------------------------------------------------------------- #

#: Model ids that can read images, by name pattern. Ids arrive in many shapes
#: (``gpt-4o``, ``openai/gpt-4o``, ``llama3.2-vision:11b``), so these are substring
#: regexes over the lower-cased id rather than exact matches. A model the list does
#: not know is treated as text-only: ``view_image`` then picks another model instead
#: of sending an image the provider would silently drop.
VISION_MODEL_PATTERNS: tuple[str, ...] = (
    # Anthropic: every Claude 3 / 4 / 5 model reads images (Opus, Sonnet, Haiku, Fable alike).
    r"claude-(?:3|4|5|opus|sonnet|haiku|fable)",
    r"(?:^|[/:_-])fable(?:$|[-_.]|$)",
    # OpenAI: 4o, 4.1, 5 and the o-series reasoning models.
    r"gpt-4o",
    r"chatgpt-4o",
    r"gpt-4\.1",
    r"gpt-4-turbo",
    r"gpt-5",
    r"(?:^|[/:_-])o[34](?:$|[-_.])",
    # Google
    r"gemini",
    r"gemma-?3",
    # xAI
    r"grok-4",
    r"grok[\w.-]*vision",
    # Open weights (Ollama, LM Studio, OpenRouter, Mistral)
    r"pixtral",
    r"llava",
    r"moondream",
    r"minicpm-v",
    r"internvl",
    r"llama-?3\.2[\w.-]*vision",
    r"qwen2(?:\.5)?-vl",
    r"qwen[\w.]*-vl",
    # Anything that says so in its name, and any "-vl" variant.
    r"vision",
    r"(?:^|[/:_-])vl(?:$|[-_.:])",
)

#: Providers whose every model reads images. ``mock`` is here so ``view_image`` and the
#: vision endpoint are testable offline.
VISION_PROVIDERS: frozenset[str] = frozenset({"mock"})

_VISION_RE = re.compile("|".join(VISION_MODEL_PATTERNS), re.IGNORECASE)


def is_vision_model(provider: str, model_id: str) -> bool:
    """Whether ``provider:model_id`` is known to accept image input."""
    provider_id = (provider or "").strip().lower()
    if provider_id in VISION_PROVIDERS:
        return True
    if provider_id == "local":
        # v3.8 §30.1: only a downloaded projector (`<id>.mmproj.gguf`) makes a local
        # model see — a name pattern alone never does.
        from ..runtime import localengine

        return localengine.has_mmproj(model_id)
    if provider_id == "chatgpt":
        # v5.0 §34.3: Codex says so itself — `inputModalities` containing "image".
        from ..runtime import codexserver

        return codexserver.sees_images(model_id)
    if provider_id == "claude":
        return True  # every current Claude model reads images (Claude Code's Read tool)
    return bool(_VISION_RE.search((model_id or "").strip().lower()))


def vision_specs() -> list[str]:
    """``provider:model`` for every vision-capable model of a configured provider.

    Reads the on-disk/in-memory model cache and the static fallbacks only — never the
    network — so ``view_image`` can pick a model without a discovery round trip.
    Ordered by :func:`provider_ids`, so the strongest configured cloud provider wins.
    """
    from . import registry

    out: list[str] = []
    for provider_id in provider_ids():
        # v3.3 §24: a provider may only be configured through an extra account.
        account = next(
            (a for a in registry.enabled_account_ids(provider_id) if is_configured(provider_id, a)),
            None,
        )
        if account is None:
            continue
        models = cached_models(provider_id) or static_models(provider_id)
        known = [str(m.get("id") or "") for m in models if m.get("id")]
        if not known:
            known = [m for m in DEFAULT_CATALOG.get(provider_id, {}).values() if m]
        for model_id in known:
            if is_vision_model(provider_id, model_id):
                spec = registry.spec_label(provider_id, account, model_id)
                if spec not in out:
                    out.append(spec)
    return out


def model_info(
    provider: str,
    model_id: str,
    label: str | None = None,
    context_length: int | None = None,
    input_price_per_m: float | None = None,
    output_price_per_m: float | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    if input_price_per_m is None and output_price_per_m is None:
        known = pricing.price_for(provider, model_id)
        if known is not None:
            input_price_per_m, output_price_per_m = known
    all_tags = list(tags or [])
    vision = is_vision_model(provider, model_id)
    if vision and "vision" not in all_tags:
        all_tags.append("vision")
    return {
        "id": model_id,
        "label": label or model_id,
        "provider": provider,
        "context_length": context_length,
        "input_price_per_m": input_price_per_m,
        "output_price_per_m": output_price_per_m,
        "tags": all_tags,
        "vision": vision,
    }


def static_models(provider_id: str) -> list[dict[str, Any]]:
    return [model_info(provider_id, m, tags=["static"]) for m in STATIC_MODELS.get(provider_id, [])]


_OPENAI_EXCLUDE = (
    "embedding",
    "tts",
    "whisper",
    "dall-e",
    "moderation",
    "realtime",
    "audio",
    "transcribe",
    "image",
    "sora",
    "davinci",
    "babbage",
    "omni-moderation",
    "codex-mini",
)


def _openai_chat_capable(model_id: str) -> bool:
    lowered = model_id.lower()
    if any(bad in lowered for bad in _OPENAI_EXCLUDE):
        return False
    return lowered.startswith(("gpt-", "o1", "o3", "o4", "chatgpt-"))


async def _discover_anthropic(key: str) -> list[dict[str, Any]]:
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    async with httpx.AsyncClient(timeout=DISCOVERY_TIMEOUT) as client:
        response = await client.get("https://api.anthropic.com/v1/models?limit=100", headers=headers)
        response.raise_for_status()
        payload = response.json()
    out: list[dict[str, Any]] = []
    for entry in payload.get("data") or []:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        out.append(model_info("anthropic", str(entry["id"]), label=str(entry.get("display_name") or entry["id"])))
    return out


async def _discover_openai_style(
    provider_id: str,
    base_url: str,
    api_key: str,
    extra_headers: dict[str, str] | None = None,
    chat_filter: bool = False,
) -> list[dict[str, Any]]:
    headers = dict(extra_headers or {})
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    url = f"{base_url.rstrip('/')}/models"
    async with httpx.AsyncClient(timeout=DISCOVERY_TIMEOUT) as client:
        response = await client.get(url, headers=headers)
        response.raise_for_status()
        payload = response.json()

    entries = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        return []
    out: list[dict[str, Any]] = []
    learned: dict[str, tuple[float | None, float | None]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        model_id = str(entry.get("id") or entry.get("name") or "").strip()
        if not model_id:
            continue
        model_id = model_id.removeprefix("models/")
        if chat_filter and not _openai_chat_capable(model_id):
            continue
        context = entry.get("context_length") or entry.get("context_window") or entry.get("max_context_length")
        input_price, output_price = _prices_from_entry(entry)
        if input_price is not None or output_price is not None:
            learned[f"{provider_id}:{model_id}"] = (input_price, output_price)
        tags: list[str] = []
        if model_id.endswith(":free"):
            tags.append("free")
        out.append(
            model_info(
                provider_id,
                model_id,
                label=str(entry.get("name") or entry.get("display_name") or model_id),
                context_length=int(context) if isinstance(context, (int, float)) else None,
                input_price_per_m=input_price,
                output_price_per_m=output_price,
                tags=tags,
            )
        )
    if learned:
        pricing.learn_many(learned)
    return out


def _prices_from_entry(entry: dict[str, Any]) -> tuple[float | None, float | None]:
    """OpenRouter-style ``pricing`` block: dollars per token as strings."""
    block = entry.get("pricing")
    if not isinstance(block, dict):
        return (None, None)

    def per_million(value: Any) -> float | None:
        try:
            return round(float(value) * 1_000_000, 6)
        except (TypeError, ValueError):
            return None

    return (per_million(block.get("prompt")), per_million(block.get("completion")))


async def list_ollama_models(base_url: str | None = None, timeout: float = 2.0) -> list[str]:
    """Live model list from ``GET {base_url}/api/tags``; empty when unreachable."""
    url = (base_url or config.get_settings().ollama_base_url).rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(f"{url}/api/tags")
            response.raise_for_status()
            payload = response.json()
    except Exception:
        return []
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        return []
    return [str(m.get("name")) for m in models if isinstance(m, dict) and m.get("name")]


async def _discover_ollama(base_url: str) -> list[dict[str, Any]]:
    url = base_url.rstrip("/")
    async with httpx.AsyncClient(timeout=DISCOVERY_TIMEOUT) as client:
        response = await client.get(f"{url}/api/tags")
        response.raise_for_status()
        payload = response.json()
    out: list[dict[str, Any]] = []
    for entry in payload.get("models") or []:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        details = entry.get("details") if isinstance(entry.get("details"), dict) else {}
        tags = [str(details.get("parameter_size"))] if details.get("parameter_size") else []
        out.append(
            model_info(
                "ollama",
                str(entry["name"]),
                label=str(entry["name"]),
                input_price_per_m=0.0,
                output_price_per_m=0.0,
                tags=tags,
            )
        )
    return out


async def _fetch(provider_id: str) -> list[dict[str, Any]]:
    """Raw discovery for one provider; may raise.

    Models are listed once per provider (v3.3 §24), asked of the first account that is
    actually configured — so a provider keyed only through an extra subscription still
    reports its live model list.
    """
    from . import registry

    if provider_id == "local":
        # v3.8 §30.1: the GGUF files on disk — never the network.
        from ..runtime import localengine

        return localengine.model_infos()
    if provider_id == "chatgpt":
        # v5.0 §34.3: whatever the Codex app-server says this subscription may use. It
        # can refuse (no Codex, signed out) — `discover_entry` turns that into the
        # provider's `error`, never a raise out of `/api/models`.
        from ..runtime import codexserver

        return await codexserver.models()
    if provider_id == "claude":
        from ..runtime import claudecode

        return claudecode.models()
    provider = registry.get_provider(provider_id, first_configured_account(provider_id) or "default")
    api_key = getattr(provider, "api_key", lambda: "")()
    base_url = getattr(provider, "base_url", lambda: "")()
    if provider_id == "mock":
        return static_models("mock")
    if provider_id == "anthropic":
        if not api_key:
            return static_models("anthropic")
        try:
            models = await _discover_anthropic(api_key)
        except Exception:
            return static_models("anthropic")
        return models or static_models("anthropic")
    if provider_id == "openai":
        if not api_key:
            return static_models("openai")
        return await _discover_openai_style(
            "openai", base_url or "https://api.openai.com/v1", api_key, chat_filter=True
        )
    if provider_id == "ollama":
        return await _discover_ollama(base_url or config.get_settings().ollama_base_url)
    if not base_url:
        raise RuntimeError(f"No base URL configured for '{provider_id}'.")
    if getattr(provider, "requires_key", False) and not api_key:
        raise RuntimeError(f"No API key configured for '{provider_id}'.")
    models = await _discover_openai_style(
        provider_id, base_url, api_key, extra_headers=getattr(provider, "extra_headers", None)
    )
    if provider_id == "lmstudio":
        for model in models:
            model["input_price_per_m"] = 0.0
            model["output_price_per_m"] = 0.0
    return models


async def discover(provider_id: str, force: bool = False) -> list[dict[str, Any]]:
    """Model list for one provider (cached ~10 minutes). Never raises."""
    entry = await discover_entry(provider_id, force=force)
    return entry["models"]


async def discover_entry(provider_id: str, force: bool = False) -> dict[str, Any]:
    """Like :func:`discover` but also reports ``error``/``cached_at``/``reachable``."""
    if not force:
        cached = _cached(provider_id)
        if cached is not None:
            return cached
    try:
        models = await asyncio.wait_for(_fetch(provider_id), timeout=DISCOVERY_TIMEOUT + 2)
        return _store(provider_id, models, None)
    except Exception as exc:
        message = str(exc) or type(exc).__name__
        fallback = static_models(provider_id)
        return _store(provider_id, fallback, message)


# --------------------------------------------------------------------------- #
# Payloads
# --------------------------------------------------------------------------- #


async def models_payload(force: bool = False) -> dict[str, Any]:
    """Everything ``GET /api/models`` returns (A3), plus the v1 keys the UI still reads."""
    from . import registry

    settings = config.get_settings()
    _load_cache()  # so `verified` survives a restart even when discovery is forced
    ids = provider_ids()
    entries = await asyncio.gather(*(discover_entry(pid, force=force) for pid in ids))

    providers: list[dict[str, Any]] = []
    for provider_id, entry in zip(ids, entries, strict=True):
        meta = provider_meta(provider_id)
        # v3.3 §24: a provider counts as configured when *any* enabled account is.
        configured = bool(configured_accounts(provider_id))
        models = _with_vision(provider_id, entry.get("models") or [])
        error = entry.get("error")
        verdict = health_of(provider_id)
        providers.append(
            {
                "id": provider_id,
                "name": meta["name"],
                "kind": meta["kind"],
                "configured": configured,
                "reachable": None if not configured else bool(entry.get("reachable")),
                "error": error,
                "needs": meta.get("needs"),
                "signup_url": meta.get("signup_url"),
                "key_url": meta.get("key_url") or meta.get("signup_url"),
                "connect": meta.get("connect", "paste"),
                "free_tier": bool(meta.get("free_tier", False)),
                "verified": verdict.get("ok"),
                "verify_error": verdict.get("error"),
                "verified_at": verdict.get("at"),
                "models": models,
                "cached_at": entry.get("cached_at"),
                # v3.3 §24: subscriptions of this provider (``default`` first) and how
                # the runtime picks between them. Models are listed once per provider;
                # the UI composes ``provider@account:model``.
                "accounts": accounts_payload(provider_id),
                "strategy": strategy_of(provider_id),
                # v1 compatibility keys
                "provider": provider_id,
                "label": meta["name"],
                "tiers": _ollama_tiers(models) if provider_id in ("ollama", "local") else tier_map(provider_id),
                "base_url": _base_url_for(provider_id),
            }
        )

    ollama_models = [m["id"] for m in next((p["models"] for p in providers if p["id"] == "ollama"), [])]
    payload: dict[str, Any] = {
        "default_model": settings.default_model,
        "tier_models": dict(settings.tier_models),
        "favorites": list(settings.model_favorites),
        "providers": providers,
        # v3 §10: which models `view_image` can use, and the configured override.
        # v3.3 §24: each spec names the account that is actually keyed.
        "vision_model": settings.vision_model,
        "vision_models": [
            registry.spec_label(p["id"], first_configured_account(p["id"]), m["id"])
            for p in providers
            if p["configured"]
            for m in p["models"]
            if m.get("vision")
        ],
        # v1 compatibility keys
        "tiers": list(TIERS),
        "ollama_models": ollama_models,
    }
    try:
        payload["resolved_default"] = registry.resolved_label(None)
    except Exception as exc:
        payload["resolved_default"] = None
        payload["default_error"] = str(exc)
    payload["default_resolved"] = payload["resolved_default"]

    from . import tiers as tiers_module

    payload["tier_suggestions"] = tiers_module.suggest_tier_models(payload)
    payload["resolved_tier_models"] = {
        tier: registry.resolve_tier(tier, payload["tier_suggestions"]) for tier in TIERS
    }
    return payload


def _with_vision(provider_id: str, models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Re-derive the ``vision`` flag/tag: cache files written before v3 lack both."""
    out: list[dict[str, Any]] = []
    for model in models:
        if not isinstance(model, dict):
            continue
        entry = dict(model)
        vision = is_vision_model(provider_id, str(entry.get("id") or ""))
        entry["vision"] = vision
        tags = [str(t) for t in (entry.get("tags") or [])]
        if vision and "vision" not in tags:
            tags.append("vision")
        entry["tags"] = tags
        out.append(entry)
    return out


def _ollama_tiers(models: list[dict[str, Any]]) -> dict[str, str]:
    """The v1 ``tiers`` key of a local provider: its first model as the ``local`` tier."""
    return {"local": models[0]["id"]} if models else {}


def _base_url_for(provider_id: str) -> str | None:
    if provider_id == "local":
        # v3.8 §30.1: wherever the built-in server listens (`local_port`).
        from ..runtime import localengine

        return localengine.base_url()
    settings = config.get_settings()
    meta = PROVIDER_META.get(provider_id)
    if meta and meta.get("base_url_field"):
        return str(getattr(settings, str(meta["base_url_field"]), "") or "")
    custom = settings.custom_provider(provider_id)
    if custom:
        return custom.base_url
    from . import registry

    try:
        provider = registry.get_provider(provider_id)
    except Exception:
        return None
    getter = getattr(provider, "base_url", None)
    return getter() if callable(getter) else None


def setup_guides() -> list[dict[str, Any]]:
    """``GET /api/providers/setup``: a genuinely useful how-to per provider."""
    guides: list[dict[str, Any]] = []
    for provider_id in provider_ids():
        meta = provider_meta(provider_id)
        guides.append(
            {
                "id": provider_id,
                "name": meta["name"],
                "kind": meta["kind"],
                "signup_url": meta.get("signup_url"),
                "key_url": meta.get("key_url") or meta.get("signup_url"),
                "connect": meta.get("connect", "paste"),
                "recommended_models": list(meta.get("recommended_models") or []),
                "docs_url": meta.get("docs_url"),
                "key_hint": meta.get("key_hint", ""),
                "key_field": meta.get("key_field", ""),
                "base_url_field": meta.get("base_url_field"),
                "needs": meta.get("needs"),
                "steps": list(meta.get("steps") or []),
                "free_tier": bool(meta.get("free_tier")),
                "notes": meta.get("notes", ""),
                "configured": is_configured(provider_id),
            }
        )
    return guides
