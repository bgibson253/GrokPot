"""Resolve ``"provider[@account]:model"`` / ``"default"`` / ``"auto"`` to a provider.

The provider map is built dynamically: the built-ins are created once, and custom
OpenAI-compatible providers are rebuilt from settings on every lookup so adding one
in Settings works without restarting the backend.

v3.3 §24: a provider can have several **accounts** (subscriptions). The legacy single
key is the account ``default``; extras live in ``settings.provider_accounts``. Model
specs name one with ``provider@account:model``, and :func:`get_provider` hands back a
per-account instance whose key/base URL getters read settings live, so editing a key
never needs a restart.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from typing import Any

from .. import config
from .anthropic_provider import AnthropicProvider
from .base import LLMProvider, ProviderError
from .chatgpt_provider import ChatGPTProvider
from .claude_provider import ClaudeProvider
from .local_provider import LocalProvider
from .mock_provider import MockProvider
from .ollama_provider import OllamaProvider
from .openai_compat import OPENROUTER_HEADERS, OpenAICompatibleProvider
from .openai_provider import OpenAIProvider

#: The legacy single key of a provider is this account.
DEFAULT_ACCOUNT = "default"

#: Extra account ids: lower-case, short, and never :data:`DEFAULT_ACCOUNT`.
ACCOUNT_ID_RE = re.compile(r"^[a-z0-9-]{1,32}$")


def _key(field: str):
    return lambda: getattr(config.get_settings(), field, "") or ""


def _const(value: str):
    return lambda: value


#: OpenAI-compatible vendors: id -> (label, base url getter, key getter, extra headers, requires key)
_COMPAT_SPECS: dict[str, dict[str, Any]] = {
    "openrouter": {
        "label": "OpenRouter",
        "base_url": _const("https://openrouter.ai/api/v1"),
        "api_key": _key("openrouter_api_key"),
        "extra_headers": OPENROUTER_HEADERS,
    },
    # v4.0 §32.4: one key for 200+ models, OpenAI-compatible, ids like ``anthropic/claude-sonnet-4.5``.
    "vercel": {
        "label": "Vercel AI Gateway",
        "base_url": _const("https://ai-gateway.vercel.sh/v1"),
        "api_key": _key("vercel_ai_gateway_api_key"),
    },
    "gemini": {
        "label": "Google Gemini",
        "base_url": _const("https://generativelanguage.googleapis.com/v1beta/openai"),
        "api_key": _key("gemini_api_key"),
    },
    "groq": {
        "label": "Groq",
        "base_url": _const("https://api.groq.com/openai/v1"),
        "api_key": _key("groq_api_key"),
    },
    "xai": {
        "label": "xAI",
        "base_url": _const("https://api.x.ai/v1"),
        "api_key": _key("xai_api_key"),
    },
    "mistral": {
        "label": "Mistral",
        "base_url": _const("https://api.mistral.ai/v1"),
        "api_key": _key("mistral_api_key"),
    },
    "deepseek": {
        "label": "DeepSeek",
        "base_url": _const("https://api.deepseek.com/v1"),
        "api_key": _key("deepseek_api_key"),
    },
    "lmstudio": {
        "label": "LM Studio",
        "base_url": _key("lmstudio_base_url"),
        "api_key": _const(""),
        "requires_key": False,
        "retry_without_tools": True,
    },
}


def _build_builtins() -> dict[str, LLMProvider]:
    providers: dict[str, LLMProvider] = {
        # v5.0 §34.3: the user's ChatGPT subscription, through OpenAI's Codex app-server.
        "chatgpt": ChatGPTProvider(),
        # v5.1: the user's Claude subscription, through the Claude Code CLI.
        "claude": ClaudeProvider(),
        "anthropic": AnthropicProvider(),
        "openai": OpenAIProvider(),
        "ollama": OllamaProvider(),
        # v3.8 §30: the Built-in (llama.cpp) provider GrokPot runs itself.
        "local": LocalProvider(),
        "mock": MockProvider(),
    }
    for provider_id, spec in _COMPAT_SPECS.items():
        providers[provider_id] = OpenAICompatibleProvider(
            provider_id,
            spec["base_url"],
            spec["api_key"],
            spec.get("extra_headers"),
            label=spec.get("label"),
            requires_key=bool(spec.get("requires_key", True)),
            retry_without_tools=bool(spec.get("retry_without_tools", False)),
        )
    return providers


_PROVIDERS: dict[str, LLMProvider] = _build_builtins()


def _custom_provider(provider_id: str) -> LLMProvider | None:
    entry = config.get_settings().custom_provider(provider_id)
    if entry is None or not entry.base_url:
        return None
    slug = (entry.id or provider_id).strip().lower()
    return OpenAICompatibleProvider(
        slug,
        _const(entry.base_url),
        _const(entry.api_key),
        None,
        label=entry.name or slug,
        requires_key=False,
        retry_without_tools=True,
    )


def provider_names() -> list[str]:
    """Built-ins plus the currently configured custom providers."""
    names = list(_PROVIDERS)
    names += [
        str(p.id).strip().lower()
        for p in config.get_settings().custom_providers
        if p.id and str(p.id).strip().lower() not in _PROVIDERS
    ]
    return names


def get_provider(name: str, account: str = DEFAULT_ACCOUNT) -> LLMProvider:
    """The provider instance for ``name``, bound to one account (v3.3 §24).

    ``account="default"`` returns the shared instance that reads the legacy key field;
    any other id returns a cached per-account instance whose getters read
    ``settings.provider_accounts`` live.
    """
    key = (name or "").strip().lower()
    account_id = normalise_account(account)
    if account_id != DEFAULT_ACCOUNT:
        return _account_provider(key, account_id)
    if key in _PROVIDERS:
        return _PROVIDERS[key]
    custom = _custom_provider(key)
    if custom is not None:
        return custom
    raise ProviderError(f"Unknown provider '{name}'. Known: {', '.join(provider_names())}")


# --------------------------------------------------------------------------- #
# Accounts (v3.3 §24)
# --------------------------------------------------------------------------- #

#: ``(provider, account) -> instance``. Only extra accounts are cached here; the
#: default account keeps using :data:`_PROVIDERS`. Nothing needs invalidating when a
#: key changes because every getter reads settings at call time.
_account_cache: dict[tuple[str, str], LLMProvider] = {}
_account_lock = threading.RLock()


def normalise_account(account: str | None) -> str:
    """``None``/``""``/whitespace → ``"default"``; otherwise lower-cased and trimmed."""
    return (account or "").strip().lower() or DEFAULT_ACCOUNT


def valid_account_id(account: str | None) -> bool:
    """Whether ``account`` is usable as an *extra* account id."""
    value = (account or "").strip().lower()
    return value != DEFAULT_ACCOUNT and bool(ACCOUNT_ID_RE.fullmatch(value))


def account_ids(provider: str) -> list[str]:
    """``["default", …]`` — every account of ``provider``, enabled or not."""
    ids = [DEFAULT_ACCOUNT]
    for entry in config.get_settings().accounts_for(provider):
        candidate = normalise_account(entry.id)
        if candidate != DEFAULT_ACCOUNT and candidate not in ids:
            ids.append(candidate)
    return ids


def enabled_account_ids(provider: str) -> list[str]:
    """Like :func:`account_ids` but without the accounts the user switched off."""
    settings = config.get_settings()
    out = [DEFAULT_ACCOUNT]
    for entry in settings.accounts_for(provider):
        candidate = normalise_account(entry.id)
        if candidate != DEFAULT_ACCOUNT and entry.enabled and candidate not in out:
            out.append(candidate)
    return out


def account_label(provider: str, account: str | None) -> str:
    """Human label for one account: the stored label, its id, or "Default"."""
    account_id = normalise_account(account)
    if account_id == DEFAULT_ACCOUNT:
        return "Default"
    entry = config.get_settings().account(provider, account_id)
    return (entry.label if entry and entry.label else account_id) or account_id


def forget_account_providers(provider: str | None = None) -> None:
    """Drop cached per-account instances (a provider was removed, or a test wants a reset)."""
    with _account_lock:
        if provider is None:
            _account_cache.clear()
            return
        key = (provider or "").strip().lower()
        for cached in [k for k in _account_cache if k[0] == key]:
            _account_cache.pop(cached, None)


def _account_provider(provider_id: str, account_id: str) -> LLMProvider:
    with _account_lock:
        cached = _account_cache.get((provider_id, account_id))
        if cached is not None:
            return cached
    built = _build_account_provider(provider_id, account_id)
    with _account_lock:
        _account_cache[(provider_id, account_id)] = built
    return built


def _account_field(provider_id: str, account_id: str, field: str) -> Callable[[], str]:
    """A getter that reads one field of an account from settings on every call."""

    def read() -> str:
        entry = config.get_settings().account(provider_id, account_id)
        return str(getattr(entry, field, "") or "") if entry is not None else ""

    return read


#: Native (non OpenAI-compatible) providers whose base URL lives in a settings field.
_NATIVE_BASE_URL_FIELDS: dict[str, str] = {"ollama": "ollama_base_url"}


def _default_base_url(provider_id: str) -> str:
    """The base URL this provider uses when an account does not override it."""
    spec = _COMPAT_SPECS.get(provider_id)
    if spec is not None:
        return str(spec["base_url"]() or "")
    field = _NATIVE_BASE_URL_FIELDS.get(provider_id)
    if field:
        return str(getattr(config.get_settings(), field, "") or "")
    entry = config.get_settings().custom_provider(provider_id)
    return str(entry.base_url or "") if entry else ""


def _account_base_url(provider_id: str, account_id: str) -> Callable[[], str]:
    override = _account_field(provider_id, account_id, "base_url")
    return lambda: override() or _default_base_url(provider_id)


def _build_account_provider(provider_id: str, account_id: str) -> LLMProvider:
    """One provider instance bound to an extra account. Raises for unknown providers."""
    api_key = _account_field(provider_id, account_id, "api_key")
    base_url = _account_base_url(provider_id, account_id)
    org_id = _account_field(provider_id, account_id, "org_id")
    # The id, not the label: the label can be renamed while this instance is cached.
    label_suffix = f" · {account_id}"

    if provider_id == "anthropic":
        return AnthropicProvider(api_key_getter=api_key, base_url_getter=base_url)
    if provider_id == "openai":
        return OpenAIProvider(api_key_getter=api_key, base_url_getter=base_url, org_id_getter=org_id)
    if provider_id == "ollama":
        return OllamaProvider(base_url_getter=base_url)
    if provider_id == "local":
        # v3.8 §30.1: one machine, one server — an "extra account" is the same thing.
        return LocalProvider()
    if provider_id == "chatgpt":
        # v5.0 §34.3: one ChatGPT sign-in per machine, held by Codex — accounts make no
        # sense, so every account id is the same instance.
        return _PROVIDERS["chatgpt"]
    if provider_id == "claude":
        return _PROVIDERS["claude"]
    if provider_id == "mock":
        return MockProvider(account=account_id)

    spec = _COMPAT_SPECS.get(provider_id)
    if spec is not None:
        return OpenAICompatibleProvider(
            provider_id,
            base_url,
            api_key,
            spec.get("extra_headers"),
            label=(spec.get("label") or provider_id) + label_suffix,
            requires_key=bool(spec.get("requires_key", True)),
            retry_without_tools=bool(spec.get("retry_without_tools", False)),
        )
    custom = config.get_settings().custom_provider(provider_id)
    if custom is not None:
        return OpenAICompatibleProvider(
            (custom.id or provider_id).strip().lower(),
            base_url,
            api_key,
            None,
            label=(custom.name or provider_id) + label_suffix,
            requires_key=False,
            retry_without_tools=True,
        )
    raise ProviderError(f"Unknown provider '{provider_id}'. Known: {', '.join(provider_names())}")


# --------------------------------------------------------------------------- #
# Model specs: "default" | "auto" | "provider[@account]:model"
# --------------------------------------------------------------------------- #


def model_mode(spec: str | None) -> str:
    value = (spec or "default").strip().lower()
    if value in ("", "default"):
        return "default"
    if value == "auto":
        return "auto"
    return "explicit"


def default_spec() -> str:
    return (config.get_settings().default_model or config.DEFAULT_MODEL).strip()


def resolve_tier(tier: str, suggestions: dict[str, str] | None = None) -> str:
    """``tier_models[tier]`` → suggestion → ``default_model``."""
    mapped = (config.get_settings().tier_models or {}).get(tier)
    if mapped:
        return str(mapped).strip()
    if suggestions and suggestions.get(tier):
        return str(suggestions[tier]).strip()
    return default_spec()


def concrete_spec(spec: str | None, agent: dict[str, Any] | None = None) -> str:
    """``"default"``/``"auto"`` → the concrete ``provider[@account]:model`` string."""
    value = (spec or "default").strip()
    lowered = value.lower()
    if lowered in ("", "default"):
        value = default_spec()
    elif lowered == "auto":
        tier = str((agent or {}).get("recommended_tier") or "standard")
        value = resolve_tier(tier)
        if value.strip().lower() in ("auto", "default", ""):
            value = default_spec()
    return value


def parse_spec(spec: str | None) -> tuple[str, str, str]:
    """Split a concrete ``provider[@account]:model`` spec (v3.3 §24).

    The account is ``""`` when the spec does not name one — meaning "the default
    account", but distinguishable from an explicit ``provider@default:model`` so
    failover can tell whether the user pinned an account.
    """
    value = (spec or "").strip()
    if ":" not in value:
        raise ProviderError(f"Model '{value}' must be written as 'provider:model'.")
    head, _, model = value.partition(":")
    provider, _, account = head.strip().lower().partition("@")
    provider = provider.strip()
    account = account.strip()
    model = model.strip()
    if not provider or not model:
        raise ProviderError(f"Model '{value}' must be written as 'provider:model'.")
    if "@" in head and not account:
        raise ProviderError(f"Model '{value}' names an empty account — use 'provider@account:model'.")
    if account and account != DEFAULT_ACCOUNT and not ACCOUNT_ID_RE.fullmatch(account):
        raise ProviderError(f"Account '{account}' in '{value}' must match [a-z0-9-]{{1,32}}.")
    return provider, account, model


def spec_label(provider: str, account: str | None, model: str) -> str:
    """``provider:model``, or ``provider@account:model`` for an extra account."""
    account_id = normalise_account(account)
    if account_id == DEFAULT_ACCOUNT:
        return f"{provider}:{model}"
    return f"{provider}@{account_id}:{model}"


def resolve_spec3(spec: str | None, agent: dict[str, Any] | None = None) -> tuple[str, str, str]:
    """``"default"``/``"auto"`` → ``(provider, account, model)``; account ``""`` = default."""
    return parse_spec(concrete_spec(spec, agent))


def resolve_spec(spec: str | None, agent: dict[str, Any] | None = None) -> tuple[str, str]:
    """``"default"``/``"auto"`` → ``(provider, model)``; any ``@account`` is stripped.

    Kept two-tuple for the callers that only validate a spec or name a model;
    :func:`resolve_spec3` (or :func:`resolve_full`) is the account-aware version.
    """
    provider, _account, model = resolve_spec3(spec, agent)
    return provider, model


def resolve(spec: str | None, agent: dict[str, Any] | None = None) -> tuple[LLMProvider, str]:
    """``(provider instance for the spec's account, model)``."""
    provider_name, account, model = resolve_spec3(spec, agent)
    return get_provider(provider_name, account), model


def resolve_full(
    spec: str | None, agent: dict[str, Any] | None = None
) -> tuple[str, str, str, LLMProvider]:
    """``(provider, account, model, instance)`` — the account is normalised to an id.

    Routed through :func:`resolve` deliberately: that is the seam callers (and tests)
    replace when they want to control which provider instance a run gets.
    """
    instance, model = resolve(spec, agent)
    provider_name, account, _model = resolve_spec3(spec, agent)
    return provider_name, normalise_account(account), model, instance


def resolved_label(spec: str | None, agent: dict[str, Any] | None = None) -> str:
    provider_name, account, model = resolve_spec3(spec, agent)
    return spec_label(provider_name, account, model)


def is_vision(spec: str | None, agent: dict[str, Any] | None = None) -> bool:
    """Whether the model behind ``spec`` (``"default"``/``"auto"`` included) sees images."""
    from . import catalog

    try:
        provider, _account, model = resolve_spec3(spec, agent)
    except ProviderError:
        return False
    return catalog.is_vision_model(provider, model)


def describe_model(agent: dict[str, Any]) -> dict[str, Any]:
    """``{"model_mode", "resolved_model", "account"}`` for an agent payload."""
    spec = agent.get("model")
    account = DEFAULT_ACCOUNT
    try:
        provider_name, parsed, model = resolve_spec3(spec, agent)
        account = normalise_account(parsed)
        resolved = spec_label(provider_name, parsed, model)
    except ProviderError:
        resolved = spec or "default"
    return {"model_mode": model_mode(spec), "resolved_model": resolved, "account": account}
