"""One-click provider connection.

* ``POST /api/providers/{id}/connect``  — paste a key (or base URL) once: it is saved,
  the provider is pinged, models are discovered, and the result comes back in one call.
  ``{"account": "work"}`` targets one subscription instead of the legacy key.
* ``GET/POST/PUT/DELETE /api/providers/{id}/accounts…`` — v3.3 §24: several
  subscriptions per provider, plus the failover strategy between them.
* ``GET  /api/providers/openrouter/oauth/start`` + ``/callback`` — "Sign in with
  OpenRouter": a PKCE flow that hands GrokPot an API key without any copy/paste.
* ``POST /api/providers/ollama/pull`` — download a local model; progress is streamed
  over the websocket as ``ollama_pull`` events.
* ``GET/POST /api/providers/{id}/found-keys|use-found-key`` — v5.0 §34.5: keys this
  machine already has (the environment, ``~/.codex/auth.json``), **masked**, so the user
  can adopt one instead of hunting for it. The full value never leaves this module.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import time
from html import escape
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from .. import config, db, store
from ..events import bus
from ..providers import catalog, failover, registry
from ..providers.base import ProviderError

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/providers", tags=["connect"])

OPENROUTER_AUTH_URL = "https://openrouter.ai/auth"
OPENROUTER_EXCHANGE_URL = "https://openrouter.ai/api/v1/auth/keys"

#: state -> (code_verifier, created_at, account). Entries live for 10 minutes.
_pkce: dict[str, tuple[str, float, str]] = {}
_PKCE_TTL = 600.0

#: Ollama pulls in flight, keyed by model name.
_pulls: dict[str, dict[str, Any]] = {}

#: Strong references to fire-and-forget tasks: without one the event loop may
#: garbage-collect a running task, and its exception would never be retrieved.
_background: set[asyncio.Task[Any]] = set()

#: A model pull can take a long time, but neither a connect nor a read may hang forever.
PULL_TIMEOUT = httpx.Timeout(connect=10.0, read=600.0, write=30.0, pool=10.0)


def _spawn(coro: Any, name: str = "") -> asyncio.Task[Any]:
    task = asyncio.create_task(coro, name=name or "connect-background")
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


# --------------------------------------------------------------------------- #
# Paste-and-go
# --------------------------------------------------------------------------- #


@router.post("/{provider_id}/connect")
async def connect_provider(provider_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Save a key / base URL for one provider, test it and discover its models.

    v3.3 §24: ``account`` (default ``"default"``) writes into that subscription instead
    of the provider's legacy key field, creating it when it does not exist yet.
    """
    provider_id = _known_provider(provider_id)
    payload = body or {}
    meta = catalog.provider_meta(provider_id)
    account = registry.normalise_account(payload.get("account"))
    api_key = str(payload.get("api_key") or "").strip()
    base_url = str(payload.get("base_url") or "").strip()

    if account != registry.DEFAULT_ACCOUNT:
        if not registry.valid_account_id(account):
            raise HTTPException(status_code=400, detail=_ACCOUNT_ID_HELP)
        fields: dict[str, Any] = {}
        if api_key and api_key != config.MASK:
            fields["api_key"] = api_key
        if base_url:
            fields["base_url"] = base_url.rstrip("/")
        if str(payload.get("org_id") or "").strip():
            fields["org_id"] = str(payload["org_id"]).strip()
        _write_account(provider_id, account, fields, create_label=str(payload.get("label") or ""))
        return await _verify(provider_id, account)

    patch: dict[str, Any] = {}
    if api_key and api_key != config.MASK:
        field = meta.get("key_field")
        if not field:
            raise HTTPException(status_code=400, detail=f"{meta['name']} does not use an API key.")
        patch[field] = api_key
    if base_url:
        field = meta.get("base_url_field") or f"{provider_id}_base_url"
        patch[field] = base_url.rstrip("/")
    if patch:
        config.update_settings(patch)
        catalog.reset_cache()
        catalog.forget_health(catalog.health_key(provider_id, account))

    return await _verify(provider_id)


async def _verify(provider_id: str, account: str = registry.DEFAULT_ACCOUNT) -> dict[str, Any]:
    """Ping one account of a provider and refresh its model list; never raises."""
    meta = catalog.provider_meta(provider_id)
    account = registry.normalise_account(account)
    entry = await catalog.discover_entry(provider_id, force=True)
    models = entry.get("models") or []
    result: dict[str, Any] = {
        "provider": provider_id,
        "name": meta["name"],
        "account": account,
        "configured": catalog.is_configured(provider_id, account),
        "models_count": len(models),
        "error": entry.get("error"),
        "ok": False,
        "latency_ms": None,
    }
    if not result["configured"]:
        result["error"] = result["error"] or "Nothing saved — paste a key first."
        return result

    model = _probe_model(provider_id, models)
    if not model:
        result["error"] = result["error"] or "No models available yet."
        return result
    started = time.perf_counter()
    try:
        provider = registry.get_provider(provider_id, account)
        reply = await provider.chat(
            model,
            "You are a connectivity check. Reply with the single word OK.",
            [{"role": "user", "content": "ping"}],
            [],
        )
        result.update(
            ok=True,
            error=None,
            model=registry.spec_label(provider_id, account, model),
            reply=reply.text[:80],
        )
    except ProviderError as exc:
        result["error"] = str(exc)
    except Exception as exc:  # pragma: no cover - network dependent
        result["error"] = f"{type(exc).__name__}: {exc}"
    result["latency_ms"] = int((time.perf_counter() - started) * 1000)
    catalog.set_health(catalog.health_key(provider_id, account), bool(result["ok"]), result["error"])
    if result["ok"]:
        bus.publish("provider_connected", provider=provider_id, models_count=len(models))
    return result


# --------------------------------------------------------------------------- #
# Accounts: several subscriptions per provider (v3.3 §24)
# --------------------------------------------------------------------------- #

_ACCOUNT_ID_HELP = (
    "An account id is 1-32 characters of a-z, 0-9 or '-', and cannot be 'default' "
    "(that is the provider's own key)."
)


def _known_provider(provider_id: str) -> str:
    value = (provider_id or "").strip().lower()
    if value not in catalog.provider_ids():
        raise HTTPException(status_code=404, detail=f"Unknown provider '{provider_id}'.")
    return value


def _slug(text: str) -> str:
    """"Work laptop" → "work-laptop"; used when an account is created without an id."""
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")
    return slug[:32].strip("-")


def _accounts_of(provider_id: str) -> list[dict[str, Any]]:
    """The stored extra accounts of one provider, as plain dicts (keys included)."""
    return [entry.model_dump() for entry in config.get_settings().accounts_for(provider_id)]


def _save_accounts(provider_id: str, rows: list[dict[str, Any]]) -> None:
    """Replace one provider's account list, leaving every other provider untouched."""
    current = {
        pid: [entry.model_dump() for entry in accounts]
        for pid, accounts in config.get_settings().provider_accounts.items()
    }
    current[provider_id] = rows
    config.update_settings({"provider_accounts": current})
    catalog.reset_cache()
    failover.reset_round_robin(provider_id)


def _write_account(
    provider_id: str, account_id: str, fields: dict[str, Any], create_label: str = ""
) -> dict[str, Any]:
    """Create or update one account and forget its stale health verdict."""
    rows = _accounts_of(provider_id)
    for row in rows:
        if registry.normalise_account(row.get("id")) == account_id:
            row.update({k: v for k, v in fields.items() if v is not None})
            row["id"] = account_id
            break
    else:
        rows.append(
            {
                "id": account_id,
                "label": create_label or account_id,
                "api_key": "",
                "base_url": "",
                "org_id": "",
                "enabled": True,
                **{k: v for k, v in fields.items() if v is not None},
            }
        )
    _save_accounts(provider_id, rows)
    if "api_key" in fields or "base_url" in fields:
        catalog.forget_health(catalog.health_key(provider_id, account_id))
    return catalog.account_entry(provider_id, account_id)


@router.get("/{provider_id}/accounts")
async def list_accounts(provider_id: str) -> list[dict[str, Any]]:
    """Every subscription of one provider, ``default`` first."""
    return catalog.accounts_payload(_known_provider(provider_id))


@router.post("/{provider_id}/accounts")
async def create_account(provider_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Add a subscription: ``{id?, label, api_key, base_url?, org_id?}`` → verify it."""
    provider_id = _known_provider(provider_id)
    payload = body or {}
    label = str(payload.get("label") or "").strip()
    account_id = registry.normalise_account(payload.get("id")) if payload.get("id") else _slug(label)
    if not registry.valid_account_id(account_id):
        raise HTTPException(status_code=400, detail=_ACCOUNT_ID_HELP)
    if config.get_settings().account(provider_id, account_id) is not None:
        raise HTTPException(status_code=409, detail=f"Account '{account_id}' already exists.")
    api_key = str(payload.get("api_key") or "").strip()
    if api_key == config.MASK:
        api_key = ""
    account = _write_account(
        provider_id,
        account_id,
        {
            "label": label or account_id,
            "api_key": api_key,
            "base_url": str(payload.get("base_url") or "").strip().rstrip("/"),
            "org_id": str(payload.get("org_id") or "").strip(),
            "enabled": True,
        },
        create_label=label or account_id,
    )
    verdict = await _verify(provider_id, account_id)
    return {
        # Re-read: the verify pass may have recorded a verdict on the account.
        "account": catalog.account_entry(provider_id, account_id) or account,
        "ok": bool(verdict.get("ok")),
        "error": verdict.get("error"),
        "models_count": verdict.get("models_count"),
    }


@router.put("/{provider_id}/accounts/{account_id}")
async def update_account(
    provider_id: str, account_id: str, body: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Change a subscription: ``{label?, api_key?, base_url?, org_id?, enabled?}``."""
    provider_id = _known_provider(provider_id)
    account = registry.normalise_account(account_id)
    if config.get_settings().account(provider_id, account) is None:
        raise HTTPException(status_code=404, detail=f"No account '{account_id}' for {provider_id}.")
    payload = body or {}
    fields: dict[str, Any] = {}
    if payload.get("label") is not None:
        fields["label"] = str(payload["label"]).strip() or account
    key = payload.get("api_key")
    if key is not None and str(key).strip() and str(key).strip() != config.MASK:
        fields["api_key"] = str(key).strip()
    if payload.get("base_url") is not None:
        fields["base_url"] = str(payload["base_url"]).strip().rstrip("/")
    if payload.get("org_id") is not None:
        fields["org_id"] = str(payload["org_id"]).strip()
    if payload.get("enabled") is not None:
        fields["enabled"] = bool(payload["enabled"])
    return _write_account(provider_id, account, fields)


@router.delete("/{provider_id}/accounts/{account_id}")
async def delete_account(provider_id: str, account_id: str) -> dict[str, Any]:
    """Remove a subscription and point everything that referenced it at the default one."""
    provider_id = _known_provider(provider_id)
    account = registry.normalise_account(account_id)
    if account == registry.DEFAULT_ACCOUNT:
        raise HTTPException(
            status_code=400,
            detail="The default account is the provider's own key — remove the key instead.",
        )
    rows = _accounts_of(provider_id)
    remaining = [row for row in rows if registry.normalise_account(row.get("id")) != account]
    if len(remaining) == len(rows):
        raise HTTPException(status_code=404, detail=f"No account '{account_id}' for {provider_id}.")
    _save_accounts(provider_id, remaining)
    catalog.forget_health(catalog.health_key(provider_id, account))
    registry.forget_account_providers(provider_id)
    rewritten = await _rewrite_specs(provider_id, account)
    return {"ok": True, "provider": provider_id, "account": account, "rewritten": rewritten}


@router.post("/{provider_id}/accounts/{account_id}/test")
async def test_account(provider_id: str, account_id: str) -> dict[str, Any]:
    """Ping one subscription: ``{ok, latency_ms, error}``."""
    provider_id = _known_provider(provider_id)
    account = registry.normalise_account(account_id)
    if account != registry.DEFAULT_ACCOUNT and config.get_settings().account(provider_id, account) is None:
        raise HTTPException(status_code=404, detail=f"No account '{account_id}' for {provider_id}.")
    verdict = await _verify(provider_id, account)
    return {
        "ok": bool(verdict.get("ok")),
        "latency_ms": verdict.get("latency_ms"),
        "error": verdict.get("error"),
        "provider": provider_id,
        "account": account,
    }


@router.put("/{provider_id}/strategy")
async def set_strategy(provider_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """How this provider picks between accounts: failover | round_robin | default."""
    provider_id = _known_provider(provider_id)
    strategy = str((body or {}).get("strategy") or "").strip().lower()
    if strategy not in failover.STRATEGIES:
        raise HTTPException(
            status_code=400, detail=f"strategy must be one of {', '.join(failover.STRATEGIES)}."
        )
    merged = {**dict(config.get_settings().provider_strategy), provider_id: strategy}
    config.update_settings({"provider_strategy": merged})
    failover.reset_round_robin(provider_id)
    return {"provider": provider_id, "strategy": strategy}


def _without_account(spec: str, provider_id: str, account: str) -> str:
    """``anthropic@work:claude-x`` → ``anthropic:claude-x`` (only for this account)."""
    text = (spec or "").strip()
    head, separator, model = text.partition(":")
    if not separator:
        return text
    name, at, named = head.strip().lower().partition("@")
    if not at or name != provider_id or named.strip() != account:
        return text
    return f"{provider_id}:{model.strip()}"


async def _rewrite_specs(provider_id: str, account: str) -> int:
    """Point ``default_model``, the tier map and every agent at the default account.

    Returns how many specs were rewritten, so the UI can say what the delete changed.
    """
    settings = config.get_settings()
    patch: dict[str, Any] = {}
    rewritten = 0

    default_model = settings.default_model or ""
    replacement = _without_account(default_model, provider_id, account)
    if replacement != default_model:
        patch["default_model"] = replacement
        rewritten += 1

    tiers = dict(settings.tier_models or {})
    changed = False
    for tier, spec in list(tiers.items()):
        replacement = _without_account(str(spec or ""), provider_id, account)
        if replacement != spec:
            tiers[tier] = replacement
            changed = True
            rewritten += 1
    if changed:
        patch["tier_models"] = tiers
    if patch:
        config.update_settings(patch)

    vision = settings.vision_model or ""
    replacement = _without_account(vision, provider_id, account)
    if replacement != vision:
        config.update_settings({"vision_model": replacement})
        rewritten += 1

    for agent in await db.run_db(store.list_agents):
        spec = str(agent.get("model") or "")
        replacement = _without_account(spec, provider_id, account)
        if replacement != spec:
            await db.run_db(store.update_agent, int(agent["id"]), model=replacement)
            rewritten += 1
    if rewritten:
        catalog.reset_cache()
    return rewritten


def _probe_model(provider_id: str, models: list[dict[str, Any]]) -> str | None:
    cat = catalog.DEFAULT_CATALOG.get(provider_id, {})
    ids = [m["id"] for m in models]
    for tier in ("fast", "standard", "frontier", "local"):
        candidate = cat.get(tier)
        if candidate and (not ids or candidate in ids):
            return candidate
    if provider_id == "openrouter":
        free = [i for i in ids if i.endswith(":free")]
        if free:
            return free[0]
    return ids[0] if ids else None


# --------------------------------------------------------------------------- #
# Keys this machine already has (v5.0 §34.5)
# --------------------------------------------------------------------------- #

#: The environment variable each provider's own SDK/CLI documents. A key in the
#: backend's environment is one the user already set up for something else, so offering
#: to reuse it beats making them find it again.
PROVIDER_ENV_VARS: dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "groq": "GROQ_API_KEY",
    "xai": "XAI_API_KEY",
    "mistral": "MISTRAL_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}

#: Where ``~/.codex/auth.json`` keeps a plain API key (never the ChatGPT tokens next to
#: it, which belong to Codex and are none of GrokPot's business).
CODEX_AUTH_FILE = "auth.json"
CODEX_AUTH_FIELD = "OPENAI_API_KEY"

SOURCE_ENV = "env"
SOURCE_CODEX = "codex"


def _env_key(provider_id: str) -> tuple[str, str]:
    """``(env var, value)`` for one provider — ``("", "")`` when it has neither."""
    variable = PROVIDER_ENV_VARS.get(provider_id, "")
    if not variable:
        return "", ""
    return variable, str(os.environ.get(variable) or "").strip()


def _codex_key() -> str:
    """``OPENAI_API_KEY`` from ``~/.codex/auth.json``, or ``""``. Never logged."""
    from ..runtime import codexserver

    try:
        raw = json.loads((codexserver.codex_home() / CODEX_AUTH_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.debug("no readable Codex auth file: %s", type(exc).__name__)
        return ""
    if not isinstance(raw, dict):
        return ""
    value = raw.get(CODEX_AUTH_FIELD)
    # A nested ``tokens`` object may sit next to it; it holds the ChatGPT sign-in and is
    # deliberately not read.
    return str(value or "").strip() if isinstance(value, str) else ""


def _found_keys(provider_id: str) -> list[tuple[str, str, str, str]]:
    """``[(source, label, env var, key)]`` for one provider — the only place the key is real."""
    out: list[tuple[str, str, str, str]] = []
    variable, value = _env_key(provider_id)
    if value:
        out.append((SOURCE_ENV, f"${variable} in GrokPot's environment", variable, value))
    if provider_id == "openai":
        codex = _codex_key()
        if codex and codex != value:
            out.append((SOURCE_CODEX, "~/.codex/auth.json", "", codex))
    return out


@router.get("/{provider_id}/found-keys")
async def found_keys(provider_id: str) -> list[dict[str, Any]]:
    """Keys for this provider already on this machine, **masked** (``sk-…wxyz``).

    Asked for on purpose (the OpenAI card's "Use a key from this Mac"), never volunteered
    and never logged; the full value is only ever read again by
    :func:`use_found_key`, which hands it straight to the normal connect path.
    """
    provider_id = _known_provider(provider_id)
    return [
        {"source": source, "label": label, "masked": catalog.mask_key(key), "env": variable or None}
        for source, label, variable, key in _found_keys(provider_id)
    ]


@router.post("/{provider_id}/use-found-key")
async def use_found_key(provider_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Adopt one found key: stored and verified through the normal connect path."""
    provider_id = _known_provider(provider_id)
    source = str((body or {}).get("source") or SOURCE_ENV).strip().lower()
    match = next((entry for entry in _found_keys(provider_id) if entry[0] == source), None)
    if match is None:
        raise HTTPException(
            status_code=404,
            detail=f"No {provider_id} key from '{source}' on this machine — press Recheck.",
        )
    log.info("adopting the %s key found in %s", provider_id, source)  # never the key itself
    return await connect_provider(provider_id, {"api_key": match[3]})


# --------------------------------------------------------------------------- #
# Sign in with OpenRouter (PKCE)
# --------------------------------------------------------------------------- #


def _prune_pkce() -> None:
    now = time.time()
    for state, entry in list(_pkce.items()):
        if now - entry[1] > _PKCE_TTL:
            _pkce.pop(state, None)


def _callback_url(request: Request, state: str) -> str:
    """The callback on *this* server, on the host and port the browser can reach.

    ``url_for`` uses the address this request arrived on, which is exactly what the
    browser can reach — except when the app was told to bind every interface, where
    the loopback name is what actually works.
    """
    callback = str(request.url_for("openrouter_oauth_callback"))
    callback = callback.replace("//0.0.0.0:", "//127.0.0.1:").replace("//[::]:", "//127.0.0.1:")
    return f"{callback}?{urlencode({'state': state})}"


@router.get("/openrouter/oauth/start")
async def openrouter_oauth_start(request: Request, account: str = "") -> dict[str, Any]:
    """Return the URL to open in the browser; the callback lands back on this server.

    v3.3 §24: ``?account=work`` stores the returned key in that subscription.
    """
    _prune_pkce()
    account_id = registry.normalise_account(account)
    if account_id != registry.DEFAULT_ACCOUNT and not registry.valid_account_id(account_id):
        raise HTTPException(status_code=400, detail=_ACCOUNT_ID_HELP)
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    )
    state = secrets.token_urlsafe(16)
    _pkce[state] = (verifier, time.time(), account_id)
    callback = _callback_url(request, state)
    # Percent-encoded: the callback carries its own query string, which would otherwise
    # be parsed as extra parameters of the OpenRouter URL.
    query = urlencode(
        {
            "callback_url": callback,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return {
        "url": f"{OPENROUTER_AUTH_URL}?{query}",
        "state": state,
        "callback_url": callback,
        "account": account_id,
    }


@router.get("/openrouter/oauth/callback", name="openrouter_oauth_callback")
async def openrouter_oauth_callback(code: str = "", state: str = "") -> HTMLResponse:
    entry = _pkce.pop(state, None)
    if not code or entry is None:
        return _page("Sign-in failed", "The sign-in link expired or was already used. Go back to GrokPot and try again.", ok=False)
    verifier, _created, account = entry
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                OPENROUTER_EXCHANGE_URL,
                json={"code": code, "code_verifier": verifier, "code_challenge_method": "S256"},
            )
            response.raise_for_status()
            key = str(response.json().get("key") or "")
    except Exception as exc:  # pragma: no cover - network dependent
        log.warning("OpenRouter key exchange failed: %s", exc)
        return _page("Sign-in failed", f"OpenRouter did not return a key ({exc}).", ok=False)
    if not key:
        return _page("Sign-in failed", "OpenRouter did not return a key.", ok=False)
    if account == registry.DEFAULT_ACCOUNT:
        config.update_settings({"openrouter_api_key": key})
        catalog.reset_cache()
        catalog.forget_health(catalog.health_key("openrouter", account))
    else:
        _write_account("openrouter", account, {"api_key": key}, create_label=account)
    _spawn(_verify("openrouter", account))
    where = "" if account == registry.DEFAULT_ACCOUNT else f" (account {account})"
    return _page(
        f"OpenRouter connected{where}", "You can close this tab and go back to GrokPot.", ok=True
    )


def _page(title: str, body: str, ok: bool) -> HTMLResponse:
    colour = "#3fb950" if ok else "#f85149"
    title = escape(title)
    body = escape(body)
    html = f"""<!doctype html><meta charset="utf-8"><title>{title}</title>
<body style="margin:0;min-height:100vh;display:grid;place-items:center;background:#0d1014;color:#e6edf3;font:16px system-ui">
<div style="text-align:center;max-width:32rem;padding:2rem">
<div style="font-size:3rem;color:{colour}">{'✓' if ok else '✕'}</div>
<h1 style="margin:.5rem 0;font-size:1.4rem">{title}</h1><p style="color:#9da7b3">{body}</p>
</div></body>"""
    return HTMLResponse(html, status_code=200 if ok else 400)


# --------------------------------------------------------------------------- #
# Ollama: pull a model
# --------------------------------------------------------------------------- #


@router.post("/ollama/pull")
async def ollama_pull(body: dict[str, Any] | None = None) -> dict[str, Any]:
    model = str((body or {}).get("model") or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail="Give a model name, e.g. 'llama3.2'.")
    existing = _pulls.get(model)
    if existing and existing.get("status") == "pulling":
        return existing
    state = {"model": model, "status": "pulling", "progress": 0.0, "detail": "starting", "error": None}
    _pulls[model] = state
    _spawn(_run_pull(model, state), name=f"ollama-pull-{model}")
    return state


@router.get("/ollama/pulls")
async def ollama_pulls() -> list[dict[str, Any]]:
    return list(_pulls.values())


async def _run_pull(model: str, state: dict[str, Any]) -> None:
    base = config.get_settings().ollama_base_url.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=PULL_TIMEOUT) as client:
            async with client.stream("POST", f"{base}/api/pull", json={"name": model, "stream": True}) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        chunk = httpx.Response(200, content=line).json()
                    except ValueError as exc:  # a partial or non-JSON progress line
                        log.debug("ignoring ollama pull line %r: %s", line[:120], exc)
                        continue
                    total = chunk.get("total") or 0
                    done = chunk.get("completed") or 0
                    if total:
                        state["progress"] = round(done / total, 3)
                    state["detail"] = str(chunk.get("status") or "")
                    if chunk.get("error"):
                        raise RuntimeError(str(chunk["error"]))
                    bus.publish("ollama_pull", **state)
        state.update(status="done", progress=1.0, detail="ready")
        catalog.reset_cache()
        await catalog.discover_entry("ollama", force=True)
        bus.publish("provider_connected", provider="ollama", models_count=None)
    except Exception as exc:
        state.update(status="error", error=f"{type(exc).__name__}: {exc}")
    bus.publish("ollama_pull", **state)
