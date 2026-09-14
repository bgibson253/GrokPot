"""Anthropic provider."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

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
    parts_of,
)

MAX_TOKENS = 8192


class AnthropicProvider(LLMProvider):
    name = "anthropic"

    def __init__(
        self,
        api_key_getter: Callable[[], str] | None = None,
        base_url_getter: Callable[[], str] | None = None,
    ) -> None:
        """v3.3 §24: the getters are how one instance is bound to one account.

        Defaults read the legacy ``anthropic_api_key`` field, so the no-argument
        constructor is still the ``default`` account.
        """
        self._api_key_getter = api_key_getter or (lambda: config.get_settings().anthropic_api_key or "")
        self._base_url_getter = base_url_getter or (lambda: "")

    def api_key(self) -> str:
        return self._api_key_getter() or ""

    def base_url(self) -> str:
        return (self._base_url_getter() or "").rstrip("/")

    def configured(self) -> bool:
        return bool(self.api_key())

    def _client(self) -> Any:
        key = self.api_key()
        if not key:
            raise ProviderError("No Anthropic API key configured (Settings → Anthropic).")
        try:
            from anthropic import AsyncAnthropic
        except ImportError as exc:  # pragma: no cover - dependency is declared
            raise ProviderError("The `anthropic` package is not installed.") from exc
        kwargs: dict[str, Any] = {"api_key": key, "timeout": REQUEST_TIMEOUT, "max_retries": 0}
        if self.base_url():
            kwargs["base_url"] = self.base_url()
        return AsyncAnthropic(**kwargs)

    async def chat(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMReply:
        ensure_can_see(self.name, model, messages)
        client = self._client()
        kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": config.get_settings().max_output_tokens,
            "system": system,
            "messages": _to_anthropic(messages),
        }
        # v5.1: the agent's effort → the Messages API's `output_config.effort` (a beta;
        # a model that lacks it answers 400, and the call is retried without).
        level = effort.for_anthropic(effort.current())
        if level:
            kwargs["extra_body"] = {"output_config": {"effort": level}}
            kwargs["extra_headers"] = {"anthropic-beta": "effort-2025-11-24"}
        if tools:
            kwargs["tools"] = [
                {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "input_schema": tool.get("parameters") or {"type": "object", "properties": {}},
                }
                for tool in tools
            ]
        try:
            response = await _request(client, kwargs)
        except Exception as exc:
            if level and getattr(exc, "status_code", None) in {None, 400, 422} and _mentions_effort(exc):
                kwargs.pop("extra_body", None)
                kwargs.pop("extra_headers", None)
                try:
                    response = await _request(client, kwargs)
                except Exception as exc2:
                    raise from_exception(exc2) from exc2
            else:
                raise from_exception(exc) from exc

        text_parts: list[str] = []
        calls: list[ToolCall] = []
        for block in response.content:
            if getattr(block, "type", None) == "text":
                text_parts.append(block.text)
            elif getattr(block, "type", None) == "tool_use":
                if not isinstance(block.input, dict):
                    raise ProviderError("Provider returned invalid tool arguments", kind="bad_request")
                arguments = block.input
                calls.append(ToolCall(id=block.id, name=block.name, arguments=dict(arguments)))
        return LLMReply(
            text="\n".join(p for p in text_parts if p).strip(),
            tool_calls=calls,
            raw=response,
            stop_reason=str(getattr(response, "stop_reason", "") or ""),
            usage=_usage(response),
        )


async def _request(client: Any, kwargs: dict[str, Any]) -> Any:
    receive = text_stream.callback()
    if receive is None:
        return await client.messages.create(**kwargs)
    async with client.messages.stream(**kwargs) as stream:
        async for piece in stream.text_stream:
            receive(piece)
        return await stream.get_final_message()


def _usage(response: Any) -> dict[str, int]:
    usage = getattr(response, "usage", None)
    if usage is None:
        return {}
    out: dict[str, int] = {}
    for neutral, name in (("input_tokens", "input_tokens"), ("output_tokens", "output_tokens")):
        value = getattr(usage, name, None)
        if isinstance(value, (int, float)):
            out[neutral] = int(value)
    cached = getattr(usage, "cache_read_input_tokens", None)
    if isinstance(cached, (int, float)) and cached:
        out["cached_tokens"] = int(cached)
    return out


def _to_anthropic(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        content = message.get("content") or ""
        if role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": message.get("tool_call_id") or "",
                "content": flatten_text(content),
            }
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
            continue
        if role == "assistant":
            blocks: list[dict[str, Any]] = []
            text = flatten_text(content)
            if text:
                blocks.append({"type": "text", "text": text})
            for call in message.get("tool_calls") or []:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call["id"],
                        "name": call["name"],
                        "input": call.get("arguments") or {},
                    }
                )
            out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": "(no output)"}]})
            continue
        out.append({"role": "user", "content": _user_blocks(content)})
    return out


def _user_blocks(content: Any) -> list[dict[str, Any]]:
    """Text and image blocks for one user turn (v3 §10 — vision)."""
    blocks: list[dict[str, Any]] = []
    for part in parts_of(content):
        if part.get("type") == "image":
            blocks.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": str(part.get("media_type") or "image/png"),
                        "data": str(part.get("data") or ""),
                    },
                }
            )
        else:
            blocks.append({"type": "text", "text": str(part.get("text") or "")})
    return blocks or [{"type": "text", "text": ""}]


def _mentions_effort(exc: Exception) -> bool:
    """Whether an API error is about the effort parameter (then it is dropped, not fatal)."""
    text = str(exc).lower()
    return "effort" in text or "output_config" in text or "anthropic-beta" in text
