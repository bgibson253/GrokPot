"""Slack channel — Socket Mode, so no public URL is needed."""

from __future__ import annotations

import logging
import re
from typing import Any

from .. import config
from .base import Channel

log = logging.getLogger("agentdesk.channels.slack")


class SlackChannel(Channel):
    id = "slack"
    label = "Slack"

    def __init__(self) -> None:
        super().__init__()
        self._app: Any = None
        self._handler: Any = None

    # -- configuration ----------------------------------------------------- #

    def configured(self) -> bool:
        settings = config.get_settings()
        return bool(settings.slack_bot_token and settings.slack_app_token)

    def setup(self) -> dict[str, Any]:
        return {
            "needs": ["slack_bot_token", "slack_app_token", "slack_allowed_user_ids"],
            "steps": [
                "Go to api.slack.com/apps and click Create New App → From scratch, then pick your workspace.",
                "Open Socket Mode and turn it ON. Slack asks for an app-level token name — create one with the connections:write scope and copy the xapp-… token.",
                "Open OAuth & Permissions and add the bot token scopes chat:write, im:history and app_mentions:read.",
                "Open Event Subscriptions, enable events, and subscribe the bot to message.im and app_mention.",
                "Click Install to Workspace and copy the Bot User OAuth Token (xoxb-…).",
                "Paste xoxb-… into Slack bot token and xapp-… into Slack app token here, then save and press Start.",
                "DM the app or @mention it in a channel. Replies come back in a thread. Commands: /agent <name>, /concierge, /status (send them as plain text).",
            ],
            "docs_url": "https://tools.slack.dev/bolt-python/concepts/socket-mode/",
        }

    def default_target(self) -> str | None:
        allowed = config.get_settings().slack_allowed_user_ids
        return str(allowed[0]) if allowed else None

    def pair(self, sender_id: str) -> None:
        self.auto_pair("slack_allowed_user_ids", sender_id)

    def _allowed(self, user_id: Any) -> bool:
        allowed = {str(x).strip() for x in config.get_settings().slack_allowed_user_ids if str(x).strip()}
        return not allowed or str(user_id) in allowed

    # -- lifecycle --------------------------------------------------------- #

    async def start(self) -> None:
        from slack_bolt.adapter.socket_mode.aiohttp import AsyncSocketModeHandler
        from slack_bolt.async_app import AsyncApp

        settings = config.get_settings()
        app = AsyncApp(token=settings.slack_bot_token)

        @app.event("message")
        async def _on_message(event: dict[str, Any], say: Any) -> None:  # pragma: no cover - network
            await self._on_event(event)

        @app.event("app_mention")
        async def _on_mention(event: dict[str, Any], say: Any) -> None:  # pragma: no cover - network
            await self._on_event(event)

        handler = AsyncSocketModeHandler(app, settings.slack_app_token)
        await handler.connect_async()
        self._app = app
        self._handler = handler
        self.set_status("running")

    async def stop(self) -> None:
        handler, self._handler = self._handler, None
        self._app = None
        if handler is not None:
            try:
                await handler.close_async()
            except Exception as exc:  # noqa: BLE001 - shutdown is best effort
                log.warning("slack shutdown: %s", exc)
        self.set_status("stopped")

    async def send(self, to: str, text: str) -> None:
        channel, _, thread_ts = str(to).partition(":")
        app = self._app
        if app is None:
            from slack_sdk.web.async_client import AsyncWebClient

            client = AsyncWebClient(token=config.get_settings().slack_bot_token)
        else:
            client = app.client
        kwargs: dict[str, Any] = {"channel": channel, "text": text}
        if thread_ts:
            kwargs["thread_ts"] = thread_ts
        await client.chat_postMessage(**kwargs)

    # -- inbound ----------------------------------------------------------- #

    async def _on_event(self, event: dict[str, Any]) -> None:
        from .manager import manager

        if event.get("bot_id") or event.get("subtype") in ("bot_message", "message_changed"):
            return
        text = str(event.get("text") or "").strip()
        user = str(event.get("user") or "")
        channel = str(event.get("channel") or "")
        if not text or not user or not channel:
            return
        if not self._allowed(user):
            log.info("slack: ignoring message from %s (not allowed)", user)
            return
        self.pair(user)
        text = _strip_mentions(text)
        if event.get("channel_type") == "im":
            thread_key = channel
        else:
            thread_key = f"{channel}:{event.get('thread_ts') or event.get('ts') or ''}"
        await manager.handle_inbound(
            self.id, sender_id=user, sender_name=f"<@{user}>", text=text, thread_key=thread_key
        )


def _strip_mentions(text: str) -> str:
    """Drop the leading ``<@U123>`` the mention event carries."""
    return re.sub(r"^\s*(<@[^>]+>\s*)+", "", text).strip()
