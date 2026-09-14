"""Process-local provider circuits. One probe at a time after a bounded cooldown."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Any

from ..events import bus
from .base import ProviderError
from .errors import MESSAGES, retry_seconds

_lock = threading.RLock()
_states: dict[tuple[str, str], dict[str, Any]] = {}


def reset() -> None:
    with _lock:
        _states.clear()


def _payload(provider: str, account: str, row: dict[str, Any]) -> dict[str, Any]:
    return {"provider": provider, "account": account, "state": row["state"],
            "reason": row.get("reason", ""),
            "retry_at": datetime.fromtimestamp(row["until"], timezone.utc).isoformat() if row.get("until") else None}


def snapshot() -> list[dict[str, Any]]:
    with _lock:
        return [_payload(*key, row) for key, row in _states.items()]


def remaining(provider: str, account: str) -> float:
    with _lock:
        row = _states.get((provider, account), {})
        return max(1.0 if row.get("probing") else 0.0, row.get("until", 0) - time.time())


def acquire(provider: str, account: str) -> bool:
    with _lock:
        row = _states.get((provider, account))
        if remaining(provider, account) > 0:
            return False
        if row and row["state"] == "down":
            row["probing"] = True
        return True


def release(provider: str, account: str) -> None:
    with _lock:
        if (provider, account) in _states:
            _states[(provider, account)]["probing"] = False


def failure(provider: str, account: str, exc: ProviderError, *, down: bool) -> None:
    if exc.kind in {"bad_request", "unknown"}:
        release(provider, account)
        return
    with _lock:
        old = _states.get((provider, account), {})
        failures = int(old.get("failures", 0)) + (1 if down else 0)
        # Do not busy-retry auth/quota failures; long vendor Retry-After is held in the circuit.
        hold = min(1800.0, 60.0 * (2 ** min(5, max(0, failures - 1))))
        hold = max(hold, min(86400.0, retry_seconds(exc.retry_after) or 0))
        row = {"state": "down" if down else "degraded", "reason": MESSAGES.get(exc.kind, MESSAGES["unknown"]),
               "until": time.time() + hold if down else 0, "failures": failures, "probing": bool(old.get("probing")) if not down else False}
        _states[(provider, account)] = row
        payload = _payload(provider, account, row)
    bus.publish("provider_health", **payload)


def success(provider: str, account: str) -> None:
    with _lock:
        old = _states.pop((provider, account), None)
    if old:
        bus.publish("provider_health", provider=provider, account=account, state="ok", reason="", retry_at=None)
