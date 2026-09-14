"""Classify SDK failures without putting vendor response bodies into user messages."""
from __future__ import annotations

import re
import math
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

from .base import ProviderError

TRANSIENT = frozenset({"rate_limit", "overloaded", "timeout", "network"})
MESSAGES = {
    "quota": "Provider quota or credit is exhausted. Check billing or subscription limits, then retry.",
    "auth": "Provider authentication failed. Reconnect the account or check its API key in Settings.",
    "rate_limit": "Provider rate limit reached. Wait briefly and retry.",
    "overloaded": "Provider is temporarily unavailable. Wait briefly and retry.",
    "timeout": "Provider request timed out. Check the connection and retry.",
    "network": "Could not reach the provider. Check the connection and retry.",
    "bad_request": "Provider rejected the request. Check the selected model and its supported options.",
    "unknown": "Provider request failed. Check the account and model in Settings, then retry.",
}


def opaque_kind(message: str) -> str:
    # Only legacy/CLI errors use text classification. Typed SDK errors use status/code.
    text = message.lower()
    for pattern, kind in (
        (r"insufficient_quota|usage[_ -]limit|\b402\b|out of credit|run out of credit|credit balance.*too low|billing.*limit|quota.*exceed", "quota"),
        (r"\b(401|403)\b|not (logged|signed) in|invalid api key|no .*api key", "auth"),
        (r"\b429\b|rate[_ -]?limit|too many requests", "rate_limit"),
        (r"\b5\d\d\b|overloaded", "overloaded"),
        (r"timed? ?out|timeout", "timeout"),
    ):
        if re.search(pattern, text):
            return kind
    return "unknown"


def retry_seconds(value: Any) -> float | None:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            seconds = (parsedate_to_datetime(str(value)) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


RAW_LIMIT = 4000
_SECRETS = (
    (re.compile(r"\b(sk|rk|pk|xox[a-z]|ghp|gho|github_pat|ya29)[-_][A-Za-z0-9_\-]{8,}"), r"\1-***"),
    (re.compile(r"(?i)\b(bearer|token|basic)\s+[A-Za-z0-9._\-+/=]{8,}"), r"\1 ***"),
    (re.compile(r"(?i)([?&;,\s](?:api[_-]?key|key|token|secret|password|authorization)\s*[=:]\s*)[^\s&;,]+"), r"\1***"),
    (re.compile(r"(https?://)[^/\s:@]+:[^/\s@]+@"), r"\1***@"),
)


def scrub(text: str) -> str:
    """Mask obvious credentials in vendor text; everything else is kept verbatim."""
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return text


def raw_text(exc: BaseException) -> str | None:
    """The original vendor/CLI text, preserved across re-wrapping, scrubbed and truncated."""
    existing = getattr(exc, "raw", None)
    text = existing if isinstance(existing, str) and existing else str(exc)
    text = scrub(text.strip())
    return text[:RAW_LIMIT] if text else None


def from_exception(exc: BaseException, *, opaque: bool = False) -> ProviderError:
    if isinstance(exc, ProviderError) and exc.kind != "unknown":
        if exc.raw is None:
            exc.raw = raw_text(exc)
        return exc
    status = getattr(exc, "status_code", None)
    body = getattr(exc, "body", None)
    body = body if isinstance(body, dict) else {}
    error = body.get("error", body)
    error = error if isinstance(error, dict) else {}
    code = str(error.get("code") or error.get("type") or "").lower()
    name = type(exc).__name__.lower()
    credit_exhausted = status == 400 and "credit balance is too low" in str(error.get("message", "")).lower()
    if credit_exhausted or code in {"insufficient_quota", "billing_hard_limit_reached", "usage_limit_reached"} or status == 402:
        kind = "quota"
    elif status in {401, 403}:
        kind = "auth"
    elif status == 429:
        kind = "rate_limit"
    elif status in {408, 504} or "timeout" in name:
        kind = "timeout"
    elif isinstance(status, int) and status >= 500:
        kind = "overloaded"
    elif "connection" in name or "connecterror" in name or "network" in name:
        kind = "network"
    elif isinstance(status, int) and 400 <= status < 500:
        kind = "bad_request"
    else:
        kind = opaque_kind(str(exc)) if opaque else "unknown"
    if status is None and opaque:
        matched = re.search(r"\b([45]\d\d)\b", str(exc))
        status = int(matched.group(1)) if matched else None
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", {}) or {}
    delay = retry_seconds(headers.get("retry-after"))
    return ProviderError(MESSAGES[kind], kind=kind, status=status, retry_after=delay, raw=raw_text(exc))


def trace_meta(exc: ProviderError) -> dict[str, Any]:
    """Diagnostic fields for the failure trace: classification plus the raw error text."""
    return {"provider_error": {"kind": exc.kind, "status": exc.status, "retry_after": exc.retry_after,
                               "raw": exc.raw if exc.raw is not None else raw_text(exc)}}


def normalized(exc: ProviderError) -> ProviderError:
    return from_exception(exc, opaque=True) if exc.kind == "unknown" else exc
