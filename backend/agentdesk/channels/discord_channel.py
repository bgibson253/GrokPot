"""Discord channel — gateway connection (bot), DMs and allow-listed channels."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .. import config
from .base import Channel

log = logging.getLogger("agentdesk.channels.discord")


class DiscordChannel(Channel):
    id = "discord"
    label = "Discord"

    def __init__(self) -> None:
        super().__init__()
        self._client: Any = None

    # -- configuration ----------------------------------------------------- #

    def configured(self) -> bool:
        return bool(config.get_settings().discord_bot_token)

    def setup(self) -> dict[str, Any]:
        return {
            "needs": ["discord_bot_token", "discord_allowed_user_ids", "discord_channel_ids"],
            "steps": [
                "Go to the Discord developer portal (discord.com/developers/applications) and click New Application.",
                "Open the Bot tab, click Add Bot, then Reset Token and copy the token.",
                "Still on the Bot tab, scroll to Privileged Gateway Intents and switch ON Message Content Intent (without it the bot receives empty messages).",
                "Paste the token into Discord bot token here and save.",
                "Open OAuth2 → URL Generator, tick the 'bot' scope plus Send Messages and Read Message History, copy the generated URL and open it to invite the bot to your server.",
                "Leave 'Discord channel ids' empty to listen to DMs only, or add channel ids (right-click a channel → Copy Channel ID with Developer Mode on) to listen there too.",
                "Press Start, then DM the bot. Commands: !agent <name>, !concierge, !status.",
            ],
            "docs_url": "https://discordpy.readthedocs.io/en/stable/discord.html",
        }

    def default_target(self) -> str | None:
        settings = config.get_settings()
        if settings.discord_channel_ids:
            return str(settings.discord_channel_ids[0])
        return None

    def pair(self, sender_id: str) -> None:
        self.auto_pair("discord_allowed_user_ids", sender_id)

    def _allowed_user(self, user_id: Any) -> bool:
        allowed = {str(x).strip() for x in config.get_settings().discord_allowed_user_ids if str(x).strip()}
        return not allowed or str(user_id) in allowed

    # -- lifecycle --------------------------------------------------------- #

    async def start(self) -> None:
        import discord

        intents = discord.Intents.default()
        intents.message_content = True
        intents.dm_messages = True
        client = discord.Client(intents=intents)

        @client.event
        async def on_ready() -> None:  # pragma: no cover - network dependent
            self.set_status("running")
            log.info("discord connected as %s", client.user)

        @client.event
        async def on_message(message: Any) -> None:  # pragma: no cover - network dependent
            await self._on_message(discord, client, message)

        self._client = client
        self._spawn(self._run(client), name="channel-discord")
        self.set_status("starting")

    async def _run(self, client: Any) -> None:
        token = config.get_settings().discord_bot_token
        try:
            await client.start(token)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced as channel state
            log.warning("discord gateway stopped: %s", exc)
            self.set_status("error", str(exc))

    async def stop(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                await client.close()
            except Exception as exc:  # noqa: BLE001
                log.warning("discord close: %s", exc)
        await self._cancel_task()
        self.set_status("stopped")

    async def send(self, to: str, text: str) -> None:
        client = self._client
        if client is None:
            raise RuntimeError("Discord is not connected — start the channel first.")
        channel = client.get_channel(int(to))
        if channel is None:
            channel = await client.fetch_channel(int(to))
        await channel.send(text)

    # -- inbound ----------------------------------------------------------- #

    async def _on_message(self, discord: Any, client: Any, message: Any) -> None:
        from .manager import manager

        if message.author.bot or message.author.id == getattr(client.user, "id", None):
            return
        text = (message.content or "").strip()
        if not text:
            return
        is_dm = isinstance(message.channel, discord.DMChannel)
        allowed_channels = {str(x).strip() for x in config.get_settings().discord_channel_ids if str(x).strip()}
        if not is_dm and str(message.channel.id) not in allowed_channels:
            return
        if not self._allowed_user(message.author.id):
            log.info("discord: ignoring message from %s (not allowed)", message.author.id)
            return
        self.pair(str(message.author.id))
        await manager.handle_inbound(
            self.id,
            sender_id=str(message.author.id),
            sender_name=getattr(message.author, "display_name", "") or str(message.author),
            text=text,
            thread_key=str(message.channel.id),
        )
