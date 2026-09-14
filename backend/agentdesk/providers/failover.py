"""Try a provider's accounts in turn when one is rate limited or out of credit.

v3.3 §24. A provider can have several accounts (subscriptions); ``settings.provider_strategy``
says what to do with them:

``failover`` (the default)
    Start at the account the spec names, else the ``default`` one, and on a retryable
    error (429, quota, credit, overloaded…) try the remaining enabled accounts in order.
``round_robin``
    Spread calls across the enabled accounts — the next one per call, per provider —
    unless the spec pins an account. Still fails over on a retryable error.
``default``
    Never switch accounts; transient API errors still receive bounded retries.

:func:`chat_with_failover` is what the agent loop calls; it returns the account that
actually answered and, when it had to move, a small ``switched`` record for the
transcript and the usage row.
"""

from __future__ import annotations

import logging
import asyncio
import random
import re
import threading
from typing import Any

from .. import config
from . import registry, health
from .errors import TRANSIENT, normalized, MESSAGES, retry_seconds
from .base import LLMReply, ProviderError

log = logging.getLogger("agentdesk.failover")

FAILOVER = "failover"
ROUND_ROBIN = "round_robin"
DEFAULT_ONLY = "default"

STRATEGIES: tuple[str, ...] = (FAILOVER, ROUND_ROBIN, DEFAULT_ONLY)

#: The strategy a provider gets when the user never chose one.
DEFAULT_STRATEGY = FAILOVER

#: Error text that means "this account is temporarily unusable — try another one".
#: Matched case-insensitively against ``str(ProviderError)``, which carries the vendor's
#: own message (the SDKs put the status code in it).
RETRYABLE_PATTERNS: tuple[str, ...] = (
    r"\b429\b",
    r"\b529\b",
    r"rate[ _-]?limit",
    r"too many requests",
    r"\b402\b",
    r"insufficient",
    r"quota",
    r"credit",
    r"billing",
    r"overloaded",
)

_RETRYABLE_RE = re.compile("|".join(RETRYABLE_PATTERNS), re.IGNORECASE)

#: Why an account was abandoned, in the words the transcript line uses.
_REASONS: tuple[tuple[str, str], ...] = (
    (r"\b429\b|rate[ _-]?limit|too many requests", "rate limited"),
    (r"\b402\b|insufficient|quota|credit|billing", "out of credit"),
    (r"\b529\b|overloaded", "overloaded"),
)

#: ``provider -> call counter`` for :data:`ROUND_ROBIN`. Module level on purpose: the
#: point is to spread one machine's calls, and every agent shares the same accounts.
_round_robin: dict[str, int] = {}
_lock = threading.RLock()


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #


def is_retryable(error: BaseException | str) -> bool:
    """Whether this failure is worth retrying on another account of the same provider."""
    if isinstance(error, ProviderError) and error.kind != "unknown":
        return error.kind in TRANSIENT or error.kind == "quota"
    message = str(error or "")
    if not message:
        return False
    return bool(_RETRYABLE_RE.search(message))


def reason_for(error: BaseException | str | None) -> str:
    """A short phrase for the transcript: "rate limited", "out of credit", …"""
    if isinstance(error, ProviderError) and error.kind != "unknown":
        return {"quota": "out of credit", "rate_limit": "rate limited", "overloaded": "overloaded",
                "auth": "authentication failed", "timeout": "timed out", "network": "connection failed"}.get(error.kind, "failed")
    message = str(error or "")
    for pattern, phrase in _REASONS:
        if re.search(pattern, message, re.IGNORECASE):
            return phrase
    return "failed" if message else "unavailable"


# --------------------------------------------------------------------------- #
# Strategy + account order
# --------------------------------------------------------------------------- #


def strategy_for(provider: str) -> str:
    """``settings.provider_strategy[provider]``, defaulting to ``"failover"``."""
    raw = (config.get_settings().provider_strategy or {}).get((provider or "").strip().lower())
    value = str(raw or "").strip().lower()
    return value if value in STRATEGIES else DEFAULT_STRATEGY


def usable_accounts(provider: str) -> list[str]:
    """Enabled accounts that actually have a key/base URL, ``default`` first.

    Falls back to ``["default"]`` so an unconfigured provider still produces its own
    "no API key" error rather than a confusing "no accounts" one.
    """
    from . import catalog

    usable = [a for a in registry.enabled_account_ids(provider) if catalog.is_configured(provider, a)]
    return usable or [registry.DEFAULT_ACCOUNT]


def _advance(provider: str, count: int) -> int:
    """The next index for :data:`ROUND_ROBIN` (starts at 0 for a provider's first call)."""
    if count <= 1:
        return 0
    with _lock:
        position = _round_robin.get(provider, -1) + 1
        _round_robin[provider] = position
    return position % count


def reset_round_robin(provider: str | None = None) -> None:
    """Forget the round-robin position (a test, or accounts that just changed)."""
    with _lock:
        if provider is None:
            _round_robin.clear()
        else:
            _round_robin.pop((provider or "").strip().lower(), None)


def account_order(provider: str, requested: str | None = None) -> list[str]:
    """The accounts to try, in order, for one call.

    ``requested`` is the account the model spec named (``""``/``None`` when it did not);
    an explicitly named account is always tried first, and with the ``default`` strategy
    it is the only one tried.
    """
    provider_id = (provider or "").strip().lower()
    strategy = strategy_for(provider_id)
    usable = usable_accounts(provider_id)
    pinned = registry.normalise_account(requested) if requested else ""

    if pinned:
        first, rest = pinned, [a for a in usable if a != pinned]
    elif strategy == ROUND_ROBIN and len(usable) > 1:
        index = _advance(provider_id, len(usable))
        first, rest = usable[index], usable[index + 1 :] + usable[:index]
    else:
        first, rest = usable[0], usable[1:]

    if strategy == DEFAULT_ONLY:
        return [first]
    return [first, *rest]


# --------------------------------------------------------------------------- #
# The call
# --------------------------------------------------------------------------- #


def switch_message(switched: dict[str, Any]) -> str:
    """The transcript line for a switch: "Switched to account work (rate limited on default)"."""
    if switched.get("provider_from"):
        return (f"Switched from {switched['provider_from']} to {switched['provider_to']} "
                f"({switched.get('model')}, account {switched.get('to')}; {switched.get('reason')}).")
    if switched.get("from") == switched.get("to"):
        return f"Provider recovered on account {switched.get('to')} after {switched.get('attempt')} attempts."
    return (
        f"Switched to account {switched.get('to')} "
        f"({switched.get('reason') or 'failed'} on {switched.get('from')})"
    )


async def chat_with_failover(
    spec: str | None,
    agent: dict[str, Any] | None,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
) -> tuple[LLMReply, str, dict[str, Any] | None]:
    """Account retries followed by configured, conservative equivalent routes."""
    from . import mesh
    provider_from, _, model_from = registry.resolve_spec3(spec, agent)
    try:
        return await _chat_accounts(spec, agent, system, messages, tools)
    except ProviderError as exc:
        # Native agent providers may already have executed tools. Never replay that
        # uncertain turn on a different provider automatically.
        if not is_retryable(exc) or provider_from in {"chatgpt", "claude"}:
            raise
        last = exc
    seen = {(provider_from, model_from)}
    for candidate in mesh.plan(spec, agent).eligible:
        key = (candidate.provider, candidate.model)
        if key in seen or candidate.provider in {"chatgpt", "claude"}:
            continue
        seen.add(key)
        routed_agent = agent
        if candidate.relation.startswith("economy") and agent:
            routed_agent = {**agent, "recommended_tier": "economy"}
        try:
            reply, account, switched = await _chat_accounts(candidate.spec, routed_agent, system, messages, tools)
        except ProviderError as exc:
            if not is_retryable(exc):
                raise
            last = exc
            continue
        return reply, account, {**(switched or {}), "provider": candidate.provider,
                                "provider_from": provider_from, "provider_to": candidate.provider,
                                "from": registry.resolve_spec3(spec, agent)[1] or "default", "to": account,
                                "reason": reason_for(last), "kind": last.kind,
                                "route": candidate.relation, "model": candidate.model,
                                "detail": str(last)[:300]}
    raise last


async def _chat_accounts(
    spec: str | None,
    agent: dict[str, Any] | None,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
) -> tuple[LLMReply, str, dict[str, Any] | None]:
    """``provider.chat`` with per-account retries. Returns ``(reply, account, switched)``.

    ``switched`` is ``None`` on the happy path and otherwise
    ``{"provider", "from", "to", "reason", "detail"}`` — what the agent loop writes to
    the transcript. The last error is re-raised when every account fails, so a genuinely
    broken key still surfaces as a :class:`ProviderError`.
    """
    # The account the spec asks for goes through `registry.resolve_full` (and so through
    # `registry.resolve`, the seam callers replace); the others are built directly.
    provider_name, primary_account, model, primary = registry.resolve_full(spec, agent)
    from ..runtime import auto_effort
    system = auto_effort.request_system(system, agent, provider_name, model)
    _name, requested, _model = registry.resolve_spec3(spec, agent)
    order = account_order(provider_name, requested)
    failed_on: str | None = None
    last: ProviderError | None = None

    for index, account in enumerate(order):
        if not health.acquire(provider_name, account):
            continue
        provider = primary if account == primary_account else registry.get_provider(provider_name, account)
        # Subscription adapters execute tools during a turn; never replay them automatically.
        attempts = 1 if provider_name in {"chatgpt", "claude"} else 3
        try:
            for attempt in range(1, attempts + 1):
                try:
                    from ..runtime import budget
                    call = budget.invoke(provider, model, system, messages, tools, provider_name=provider_name, account=account, agent=agent)
                    reply = await asyncio.wait_for(call, 120.0) if provider_name not in {"chatgpt", "claude"} else await call
                except (ProviderError, TimeoutError) as raw:
                    exc = normalized(raw) if isinstance(raw, ProviderError) else ProviderError(MESSAGES["timeout"], kind="timeout")
                    last = exc
                    delay = max((1.0, 4.0)[min(attempt - 1, 1)] + random.uniform(0, 0.25), retry_seconds(exc.retry_after) or 0)
                    retry = exc.kind in TRANSIENT and attempt < attempts and delay <= 10.0
                    health.failure(provider_name, account, exc, down=not retry)
                    if retry:
                        await asyncio.sleep(delay)
                        continue
                    if index + 1 < len(order) and is_retryable(exc):
                        failed_on = account
                        break
                    raise exc from raw
                health.success(provider_name, account)
                switched = None
                if failed_on is not None or attempt > 1:
                    switched = {"provider": provider_name, "from": failed_on or account, "to": account,
                                "reason": reason_for(last), "detail": str(last or "")[:300],
                                "kind": last.kind if last else "unknown", "attempt": attempt}
                return reply, account, switched
        finally:
            health.release(provider_name, account)
    raise last or ProviderError("Provider account is cooling down. Wait for the next retry or select another account.", kind="overloaded")


def blocked_for(spec: str | None, agent: dict[str, Any] | None) -> tuple[float, str]:
    provider, requested, _ = registry.resolve_spec3(spec, agent)
    # Do not advance round-robin merely by checking queue readiness.
    accounts = ([registry.normalise_account(requested) if requested else usable_accounts(provider)[0]]
                if strategy_for(provider) == DEFAULT_ONLY else
                list(dict.fromkeys(([registry.normalise_account(requested)] if requested else []) + usable_accounts(provider))))
    delays = [health.remaining(provider, account) for account in accounts]
    delay = min(delays, default=0.0)
    if delay > 0 and provider not in {"chatgpt", "claude"}:
        from . import mesh
        plan = mesh.plan(spec, agent)
        available = [c for c in plan.candidates if c.configured and c.credential_available
                     and c.provider not in {"chatgpt", "claude"}
                     and (strategy_for(provider) != DEFAULT_ONLY or c.relation == "requested")]
        if available:
            delay = min(health.remaining(c.provider, c.account) for c in available)
    return delay, f"Waiting: {provider} account unavailable; retrying automatically. Check account limits or credentials in Settings."
