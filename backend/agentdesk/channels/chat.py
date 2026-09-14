"""Chat / voice channel: user text in, Concierge reply out."""

from __future__ import annotations

from typing import Any

from .. import db, store
from ..runtime import concierge

#: Every channel the user can reach the agents on (``internal`` is agent-to-agent and
#: ``import`` a transcript brought over from another tool — neither shows in the chat).
USER_CHANNELS = (
    "chat",
    "voice",
    "sms",
    "telegram",
    "discord",
    "slack",
    "whatsapp",
    "email",
    "imessage",
    "twilio_sms",
)


async def send(
    text: str, channel: str = "chat", images: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Run one user turn through the Concierge and return ``{reply, message_id, ...}``.

    ``images`` are ``{media_type, data}`` camera frames (base64); they travel with the
    text to the model and are not persisted.
    """
    cleaned = (text or "").strip()
    if not cleaned and not images:
        raise ValueError("Message text is empty.")
    if channel not in USER_CHANNELS:
        raise ValueError(f"Unknown channel '{channel}'.")
    return await concierge.handle_user_message(cleaned, channel, images=images)


async def history(limit: int = 100) -> list[dict[str, Any]]:
    """The Concierge conversation as shown in the chat panel."""
    agent = await concierge.get_concierge()
    messages = await db.run_db(store.list_messages, None, agent["id"], limit)
    return [m for m in messages if m["channel"] in USER_CHANNELS]
