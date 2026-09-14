"""Messaging channels: listing, lifecycle, webhooks and per-agent bindings."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from .. import db, store
from ..channels import twilio_sms
from ..channels.manager import manager
from ..runtime.inbox import publish_state
from ..schemas import BindingCreate, TwilioSend

router = APIRouter(prefix="/api", tags=["channels"])


# --------------------------------------------------------------------------- #
# Channels
# --------------------------------------------------------------------------- #


@router.get("/channels")
async def list_channels() -> list[dict[str, Any]]:
    manager.build_defaults()
    return await manager.list_channels()


@router.post("/channels/twilio/sms")
async def twilio_webhook(request: Request) -> Response:
    return await _twilio_inbound(request, "twilio_sms")


@router.post("/channels/twilio/whatsapp")
async def twilio_whatsapp_webhook(request: Request) -> Response:
    return await _twilio_inbound(request, "whatsapp")


def external_url(request: Request) -> str:
    """The URL Twilio actually requested, as it saw it.

    The webhook is reached through a tunnel (ngrok/cloudflared), so ``request.url`` is
    the *internal* ``http://127.0.0.1:8765/…`` address while Twilio signed the public
    ``https://…`` one. Signature validation has to use the forwarded values.
    """
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    forwarded_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    scheme = forwarded_proto or request.url.scheme
    host = forwarded_host or request.headers.get("host") or request.url.netloc
    prefix = (request.headers.get("x-forwarded-prefix") or "").rstrip("/")
    query = f"?{request.url.query}" if request.url.query else ""
    return f"{scheme}://{host}{prefix}{request.url.path}{query}"


async def _twilio_inbound(request: Request, channel_id: str) -> Response:
    manager.build_defaults()
    form = await request.form()
    params = {key: str(value) for key, value in form.items()}
    signature = request.headers.get("X-Twilio-Signature")
    try:
        body = await twilio_sms.handle_inbound(
            from_number=params.get("From", ""),
            body=params.get("Body", ""),
            # Accept a signature over either the public URL or the one we were reached
            # on, so both tunnelled and direct set-ups validate.
            url=(external_url(request), str(request.url)),
            signature=signature,
            params=params,
            channel_id=channel_id,
        )
    except twilio_sms.SmsRejected as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return Response(content=body, media_type="application/xml")


@router.post("/channels/twilio/send")
async def twilio_send(payload: TwilioSend) -> dict[str, Any]:
    try:
        return await twilio_sms.send_sms(payload.to, payload.body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # pragma: no cover - network dependent
        raise HTTPException(status_code=502, detail=f"Twilio send failed: {exc}") from exc


@router.post("/channels/{channel_id}/start")
async def start_channel(channel_id: str) -> dict[str, Any]:
    return await _lifecycle(channel_id, "start")


@router.post("/channels/{channel_id}/stop")
async def stop_channel(channel_id: str) -> dict[str, Any]:
    return await _lifecycle(channel_id, "stop")


@router.post("/channels/{channel_id}/test")
async def test_channel(channel_id: str) -> dict[str, Any]:
    manager.build_defaults()
    try:
        return await manager.test(channel_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"No channel '{channel_id}'.") from exc


async def _lifecycle(channel_id: str, action: str) -> dict[str, Any]:
    manager.build_defaults()
    try:
        return await (manager.start(channel_id) if action == "start" else manager.stop(channel_id))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"No channel '{channel_id}'.") from exc


# --------------------------------------------------------------------------- #
# Per-agent bindings
# --------------------------------------------------------------------------- #


@router.get("/agents/{agent_id}/bindings")
async def list_bindings(agent_id: int) -> list[dict[str, Any]]:
    await _require_agent(agent_id)
    return await db.run_db(store.list_bindings, agent_id)


@router.post("/agents/{agent_id}/bindings")
async def create_binding(agent_id: int, payload: BindingCreate) -> dict[str, Any]:
    await _require_agent(agent_id)
    channel_id = payload.channel_id.strip()
    thread_key = payload.thread_key.strip()
    if not channel_id or not thread_key:
        raise HTTPException(status_code=400, detail="channel_id and thread_key are required.")
    manager.build_defaults()
    if manager.get(channel_id) is None and channel_id not in ("chat", "voice"):
        raise HTTPException(status_code=400, detail=f"No channel '{channel_id}'.")
    binding = await db.run_db(store.upsert_binding, channel_id, thread_key, agent_id)
    await publish_state()
    return binding


@router.delete("/bindings/{binding_id}")
async def delete_binding(binding_id: int) -> dict[str, Any]:
    binding = await db.run_db(store.delete_binding, binding_id)
    if binding is None:
        raise HTTPException(status_code=404, detail="No such binding.")
    await publish_state()
    return {"deleted": binding_id, "binding": binding}


async def _require_agent(agent_id: int) -> dict[str, Any]:
    agent = await db.run_db(store.get_agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="No such agent.")
    return agent
