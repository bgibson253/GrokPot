"""iMessage channel (macOS only) — reads chat.db, sends through Messages.app."""

from __future__ import annotations

import asyncio
import logging
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

from .. import config
from .base import Channel

log = logging.getLogger("agentdesk.channels.imessage")

CHAT_DB = Path.home() / "Library" / "Messages" / "chat.db"
POLL_SECONDS = 3
NOT_MACOS = "iMessage is only available on macOS"

_QUERY = """
SELECT message.ROWID,
       COALESCE(handle.id, ''),
       COALESCE(message.text, ''),
       COALESCE(message.attributedBody, x'')
FROM message
LEFT JOIN handle ON message.handle_id = handle.ROWID
WHERE message.is_from_me = 0 AND message.ROWID > ?
ORDER BY message.ROWID
LIMIT 50
"""


class IMessageChannel(Channel):
    id = "imessage"
    label = "iMessage"

    def __init__(self) -> None:
        super().__init__()
        self._last_rowid: int | None = None
        if not self.is_macos():
            self.status = "error"
            self.last_error = NOT_MACOS

    # -- configuration ----------------------------------------------------- #

    @staticmethod
    def is_macos() -> bool:
        return sys.platform == "darwin"

    def configured(self) -> bool:
        return bool(config.get_settings().imessage_enabled)

    def setup(self) -> dict[str, Any]:
        return {
            "needs": ["imessage_enabled", "imessage_allowed_handles"],
            "steps": [
                "macOS only — this channel cannot run on Windows or Linux.",
                "Sign in to Messages.app with the Apple ID that receives your iMessages and send one message by hand so the account is live.",
                "Grant Full Disk Access to whatever runs GrokPot (System Settings → Privacy & Security → Full Disk Access → add GrokPot, or Terminal/iTerm if you start it from a shell), then restart that app. Without this, reading ~/Library/Messages/chat.db is denied.",
                "Allow automation: the first outgoing message pops up 'GrokPot wants to control Messages' — click OK (System Settings → Privacy & Security → Automation lists it afterwards).",
                "Tick 'iMessage enabled' here and add the phone numbers or Apple IDs allowed to write, e.g. +15551234567 — leave empty to accept anyone who texts you.",
                "Press Start. GrokPot polls chat.db every 3 seconds for new incoming messages and replies through Messages.app.",
                "Prefix a text with @Researcher to talk to one agent, send /concierge to go back, /status for a summary.",
            ],
            "docs_url": "https://support.apple.com/guide/mac-help/change-privacy-security-settings-mchl211c911f/mac",
        }

    def default_target(self) -> str | None:
        allowed = config.get_settings().imessage_allowed_handles
        return str(allowed[0]) if allowed else None

    def _allowed(self, handle: str) -> bool:
        allowed = {
            _digits(x) for x in config.get_settings().imessage_allowed_handles if str(x).strip()
        }
        return not allowed or _digits(handle) in allowed

    # -- lifecycle --------------------------------------------------------- #

    async def start(self) -> None:
        if not self.is_macos():
            self.set_status("error", NOT_MACOS)
            return
        if not CHAT_DB.exists():
            self.set_status(
                "error",
                f"Cannot read {CHAT_DB} — grant Full Disk Access to the app running GrokPot.",
            )
            return
        self._last_rowid = await asyncio.to_thread(self._max_rowid)
        self._spawn(self.poll_forever(POLL_SECONDS, self._tick), name="channel-imessage")
        self.set_status("running")

    async def _tick(self) -> None:
        from .manager import manager

        rows = await asyncio.to_thread(self._read_new)
        if self.status != "running":
            self.set_status("running")
        for rowid, handle, text in rows:
            self._last_rowid = max(self._last_rowid or 0, rowid)
            if not text.strip() or not handle:
                continue
            if not self._allowed(handle):
                log.info("imessage: ignoring message from %s (not allowed)", handle)
                continue
            await manager.handle_inbound(
                self.id, sender_id=handle, sender_name=handle, text=text, thread_key=handle
            )

    def _connect(self) -> Any:
        return closing(sqlite3.connect(f"file:{CHAT_DB}?mode=ro", uri=True, timeout=5))

    def _max_rowid(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COALESCE(MAX(ROWID), 0) FROM message").fetchone()
        return int(row[0] if row else 0)

    def _read_new(self) -> list[tuple[int, str, str]]:
        last = self._last_rowid if self._last_rowid is not None else self._max_rowid()
        with self._connect() as conn:
            rows = conn.execute(_QUERY, (last,)).fetchall()
        out: list[tuple[int, str, str]] = []
        for rowid, handle, text, attributed in rows:
            out.append((int(rowid), str(handle), text or _from_attributed_body(attributed)))
        return out

    async def send(self, to: str, text: str) -> None:
        if not self.is_macos():
            raise RuntimeError(NOT_MACOS)
        await asyncio.to_thread(self._osascript, to, text)

    def _osascript(self, to: str, text: str) -> None:
        binary = shutil.which("osascript")
        if not binary:
            raise RuntimeError("osascript is not available.")
        script = (
            f"tell application \"Messages\" to send {_applescript_string(text)} "
            f"to buddy {_applescript_string(to)} "
            "of (service 1 whose service type = iMessage)"
        )
        proc = subprocess.run(  # noqa: S603 - fixed binary, quoted arguments
            [binary, "-e", script], capture_output=True, text=True, timeout=30
        )
        if proc.returncode != 0:
            raise RuntimeError(
                (proc.stderr or "osascript failed").strip()
                + " — check Privacy & Security → Automation allows controlling Messages."
            )


def _applescript_string(value: str) -> str:
    escaped = (value or "").replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _digits(value: Any) -> str:
    text = str(value or "").strip().lower()
    stripped = "".join(ch for ch in text if ch.isdigit())
    return stripped or text


def _from_attributed_body(blob: Any) -> str:
    """Newer macOS stores the text in a binary NSAttributedString — pull the readable run out."""
    if not blob:
        return ""
    try:
        raw = bytes(blob).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - defensive
        return ""
    marker = "NSString"
    index = raw.find(marker)
    if index < 0:
        return ""
    tail = raw[index + len(marker) :]
    printable = "".join(ch for ch in tail if ch.isprintable() or ch in "\n\t")
    return printable.lstrip("+ \x01\x02\x03\x04\x05\x06").strip()
