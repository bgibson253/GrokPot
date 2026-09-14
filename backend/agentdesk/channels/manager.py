"""The channel registry: lifecycle, inbound routing, bindings and outbound sends."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from .. import config, db, store
from ..events import bus
from ..runtime import concierge
from .base import Channel

log = logging.getLogger("agentdesk.channels")

GREETING = (
    "Hi — I'm your GrokPot Concierge. Tell me what you want done and I'll get the right "
    "agents on it. Commands: /agent <name> to talk to one agent directly, /concierge to come "
    "back to me, /status for what everyone is doing."
)

#: ``/agent Name``, ``!agent Name``, ``[agent: Name]`` or ``@Name <text>``.
_AGENT_CMD = re.compile(r"^[/!]agent\s+(?P<name>.+)$", re.IGNORECASE)
_AGENT_TAG = re.compile(r"\[agent:\s*(?P<name>[^\]]+)\]", re.IGNORECASE)
_AGENT_AT = re.compile(r"^@(?P<name>[A-Za-z][\w-]*)\s+(?P<rest>.+)$", re.DOTALL)
_CONCIERGE_CMD = re.compile(r"^[/!]concierge\b", re.IGNORECASE)
_STATUS_CMD = re.compile(r"^[/!]status\b", re.IGNORECASE)
_START_CMD = re.compile(r"^[/!]start\b", re.IGNORECASE)
_DECISION = re.compile(r"^(?P<verb>approve|approved|deny|denied|reject)\s*#?(?P<id>\d+)\s*(?P<note>.*)$", re.IGNORECASE | re.DOTALL)

TEST_MESSAGE = "GrokPot test message"

#: Seconds a channel may take to connect before it is reported as an error.
START_TIMEOUT = 30.0

#: Channels where a bare ``@Name ...`` prefix means "bind to that agent".
AT_FORM_CHANNELS = frozenset({"twilio_sms", "whatsapp", "imessage", "email"})


class ChannelManager:
    """Holds one instance per channel and routes messages in and out."""

    def __init__(self) -> None:
        self._channels: dict[str, Channel] = {}

    # -- registry ---------------------------------------------------------- #

    def register(self, channel: Channel) -> Channel:
        self._channels[channel.id] = channel
        return channel

    def unregister(self, channel_id: str) -> None:
        self._channels.pop(channel_id, None)

    def get(self, channel_id: str) -> Channel | None:
        return self._channels.get(channel_id)

    def all(self) -> list[Channel]:
        return list(self._channels.values())

    @property
    def ids(self) -> list[str]:
        return list(self._channels)

    def build_defaults(self) -> None:
        """Register the built-in adapters (idempotent)."""
        from .discord_channel import DiscordChannel
        from .email_channel import EmailChannel
        from .imessage_channel import IMessageChannel
        from .slack_channel import SlackChannel
        from .telegram_channel import TelegramChannel
        from .twilio_channel import TwilioSmsChannel, WhatsAppChannel

        for factory in (
            TelegramChannel,
            DiscordChannel,
            SlackChannel,
            WhatsAppChannel,
            EmailChannel,
            IMessageChannel,
            TwilioSmsChannel,
        ):
            if factory.id not in self._channels:
                self.register(factory())

    # -- lifecycle --------------------------------------------------------- #

    async def start_all(self) -> None:
        self.build_defaults()
        for channel in self.all():
            try:
                wanted = channel.configured() and channel.enabled()
            except Exception as exc:  # noqa: BLE001 - one bad channel must not stop startup
                log.warning("channel %s could not be inspected: %s", channel.id, exc)
                continue
            if wanted:
                await self.start(channel.id)

    async def stop_all(self) -> None:
        for channel in self.all():
            try:
                await channel.stop()
            except Exception as exc:  # noqa: BLE001 - shutdown must not raise
                log.warning("stopping channel %s failed: %s", channel.id, exc)

    async def start(self, channel_id: str) -> dict[str, Any]:
        channel = self._require(channel_id)
        if not channel.configured():
            channel.set_status("error", "This channel is not configured yet.")
            return channel.payload()
        channel.set_status("starting")
        try:
            # Bounded: a gateway or IMAP connect that never answers would otherwise
            # hang app startup, and the app would never report itself ready.
            await asyncio.wait_for(channel.start(), timeout=START_TIMEOUT)
        except (asyncio.TimeoutError, TimeoutError):
            log.warning("channel %s did not start within %ss", channel_id, int(START_TIMEOUT))
            channel.set_status("error", f"Did not start within {int(START_TIMEOUT)}s.")
        except Exception as exc:  # noqa: BLE001 - surfaced as channel state
            log.warning("channel %s failed to start: %s", channel_id, exc)
            channel.set_status("error", str(exc))
        return channel.payload()

    async def stop(self, channel_id: str) -> dict[str, Any]:
        channel = self._require(channel_id)
        try:
            await channel.stop()
        except Exception as exc:  # noqa: BLE001
            channel.set_status("error", str(exc))
        return channel.payload()

    async def test(self, channel_id: str) -> dict[str, Any]:
        """Send ``GrokPot test message`` to the owner / first paired thread."""
        channel = self._require(channel_id)
        if not channel.configured():
            return {"ok": False, "error": "This channel is not configured yet."}
        target = await self.target_for(channel)
        if not target:
            return {"ok": False, "error": "No recipient yet — message the bot once so it knows you."}
        try:
            await channel.deliver(target, TEST_MESSAGE)
        except Exception as exc:  # noqa: BLE001 - network dependent
            channel.set_status("error", str(exc))
            return {"ok": False, "error": str(exc), "to": target}
        return {"ok": True, "to": target}

    def _require(self, channel_id: str) -> Channel:
        channel = self.get(channel_id)
        if channel is None:
            raise KeyError(channel_id)
        return channel

    # -- listing ----------------------------------------------------------- #

    async def list_channels(self) -> list[dict[str, Any]]:
        bindings = await db.run_db(store.list_bindings)
        agents = await db.run_db(store.list_agents)
        names = {a["id"]: a["name"] for a in agents}
        out: list[dict[str, Any]] = []
        for channel in self.all():
            bound = [
                {
                    "id": b["id"],
                    "agent_id": b["agent_id"],
                    "name": names.get(b["agent_id"], ""),
                    "thread_key": b["thread_key"],
                }
                for b in bindings
                if b["channel_id"] == channel.id
            ]
            out.append({**channel.payload(), "bound_agents": bound})
        return out

    async def target_for(self, channel: Channel) -> str | None:
        bindings = await db.run_db(store.list_bindings, None, channel.id)
        if bindings:
            return str(bindings[0]["thread_key"])
        return channel.default_target()

    # -- inbound ----------------------------------------------------------- #

    async def handle_inbound(
        self,
        channel_id: str,
        sender_id: str,
        sender_name: str = "",
        text: str = "",
        thread_key: str | None = None,
        send_reply: bool = True,
    ) -> str:
        """Route one inbound message and return the reply that was (or would be) sent."""
        channel = self.get(channel_id)
        key = str(thread_key or sender_id or "")
        channel_key = channel.channel_key if channel else channel_id
        who = sender_name or sender_id or "the user"
        body = (text or "").strip()

        if channel is not None:
            try:
                channel.pair(str(sender_id))
            except Exception as exc:  # noqa: BLE001 - pairing is best effort
                log.warning("%s pairing failed: %s", channel_id, exc)

        if not body:
            return await self._respond(
                channel, key, "I did not get any text — could you send that again?", channel_key, send_reply
            )

        decision = _DECISION.match(body)
        if decision:
            reply = await self._decide(decision, channel_key)
            return await self._respond(channel, key, reply, channel_key, send_reply)

        if _START_CMD.match(body):
            return await self._respond(channel, key, GREETING, channel_key, send_reply)

        if _STATUS_CMD.match(body):
            return await self._respond(channel, key, await status_summary(), channel_key, send_reply)

        if _CONCIERGE_CMD.match(body):
            removed = await db.run_db(store.delete_binding, None, channel_id, key)
            reply = (
                "Back to the Concierge." if removed else "You were already talking to the Concierge."
            )
            await self._publish_state()
            return await self._respond(channel, key, reply, channel_key, send_reply)

        name, body = _extract_agent_command(body, channel_id)
        if name is not None:
            reply = await self._bind(channel_id, key, name)
            if not body:
                return await self._respond(channel, key, reply, channel_key, send_reply)
            await self._respond(channel, key, reply, channel_key, send_reply)

        binding = await db.run_db(store.get_binding, channel_id, key)
        agent = await db.run_db(store.get_agent, binding["agent_id"]) if binding else None
        if agent is None or agent.get("kind") == "concierge":
            # The Concierge persists both the inbound and the outbound message itself.
            outcome = await concierge.handle_user_message(body, channel_key)
            reply = str(outcome.get("reply") or "")
            if channel is not None and send_reply:
                await self._deliver(channel, key, reply)
            return reply

        return await self._run_bound_agent(channel, agent, who, body, key, channel_key, send_reply)

    async def _run_bound_agent(
        self,
        channel: Channel | None,
        agent: dict[str, Any],
        who: str,
        body: str,
        key: str,
        channel_key: str,
        send_reply: bool,
    ) -> str:
        from ..runtime import agent_runner

        # v3 §4: a paused agent would leave the sender waiting for a reply that cannot
        # come — say so instead of queueing work nobody will start.
        if agent.get("paused"):
            return await self._respond(
                channel,
                key,
                f"{agent['name']} is paused. Resume it in GrokPot, or send /concierge "
                "to talk to the Concierge instead.",
                channel_key,
                send_reply,
            )

        await db.run_db(
            store.add_message,
            content=body,
            role="user",
            channel=channel_key,
            project_id=agent.get("project_id"),
            to_agent_id=agent["id"],
        )
        _, reply = await agent_runner.run_task_now(
            agent["id"],
            f"Reply to {who} via {channel_key}: {_short(body)}",
            f"{who} sent you this over {channel_key}:\n\n{body}\n\n"
            "Answer them directly. Your reply is sent straight back to them.",
            agent.get("project_id"),
            timeout=concierge.REPLY_TIMEOUT,
        )
        return await self._respond(channel, key, reply, channel_key, send_reply, from_agent_id=agent["id"])

    async def _bind(self, channel_id: str, thread_key: str, name: str) -> str:
        agent = await db.run_db(store.find_agent_by_name, name)
        if agent is None:
            return f"I could not find an agent called '{name}'. Try /status to see the list."
        if agent.get("kind") == "concierge":
            await db.run_db(store.delete_binding, None, channel_id, thread_key)
            await self._publish_state()
            return "Back to the Concierge."
        await db.run_db(store.upsert_binding, channel_id, thread_key, agent["id"])
        await self._publish_state()
        return f"You are now talking to {agent['name']}. Send /concierge to go back."

    async def _decide(self, match: re.Match[str], channel_key: str) -> str:
        from ..runtime import approvals

        approval_id = int(match.group("id"))
        verb = match.group("verb").lower()
        status = "approved" if verb.startswith("approve") else "denied"
        approval = await approvals.decide(
            approval_id, status, decided_via=channel_key, note=(match.group("note") or "").strip()
        )
        if approval is None:
            return f"Approval {approval_id} does not exist."
        if approval["status"] != status:
            return f"Approval {approval_id} was already {approval['status']}."
        verb_text = "Approved" if status == "approved" else "Denied"
        return f"{verb_text} #{approval_id} ({approval['tool']})."

    # -- outbound ---------------------------------------------------------- #

    async def _respond(
        self,
        channel: Channel | None,
        thread_key: str,
        text: str,
        channel_key: str,
        send_reply: bool,
        from_agent_id: int | None = None,
    ) -> str:
        message = await db.run_db(
            store.add_message,
            content=text,
            role="assistant",
            channel=channel_key,
            from_agent_id=from_agent_id,
        )
        bus.publish("message", message=message)
        if channel is not None and send_reply:
            await self._deliver(channel, thread_key, text)
        return text

    async def _deliver(self, channel: Channel, thread_key: str, text: str) -> None:
        try:
            await channel.deliver(thread_key, text)
        except Exception as exc:  # noqa: BLE001 - a send failure must not kill the turn
            log.warning("channel %s send failed: %s", channel.id, exc)
            channel.set_status("error", str(exc))

    async def send_to_user(
        self, text: str, channel: str | None = None, agent: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Proactive message to the user over ``channel`` or the preferred channel."""
        body = (text or "").strip()
        if not body:
            raise ValueError("message_user needs some text.")
        key = (channel or config.get_settings().preferred_channel or "chat").strip() or "chat"
        agent_id = int(agent["id"]) if agent else None

        if key in ("chat", "voice"):
            message = await db.run_db(
                store.add_message,
                content=body,
                role="assistant",
                channel="chat" if key == "chat" else key,
                project_id=(agent or {}).get("project_id"),
                from_agent_id=agent_id,
            )
            bus.publish("message", message=message)
            return {"ok": True, "channel": key, "to": "chat", "message_id": message["id"]}

        target = self.get(key)
        if target is None:
            raise ValueError(f"Unknown channel '{key}'.")
        if not target.configured():
            raise ValueError(f"Channel '{key}' is not configured.")
        thread_key = None
        if agent_id is not None:
            bindings = await db.run_db(store.list_bindings, agent_id, key)
            thread_key = str(bindings[0]["thread_key"]) if bindings else None
        thread_key = thread_key or await self.target_for(target)
        if not thread_key:
            raise ValueError(f"No recipient known for '{key}' yet.")
        await target.deliver(thread_key, body)
        message = await db.run_db(
            store.add_message,
            content=body,
            role="assistant",
            channel=target.channel_key,
            project_id=(agent or {}).get("project_id"),
            from_agent_id=agent_id,
        )
        bus.publish("message", message=message)
        return {"ok": True, "channel": key, "to": thread_key, "message_id": message["id"]}

    async def _publish_state(self) -> None:
        from ..runtime.inbox import publish_state

        await publish_state()


def _extract_agent_command(body: str, channel_id: str = "") -> tuple[str | None, str]:
    """Pull an agent name out of ``/agent X``, ``[agent: X]`` or ``@X rest``."""
    command = _AGENT_CMD.match(body)
    if command:
        rest = command.group("name").strip()
        parts = rest.split(None, 1)
        return parts[0] if len(parts) > 1 else rest, (parts[1].strip() if len(parts) > 1 else "")
    tag = _AGENT_TAG.search(body)
    if tag:
        return tag.group("name").strip(), _AGENT_TAG.sub("", body).strip()
    if channel_id in AT_FORM_CHANNELS:
        at_form = _AGENT_AT.match(body)
        if at_form:
            return at_form.group("name").strip(), at_form.group("rest").strip()
    return None, body


async def status_summary() -> str:
    """One line per agent — used by ``/status`` on every channel."""
    state = await db.run_db(store.build_state)
    lines: list[str] = []
    for agent in state["agents"]:
        detail = f" — {agent['status_detail']}" if agent["status_detail"] else ""
        badge = f" (scheduled {agent['cron_badge']})" if agent.get("cron_badge") else ""
        lines.append(f"{agent['name']}: {agent['status']}{detail}{badge}")
    pending = state.get("pending_approvals") or []
    if pending:
        lines.append("")
        lines.append("Waiting for you:")
        lines.extend(
            f"#{a['id']} {a.get('agent_name') or 'an agent'} wants {a['tool']} — reply approve {a['id']} or deny {a['id']}"
            for a in pending
        )
    return "\n".join(lines) if lines else "No agents yet."


def _short(text: str, limit: int = 60) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


manager = ChannelManager()

__all__ = ["ChannelManager", "manager", "status_summary"]
