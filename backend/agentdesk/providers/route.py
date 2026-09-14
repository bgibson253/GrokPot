"""Pure, explainable provider-route discovery.

The runtime owns configuration, credential lookup, and health circuits.  This module
deliberately accepts a secret-free snapshot of that state instead of reading any of
those sources itself.  Callers can therefore use the same deterministic plan for a
preflight response and for execution.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Iterable, Literal


DEFAULT_ACCOUNT = "default"
GATEWAY_PROVIDERS = frozenset({"openrouter", "vercel"})
HEALTH_STATES = frozenset({"healthy", "degraded", "unknown", "unhealthy"})

# Only explicit namespace aliases are allowed.  In particular, punctuation, release
# suffixes, and model aliases are never rewritten: if the tails differ, the models are
# not considered equivalent.
GATEWAY_VENDOR_NAMESPACES: dict[str, str] = {
    "anthropic": "anthropic",
    "deepseek": "deepseek",
    "google": "gemini",
    "gemini": "gemini",
    "mistral": "mistral",
    "mistralai": "mistral",
    "openai": "openai",
    "x-ai": "xai",
    "xai": "xai",
}
DIRECT_PROVIDERS = frozenset(GATEWAY_VENDOR_NAMESPACES.values())

_PROVIDER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
# Keep pinned account ids executable by the existing provider registry rather than
# producing a preflight route that the runtime parser would later reject.
_ACCOUNT_ID_RE = re.compile(r"^[a-z0-9-]{1,32}$")

Relation = Literal[
    "requested",
    "requested_other_account",
    "equivalent_model",
    "economy_fallback",
    "economy_other_account",
    "economy_equivalent_model",
]
HealthState = Literal["healthy", "degraded", "unknown", "unhealthy"]

_RELATION_REASONS: dict[str, str] = {
    "requested": "requested route",
    "requested_other_account": "requested model on another account",
    "equivalent_model": "same model through an equivalent provider route",
    "economy_fallback": "configured economy fallback",
    "economy_other_account": "configured economy fallback on another account",
    "economy_equivalent_model": "configured economy model through an equivalent provider route",
}


@dataclass(frozen=True)
class RouteSpec:
    """Parsed ``provider[@account]:model`` identity."""

    provider: str
    account: str
    model: str

    @property
    def spec(self) -> str:
        account = "" if self.account == DEFAULT_ACCOUNT else f"@{self.account}"
        return f"{self.provider}{account}:{self.model}"

    @property
    def execution_spec(self) -> str:
        """A model spec that names this account explicitly, including ``default``."""

        return f"{self.provider}@{self.account}:{self.model}"


@dataclass(frozen=True)
class RouteAvailability:
    """Secret-free state supplied by the runtime for one provider/account/model."""

    spec: str
    configured: bool = True
    credential_available: bool = True
    health: HealthState = "healthy"

    def __post_init__(self) -> None:
        parse_spec(self.spec)
        if type(self.configured) is not bool or type(self.credential_available) is not bool:
            raise ValueError("Route availability flags must be booleans")
        if self.health not in HEALTH_STATES:
            raise ValueError("Unknown health state")


@dataclass(frozen=True)
class RouteCandidate:
    """One considered route, including safe eligibility and explanation fields."""

    spec: str
    provider: str
    account: str
    model: str
    relation: Relation
    eligible: bool
    reason: str
    configured: bool
    credential_available: bool
    health: HealthState

    @property
    def execution_spec(self) -> str:
        """A runtime model spec that names this candidate's account explicitly."""

        return f"{self.provider}@{self.account}:{self.model}"

    def as_dict(self) -> dict[str, object]:
        return {
            "spec": self.spec,
            "execution_spec": self.execution_spec,
            "provider": self.provider,
            "account": self.account,
            "model": self.model,
            "relation": self.relation,
            "eligible": self.eligible,
            "reason": self.reason,
            "configured": self.configured,
            "credential_available": self.credential_available,
            "health": self.health,
        }


@dataclass(frozen=True)
class RoutePlan:
    """Ordered routing result.  Blocked candidates remain visible for preflight UI."""

    requested: str
    economy_fallback: str | None
    candidates: tuple[RouteCandidate, ...]

    @property
    def eligible(self) -> tuple[RouteCandidate, ...]:
        return tuple(candidate for candidate in self.candidates if candidate.eligible)

    def as_dict(self) -> dict[str, object]:
        return {
            "requested": self.requested,
            "economy_fallback": self.economy_fallback,
            "candidates": [candidate.as_dict() for candidate in self.candidates],
            "eligible_specs": [candidate.spec for candidate in self.eligible],
        }


def parse_spec(spec: str | RouteSpec) -> RouteSpec:
    """Parse and canonicalize ``provider[@account]:model``.

    Only provider/account identifiers are case-normalized.  Model ids remain exact,
    because changing their case or punctuation is not a conservative equivalence.
    The first colon separates the provider portion, so Ollama-style model tags remain
    valid.
    """

    if isinstance(spec, RouteSpec):
        spec = spec.spec
    if not isinstance(spec, str):
        raise ValueError("Model route must be a string")
    head, separator, model = spec.strip().partition(":")
    if not separator or not head or not model.strip():
        raise ValueError("Model route must use provider[@account]:model")
    if "@" in head:
        provider, account = head.split("@", 1)
    else:
        provider, account = head, DEFAULT_ACCOUNT
    provider = provider.strip().lower()
    account = account.strip().lower()
    if not _PROVIDER_ID_RE.fullmatch(provider):
        raise ValueError("Model route has an invalid provider id")
    if not _ACCOUNT_ID_RE.fullmatch(account):
        raise ValueError("Model route has an invalid account id")
    return RouteSpec(provider=provider, account=account, model=model.strip())


def model_identity(spec: str | RouteSpec) -> tuple[str, str]:
    """Return a conservative underlying-model identity.

    Direct models keep ``(provider, exact_model_id)``.  OpenRouter and Vercel model
    ids are unwrapped only when they use a whitelisted vendor namespace.  Unknown
    gateway namespaces remain gateway-specific, preventing speculative equivalence.
    """

    parsed = parse_spec(spec)
    if parsed.provider not in GATEWAY_PROVIDERS:
        return parsed.provider, parsed.model
    vendor, separator, model = parsed.model.partition("/")
    direct = GATEWAY_VENDOR_NAMESPACES.get(vendor.strip().lower()) if separator else None
    if direct and model:
        return direct, model
    return parsed.provider, parsed.model


def models_equivalent(left: str | RouteSpec, right: str | RouteSpec) -> bool:
    """Whether two routes conservatively name the exact same underlying model."""

    return model_identity(left) == model_identity(right)


def discover_candidates(
    requested: str,
    inventory: Iterable[RouteAvailability],
    *,
    economy_fallback: str | None = None,
) -> RoutePlan:
    """Build an ordered, explainable route plan from injected availability.

    Ordering is stable and intentional:

    1. the requested (possibly pinned) account;
    2. other inventory accounts for that exact provider/model;
    3. conservative direct/OpenRouter/Vercel equivalents;
    4. the configured economy fallback, with the same account/equivalence expansion.

    The requested and economy specs are represented even if absent from ``inventory``
    so a preflight can explain that they are unconfigured.  Filtering never removes a
    row from ``candidates``; callers execute ``plan.eligible`` in the same order.
    """

    requested_spec = parse_spec(requested)
    fallback_spec = (
        parse_spec(economy_fallback)
        if economy_fallback is not None and (not isinstance(economy_fallback, str) or economy_fallback.strip())
        else None
    )

    items: list[tuple[RouteSpec, RouteAvailability]] = []
    seen_inventory: set[tuple[str, str, str]] = set()
    for availability in inventory:
        if not isinstance(availability, RouteAvailability):
            raise TypeError("inventory entries must be RouteAvailability values")
        parsed = parse_spec(availability.spec)
        key = _route_key(parsed)
        if key in seen_inventory:
            raise ValueError(f"Duplicate route availability for {parsed.spec}")
        seen_inventory.add(key)
        items.append((parsed, availability))

    by_key = {_route_key(parsed): availability for parsed, availability in items}
    candidates: list[RouteCandidate] = []
    emitted: set[tuple[str, str, str]] = set()

    def emit(parsed: RouteSpec, relation: Relation) -> None:
        key = _route_key(parsed)
        if key in emitted:
            return
        emitted.add(key)
        availability = by_key.get(key)
        if availability is None:
            availability = RouteAvailability(
                parsed.spec,
                configured=False,
                credential_available=False,
                health="unknown",
            )
        candidates.append(_candidate(parsed, availability, relation))

    def expand(base: RouteSpec, *, economy: bool) -> None:
        exact: Relation = "economy_fallback" if economy else "requested"
        other: Relation = "economy_other_account" if economy else "requested_other_account"
        equivalent: Relation = "economy_equivalent_model" if economy else "equivalent_model"
        emit(base, exact)
        for parsed, _availability in items:
            if parsed.provider == base.provider and parsed.model == base.model:
                emit(parsed, other)
        for parsed, _availability in items:
            if parsed.provider != base.provider and models_equivalent(base, parsed):
                emit(parsed, equivalent)

    expand(requested_spec, economy=False)
    if fallback_spec is not None:
        expand(fallback_spec, economy=True)

    return RoutePlan(
        requested=requested_spec.spec,
        economy_fallback=fallback_spec.spec if fallback_spec else None,
        candidates=tuple(candidates),
    )


def _route_key(spec: RouteSpec) -> tuple[str, str, str]:
    return spec.provider, spec.account, spec.model


def _candidate(
    parsed: RouteSpec,
    availability: RouteAvailability,
    relation: Relation,
) -> RouteCandidate:
    reason = _RELATION_REASONS[relation]
    if not availability.configured:
        eligible = False
        reason = f"{reason}; provider account is not configured"
    elif not availability.credential_available:
        eligible = False
        reason = f"{reason}; credential is unavailable"
    elif availability.health == "unhealthy":
        eligible = False
        reason = f"{reason}; provider account is temporarily unhealthy"
    else:
        eligible = True
        if availability.health == "degraded":
            reason = f"{reason}; provider health is degraded"
        elif availability.health == "unknown":
            reason = f"{reason}; provider health has not been checked"
    return RouteCandidate(
        spec=parsed.spec,
        provider=parsed.provider,
        account=parsed.account,
        model=parsed.model,
        relation=relation,
        eligible=eligible,
        reason=reason,
        configured=availability.configured,
        credential_available=availability.credential_available,
        health=availability.health,
    )


__all__ = [
    "DEFAULT_ACCOUNT",
    "DIRECT_PROVIDERS",
    "GATEWAY_PROVIDERS",
    "GATEWAY_VENDOR_NAMESPACES",
    "HEALTH_STATES",
    "RouteAvailability",
    "RouteCandidate",
    "RoutePlan",
    "RouteSpec",
    "discover_candidates",
    "model_identity",
    "models_equivalent",
    "parse_spec",
]
