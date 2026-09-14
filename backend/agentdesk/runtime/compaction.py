"""Context compaction (v3 §3).

A long task can push a conversation past the model's context window, and the bulk of
it is almost always old tool output nobody needs verbatim any more. :func:`compact`
keeps the first user message and the last few turns intact, replaces older tool
results with a one-line placeholder, and asks the model for a short "Progress so far"
summary of the span it removed — inserted as a single assistant message so the model
still knows what happened.

Called from :func:`agentdesk.runtime.agent_runner._run_loop` once per three
iterations at most; the estimate is deliberately cheap (``chars / 4``) because the
alternative is a tokeniser per provider.
"""

from __future__ import annotations

import logging
from typing import Any

from .. import config
from ..providers.base import LLMProvider, ProviderError

log = logging.getLogger("agentdesk.compaction")

#: Turns at the end of the conversation that are never touched.
KEEP_LAST_TURNS = 6

#: Minimum gap, in agent-loop iterations, between two compactions.
MIN_ITERATION_GAP = 3

SUMMARY_WORDS = 400

SUMMARY_REQUEST = (
    "Summarise the work so far in at most 400 words, as a 'Progress so far' note for "
    "yourself: what was asked, what you have already done and found (with file paths, "
    "numbers and names), what failed, and what is still left. Write it as plain prose "
    "for your own use — no preamble, no markdown headings."
)

SUMMARY_PREFIX = "Progress so far (compacted from earlier steps):"


def estimate_tokens(messages: list[dict[str, Any]], system: str = "") -> int:
    """Rough token count for a conversation: about four characters per token."""
    total = len(system or "")
    for message in messages or []:
        total += len(_text_of(message))
        for call in message.get("tool_calls") or []:
            total += len(str(call))
    return total // 4


def _text_of(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # vision-style content parts
        return "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    return str(content or "")


def should_compact(
    messages: list[dict[str, Any]],
    system: str = "",
    *,
    iteration: int = 0,
    last_iteration: int | None = None,
) -> bool:
    """Whether this loop is over budget and far enough from the last compaction."""
    budget = int(config.get_settings().context_budget_tokens or 0)
    if budget <= 0:
        return False
    if last_iteration is not None and iteration - last_iteration < MIN_ITERATION_GAP:
        return False
    return estimate_tokens(messages, system) > budget


def _split(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """``(head, middle, tail)``: the first user message, the compactable span, the last turns."""
    if not messages:
        return [], [], []
    head = messages[:1]
    rest = messages[1:]
    if len(rest) <= KEEP_LAST_TURNS:
        return head, [], rest
    return head, rest[:-KEEP_LAST_TURNS], rest[-KEEP_LAST_TURNS:]


def _placeholder(message: dict[str, Any]) -> dict[str, Any]:
    """A tool result reduced to one line that still says what ran and how much it said."""
    text = _text_of(message)
    name = str(message.get("name") or "tool")
    return {**message, "content": f"[compacted: {name} output, {len(text)} chars]"}


def shrink(middle: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Replace every tool result in the removed span with its placeholder."""
    return [_placeholder(m) if m.get("role") == "tool" else m for m in middle]


async def summarise(
    provider: LLMProvider,
    model: str,
    system: str,
    span: list[dict[str, Any]],
) -> str:
    """Ask the model for the ≤400-word progress note. Returns ``""`` when it cannot."""
    if not span:
        return ""
    transcript = "\n\n".join(f"{m.get('role', '?')}: {_text_of(m)[:4000]}" for m in span)
    messages = [{"role": "user", "content": f"{SUMMARY_REQUEST}\n\n--- transcript ---\n{transcript}"}]
    try:
        reply = await provider.chat(model, system or "You summarise your own work.", messages, None)
    except ProviderError as exc:
        log.warning("compaction summary failed: %s", exc)
        return ""
    except Exception as exc:  # noqa: BLE001 - compaction must never break the task
        log.warning("compaction summary failed: %s", exc)
        return ""
    words = (reply.text or "").split()
    return " ".join(words[:SUMMARY_WORDS])


async def compact(
    messages: list[dict[str, Any]],
    provider: LLMProvider,
    model: str,
    system: str = "",
    *,
    agent_id: int | None = None,
    task_id: int | None = None,
    project_id: int | None = None,
    local_only: bool = False,
) -> list[dict[str, Any]]:
    """Return a shorter conversation. Records a ``compaction`` trace when it shrinks one.

    The result is always a valid conversation: assistant messages keep their
    ``tool_calls`` and every tool result keeps its ``tool_call_id``, so a provider that
    pairs them (Anthropic, OpenAI) still sees matching pairs.
    """
    before = estimate_tokens(messages, system)
    head, middle, tail = _split(messages)
    if not middle:
        return messages

    if local_only:
        # Word limits alone do not bound long unbroken tool output (logs/base64).
        excerpts = [f"{m.get('role', '?')} {m.get('name', '')}: {_text_of(m)[:240]}" for m in middle]
        summary = " ".join(" ".join(excerpts).split()[:SUMMARY_WORDS])[:1600]
    else:
        summary = await summarise(provider, model, system, middle)
    compacted: list[dict[str, Any]] = list(head)
    if summary:
        compacted.append({"role": "assistant", "content": f"{SUMMARY_PREFIX} {summary}"})
    compacted.extend(shrink(middle))
    compacted.extend(tail)

    after = estimate_tokens(compacted, system)
    if after >= before:  # nothing gained (a short span of small results)
        return messages
    if agent_id is not None:
        from .agent_runner import trace

        await trace(
            agent_id,
            "compaction",
            f"Compacted the transcript: ~{before} → ~{after} tokens "
            f"({len(middle)} older messages summarised).",
            task_id=task_id,
            project_id=project_id,
            meta={"before_tokens": before, "after_tokens": after, "summarised": len(middle)},
        )
    log.info("compacted task %s: ~%s -> ~%s tokens", task_id, before, after)
    return compacted
