"""Deterministic, offline reconstruction of neutral provider journal replies.

``ReplayProvider`` accepts rows returned by ``runtime.journal.steps``.  It ignores
non-provider steps and consumes ``provider_reply`` / ``provider_error`` rows in their
supplied sequence.  It performs no provider, credential, network, or tool operation.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import threading
from typing import Any, Iterable, Mapping

from .base import LLMProvider, LLMReply, ProviderError, ToolCall


PROVIDER_REPLY = "provider_reply"
PROVIDER_ERROR = "provider_error"
_PROVIDER_KINDS = frozenset({PROVIDER_REPLY, PROVIDER_ERROR})
_ROW_KEYS = frozenset({"task_id", "seq", "kind", "payload", "created_at"})
_REPLY_KEYS = frozenset(
    {
        "text",
        "tool_calls",
        "note",
        "usage",
        "stop_reason",
        "accounted",
        "provider",
        "model",
        # ``account`` is journal metadata written beside the neutral reply.  It is
        # validated and retained in the row, but LLMReply has no account field.
        "account",
    }
)
_ERROR_KEYS = frozenset({"kind", "status", "retry_after"})
RECORDED_ERROR_KINDS = frozenset(
    {
        "quota",
        "auth",
        "rate_limit",
        "overloaded",
        "timeout",
        "network",
        "bad_request",
        "unknown",
    }
)


class ReplayError(ProviderError):
    """Base class for replay-only failures."""


class ReplayFormatError(ReplayError):
    """A replay row did not match the neutral journal schema."""

    def __init__(self, location: str) -> None:
        # Locations contain only structural field names and indexes, never row values.
        super().__init__(f"Malformed replay journal at {location}.", kind="bad_response")


class ReplayExhaustedError(ReplayError):
    """No recorded provider result remains."""

    def __init__(self) -> None:
        super().__init__("Replay journal is exhausted.", kind="replay_exhausted")


class RecordedProviderError(ReplayError):
    """A sanitized error row was reached during replay."""

    def __init__(
        self,
        kind: str,
        *,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(
            f"Recorded provider error ({kind}).",
            kind=kind,
            status=status,
            retry_after=retry_after,
        )


@dataclass(frozen=True)
class _ReplayEntry:
    kind: str
    payload: dict[str, Any]


def serialize_reply(reply: LLMReply, *, account: str | None = None) -> dict[str, Any]:
    """Serialize neutral :class:`LLMReply` fields; provider ``raw`` is omitted.

    ``account`` is optional journal metadata rather than an ``LLMReply`` field.  The
    runtime can pass the account selected by failover without constructing a second
    payload or exposing any credential material.
    """

    if not isinstance(reply, LLMReply):
        raise TypeError("reply must be an LLMReply")
    if not isinstance(reply.tool_calls, list) or not isinstance(reply.usage, Mapping):
        raise ReplayFormatError("reply")
    tool_calls: list[dict[str, Any]] = []
    for index, call in enumerate(reply.tool_calls):
        if not isinstance(call, ToolCall):
            raise ReplayFormatError(f"reply.tool_calls[{index}]")
        tool_calls.append(call.to_dict())
    payload = {
        "text": reply.text,
        "tool_calls": tool_calls,
        "note": reply.note,
        "usage": dict(reply.usage),
        "stop_reason": reply.stop_reason,
        "accounted": reply.accounted,
        "provider": reply.provider,
        "model": reply.model,
    }
    if account is not None:
        payload["account"] = account
    # Reuse the decoder as the single schema validator, then return detached JSON data.
    deserialize_reply(payload)
    return _json_clone(payload, "reply")


def deserialize_reply(payload: Mapping[str, Any]) -> LLMReply:
    """Reconstruct an :class:`LLMReply` from the exact neutral reply payload."""

    if not isinstance(payload, Mapping):
        raise ReplayFormatError("reply payload")
    if set(payload) - _REPLY_KEYS or "text" not in payload:
        raise ReplayFormatError("reply payload fields")
    text = payload.get("text")
    note = payload.get("note", "")
    stop_reason = payload.get("stop_reason", "")
    accounted = payload.get("accounted", False)
    provider = payload.get("provider", "")
    model = payload.get("model", "")
    account = payload.get("account")
    tool_rows = payload.get("tool_calls", [])
    usage = payload.get("usage", {})
    if not isinstance(text, str):
        raise ReplayFormatError("reply.text")
    if not isinstance(note, str):
        raise ReplayFormatError("reply.note")
    if not isinstance(stop_reason, str):
        raise ReplayFormatError("reply.stop_reason")
    if type(accounted) is not bool:
        raise ReplayFormatError("reply.accounted")
    if not isinstance(provider, str):
        raise ReplayFormatError("reply.provider")
    if not isinstance(model, str):
        raise ReplayFormatError("reply.model")
    if account is not None and (not isinstance(account, str) or not account):
        raise ReplayFormatError("reply.account")
    if not isinstance(tool_rows, list):
        raise ReplayFormatError("reply.tool_calls")
    if not isinstance(usage, Mapping):
        raise ReplayFormatError("reply.usage")

    tool_calls: list[ToolCall] = []
    for index, row in enumerate(tool_rows):
        location = f"reply.tool_calls[{index}]"
        if not isinstance(row, Mapping) or set(row) != {"id", "name", "arguments"}:
            raise ReplayFormatError(location)
        call_id = row.get("id")
        name = row.get("name")
        arguments = row.get("arguments")
        if not isinstance(call_id, str) or not call_id:
            raise ReplayFormatError(f"{location}.id")
        if not isinstance(name, str) or not name:
            raise ReplayFormatError(f"{location}.name")
        if not isinstance(arguments, Mapping):
            raise ReplayFormatError(f"{location}.arguments")
        detached_arguments = _json_clone(dict(arguments), f"{location}.arguments")
        tool_calls.append(ToolCall(id=call_id, name=name, arguments=detached_arguments))

    detached_usage: dict[str, int] = {}
    for key, value in usage.items():
        if not isinstance(key, str) or not key:
            raise ReplayFormatError("reply.usage key")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ReplayFormatError("reply.usage value")
        detached_usage[key] = value

    return LLMReply(
        text=text,
        tool_calls=tool_calls,
        raw=None,
        note=note,
        stop_reason=stop_reason,
        accounted=accounted,
        provider=provider,
        model=model,
        usage=detached_usage,
    )


def serialize_error(error: ProviderError) -> dict[str, Any]:
    """Serialize safe error classification fields, deliberately excluding messages."""

    if not isinstance(error, ProviderError):
        raise TypeError("error must be a ProviderError")
    payload = {
        "kind": error.kind,
        "status": error.status,
        "retry_after": error.retry_after,
    }
    _decode_error(payload)
    return dict(payload)


class ReplayProvider(LLMProvider):
    """Return recorded neutral replies in order without performing external work."""

    name = "replay"

    def __init__(self, rows: Iterable[Mapping[str, Any]]) -> None:
        self._entries = _decode_rows(rows)
        self._position = 0
        self._lock = threading.Lock()

    @property
    def position(self) -> int:
        with self._lock:
            return self._position

    @property
    def remaining(self) -> int:
        with self._lock:
            return len(self._entries) - self._position

    async def chat(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMReply:
        # Inputs intentionally do not affect an offline recording.  In particular,
        # tool schemas are data here and no handler is imported or invoked.
        del model, system, messages, tools
        with self._lock:
            if self._position >= len(self._entries):
                raise ReplayExhaustedError()
            entry = self._entries[self._position]
            self._position += 1
        if entry.kind == PROVIDER_ERROR:
            error = _decode_error(entry.payload)
            raise RecordedProviderError(**error)
        return deserialize_reply(entry.payload)


def _decode_rows(rows: Iterable[Mapping[str, Any]]) -> tuple[_ReplayEntry, ...]:
    if isinstance(rows, (str, bytes, Mapping)):
        raise ReplayFormatError("rows")
    try:
        iterator = iter(rows)
    except TypeError as exc:
        raise ReplayFormatError("rows") from exc

    entries: list[_ReplayEntry] = []
    previous_seq: int | None = None
    task_id_seen: int | None = None
    for index, row in enumerate(iterator):
        location = f"row[{index}]"
        if not isinstance(row, Mapping):
            raise ReplayFormatError(location)
        if set(row) != _ROW_KEYS:
            raise ReplayFormatError(f"{location} fields")
        kind = row.get("kind")
        if not isinstance(kind, str) or not kind:
            raise ReplayFormatError(f"{location}.kind")
        task_id = row.get("task_id")
        if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id < 1:
            raise ReplayFormatError(f"{location}.task_id")
        if task_id_seen is not None and task_id != task_id_seen:
            raise ReplayFormatError(f"{location}.task_id consistency")
        task_id_seen = task_id
        if not isinstance(row.get("created_at"), str) or not row.get("created_at"):
            raise ReplayFormatError(f"{location}.created_at")
        seq = row.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
            raise ReplayFormatError(f"{location}.seq")
        if previous_seq is not None and seq <= previous_seq:
            raise ReplayFormatError(f"{location}.seq order")
        previous_seq = seq
        payload = row.get("payload")
        if not isinstance(payload, Mapping):
            raise ReplayFormatError(f"{location}.payload")
        if kind not in _PROVIDER_KINDS:
            continue
        detached = _json_clone(dict(payload), f"{location}.payload")
        if kind == PROVIDER_REPLY:
            deserialize_reply(detached)
        else:
            _decode_error(detached)
        entries.append(_ReplayEntry(kind=kind, payload=detached))
    return tuple(entries)


def _decode_error(payload: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, Mapping) or set(payload) != _ERROR_KEYS:
        raise ReplayFormatError("provider_error payload")
    kind = payload.get("kind")
    status = payload.get("status")
    retry_after = payload.get("retry_after")
    if not isinstance(kind, str) or kind not in RECORDED_ERROR_KINDS:
        raise ReplayFormatError("provider_error.kind")
    if status is not None and (
        isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599
    ):
        raise ReplayFormatError("provider_error.status")
    if retry_after is not None and (
        isinstance(retry_after, bool)
        or not isinstance(retry_after, (int, float))
        or not math.isfinite(float(retry_after))
        or retry_after < 0
    ):
        raise ReplayFormatError("provider_error.retry_after")
    return {
        "kind": kind,
        "status": status,
        "retry_after": float(retry_after) if retry_after is not None else None,
    }


def _json_clone(value: Any, location: str) -> Any:
    try:
        _validate_json(value, location)
        return json.loads(json.dumps(value, allow_nan=False))
    except (OverflowError, RecursionError, TypeError, ValueError) as exc:
        raise ReplayFormatError(location) from exc


def _validate_json(value: Any, location: str) -> None:
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if math.isfinite(value):
            return
        raise ReplayFormatError(location)
    if isinstance(value, list):
        for item in value:
            _validate_json(item, location)
        return
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise ReplayFormatError(location)
        for item in value.values():
            _validate_json(item, location)
        return
    raise ReplayFormatError(location)


__all__ = [
    "PROVIDER_ERROR",
    "PROVIDER_REPLY",
    "RECORDED_ERROR_KINDS",
    "RecordedProviderError",
    "ReplayError",
    "ReplayExhaustedError",
    "ReplayFormatError",
    "ReplayProvider",
    "deserialize_reply",
    "serialize_error",
    "serialize_reply",
]
