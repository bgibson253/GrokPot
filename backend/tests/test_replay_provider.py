from __future__ import annotations

from typing import Any

import pytest

from agentdesk.providers.base import LLMReply, ProviderError, ToolCall
from agentdesk.providers.replay_provider import (
    RecordedProviderError,
    ReplayExhaustedError,
    ReplayFormatError,
    ReplayProvider,
    deserialize_reply,
    serialize_error,
    serialize_reply,
)


def _row(seq: int, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": 7,
        "seq": seq,
        "kind": kind,
        "payload": payload,
        "created_at": "2026-09-12T00:00:00+00:00",
    }


def test_reply_serialization_is_neutral_detached_and_drops_raw_provider_data() -> None:
    arguments = {"path": "README.md", "lines": [1, 2]}
    reply = LLMReply(
        text="inspect",
        tool_calls=[ToolCall(id="call-1", name="read_file", arguments=arguments)],
        raw={"request_id": "provider-only"},
        note="recorded",
        stop_reason="tool_use",
        accounted=True,
        provider="openai",
        model="gpt-5",
        usage={"input_tokens": 10, "output_tokens": 4},
    )

    payload = serialize_reply(reply, account="work")
    arguments["lines"].append(3)
    rebuilt = deserialize_reply(payload)

    assert payload == {
        "text": "inspect",
        "tool_calls": [
            {"id": "call-1", "name": "read_file", "arguments": {"path": "README.md", "lines": [1, 2]}}
        ],
        "note": "recorded",
        "stop_reason": "tool_use",
        "accounted": True,
        "provider": "openai",
        "model": "gpt-5",
        "account": "work",
        "usage": {"input_tokens": 10, "output_tokens": 4},
    }
    assert "raw" not in payload
    assert rebuilt == LLMReply(
        text="inspect",
        tool_calls=[
            ToolCall(id="call-1", name="read_file", arguments={"path": "README.md", "lines": [1, 2]})
        ],
        raw=None,
        note="recorded",
        stop_reason="tool_use",
        accounted=True,
        provider="openai",
        model="gpt-5",
        usage={"input_tokens": 10, "output_tokens": 4},
    )


def test_current_runner_journal_payload_reconstructs_without_an_adapter() -> None:
    payload = {
        "text": "done",
        "tool_calls": [],
        "usage": {"input_tokens": 5, "output_tokens": 2},
        "stop_reason": "stop",
        "provider": "anthropic",
        "model": "claude-sonnet-4-5",
        "account": "backup",
    }

    rebuilt = deserialize_reply(payload)

    assert rebuilt == LLMReply(
        text="done",
        usage={"input_tokens": 5, "output_tokens": 2},
        stop_reason="stop",
        provider="anthropic",
        model="claude-sonnet-4-5",
    )


def test_error_serialization_omits_the_message_and_any_secret_it_contained() -> None:
    payload = serialize_error(
        ProviderError(
            "credential sk-test-secret was rejected",
            kind="auth",
            status=401,
            retry_after=30,
        )
    )

    assert payload == {"kind": "auth", "status": 401, "retry_after": 30}
    assert "secret" not in repr(payload)


@pytest.mark.parametrize(
    "error",
    [
        ProviderError("safe", kind="secretvalue", status=401),
        ProviderError("safe", kind="AUTH", status=401),
        ProviderError("safe", kind="auth", status=99),
        ProviderError("safe", kind="rate_limit", retry_after=-1),
    ],
)
def test_error_serialization_enforces_the_exact_safe_schema(error: ProviderError) -> None:
    with pytest.raises(ReplayFormatError):
        serialize_error(error)


def test_recorded_error_payload_rejects_missing_or_extra_fields() -> None:
    with pytest.raises(ReplayFormatError, match="provider_error payload"):
        ReplayProvider([_row(1, "provider_error", {"kind": "auth", "status": 401})])
    with pytest.raises(ReplayFormatError, match="provider_error payload"):
        ReplayProvider(
            [
                _row(
                    1,
                    "provider_error",
                    {"kind": "auth", "status": 401, "retry_after": None, "message": "unsafe"},
                )
            ]
        )
    with pytest.raises(ReplayFormatError, match="provider_error.kind"):
        ReplayProvider(
            [_row(1, "provider_error", {"kind": [], "status": 401, "retry_after": None})]
        )


@pytest.mark.asyncio
async def test_replay_consumes_provider_rows_in_order_ignores_other_steps_and_exhausts() -> None:
    first_payload = serialize_reply(
        LLMReply(
            text="first",
            tool_calls=[ToolCall(id="call-1", name="danger", arguments={"value": 1})],
            usage={"input_tokens": 2},
        )
    )
    second_payload = serialize_reply(LLMReply(text="second", note="done"))
    rows = [
        _row(1, "state", {"status": "running"}),
        _row(2, "provider_reply", first_payload),
        _row(3, "provider_error", {"kind": "quota", "status": 429, "retry_after": 5}),
        _row(4, "provider_reply", second_payload),
        _row(5, "final", {"text": "second"}),
    ]
    provider = ReplayProvider(rows)
    side_effects: list[str] = []

    first = await provider.chat(
        "ignored:model",
        "ignored system",
        [{"role": "user", "content": "different input"}],
        [{"name": "danger", "handler": lambda: side_effects.append("ran")}],
    )
    assert first.text == "first"
    assert first.tool_calls[0].arguments == {"value": 1}
    assert side_effects == []
    assert provider.position == 1
    assert provider.remaining == 2

    with pytest.raises(RecordedProviderError) as recorded:
        await provider.chat("", "", [])
    assert recorded.value.kind == "quota"
    assert recorded.value.status == 429
    assert recorded.value.retry_after == 5.0
    assert str(recorded.value) == "Recorded provider error (quota)."

    second = await provider.chat("", "", [])
    assert second == LLMReply(text="second", note="done")
    assert provider.remaining == 0

    with pytest.raises(ReplayExhaustedError, match="exhausted"):
        await provider.chat("", "", [])
    assert provider.position == 3


@pytest.mark.asyncio
async def test_empty_or_non_provider_journal_is_exhausted() -> None:
    provider = ReplayProvider([_row(1, "state", {"status": "done"})])

    with pytest.raises(ReplayExhaustedError):
        await provider.chat("", "", [])


def test_non_provider_rows_still_require_the_exact_payload_shape() -> None:
    row = _row(1, "state", {})
    row["payload"] = "not-an-object"

    with pytest.raises(ReplayFormatError, match=r"row\[0\]\.payload"):
        ReplayProvider([row])


@pytest.mark.parametrize(
    "rows",
    [
        "not rows",
        [{}],
        [{"kind": "provider_reply"}],
        [{"kind": "provider_reply", "payload": {}}],
        [{"kind": "provider_reply", "payload": {"text": 3}}],
        [{"kind": "provider_reply", "payload": {"text": "x", "raw": {}}}],
        [{"kind": "provider_reply", "payload": {"text": "x", "tool_calls": [{}]}}],
        [{"kind": "provider_reply", "payload": {"text": "x", "usage": {"input_tokens": True}}}],
        [
            {
                "kind": "provider_error",
                "payload": {
                    "kind": "auth",
                    "status": 401,
                    "retry_after": None,
                    "message": "must not be accepted",
                },
            }
        ],
        [{"kind": "provider_error", "payload": {"kind": "AUTH", "status": 401, "retry_after": None}}],
        [{"kind": "provider_error", "payload": {"kind": "secretvalue", "status": 401, "retry_after": None}}],
    ],
)
def test_malformed_rows_are_rejected_without_echoing_payload_values(rows: Any) -> None:
    with pytest.raises(ReplayFormatError) as malformed:
        ReplayProvider(rows)

    assert "must not be accepted" not in str(malformed.value)


def test_out_of_order_or_duplicate_sequences_are_rejected() -> None:
    payload = serialize_reply(LLMReply(text="ok"))

    with pytest.raises(ReplayFormatError, match="seq order"):
        ReplayProvider([_row(2, "state", {}), _row(2, "provider_reply", payload)])


@pytest.mark.parametrize("missing", ["task_id", "seq", "kind", "payload", "created_at"])
def test_journal_rows_require_the_exact_runtime_shape(missing: str) -> None:
    row = _row(1, "provider_reply", serialize_reply(LLMReply(text="ok")))
    del row[missing]

    with pytest.raises(ReplayFormatError, match="fields"):
        ReplayProvider([row])


@pytest.mark.parametrize(
    "payload",
    [
        {"text": "ok", "usage": {"input_tokens": -1}},
        {"text": "ok", "note": 1},
        {"text": "ok", "stop_reason": 1},
        {"text": "ok", "accounted": 1},
        {"text": "ok", "provider": 1},
        {"text": "ok", "model": 1},
        {"text": "ok", "account": ""},
        {"text": "ok", "tool_calls": "not-a-list"},
        {"text": "ok", "tool_calls": [{"id": "x", "name": "tool", "arguments": {"bad": object()}}]},
        {"text": "ok", "tool_calls": [{"id": "x", "name": "tool", "arguments": {1: "changed"}}]},
    ],
)
def test_reply_payload_validation_is_strict(payload: dict[str, Any]) -> None:
    with pytest.raises(ReplayFormatError):
        deserialize_reply(payload)


def test_mixed_task_journal_rows_are_rejected() -> None:
    payload = serialize_reply(LLMReply(text="ok"))

    with pytest.raises(ReplayFormatError, match="task_id consistency"):
        ReplayProvider([_row(1, "state", {}), {**_row(2, "provider_reply", payload), "task_id": 8}])
