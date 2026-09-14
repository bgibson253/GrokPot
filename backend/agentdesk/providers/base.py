"""Neutral LLM provider interface.

Neutral message format::

    {"role": "user" | "assistant" | "tool" | "system",
     "content": str | [ContentPart],
     "tool_calls": [ToolCall-as-dict]?,   # assistant turns that called tools
     "tool_call_id": str?}                # tool result turns

``content`` is normally a plain string. For vision (v3 §10) it may instead be a list
of content parts::

    {"type": "text",  "text": "what is in this picture?"}
    {"type": "image", "media_type": "image/png", "data": "<base64>"}

Each provider translates the parts into its own shape (Anthropic image blocks,
OpenAI ``image_url`` data URLs). Only build a part list when an image is actually
present — text-only models must keep receiving plain strings.

Neutral tool schema: ``{"name": str, "description": str, "parameters": {json-schema}}``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


#: Seconds before an outbound LLM request is abandoned. The SDK defaults are ten
#: minutes, and an agent loop can make many calls back to back — one
#: hung request would otherwise block that agent's queue for hours.
REQUEST_TIMEOUT = 120.0


class ProviderError(RuntimeError):
    """Provider failure with a safe message and machine-readable recovery fields.

    Legacy callers may still pass only a message. Vendor exceptions should use
    errors.from_exception(), which never copies request bodies or credentials.
    """

    def __init__(self, message: str, *, kind: str = "unknown", status: int | None = None,
                 retry_after: float | None = None, raw: str | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.retry_after = retry_after
        #: The vendor/CLI error text as received. Never shown to the user or agent as the
        #: message; kept for the diagnostic trace metadata (``provider_error.raw``).
        self.raw = raw



@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "arguments": self.arguments}


@dataclass
class LLMReply:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    raw: Any = None
    note: str = ""
    stop_reason: str = ""
    accounted: bool = False
    provider: str = ""
    model: str = ""
    #: ``{"input_tokens": int, "output_tokens": int, "cached_tokens": int?}`` when reported.
    usage: dict[str, int] = field(default_factory=dict)


class LLMProvider:
    """Base class for all providers."""

    name: str = "base"

    def configured(self) -> bool:
        return True

    async def chat(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMReply:
        raise NotImplementedError


# --------------------------------------------------------------------------- #
# Content parts (v3 §10 — vision)
# --------------------------------------------------------------------------- #

#: Image formats every vision model in the catalog accepts.
IMAGE_MEDIA_TYPES: tuple[str, ...] = ("image/png", "image/jpeg", "image/gif", "image/webp")

CANNOT_SEE = "model cannot view images"


def image_part(media_type: str, data: str) -> dict[str, Any]:
    """A neutral image content part from a media type and base64 payload."""
    return {"type": "image", "media_type": media_type or "image/png", "data": data}


def text_part(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def is_part_list(content: Any) -> bool:
    """True when ``content`` is a neutral content-part list rather than a string."""
    return isinstance(content, list) and all(isinstance(part, dict) for part in content)


def parts_of(content: Any) -> list[dict[str, Any]]:
    """``content`` as a part list; a plain string becomes one text part."""
    if is_part_list(content):
        return [part for part in content if part.get("type") in ("text", "image")]
    return [text_part(str(content or ""))]


def has_image(content: Any) -> bool:
    return any(part.get("type") == "image" for part in parts_of(content)) if is_part_list(content) else False


def flatten_text(content: Any) -> str:
    """Just the text of a message — for the providers and callers that need a string.

    Images are dropped rather than described: every path that flattens content is one
    where an image cannot go (a tool result, an assistant turn, a token estimate).
    Use :func:`has_image` to ask whether one is present.
    """
    if not is_part_list(content):
        return str(content or "")
    chunks = [str(part.get("text") or "") for part in parts_of(content) if part.get("type") == "text"]
    return "\n".join(chunk for chunk in chunks if chunk)


def messages_have_images(messages: list[dict[str, Any]]) -> bool:
    return any(has_image(message.get("content")) for message in messages)


def ensure_can_see(provider: str, model: str, messages: list[dict[str, Any]]) -> None:
    """Raise when a caller sends images to a model the catalog says cannot see them.

    Called at the top of every provider's ``chat``: a silently dropped image reads to
    the agent as "the model looked and saw nothing", which is worse than an error.
    """
    if not messages_have_images(messages):
        return
    from . import catalog  # local import: catalog imports config and pricing

    if not catalog.is_vision_model(provider, model):
        raise ProviderError(f"{CANNOT_SEE}: {provider}:{model} is not vision-capable.")
