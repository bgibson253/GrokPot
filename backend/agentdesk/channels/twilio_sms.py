"""Twilio SMS channel: inbound webhook (TwiML) and outbound REST messages."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Sequence
from typing import Any
from xml.sax.saxutils import escape

from .. import config
from . import chat

log = logging.getLogger("agentdesk.twilio")

SMS_CHUNK = 1500


class SmsRejected(Exception):
    """Raised for a request that must be answered with 403."""


def normalise(number: str) -> str:
    return re.sub(r"\D", "", number or "")


EMPTY_ALLOW_LIST = (
    "No allowed numbers are configured — add your own number to twilio_allowed_numbers "
    "in Settings before exposing this webhook."
)


def is_allowed(number: str) -> bool:
    """Only numbers on the allow-list may drive the agents.

    An empty list rejects everything: this webhook is reachable by anyone who can
    reach the tunnel, and ``From`` is attacker-controlled, so "empty means allow all"
    handed control of the agents to the whole internet.
    """
    allowed = config.get_settings().twilio_allowed_numbers
    if not allowed:
        log.warning("rejecting inbound Twilio message: twilio_allowed_numbers is empty.")
        return False
    target = normalise(number)
    return any(normalise(entry) == target for entry in allowed)


def signature_required() -> bool:
    """Whether this request must carry a valid ``X-Twilio-Signature``.

    True as soon as an auth token is configured — a missing header is a rejection, not
    a free pass (checking ``signature`` here let anyone skip validation by omitting it).
    """
    return bool(config.get_settings().twilio_auth_token)


def validate_signature(url: str | Sequence[str], params: dict[str, Any], signature: str) -> bool:
    """Validate against any of the candidate URLs (see :func:`external_url`)."""
    token = config.get_settings().twilio_auth_token
    if not token:
        return True
    try:
        from twilio.request_validator import RequestValidator
    except ImportError:  # pragma: no cover - dependency is declared
        log.warning("twilio package missing — cannot validate the webhook signature.")
        return False
    validator = RequestValidator(token)
    candidates = [url] if isinstance(url, str) else list(url)
    return any(candidate and validator.validate(candidate, params, signature) for candidate in candidates)


def split_message(text: str, limit: int = SMS_CHUNK) -> list[str]:
    body = (text or "").strip() or "(no reply)"
    return [body[i : i + limit] for i in range(0, len(body), limit)]


def twiml(reply: str) -> str:
    parts = "".join(f"<Message>{escape(chunk)}</Message>" for chunk in split_message(reply))
    return f'<?xml version="1.0" encoding="UTF-8"?><Response>{parts}</Response>'


async def handle_inbound(
    from_number: str,
    body: str,
    url: str | Sequence[str] = "",
    signature: str | None = None,
    params: dict[str, Any] | None = None,
    channel_id: str = "twilio_sms",
) -> str:
    """Validate, route through the channel manager, and return the TwiML response body."""
    if signature_required():
        if not signature:
            raise SmsRejected("Missing X-Twilio-Signature header.")
        if not validate_signature(url, params or {}, signature):
            raise SmsRejected("Invalid Twilio signature.")
    if not config.get_settings().twilio_allowed_numbers:
        raise SmsRejected(EMPTY_ALLOW_LIST)
    if not is_allowed(from_number):
        raise SmsRejected(f"Number {from_number} is not in twilio_allowed_numbers.")

    text = (body or "").strip()
    if not text:
        return twiml("I did not get any text — could you send that again?")

    from .manager import manager

    sender = strip_prefix(from_number)
    if manager.get(channel_id) is None:
        # Manager not populated (e.g. a bare unit test) — fall back to the Concierge.
        outcome = await chat.send(text, "sms")
        return twiml(outcome["reply"])
    reply = await manager.handle_inbound(
        channel_id,
        sender_id=sender,
        sender_name=sender,
        text=text,
        thread_key=sender,
        send_reply=False,  # the reply travels back as TwiML
    )
    return twiml(reply)


def strip_prefix(number: str) -> str:
    """``whatsapp:+1555…`` → ``+1555…``."""
    value = (number or "").strip()
    return value.split(":", 1)[1] if ":" in value else value


async def send_message(to: str, body: str, from_number: str = "") -> dict[str, Any]:
    """Outbound message via the Twilio REST API (SMS or WhatsApp)."""
    settings = config.get_settings()
    sender = from_number or settings.twilio_from_number
    if not (settings.twilio_account_sid and settings.twilio_auth_token and sender):
        raise ValueError("Twilio is not configured (account SID, auth token and from number are required).")

    def send() -> Any:
        from twilio.rest import Client

        client = Client(settings.twilio_account_sid, settings.twilio_auth_token)
        return client.messages.create(to=to, from_=sender, body=body)

    message = await asyncio.to_thread(send)
    return {"sid": getattr(message, "sid", None), "to": to, "status": getattr(message, "status", None)}


async def send_sms(to: str, body: str) -> dict[str, Any]:
    """Outbound proactive SMS via the Twilio REST API."""
    return await send_message(to, body)
