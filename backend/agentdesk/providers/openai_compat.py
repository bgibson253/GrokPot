"""One generic provider for every OpenAI-compatible endpoint.

``OpenAICompatibleProvider`` is instantiated once per vendor (OpenRouter, Gemini's
OpenAI-compat surface, Groq, xAI, Mistral, DeepSeek, LM Studio) and once per
user-defined custom provider. The getters are callables so a settings change takes
effect without restarting the process.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .base import LLMProvider, LLMReply, ProviderError, ensure_can_see
from .openai_provider import complete, make_client

OPENROUTER_HEADERS = {
    "HTTP-Referer": "https://agentdesk.local",
    "X-Title": "GrokPot",
}


class OpenAICompatibleProvider(LLMProvider):
    """Chat via the OpenAI SDK pointed at an arbitrary base URL."""

    def __init__(
        self,
        name: str,
        base_url_getter: Callable[[], str],
        api_key_getter: Callable[[], str],
        extra_headers: dict[str, str] | None = None,
        *,
        label: str | None = None,
        requires_key: bool = True,
        retry_without_tools: bool = False,
    ) -> None:
        self.name = name
        self.label = label or name
        self._base_url_getter = base_url_getter
        self._api_key_getter = api_key_getter
        self.extra_headers = dict(extra_headers or {})
        self.requires_key = requires_key
        self.retry_without_tools = retry_without_tools

    # -- configuration ----------------------------------------------------- #

    def base_url(self) -> str:
        return (self._base_url_getter() or "").rstrip("/")

    def api_key(self) -> str:
        return self._api_key_getter() or ""

    def configured(self) -> bool:
        if not self.base_url():
            return False
        return bool(self.api_key()) if self.requires_key else True

    # -- chat -------------------------------------------------------------- #

    def client(self) -> Any:
        base = self.base_url()
        if not base:
            raise ProviderError(f"No base URL configured for '{self.name}'.")
        if self.requires_key and not self.api_key():
            raise ProviderError(f"No API key configured for '{self.name}' (Settings → Models).")
        client = make_client(api_key=self.api_key() or "not-needed", base_url=base)
        if self.extra_headers:
            client = client.with_options(default_headers=self.extra_headers)
        return client

    async def chat(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMReply:
        # Images become `image_url` data URLs in `to_openai_messages`; refuse early when
        # the catalog says this model cannot see (v3 §10).
        ensure_can_see(self.name, model, messages)
        return await complete(
            self.client(),
            model,
            system,
            messages,
            tools,
            retry_without_tools=self.retry_without_tools,
        )
