"""Telegram channel — long polling, so no public URL is needed."""

from __future__ import annotations

import logging
from typing import Any

from .. import config
from .base import Channel

log = logging.getLogger("agentdesk.channels.telegram")


class TelegramChannel(Channel):
    id = "telegram"
    label = "Telegram"

    def __init__(self) -> None:
        super().__init__()
        self._app: Any = None

    # -- configuration ----------------------------------------------------- #

    def configured(self) -> bool:
        return bool(config.get_settings().telegram_bot_token)

    def setup(self) -> dict[str, Any]:
        return {
            "needs": ["telegram_bot_token", "telegram_allowed_user_ids"],
            "steps": [
                "Open Telegram and start a chat with @BotFather.",
                "Send /newbot, then pick a display name and a username ending in 'bot'.",
                "BotFather replies with a token like 123456789:AA… — paste it into Telegram bot token here and save.",
                "Press Start (or Enable) on this card — GrokPot starts long polling, so no public URL or tunnel is needed.",
                "Message your new bot once. If the allowed-user list is empty the first person to write is paired automatically and stored.",
                "Optional: put extra Telegram numeric user ids in the allowed list to let other people in.",
                "In the chat: /agent <name> talks to one agent, /concierge comes back, /status shows what everyone is doing.",
            ],
            "docs_url": "https://core.telegram.org/bots/tutorial",
        }

    def default_target(self) -> str | None:
        allowed = config.get_settings().telegram_allowed_user_ids
        return str(allowed[0]) if allowed else None

    def pair(self, sender_id: str) -> None:
        self.auto_pair("telegram_allowed_user_ids", sender_id)

    def _allowed(self, *candidates: Any) -> bool:
        allowed = {str(x).strip() for x in config.get_settings().telegram_allowed_user_ids if str(x).strip()}
        if not allowed:
            return True
        return any(str(c) in allowed for c in candidates if c is not None)

    # -- lifecycle --------------------------------------------------------- #

    async def start(self) -> None:
        from telegram.ext import Application, MessageHandler, filters

        token = config.get_settings().telegram_bot_token
        app = Application.builder().token(token).build()
        app.add_handler(MessageHandler(filters.TEXT, self._on_message))
        await app.initialize()
        await app.start()
        await app.updater.start_polling(drop_pending_updates=True)
        self._app = app
        self.set_status("running")

    async def stop(self) -> None:
        app, self._app = self._app, None
        if app is not None:
            try:
                if app.updater is not None:
                    await app.updater.stop()
                await app.stop()
                await app.shutdown()
            except Exception as exc:  # noqa: BLE001 - shutdown is best effort
                log.warning("telegram shutdown: %s", exc)
        self.set_status("stopped")

    async def send(self, to: str, text: str) -> None:
        bot = self._app.bot if self._app is not None else None
        if bot is None:
            from telegram import Bot

            bot = Bot(config.get_settings().telegram_bot_token)
        await bot.send_message(chat_id=int(to), text=text)

    # -- inbound ----------------------------------------------------------- #

    async def _on_message(self, update: Any, context: Any) -> None:
        from .manager import manager

        message = getattr(update, "effective_message", None)
        chat = getattr(update, "effective_chat", None)
        user = getattr(update, "effective_user", None)
        if message is None or chat is None or not (message.text or "").strip():
            return
        user_id = str(getattr(user, "id", "") or "")
        if not self._allowed(user_id, chat.id):
            log.info("telegram: ignoring message from %s (not allowed)", user_id)
            return
        self.pair(user_id or str(chat.id))
        name = " ".join(
            part for part in (getattr(user, "first_name", ""), getattr(user, "last_name", "")) if part
        ) or getattr(user, "username", "") or "the user"
        await manager.handle_inbound(
            self.id,
            sender_id=user_id or str(chat.id),
            sender_name=name,
            text=message.text,
            thread_key=str(chat.id),
        )
