"""Concierge behaviour: the single point of contact for the user."""

from __future__ import annotations

from typing import Any

from .. import db, store
from ..events import bus
from ..providers import registry
from ..providers.base import ProviderError, image_part
from . import agent_runner
from .prompts import CONCIERGE_SYSTEM

__all__ = [
    "CONCIERGE_SYSTEM",
    "CameraUnsupported",
    "camera_note",
    "get_concierge",
    "handle_user_message",
    "vision_status",
]

REPLY_TIMEOUT = 600.0

#: Text a camera turn carries when the user typed nothing: the model still needs a
#: question, and the transcript needs a line to show.
DEFAULT_CAMERA_PROMPT = "Look at what I am showing the camera and respond to it."


class CameraUnsupported(ValueError):
    """Frames were sent but the agent answering this turn cannot view images."""


def camera_note(count: int) -> str:
    """The transcript marker for a turn that carried camera frames.

    Mirrored verbatim by the chat composer's optimistic row (``ChatPanel``), so the
    server copy of the message replaces it instead of showing up twice.
    """
    if count <= 0:
        return ""
    return f"📷 {count} camera frame{'s' if count != 1 else ''} attached"


def _model_label(agent: dict[str, Any]) -> str:
    try:
        return registry.resolved_label(agent.get("model"), agent)
    except ProviderError:
        return str(agent.get("model") or "default")


def vision_status(agent: dict[str, Any]) -> dict[str, Any]:
    """Whether ``agent``'s model can look at camera frames, and why not if it cannot."""
    label = _model_label(agent)
    name = str(agent.get("name") or agent.get("kind") or "agent")
    if registry.is_vision(agent.get("model"), agent):
        return {"available": True, "agent": name, "model": label, "reason": ""}
    return {
        "available": False,
        "agent": name,
        "model": label,
        "reason": (
            f"{name}'s model ({label}) cannot view images. In Settings → Models pick a "
            f"vision-capable model for {name} — Claude, GPT-4o/GPT-5, Gemini, a vision "
            "Ollama model, or a local model downloaded with its vision projector — then "
            "turn the camera on again."
        ),
    }


def _frame_parts(images: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    for image in images or []:
        data = str(image.get("data") or "").strip()
        if not data:
            continue
        parts.append(image_part(str(image.get("media_type") or "image/jpeg"), data))
    return parts


async def get_concierge() -> dict[str, Any]:
    agent = await db.run_db(store.get_agent_by_kind, "concierge")
    if agent is None:
        agents = await db.run_db(store.ensure_core_agents)
        agent = agents["concierge"]
    return agent


async def handle_user_message(
    text: str, channel: str = "chat", images: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Persist the user's message, run the Concierge, return its reply.

    Camera ``images`` (``{media_type, data}``) are handed to the model with the first
    user turn only; the stored message and task carry a short note instead of pixels.
    """
    concierge = await get_concierge()
    frames = _frame_parts(images)
    prompt = text or (DEFAULT_CAMERA_PROMPT if frames else "")

    administrator: dict[str, Any] | None = None
    if channel == "voice":
        administrator = await db.run_db(store.get_agent_by_kind, "administrator")
        if administrator is None:
            raise ValueError("The Administrator is unavailable.")
    if frames:
        # Refuse before anything is stored: a silently dropped frame would read to the
        # user as "the Concierge looked and saw nothing".
        status = vision_status(administrator or concierge)
        if not status["available"]:
            raise CameraUnsupported(status["reason"])

    stored_text = f"{prompt}\n\n{camera_note(len(frames))}".strip() if frames else prompt
    user_message = await db.run_db(
        store.add_message,
        content=stored_text,
        role="user",
        channel=channel,
        to_agent_id=concierge["id"],
    )
    bus.publish("message", message=user_message)

    extra: dict[str, Any] = {"images": frames} if frames else {}
    if administrator is not None:
        # Voice is an explicit instruction to relay. Avoid a second model turn
        # before the Administrator can start, and keep waiting for the real
        # result instead of losing it at the relay's five-minute timeout.
        task, reply = await agent_runner.run_task_now(
            administrator["id"], "Voice request from the user", stored_text,
            timeout=None, sender_agent_id=concierge["id"], **extra,
        )
    else:
        task, reply = await agent_runner.run_task_now(
            concierge["id"],
            f"{channel.capitalize()} message from the user",
            stored_text,
            timeout=REPLY_TIMEOUT,
            **extra,
        )

    assistant_message = await db.run_db(
        store.add_message,
        content=reply,
        role="assistant",
        channel=channel,
        from_agent_id=concierge["id"],
    )
    bus.publish("message", message=assistant_message)

    return {
        "reply": reply,
        "message_id": assistant_message["id"],
        "user_message_id": user_message["id"],
        "task_id": task["id"],
    }
