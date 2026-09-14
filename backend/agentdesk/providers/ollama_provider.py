"""Ollama provider via its OpenAI-compatible ``/v1`` endpoint.

Ollama's ``/v1/chat/completions`` accepts the same ``image_url`` data-URL content parts
as OpenAI (it maps them onto the native ``images`` field internally), so vision needs no
special casing here beyond refusing models the catalog says cannot see — see
:func:`agentdesk.providers.openai_provider._user_content`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .. import config
from .base import LLMProvider, LLMReply, ensure_can_see
from .openai_provider import complete, make_client


class OllamaProvider(LLMProvider):
    name = "ollama"

    def __init__(self, base_url_getter: Callable[[], str] | None = None) -> None:
        """v3.3 §24: an account can point one instance at a second Ollama host."""
        self._base_url_getter = base_url_getter or (lambda: config.get_settings().ollama_base_url or "")

    def base_url(self) -> str:
        return (self._base_url_getter() or "").rstrip("/")

    def configured(self) -> bool:
        return bool(self.base_url())

    async def chat(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMReply:
        ensure_can_see(self.name, model, messages)
        base = self.base_url()
        client = make_client(api_key="ollama", base_url=f"{base}/v1")
        # Not every local model supports tool calling; fall back transparently.
        return await complete(client, model, system, messages, tools, retry_without_tools=True)
