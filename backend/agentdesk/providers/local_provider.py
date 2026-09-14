"""The ``local`` provider — **Built-in (llama.cpp)** (SPEC-v3 §30.1, §31.2).

An OpenAI-compatible provider pointed at the llama-server instances that
:mod:`agentdesk.runtime.localengine` runs — one per model, each on its own port from
``local_port`` upwards. The one difference from LM Studio or a custom endpoint is that
the instance may not be running yet: every ``chat`` first asks the engine to make sure
the requested model is loaded (starting an instance, evicting an idle one when the
memory budget is full), builds the client for **that** instance's URL, and brackets the
completion with ``begin_request`` / ``end_request`` so a busy instance is never evicted
and the idle timer counts from the call. Model ids are GGUF file stems
(``Qwen2.5-7B-Instruct-Q4_K_M``), so specs look like ``local:Qwen2.5-7B-Instruct-Q4_K_M``.
Accounts make no sense here — ``registry.account_ids("local")`` is just ``default``.
"""

from __future__ import annotations

from typing import Any

from .. import config
from ..runtime import localengine
from .base import LLMReply, ProviderError, ensure_can_see
from .openai_compat import OpenAICompatibleProvider
from .openai_provider import complete, make_client

LABEL = "Built-in (llama.cpp)"


class LocalProvider(OpenAICompatibleProvider):
    """Chat with a GGUF model served by GrokPot's own llama-server pool."""

    def __init__(self) -> None:
        # The static base URL is the pool's first port (what the catalog shows); a chat
        # call goes to the URL `ensure_model` returns — the instance's own port.
        super().__init__(
            "local",
            localengine.base_url,
            lambda: "",
            None,
            label=LABEL,
            requires_key=False,
            retry_without_tools=True,
        )

    def configured(self) -> bool:
        """The engine is available **and** at least one model file is on disk."""
        try:
            return localengine.engine_available() and bool(localengine.list_models())
        except Exception:  # noqa: BLE001 - an unreadable folder is "not configured"
            return False

    async def chat(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMReply:
        # A local model only sees images when its projector is installed (§30.1).
        ensure_can_see(self.name, model, messages)
        try:
            base_url = await localengine.ensure_model(model)
        except localengine.LocalError as exc:
            raise ProviderError(str(exc)) from exc
        # CPU generation is slow: the cloud REQUEST_TIMEOUT would cut long answers off.
        timeout = float(config.get_settings().local_request_timeout or 600)
        client = make_client(api_key="not-needed", base_url=f"{base_url}/v1").with_options(timeout=timeout)
        localengine.begin_request(model)
        try:
            return await complete(client, model, system, messages, tools, retry_without_tools=True)
        finally:
            localengine.end_request(model)
            localengine.touch(model)
