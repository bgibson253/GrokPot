"""OpenAI provider (chat.completions with tools)."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from types import SimpleNamespace

from .. import config
from ..runtime import text_stream
from .errors import from_exception
from . import effort
from .base import (
    REQUEST_TIMEOUT,
    LLMProvider,
    LLMReply,
    ProviderError,
    ToolCall,
    ensure_can_see,
    flatten_text,
    has_image,
    parts_of,
)


class OpenAIProvider(LLMProvider):
    name = "openai"

    def __init__(
        self,
        api_key_getter: Callable[[], str] | None = None,
        base_url_getter: Callable[[], str] | None = None,
        org_id_getter: Callable[[], str] | None = None,
    ) -> None:
        """v3.3 §24: the getters are how one instance is bound to one account.

        Defaults read the legacy ``openai_api_key`` field, so the no-argument
        constructor is still the ``default`` account. ``org_id`` becomes the
        ``OpenAI-Organization`` header (OpenAI ignores it when empty).
        """
        self._api_key_getter = api_key_getter or (lambda: config.get_settings().openai_api_key or "")
        self._base_url_getter = base_url_getter or (lambda: "")
        self._org_id_getter = org_id_getter or (lambda: "")

    def api_key(self) -> str:
        return self._api_key_getter() or ""

    def base_url(self) -> str:
        return (self._base_url_getter() or "").rstrip("/")

    def org_id(self) -> str:
        return self._org_id_getter() or ""

    def configured(self) -> bool:
        return bool(self.api_key())

    def _client(self) -> Any:
        key = self.api_key()
        if not key:
            raise ProviderError("No OpenAI API key configured (Settings → OpenAI).")
        client = make_client(api_key=key, base_url=self.base_url() or None)
        organisation = self.org_id()
        if organisation:
            client = client.with_options(default_headers={"OpenAI-Organization": organisation})
        return client

    async def chat(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMReply:
        ensure_can_see(self.name, model, messages)
        return await complete(self._client(), model, system, messages, tools)


def make_client(api_key: str, base_url: str | None = None) -> Any:
    try:
        from openai import AsyncOpenAI
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise ProviderError("The `openai` package is not installed.") from exc
    kwargs: dict[str, Any] = {"api_key": api_key, "timeout": REQUEST_TIMEOUT, "max_retries": 0}
    if base_url:
        kwargs["base_url"] = base_url
    return AsyncOpenAI(**kwargs)


def to_openai_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool.get("description", ""),
                "parameters": tool.get("parameters") or {"type": "object", "properties": {}},
            },
        }
        for tool in tools
    ]


def to_openai_messages(system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for message in messages:
        role = message.get("role")
        content = message.get("content") or ""
        if role == "tool":
            out.append(
                {
                    "role": "tool",
                    "tool_call_id": message.get("tool_call_id") or "",
                    "content": flatten_text(content),
                }
            )
            continue
        if role == "assistant":
            entry: dict[str, Any] = {"role": "assistant", "content": flatten_text(content) or None}
            calls = message.get("tool_calls") or []
            if calls:
                entry["tool_calls"] = [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": json.dumps(call.get("arguments") or {}),
                        },
                    }
                    for call in calls
                ]
            out.append(entry)
            continue
        out.append({"role": "user", "content": _user_content(content)})
    return out


def _user_content(content: Any) -> Any:
    """A plain string, or OpenAI content parts when the turn carries an image (§10).

    Text-only turns stay plain strings: some OpenAI-compatible servers (and older
    local models) reject a parts array outright.
    """
    if not has_image(content):
        return flatten_text(content)
    parts: list[dict[str, Any]] = []
    for part in parts_of(content):
        if part.get("type") == "image":
            media_type = str(part.get("media_type") or "image/png")
            parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{media_type};base64,{part.get('data') or ''}"},
                }
            )
        else:
            parts.append({"type": "text", "text": str(part.get("text") or "")})
    return parts


async def complete(
    client: Any,
    model: str,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    retry_without_tools: bool = False,
) -> LLMReply:
    """Shared completion path for OpenAI and Ollama's OpenAI-compatible endpoint."""
    payload: dict[str, Any] = {"model": model, "messages": to_openai_messages(system, messages)}
    payload["max_completion_tokens"] = config.get_settings().max_output_tokens
    if tools:
        payload["tools"] = to_openai_tools(tools)
    # v5.1: the agent's effort → `reasoning_effort` (reasoning models only; anything
    # else answers 400 about the parameter and the call is retried without it).
    level = effort.for_openai(effort.current())
    if level:
        payload["reasoning_effort"] = level
    note = ""
    try:
        response = await _request(client, payload)
    except Exception as exc:
        # Two things a model may refuse, each retried once without: the effort dial
        # (non-reasoning models) and the tools (some local endpoints).
        if level and getattr(exc, "status_code", None) in {None, 400, 422} and "reasoning" in str(exc).lower():
            payload.pop("reasoning_effort", None)
            note = "model has no reasoning_effort; retried without it"
        elif tools and retry_without_tools and getattr(exc, "status_code", None) in {None, 400, 422} and "tool" in str(exc).lower():
            payload.pop("tools", None)
            note = "model rejected tools; retried without them"
        else:
            raise from_exception(exc) from exc
        try:
            response = await _request(client, payload)
        except Exception as exc2:
            if "tools" in payload and retry_without_tools and getattr(exc2, "status_code", None) in {None, 400, 422} and "tool" in str(exc2).lower():
                payload.pop("tools", None)
                note += "; model rejected tools; retried without them"
                try:
                    response = await _request(client, payload)
                except Exception as exc3:
                    raise from_exception(exc3) from exc3
            else:
                raise from_exception(exc2) from exc2

    choice = response.choices[0].message
    calls: list[ToolCall] = []
    for call in getattr(choice, "tool_calls", None) or []:
        try:
            arguments = json.loads(call.function.arguments or "{}")
        except json.JSONDecodeError as exc:
            if getattr(response.choices[0], "finish_reason", "") == "length":
                continue
            raise ProviderError("Provider returned invalid tool arguments", kind="bad_request") from exc
        calls.append(
            ToolCall(
                id=call.id,
                name=call.function.name,
                arguments=arguments if isinstance(arguments, dict) else {},
            )
        )
    return LLMReply(
        text=(choice.content or "").strip(),
        tool_calls=calls,
        raw=response,
        note=note,
        stop_reason=str(getattr(response.choices[0], "finish_reason", "") or ""),
        usage=usage_from_openai(response),
    )


async def _request(client: Any, payload: dict[str, Any]) -> Any:
    receive = text_stream.callback()
    if receive is None:
        return await client.chat.completions.create(**payload)
    try:
        stream = await client.chat.completions.create(**payload, stream=True, stream_options={"include_usage": True})
    except Exception as exc:
        # Some compatible endpoints stream but do not accept OpenAI's usage option.
        if getattr(exc, "status_code", None) not in {400, 422} or "stream_options" not in str(exc):
            raise
        stream = await client.chat.completions.create(**payload, stream=True)
    pieces: list[str] = []
    calls: dict[int, Any] = {}
    usage = None
    finish = None
    try:
        async for chunk in stream:
            usage = getattr(chunk, "usage", None) or usage
            for choice in chunk.choices:
                if choice.index != 0:
                    continue
                finish = choice.finish_reason or finish
                delta = choice.delta
                if delta.content:
                    pieces.append(delta.content)
                    receive(delta.content)
                for part in delta.tool_calls or []:
                    call = calls.setdefault(part.index, SimpleNamespace(id="", function=SimpleNamespace(name="", arguments="")))
                    if part.id:
                        call.id = part.id
                    if part.function is not None:
                        call.function.name += part.function.name or ""
                        call.function.arguments += part.function.arguments or ""
    finally:
        await stream.close()
    if finish is None:
        raise ProviderError("Provider stream ended before completion", kind="network")
    message = SimpleNamespace(content="".join(pieces), tool_calls=[calls[i] for i in sorted(calls)])
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish)], usage=usage)


def usage_from_openai(response: Any) -> dict[str, int]:
    """``usage`` block of an OpenAI-compatible response, in neutral form."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return {}
    out: dict[str, int] = {}
    for neutral, candidates in (
        ("input_tokens", ("prompt_tokens", "input_tokens")),
        ("output_tokens", ("completion_tokens", "output_tokens")),
    ):
        for name in candidates:
            value = getattr(usage, name, None)
            if isinstance(value, (int, float)):
                out[neutral] = int(value)
                break
    details = getattr(usage, "prompt_tokens_details", None)
    cached = getattr(details, "cached_tokens", None) if details is not None else None
    if isinstance(cached, (int, float)) and cached:
        out["cached_tokens"] = int(cached)
    return out
