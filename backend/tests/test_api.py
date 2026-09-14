"""REST surface, chat, cron badge data and the Twilio webhook."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentdesk import config, db, store
from agentdesk.runtime import scheduler


def test_health_and_startup_creates_core_agents(client: TestClient) -> None:
    health = client.get("/api/health").json()
    assert health["status"] == "ok"
    assert health["default_model"] == "mock:mock"

    state = client.get("/api/state").json()
    assert state["concierge"]["name"] == "Concierge"
    assert state["administrator"]["name"] == "Administrator"
    assert state["concierge"]["project_id"] is None
    assert state["administrator"]["project_id"] is None
    assert state["projects"] == []
    assert state["cron"] == []

    # Restarting must not duplicate them.
    agents = db.with_session(store.ensure_core_agents)
    assert agents["concierge"]["id"] == state["concierge"]["id"]
    assert len(client.get("/api/agents").json()) == 2


def test_models_endpoint(client: TestClient) -> None:
    body = client.get("/api/models").json()
    assert body["tiers"] == ["frontier", "standard", "fast", "local"]
    assert body["default_model"] == "mock:mock"
    assert body["default_resolved"] == "mock:mock"

    providers = {p["provider"]: p for p in body["providers"]}
    # v2 adds many more providers; the v1 four must still be there with the v1 keys.
    assert {"anthropic", "openai", "ollama", "mock"} <= set(providers)
    assert providers["anthropic"]["configured"] is False
    assert providers["anthropic"]["tiers"]["standard"] == "claude-sonnet-4-5"
    assert providers["mock"]["configured"] is True
    assert providers["ollama"]["models"] == []


def test_settings_round_trip_redacts_secrets(client: TestClient) -> None:
    body = client.get("/api/settings").json()
    assert body["default_model"] == "mock:mock"
    assert body["anthropic_api_key"] == ""

    updated = client.put(
        "/api/settings",
        json={"anthropic_api_key": "sk-test-123", "twilio_allowed_numbers": ["+15550001111"]},
    )
    assert updated.status_code == 200
    assert updated.json()["anthropic_api_key"] == "***"
    assert config.get_settings().anthropic_api_key == "sk-test-123"

    # The placeholder must not overwrite the stored key.
    client.put("/api/settings", json={"anthropic_api_key": "***"})
    assert config.get_settings().anthropic_api_key == "sk-test-123"

    assert client.put("/api/settings", json={"default_model": "nonsense"}).status_code == 400


def test_chat_returns_a_concierge_reply(client: TestClient) -> None:
    response = client.post("/api/chat", json={"text": "Hello, are you there?", "channel": "chat"})
    assert response.status_code == 200
    body = response.json()
    assert body["reply"].strip()
    assert body["message_id"] > 0

    messages = client.get("/api/messages").json()
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[0]["channel"] == "chat"
    assert messages[1]["content"] == body["reply"]

    assert client.post("/api/chat", json={"text": "   "}).status_code == 400


def test_chat_events_reach_the_websocket(client: TestClient) -> None:
    with client.websocket_connect("/ws") as websocket:
        assert websocket.receive_json()["type"] == "state_snapshot"
        client.post("/api/chat", json={"text": "Status please", "channel": "voice"})

        seen: list[str] = []
        for _ in range(100):
            event = websocket.receive_json()
            seen.append(event["type"])
            if event["type"] == "message" and event["message"]["role"] == "assistant" and event["message"]["channel"] != "internal":
                assert event["message"]["channel"] == "voice"
                break
        else:  # pragma: no cover
            raise AssertionError("no assistant message arrived over the websocket")
    assert "agent_status" in seen and "task" in seen


def test_cron_badge_lifecycle(client: TestClient) -> None:
    administrator_id = client.get("/api/state").json()["administrator"]["id"]

    created = client.post(
        f"/api/agents/{administrator_id}/cron",
        json={"cron_expr": "*/15 * * * *", "instructions": "Check every project for stalled tasks."},
    )
    assert created.status_code == 200
    job = created.json()
    assert job["human_freq"] == "every 15 min"
    assert job["enabled"] is True
    assert job["next_run_at"] is not None

    state = client.get("/api/state").json()
    assert [c["human_freq"] for c in state["cron"]] == ["every 15 min"]
    row = next(a for a in state["agents"] if a["id"] == administrator_id)
    assert row["cron_badge"] == "every 15 min"
    assert row["cron"][0]["id"] == job["id"]

    disabled = client.patch(f"/api/cron/{job['id']}", json={"enabled": False})
    assert disabled.json()["enabled"] is False
    row = next(a for a in client.get("/api/state").json()["agents"] if a["id"] == administrator_id)
    assert row["cron_badge"] is None

    assert client.delete(f"/api/cron/{job['id']}").status_code == 200
    assert client.get("/api/state").json()["cron"] == []
    assert client.get(f"/api/agents/{administrator_id}/cron").json() == []
    assert client.delete(f"/api/cron/{job['id']}").status_code == 404

    bad = client.post(f"/api/agents/{administrator_id}/cron", json={"cron_expr": "nope", "instructions": "x"})
    assert bad.status_code == 400


def test_human_freq_formats() -> None:
    assert scheduler.human_freq("*/15 * * * *") == "every 15 min"
    assert scheduler.human_freq("0 9 * * *") == "daily at 09:00"
    assert scheduler.human_freq("30 17 * * *") == "daily at 17:30"
    assert scheduler.human_freq("0 9 * * 1") == "weekly Mon 09:00"
    assert scheduler.human_freq("0 * * * *") == "hourly"
    assert scheduler.human_freq("0 */4 * * *") == "every 4 hours"
    assert scheduler.human_freq("15 3 1 * *") == "15 3 1 * *"


def test_twilio_webhook_accepts_allowed_number(client: TestClient) -> None:
    response = client.post(
        "/api/channels/twilio/sms",
        data={"From": "+15551234567", "Body": "What is going on?"},
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/xml")
    assert response.text.startswith('<?xml version="1.0" encoding="UTF-8"?><Response><Message>')
    assert response.text.rstrip().endswith("</Response>")

    messages = client.get("/api/messages").json()
    assert messages[0]["channel"] == "sms"


def test_twilio_webhook_rejects_unknown_number(client: TestClient) -> None:
    response = client.post(
        "/api/channels/twilio/sms",
        data={"From": "+15559999999", "Body": "let me in"},
    )
    assert response.status_code == 403


def test_twilio_webhook_rejects_bad_signature(client: TestClient) -> None:
    client.put("/api/settings", json={"twilio_auth_token": "secret-token"})
    response = client.post(
        "/api/channels/twilio/sms",
        data={"From": "+15551234567", "Body": "hi"},
        headers={"X-Twilio-Signature": "not-a-real-signature"},
    )
    assert response.status_code == 403


def test_a_web_page_cannot_drive_the_backend(client: TestClient) -> None:
    """CORS does not stop a form POST, so an unexpected Origin is refused outright."""
    agent_id = client.get("/api/state").json()["administrator"]["id"]
    evil = {"Origin": "https://evil.example"}

    assert client.post("/api/system/shutdown", headers=evil).status_code == 403
    assert client.post("/api/approvals/1/approve", headers=evil).status_code == 403
    assert client.post(f"/api/agents/{agent_id}/tasks", json={"title": "x"}, headers=evil).status_code == 403
    assert client.put("/api/settings", json={"default_model": "mock:mock"}, headers=evil).status_code == 403
    # Reads are harmless (and CORS already stops the page from seeing the answer).
    assert client.get("/api/state", headers=evil).status_code == 200

    # The UI's own origins keep working: same-origin, and the Vite dev server.
    same_origin = {"Origin": "http://127.0.0.1"}
    assert client.put("/api/settings", json={"default_model": "mock:mock"}, headers=same_origin).status_code == 200
    dev = {"Origin": "http://localhost:5173"}
    assert client.put("/api/settings", json={"default_model": "mock:mock"}, headers=dev).status_code == 200
    # And so do non-browser callers, which send no Origin at all (Twilio, curl).
    assert client.put("/api/settings", json={"default_model": "mock:mock"}).status_code == 200


def test_a_client_vanishing_mid_broadcast_is_not_an_error() -> None:
    """The pump must treat every flavour of "gone" as a disconnect, not a crash."""
    from anyio import BrokenResourceError, ClosedResourceError
    from starlette.websockets import WebSocketDisconnect

    from agentdesk.app import _is_disconnect

    for exc in (
        WebSocketDisconnect(1001),
        ConnectionResetError(),
        BrokenPipeError(),
        ClosedResourceError(),
        BrokenResourceError(),
        RuntimeError('Cannot call "send" once a close message has been sent.'),
    ):
        assert _is_disconnect(exc), exc

    assert not _is_disconnect(ValueError("a real bug"))
    assert not _is_disconnect(RuntimeError("something else went wrong"))


def test_a_web_page_cannot_open_the_event_websocket(client: TestClient) -> None:
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws", headers={"Origin": "https://evil.example"}) as socket:
            socket.receive_json()


def test_twilio_send_requires_configuration(client: TestClient) -> None:
    assert client.post("/api/channels/twilio/send", json={"to": "+1555", "body": "hi"}).status_code == 400


def test_agent_patch_and_task_endpoints(client: TestClient) -> None:
    state = client.get("/api/state").json()
    administrator_id = state["administrator"]["id"]

    patched = client.patch(f"/api/agents/{administrator_id}", json={"model": "mock:mock"})
    assert patched.status_code == 200
    assert patched.json()["resolved_model"] == "mock:mock"
    assert client.patch(f"/api/agents/{administrator_id}", json={"model": "bogus"}).status_code == 400
    assert client.delete(f"/api/agents/{administrator_id}").status_code == 400
    assert client.get("/api/agents/9999").status_code == 404

    created = client.post(
        f"/api/agents/{administrator_id}/tasks",
        json={"title": "Say hello", "instructions": "Just say hello."},
    )
    assert created.status_code == 200
    task_id = created.json()["id"]

    _wait_for_task(client, administrator_id, task_id)
    tasks = client.get(f"/api/agents/{administrator_id}/tasks").json()
    assert next(t for t in tasks if t["id"] == task_id)["status"] == "done"


def test_project_crud_and_404s(client: TestClient) -> None:
    body = client.post("/api/projects", json={"name": "Tidy", "goal": "Tidy up the notes."}).json()
    project_id = body["id"]

    assert client.get("/api/projects/9999").status_code == 404
    assert client.get("/api/projects/9999/plans").status_code == 404

    patched = client.patch(f"/api/projects/{project_id}", json={"status": "paused"})
    assert patched.json()["status"] == "paused"

    assert client.delete(f"/api/projects/{project_id}").status_code == 200
    assert client.get(f"/api/projects/{project_id}").status_code == 404
    assert client.get("/api/state").json()["projects"] == []


def _wait_for_task(client: TestClient, agent_id: int, task_id: int, tries: int = 100) -> dict[str, Any]:
    import time

    for _ in range(tries):
        tasks = client.get(f"/api/agents/{agent_id}/tasks").json()
        task = next((t for t in tasks if t["id"] == task_id), None)
        if task and task["status"] in ("done", "failed"):
            return task
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} never finished")
