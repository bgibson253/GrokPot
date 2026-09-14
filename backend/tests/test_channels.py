"""Channel manager: inbound routing, per-agent bindings and channel approvals."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from agentdesk import db, store
from agentdesk.channels.base import Channel, split_text
from agentdesk.channels.manager import manager
from agentdesk.runtime.inbox import orchestrator


class FakeChannel(Channel):
    """A channel that records what it would have sent."""

    id = "fake"
    label = "Fake"

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[tuple[str, str]] = []

    def configured(self) -> bool:
        return True

    def setup(self) -> dict[str, Any]:
        return {"needs": [], "steps": ["Nothing to do — this one is for tests."], "docs_url": ""}

    def default_target(self) -> str | None:
        return "owner"

    async def start(self) -> None:
        self.set_status("running")

    async def send(self, to: str, text: str) -> None:
        self.sent.append((to, text))


@pytest.fixture()
async def fake(data_dir: Path) -> AsyncIterator[FakeChannel]:
    channel = FakeChannel()
    manager.register(channel)
    try:
        yield channel
    finally:
        manager.unregister(channel.id)
        await orchestrator.shutdown()


@pytest.fixture()
def researcher(core_agents: dict[str, dict[str, Any]]) -> dict[str, Any]:
    project = db.with_session(store.create_project, "Fake Project", "Test the channels")
    return db.with_session(
        store.create_agent,
        name="Researcher",
        role="Research",
        system_prompt="You are Researcher. Answer briefly.",
        project_id=project["id"],
    )


# --------------------------------------------------------------------------- #


def test_split_text_respects_the_limit() -> None:
    chunks = split_text("line one\nline two\nline three", 12)
    assert chunks == ["line one", "line two", "line three"]
    assert split_text("", 10) == ["(no reply)"]
    assert split_text("x" * 25, 10) == ["x" * 10, "x" * 10, "x" * 5]


async def test_inbound_message_gets_a_concierge_reply(
    fake: FakeChannel, core_agents: dict[str, dict[str, Any]]
) -> None:
    reply = await manager.handle_inbound(
        "fake", sender_id="u1", sender_name="Ada", text="What is going on?"
    )

    assert reply
    assert fake.sent and fake.sent[0][0] == "u1"
    assert fake.sent[0][1] == reply

    messages = db.with_session(store.list_messages, None, core_agents["concierge"]["id"])
    channels = {m["channel"] for m in messages}
    assert channels == {"fake"}
    assert [m["role"] for m in messages] == ["user", "assistant"]


async def test_agent_command_binds_the_thread_and_routes_there(
    fake: FakeChannel, researcher: dict[str, Any]
) -> None:
    bind_reply = await manager.handle_inbound("fake", sender_id="u1", text="/agent Researcher")
    assert "Researcher" in bind_reply

    binding = db.with_session(store.get_binding, "fake", "u1")
    assert binding is not None and binding["agent_id"] == researcher["id"]

    await manager.handle_inbound("fake", sender_id="u1", sender_name="Ada", text="Summarise the plan")

    tasks = db.with_session(store.list_tasks, researcher["id"])
    assert tasks, "the bound agent should have been given a task"
    assert "Ada" in tasks[0]["title"] and "fake" in tasks[0]["title"]

    messages = db.with_session(store.list_messages, None, researcher["id"])
    assert any(m["role"] == "user" and m["channel"] == "fake" for m in messages)

    back = await manager.handle_inbound("fake", sender_id="u1", text="/concierge")
    assert "Concierge" in back
    assert db.with_session(store.get_binding, "fake", "u1") is None


async def test_status_command_lists_the_agents(fake: FakeChannel, researcher: dict[str, Any]) -> None:
    reply = await manager.handle_inbound("fake", sender_id="u1", text="/status")
    assert "Researcher" in reply and "Concierge" in reply


async def test_approve_reply_decides_a_pending_approval(
    fake: FakeChannel, researcher: dict[str, Any]
) -> None:
    approval = db.with_session(
        store.create_approval,
        agent_id=researcher["id"],
        tool="run_shell",
        arguments={"command": "echo hi"},
        reason="run_shell can change files or run commands on your machine.",
    )

    reply = await manager.handle_inbound("fake", sender_id="u1", text=f"approve {approval['id']}")
    assert f"#{approval['id']}" in reply and "Approved" in reply

    stored = db.with_session(store.get_approval, approval["id"])
    assert stored is not None
    assert stored["status"] == "approved"
    assert stored["decided_via"] == "fake"

    again = await manager.handle_inbound("fake", sender_id="u1", text=f"deny {approval['id']}")
    assert "already approved" in again


async def test_deny_reply_decides_a_pending_approval(
    fake: FakeChannel, researcher: dict[str, Any]
) -> None:
    approval = db.with_session(
        store.create_approval, agent_id=researcher["id"], tool="run_shell", arguments={"command": "rm -rf /"}
    )
    reply = await manager.handle_inbound(
        "fake", sender_id="u1", text=f"deny {approval['id']} too dangerous"
    )
    assert "Denied" in reply

    stored = db.with_session(store.get_approval, approval["id"])
    assert stored is not None and stored["status"] == "denied"
    assert stored["note"] == "too dangerous"


async def test_send_to_user_uses_the_named_channel(fake: FakeChannel, researcher: dict[str, Any]) -> None:
    outcome = await manager.send_to_user("Found it.", channel="fake", agent=researcher)
    assert outcome["ok"] and outcome["to"] == "owner"
    assert fake.sent[-1] == ("owner", "Found it.")

    in_app = await manager.send_to_user("Also in the app.", channel="chat", agent=researcher)
    assert in_app["channel"] == "chat"
    messages = db.with_session(store.list_messages, None, researcher["id"])
    assert any(m["content"] == "Also in the app." and m["channel"] == "chat" for m in messages)


async def test_message_user_tool_sends_over_a_channel(
    fake: FakeChannel, researcher: dict[str, Any]
) -> None:
    from agentdesk import config
    from agentdesk.runtime import tools

    config.update_settings({"approval_mode": "off"})
    ctx = tools.ToolContext(agent=researcher)
    assert "message_user" in {t["name"] for t in tools.tools_for(researcher)}

    result = await tools.execute(ctx, "message_user", {"text": "Heads up", "channel": "fake"})
    assert "fake" in result
    assert fake.sent[-1] == ("owner", "Heads up")

    assert "[error]" in await tools.execute(ctx, "message_user", {"text": "hi", "channel": "nope"})


def _twilio_signature(token: str, url: str, params: dict[str, str]) -> str:
    from twilio.request_validator import RequestValidator

    return RequestValidator(token).compute_signature(url, params)


def test_whatsapp_webhook_routes_through_the_manager(client: Any) -> None:
    client.put(
        "/api/settings",
        json={
            "twilio_account_sid": "AC-test",
            "twilio_auth_token": "token",
            "twilio_whatsapp_from": "whatsapp:+14155238886",
        },
    )
    form = {"From": "whatsapp:+15551234567", "Body": "Any news?"}
    url = "http://127.0.0.1/api/channels/twilio/whatsapp"

    # A configured auth token means a signature is mandatory: leaving the header off
    # must not skip validation.
    unsigned = client.post("/api/channels/twilio/whatsapp", data=form)
    assert unsigned.status_code == 403
    assert "signature" in unsigned.json()["detail"].lower()

    response = client.post(
        "/api/channels/twilio/whatsapp",
        data=form,
        headers={"X-Twilio-Signature": _twilio_signature("token", url, form)},
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/xml")
    assert "<Message>" in response.text

    messages = client.get("/api/messages").json()
    assert {m["channel"] for m in messages} == {"whatsapp"}

    rejected = client.post(
        "/api/channels/twilio/whatsapp",
        data={"From": "whatsapp:+15559999999", "Body": "let me in"},
        headers={
            "X-Twilio-Signature": _twilio_signature(
                "token", url, {"From": "whatsapp:+15559999999", "Body": "let me in"}
            )
        },
    )
    assert rejected.status_code == 403


def test_twilio_signature_is_validated_against_the_public_url(client: Any) -> None:
    """Behind ngrok/cloudflared, Twilio signs the public https URL, not 127.0.0.1."""
    client.put("/api/settings", json={"twilio_auth_token": "token"})
    form = {"From": "+15551234567", "Body": "hello from the tunnel"}
    public = "https://agents.example.com/api/channels/twilio/sms"

    signed_for_public = {
        "X-Twilio-Signature": _twilio_signature("token", public, form),
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": "agents.example.com",
    }
    assert client.post("/api/channels/twilio/sms", data=form, headers=signed_for_public).status_code == 200

    # Same signature without the forwarded headers cannot match — and is refused.
    del signed_for_public["X-Forwarded-Proto"]
    del signed_for_public["X-Forwarded-Host"]
    assert client.post("/api/channels/twilio/sms", data=form, headers=signed_for_public).status_code == 403


def test_twilio_webhook_refuses_an_empty_allow_list(client: Any) -> None:
    """Nobody may drive the agents until the user names the numbers that may."""
    client.put("/api/settings", json={"twilio_allowed_numbers": []})
    response = client.post(
        "/api/channels/twilio/sms", data={"From": "+15551234567", "Body": "anyone home?"}
    )
    assert response.status_code == 403
    assert "twilio_allowed_numbers" in response.json()["detail"]


def test_channel_listing_and_lifecycle_over_http(client: Any, researcher: dict[str, Any]) -> None:
    channels = client.get("/api/channels").json()
    by_id = {c["id"]: c for c in channels}
    assert {"telegram", "discord", "slack", "whatsapp", "email", "imessage", "twilio_sms"} <= set(by_id)

    telegram = by_id["telegram"]
    assert telegram["configured"] is False
    assert telegram["setup"]["needs"] and telegram["setup"]["steps"]
    assert "BotFather" in " ".join(telegram["setup"]["steps"])
    assert by_id["imessage"]["setup"]["docs_url"]

    # Unconfigured channels cannot start.
    started = client.post("/api/channels/telegram/start").json()
    assert started["status"] == "error" and started["last_error"]
    assert client.post("/api/channels/nope/start").status_code == 404
    assert client.post("/api/channels/telegram/test").json()["ok"] is False

    created = client.post(
        f"/api/agents/{researcher['id']}/bindings",
        json={"channel_id": "telegram", "thread_key": "12345"},
    )
    assert created.status_code == 200
    binding = created.json()
    assert binding["channel_id"] == "telegram"

    listed = client.get(f"/api/agents/{researcher['id']}/bindings").json()
    assert [b["id"] for b in listed] == [binding["id"]]

    channels = {c["id"]: c for c in client.get("/api/channels").json()}
    assert channels["telegram"]["bound_agents"][0]["name"] == "Researcher"

    state = client.get("/api/state").json()
    agent = next(a for a in state["agents"] if a["id"] == researcher["id"])
    assert agent["bindings"][0]["thread_key"] == "12345"

    assert client.delete(f"/api/bindings/{binding['id']}").status_code == 200
    assert client.get(f"/api/agents/{researcher['id']}/bindings").json() == []
    assert client.delete(f"/api/bindings/{binding['id']}").status_code == 404
