"""Email channel — IMAP polling for UNSEEN mail, SMTP for the reply."""

from __future__ import annotations

import asyncio
import email
import imaplib
import logging
import re
import smtplib
from contextlib import suppress
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import parseaddr
from typing import Any

from .. import config
from .base import Channel

log = logging.getLogger("agentdesk.channels.email")

MAX_BODY_CHARS = 8_000
#: Seconds before an IMAP/SMTP conversation is abandoned.
IMAP_TIMEOUT = 30
_AGENT_TAG = re.compile(r"\[agent:\s*[^\]]+\]", re.IGNORECASE)


class EmailChannel(Channel):
    id = "email"
    label = "Email"

    def __init__(self) -> None:
        super().__init__()
        #: sender address -> (Message-ID, Subject) of their last mail, for threading.
        self._threads: dict[str, tuple[str, str]] = {}

    # -- configuration ----------------------------------------------------- #

    def configured(self) -> bool:
        settings = config.get_settings()
        return bool(
            settings.email_imap_host
            and settings.email_smtp_host
            and settings.email_address
            and settings.email_password
        )

    def setup(self) -> dict[str, Any]:
        return {
            "needs": [
                "email_imap_host",
                "email_imap_port",
                "email_smtp_host",
                "email_smtp_port",
                "email_address",
                "email_password",
                "email_allowed_senders",
                "email_poll_seconds",
            ],
            "steps": [
                "Use a mailbox you are happy for agents to read — a dedicated address is safer than your main inbox.",
                "Find your provider's IMAP and SMTP hosts. Gmail: imap.gmail.com:993 and smtp.gmail.com:587. Outlook: outlook.office365.com:993 and smtp.office365.com:587. iCloud: imap.mail.me.com:993 and smtp.mail.me.com:587.",
                "Create an app-specific password (Gmail: Google Account → Security → 2-Step Verification → App passwords). Normal account passwords are rejected when 2FA is on.",
                "Fill in the address, the app password, and both host/port pairs here.",
                "Add the addresses allowed to write to your agents in 'Allowed senders' — mail from anyone else is ignored.",
                "Press Start. GrokPot checks for UNSEEN mail every 'poll seconds' (default 60), replies with Re: threading, and marks the mail as read.",
                "To reach one agent directly, put [agent: Researcher] in the subject; approvals work by replying 'approve 12' or 'deny 12'.",
            ],
            "docs_url": "https://support.google.com/accounts/answer/185833",
        }

    def default_target(self) -> str | None:
        settings = config.get_settings()
        if settings.email_allowed_senders:
            return str(settings.email_allowed_senders[0])
        return settings.email_address or None

    def _allowed(self, sender: str) -> bool:
        allowed = {
            str(x).strip().lower() for x in config.get_settings().email_allowed_senders if str(x).strip()
        }
        return not allowed or (sender or "").strip().lower() in allowed

    # -- lifecycle --------------------------------------------------------- #

    async def start(self) -> None:
        interval = max(10, int(config.get_settings().email_poll_seconds or 60))
        self._spawn(self.poll_forever(interval, self._tick), name="channel-email")
        self.set_status("running")

    async def _tick(self) -> None:
        from .manager import manager

        mails = await asyncio.to_thread(self._fetch_unseen)
        if self.status != "running":
            self.set_status("running")
        for mail in mails:
            sender = mail["from"]
            if not self._allowed(sender):
                log.info("email: ignoring mail from %s (not allowed)", sender)
                continue
            self._threads[sender] = (mail["message_id"], mail["subject"])
            text = mail["body"]
            if _AGENT_TAG.search(mail["subject"]):
                text = f"{mail['subject']}\n\n{text}"
            await manager.handle_inbound(
                self.id,
                sender_id=sender,
                sender_name=mail["name"] or sender,
                text=text,
                thread_key=sender,
            )

    def _fetch_unseen(self) -> list[dict[str, str]]:
        settings = config.get_settings()
        out: list[dict[str, str]] = []
        # Without a timeout an unreachable IMAP host blocks this worker thread — and
        # therefore the poll loop — for good.
        client = imaplib.IMAP4_SSL(
            settings.email_imap_host, int(settings.email_imap_port or 993), timeout=IMAP_TIMEOUT
        )
        try:
            client.login(settings.email_address, settings.email_password)
            client.select("INBOX")
            status, data = client.search(None, "UNSEEN")
            if status != "OK":
                return out
            for uid in (data[0] or b"").split():
                status, payload = client.fetch(uid, "(RFC822)")
                if status != "OK" or not payload or not isinstance(payload[0], tuple):
                    continue
                message = email.message_from_bytes(payload[0][1])
                name, address = parseaddr(message.get("From", ""))
                out.append(
                    {
                        "from": address,
                        "name": _decode(name),
                        "subject": _decode(message.get("Subject", "")),
                        "message_id": message.get("Message-ID", ""),
                        "body": _plain_body(message),
                    }
                )
                client.store(uid, "+FLAGS", "\\Seen")
        finally:
            with suppress(Exception):  # closing is best effort
                client.logout()
        return out

    async def send(self, to: str, text: str) -> None:
        await asyncio.to_thread(self._send_smtp, to, text)

    def _send_smtp(self, to: str, text: str) -> None:
        settings = config.get_settings()
        in_reply_to, subject = self._threads.get(to, ("", ""))
        message = EmailMessage()
        message["From"] = settings.email_address
        message["To"] = to
        message["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject or 'GrokPot'}"
        if in_reply_to:
            message["In-Reply-To"] = in_reply_to
            message["References"] = in_reply_to
        message.set_content(text)

        port = int(settings.email_smtp_port or 587)
        if port == 465:
            with smtplib.SMTP_SSL(settings.email_smtp_host, port, timeout=IMAP_TIMEOUT) as server:
                server.login(settings.email_address, settings.email_password)
                server.send_message(message)
            return
        with smtplib.SMTP(settings.email_smtp_host, port, timeout=IMAP_TIMEOUT) as server:
            server.starttls()
            server.login(settings.email_address, settings.email_password)
            server.send_message(message)


def _decode(value: str) -> str:
    try:
        return str(make_header(decode_header(value or "")))
    except Exception:  # noqa: BLE001 - malformed headers are common
        return value or ""


def _decode_part(part: Any) -> str:
    """Decoded text of one MIME part; ``""`` when it cannot be decoded.

    ``get_payload(decode=True)`` returns ``None`` for a malformed part, which used to
    raise ``AttributeError`` and put the whole channel into an error state.
    """
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return ""
    return payload.decode(part.get_content_charset() or "utf-8", "replace")


def _plain_body(message: Any) -> str:
    """The text/plain part (or the HTML stripped of tags), truncated."""
    body = ""
    if message.is_multipart():
        for part in message.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(
                part.get("Content-Disposition") or ""
            ):
                body = _decode_part(part)
                if body:
                    break
        if not body:
            for part in message.walk():
                if part.get_content_type() == "text/html":
                    html = _decode_part(part)
                    if html:
                        body = re.sub(r"<[^>]+>", " ", html)
                        break
    else:
        body = _decode_part(message) or str(message.get_payload() or "")
    body = _strip_quoted(body)
    return body[:MAX_BODY_CHARS].strip()


def _strip_quoted(body: str) -> str:
    """Drop the quoted tail so agents only see the new text."""
    lines: list[str] = []
    for line in (body or "").splitlines():
        stripped = line.strip()
        if stripped.startswith(">"):
            continue
        if re.match(r"^on .+ wrote:$", stripped, re.IGNORECASE):
            break
        if stripped in ("--", "-- "):
            break
        lines.append(line)
    return "\n".join(lines).strip()
