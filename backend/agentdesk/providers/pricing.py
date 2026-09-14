"""Token pricing: a static table plus live prices learned from discovery.

All prices are US dollars per 1,000,000 tokens. ``None`` means "unknown" — the
usage row then stores ``cost_usd = NULL`` rather than a made-up number.
"""

from __future__ import annotations

import threading

#: ``"provider:model"`` -> (input per 1M, output per 1M)
STATIC_PRICES: dict[str, tuple[float, float]] = {
    # Anthropic
    "anthropic:claude-opus-4-5": (5.0, 25.0),
    "anthropic:claude-opus-4-1": (15.0, 75.0),
    "anthropic:claude-opus-4-0": (15.0, 75.0),
    "anthropic:claude-sonnet-4-5": (3.0, 15.0),
    "anthropic:claude-sonnet-4-0": (3.0, 15.0),
    "anthropic:claude-haiku-4-5": (1.0, 5.0),
    "anthropic:claude-3-7-sonnet-latest": (3.0, 15.0),
    "anthropic:claude-3-5-haiku-latest": (0.8, 4.0),
    # OpenAI
    "openai:gpt-5": (1.25, 10.0),
    "openai:gpt-5-mini": (0.25, 2.0),
    "openai:gpt-5-nano": (0.05, 0.4),
    "openai:gpt-4.1": (2.0, 8.0),
    "openai:gpt-4.1-mini": (0.4, 1.6),
    "openai:gpt-4.1-nano": (0.1, 0.4),
    "openai:gpt-4o": (2.5, 10.0),
    "openai:gpt-4o-mini": (0.15, 0.6),
    "openai:o3": (2.0, 8.0),
    "openai:o4-mini": (1.1, 4.4),
    # Google (OpenAI-compatible surface)
    "gemini:gemini-2.5-pro": (1.25, 10.0),
    "gemini:gemini-2.5-flash": (0.3, 2.5),
    "gemini:gemini-2.5-flash-lite": (0.1, 0.4),
    "gemini:gemini-2.0-flash": (0.1, 0.4),
    # Groq
    "groq:llama-3.3-70b-versatile": (0.59, 0.79),
    "groq:llama-3.1-8b-instant": (0.05, 0.08),
    "groq:openai/gpt-oss-120b": (0.15, 0.75),
    "groq:openai/gpt-oss-20b": (0.1, 0.5),
    "groq:moonshotai/kimi-k2-instruct": (1.0, 3.0),
    "groq:qwen/qwen3-32b": (0.29, 0.59),
    # xAI
    "xai:grok-4": (3.0, 15.0),
    "xai:grok-4-fast-reasoning": (0.2, 0.5),
    "xai:grok-3": (3.0, 15.0),
    "xai:grok-3-mini": (0.3, 0.5),
    "xai:grok-code-fast-1": (0.2, 1.5),
    # Mistral
    "mistral:mistral-large-latest": (2.0, 6.0),
    "mistral:mistral-medium-latest": (0.4, 2.0),
    "mistral:mistral-small-latest": (0.1, 0.3),
    "mistral:magistral-medium-latest": (2.0, 5.0),
    "mistral:codestral-latest": (0.3, 0.9),
    "mistral:open-mistral-nemo": (0.15, 0.15),
    # DeepSeek
    "deepseek:deepseek-chat": (0.27, 1.1),
    "deepseek:deepseek-reasoner": (0.55, 2.19),
}

#: Providers with no per-token price. ``local`` is the built-in llama.cpp provider
#: (v3.8 §30); ``chatgpt`` is metered by OpenAI against the user's subscription, not by
#: the token, so its usage rows carry ``cost_usd = 0`` rather than a made-up number
#: (v5.0 §34.3).
FREE_PROVIDERS: frozenset[str] = frozenset({"ollama", "lmstudio", "local", "mock", "chatgpt", "claude"})

_lock = threading.RLock()
_live_prices: dict[str, tuple[float, float]] = {}


def learn(key: str, input_per_m: float | None, output_per_m: float | None) -> None:
    """Remember a price discovered live (OpenRouter reports per-token prices)."""
    if input_per_m is None and output_per_m is None:
        return
    with _lock:
        _live_prices[key] = (float(input_per_m or 0.0), float(output_per_m or 0.0))


def learn_many(prices: dict[str, tuple[float | None, float | None]]) -> None:
    for key, (inp, out) in prices.items():
        learn(key, inp, out)


def price_for(provider: str, model: str) -> tuple[float, float] | None:
    """Prices per 1M tokens for ``provider:model``, or ``None`` when unknown."""
    if provider in FREE_PROVIDERS:
        return (0.0, 0.0)
    key = f"{provider}:{model}"
    with _lock:
        if key in _live_prices:
            return _live_prices[key]
    if key in STATIC_PRICES:
        return STATIC_PRICES[key]
    # OpenRouter ids are "vendor/model"; a bare match on the tail is a decent guess.
    tail = model.split("/")[-1]
    for candidate in (f"{provider}:{tail}", f"openai:{tail}", f"anthropic:{tail}"):
        if candidate in STATIC_PRICES:
            return STATIC_PRICES[candidate]
    return None


def estimate_cost(provider: str, model: str, input_tokens: int, output_tokens: int) -> float | None:
    prices = price_for(provider, model)
    if prices is None:
        return None
    input_per_m, output_per_m = prices
    cost = (input_tokens / 1_000_000) * input_per_m + (output_tokens / 1_000_000) * output_per_m
    return round(cost, 6)


def known_prices() -> dict[str, tuple[float, float]]:
    with _lock:
        return {**STATIC_PRICES, **_live_prices}
