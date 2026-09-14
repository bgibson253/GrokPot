"""Reasoning effort (v5.1): one per-agent dial, mapped to each provider's own knob.

An agent's ``effort`` is one of ``""`` (leave the model at its default), ``low``,
``medium``, ``high``, ``xhigh`` or ``max``. Providers read it from the call context
(:func:`current`) — the same place the ``chatgpt``/``claude`` providers find the
workspace — so the ``chat()`` signature shared by every provider stays unchanged.
"""

from __future__ import annotations

from ..runtime import agent_context

LEVELS: tuple[str, ...] = ("", "auto", "low", "medium", "high", "xhigh", "max")


def normalize(value: str | None) -> str:
    level = str(value or "").strip().lower()
    return level if level in LEVELS else ""


def current() -> str:
    """The effort of the agent whose turn this is ("" outside an agent call)."""
    level = normalize(agent_context.get_call().get("effort"))
    return "low" if level == "auto" else level


def for_anthropic(level: str) -> str | None:
    """``output_config.effort`` for the Messages API: low | medium | high | max."""
    level = normalize(level)
    return {"low": "low", "medium": "medium", "high": "high", "xhigh": "max", "max": "max"}.get(level)


def for_openai(level: str) -> str | None:
    """``reasoning_effort`` for the Chat Completions API: low | medium | high | xhigh."""
    level = normalize(level)
    return {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "xhigh"}.get(level)


def for_claude_code(level: str) -> str | None:
    """``CLAUDE_CODE_EFFORT_LEVEL``: low | medium | high | xhigh (``max`` is CLI-only)."""
    level = normalize(level)
    return {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "xhigh"}.get(level)


def for_codex(level: str) -> str:
    """Codex's ``supportedReasoningEfforts``; ``codexserver`` drops what a model lacks."""
    level = normalize(level)
    return {"xhigh": "xhigh", "max": "xhigh"}.get(level, level)
