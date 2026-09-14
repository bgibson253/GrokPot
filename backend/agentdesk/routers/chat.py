"""Chat / voice endpoints and message history."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from .. import db, store
from ..channels import chat as chat_channel
from ..runtime import concierge
from ..schemas import ChatIn

router = APIRouter(prefix="/api", tags=["chat"])


@router.get('/chat/latest-user-prompt')
async def latest_user_prompt(agent_id: int | None = None, project_id: int | None = None):
    return await db.run_db(store.latest_user_prompt, agent_id, project_id)


@router.post("/chat")
async def post_chat(payload: ChatIn) -> dict[str, Any]:
    images = [image.model_dump() for image in payload.images]
    try:
        return await chat_channel.send(payload.text, payload.channel, images=images)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/chat/vision")
async def chat_vision(channel: str = "chat") -> dict[str, Any]:
    """Whether camera frames sent on ``channel`` reach a model that can see them.

    Voice turns run on the Administrator, every other channel on the Concierge; the
    composer asks before it turns the camera on so a text-only model is explained
    rather than failing at Send.
    """
    agent = await concierge.get_concierge()
    if channel == "voice":
        administrator = await db.run_db(store.get_agent_by_kind, "administrator")
        if administrator is not None:
            agent = administrator
    return concierge.vision_status(agent)


@router.get("/chat/history")
async def get_history(limit: int = 100) -> list[dict[str, Any]]:
    return await chat_channel.history(limit)


@router.get("/messages")
async def get_messages(
    project_id: int | None = None,
    agent_id: int | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    return await db.run_db(store.list_messages, project_id, agent_id, max(1, min(limit, 1000)))
