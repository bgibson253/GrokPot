"""Twilio-backed channels: the existing SMS webhook and WhatsApp, as Channel objects."""

from __future__ import annotations

from typing import Any

from .. import config
from . import twilio_sms
from .base import Channel


class TwilioSmsChannel(Channel):
    """Webhook-driven, so ``start()`` only flips the light."""

    id = "twilio_sms"
    label = "SMS (Twilio)"
    message_channel = "sms"

    def configured(self) -> bool:
        settings = config.get_settings()
        return bool(
            settings.twilio_account_sid and settings.twilio_auth_token and settings.twilio_from_number
        )

    def setup(self) -> dict[str, Any]:
        return {
            "needs": [
                "twilio_account_sid",
                "twilio_auth_token",
                "twilio_from_number",
                "twilio_allowed_numbers",
            ],
            "steps": [
                "Create a Twilio account and buy (or borrow from the trial) a phone number with SMS enabled.",
                "From the Twilio console copy the Account SID and Auth Token, and paste them here with the number in E.164 form (+15551234567).",
                "Add your own mobile number to 'Allowed numbers' — only those numbers may text your agents.",
                "Expose this app on a public URL, e.g. `ngrok http 8765` or `cloudflared tunnel --url http://127.0.0.1:8765`.",
                "In the Twilio console set the number's 'A message comes in' webhook to https://<your-tunnel>/api/channels/twilio/sms (HTTP POST).",
                "Text the number. Replies come back as SMS, split into 1500-character parts.",
            ],
            "docs_url": "https://www.twilio.com/docs/messaging/guides/webhook-request",
        }

    def default_target(self) -> str | None:
        allowed = config.get_settings().twilio_allowed_numbers
        return str(allowed[0]) if allowed else None

    async def start(self) -> None:
        self.set_status("running")

    async def stop(self) -> None:
        self.set_status("stopped")

    async def send(self, to: str, text: str) -> None:
        await twilio_sms.send_message(to, text)


class WhatsAppChannel(Channel):
    """WhatsApp through Twilio's sandbox or a registered sender."""

    id = "whatsapp"
    label = "WhatsApp (Twilio)"

    def configured(self) -> bool:
        settings = config.get_settings()
        return bool(
            settings.twilio_account_sid and settings.twilio_auth_token and settings.twilio_whatsapp_from
        )

    def setup(self) -> dict[str, Any]:
        return {
            "needs": [
                "twilio_account_sid",
                "twilio_auth_token",
                "twilio_whatsapp_from",
                "twilio_allowed_numbers",
            ],
            "steps": [
                "In the Twilio console open Messaging → Try it out → Send a WhatsApp message.",
                "Twilio shows a sandbox number and a join code — send `join <code>` from WhatsApp to that number to opt in.",
                "Copy the sandbox number into 'WhatsApp from' here in the form whatsapp:+14155238886, together with your Account SID and Auth Token.",
                "Add your own WhatsApp number to 'Allowed numbers' (E.164, e.g. +15551234567).",
                "Expose this app publicly (`ngrok http 8765`) and set the sandbox's 'When a message comes in' webhook to https://<your-tunnel>/api/channels/twilio/whatsapp (HTTP POST).",
                "Message the sandbox number from WhatsApp. The sandbox session expires after 72 hours of silence — send the join code again to renew it.",
            ],
            "docs_url": "https://www.twilio.com/docs/whatsapp/sandbox",
        }

    def default_target(self) -> str | None:
        allowed = config.get_settings().twilio_allowed_numbers
        return str(allowed[0]) if allowed else None

    async def start(self) -> None:
        self.set_status("running")

    async def stop(self) -> None:
        self.set_status("stopped")

    async def send(self, to: str, text: str) -> None:
        number = twilio_sms.strip_prefix(to)
        await twilio_sms.send_message(
            f"whatsapp:{number}", text, from_number=config.get_settings().twilio_whatsapp_from
        )
