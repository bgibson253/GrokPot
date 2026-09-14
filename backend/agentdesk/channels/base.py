"""Channel framework: one :class:`Channel` instance per messaging account.

Adapters live next to this module. They must import their third-party package
*inside* ``start()`` (never at module import time) so a missing dependency can
never stop the app from booting — it only makes that one channel report an
error.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from typing import Any

from .. import config
from ..events import bus

log = logging.getLogger("agentdesk.channels")

#: Per-channel outbound message size limits (characters).
CHUNK_LIMITS: dict[str, int] = {
    "telegram": 4096,
    "discord": 2000,
    "slack": 4000,
    "whatsapp": 1500,
    "twilio_sms": 1500,
    "imessage": 8000,
    "email": 0,  # 0 = no limit
}

STATUSES = ("stopped", "starting", "running", "error")


def split_text(text: str, limit: int) -> list[str]:
    """Split a reply into chunks of at most ``limit`` chars, preferring line breaks."""
    body = (text or "").strip() or "(no reply)"
    if limit <= 0 or len(body) <= limit:
        return [body]
    chunks: list[str] = []
    remaining = body
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        window = remaining[:limit]
        cut = window.rfind("\n")
        if cut < limit // 2:
            cut = window.rfind(" ")
        if cut < limit // 2:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    return [chunk for chunk in chunks if chunk] or [body]


class Channel:
    """Base class: configuration, status, lifecycle and outbound send."""

    id: str = ""
    label: str = ""
    #: ``Message.channel`` value used when persisting rows (defaults to ``id``).
    message_channel: str | None = None

    def __init__(self) -> None:
        self.status: str = "stopped"
        self.last_error: str | None = None
        self._task: asyncio.Task[None] | None = None

    # -- configuration ----------------------------------------------------- #

    @property
    def limit(self) -> int:
        return CHUNK_LIMITS.get(self.id, 4000)

    @property
    def channel_key(self) -> str:
        return self.message_channel or self.id

    def settings(self) -> Any:
        return config.get_settings()

    def configured(self) -> bool:
        """True when the user has filled in everything this channel needs."""
        return False

    def enabled(self) -> bool:
        return bool(config.get_settings().channels_enabled.get(self.id, True))

    def setup(self) -> dict[str, Any]:
        """A guide the Settings UI can render: what is needed and how to get it."""
        return {"needs": [], "steps": [], "docs_url": ""}

    def default_target(self) -> str | None:
        """Where a proactive/test message goes when no thread is given."""
        return None

    def pair(self, sender_id: str) -> None:
        """Called for every inbound message — adapters use it to auto-pair a first user."""
        return None

    def auto_pair(self, field: str, sender_id: str) -> None:
        """Store ``sender_id`` in the allow-list ``field`` when that list is still empty."""
        sender = str(sender_id or "").strip()
        if not sender:
            return
        current = list(getattr(config.get_settings(), field, []) or [])
        if current:
            return
        config.update_settings({field: [sender]})
        log.info("%s paired with %s (stored in %s)", self.id, sender, field)

    # -- status ------------------------------------------------------------ #

    def set_status(self, status: str, last_error: str | None = None) -> None:
        self.status = status if status in STATUSES else "error"
        self.last_error = last_error
        bus.publish(
            "channel_status",
            channel_id=self.id,
            status=self.status,
            last_error=self.last_error,
            configured=self.configured(),
            enabled=self.enabled(),
        )

    def payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "configured": self.configured(),
            "enabled": self.enabled(),
            "status": self.status,
            "last_error": self.last_error,
            "setup": self.setup(),
        }

    # -- lifecycle --------------------------------------------------------- #

    async def start(self) -> None:
        """Begin listening. Subclasses import their package here and set status."""
        self.set_status("running")

    async def stop(self) -> None:
        await self._cancel_task()
        self.set_status("stopped")

    async def send(self, to: str, text: str) -> None:
        raise NotImplementedError(f"{self.id} cannot send messages.")

    async def deliver(self, to: str, text: str) -> None:
        """Send ``text`` to ``to``, split to this channel's size limit."""
        for chunk in split_text(text, self.limit):
            await self.send(to, chunk)

    # -- helpers for polling adapters -------------------------------------- #

    def _spawn(self, coro: Any, name: str = "") -> None:
        self._task = asyncio.create_task(coro, name=name or f"channel-{self.id}")

    async def _cancel_task(self) -> None:
        task, self._task = self._task, None
        if task is None or task.done():
            return
        task.cancel()
        with suppress(BaseException):  # draining on shutdown
            await task

    async def poll_forever(self, interval: float, tick: Any) -> None:
        """Run ``tick()`` every ``interval`` seconds until cancelled."""
        while True:
            try:
                await tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep polling after a hiccup
                log.warning("%s poll failed: %s", self.id, exc)
                self.set_status("error", str(exc))
            await asyncio.sleep(max(1.0, float(interval)))
