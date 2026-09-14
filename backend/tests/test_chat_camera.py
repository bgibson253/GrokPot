"""Camera frames on the Concierge chat: ``POST /api/chat`` with ``images``.

Offline: the mock provider is vision-capable and echoes what it received, so the path
from the composer to the model's first turn is checked end to end, along with the two
guarantees the feature makes — a text-only model is refused with a named requirement,
and no frame is ever written to the database.
"""

from __future__ import annotations

import base64
import json
from typing import Any

from fastapi.testclient import TestClient

from agentdesk import config, db, store
from agentdesk.providers.base import image_part
from agentdesk.providers.mock_provider import MOCK_VISION_PREFIX
from agentdesk.runtime import agent_runner, concierge, journal

#: A 1×1 red PNG.
PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="
FRAME = {"media_type": "image/png", "data": PNG_B64}


def _set_concierge_model(model: str) -> dict[str, Any]:
    agents = db.with_session(store.ensure_core_agents)
    return db.with_session(store.update_agent, agents["concierge"]["id"], model=model)


def _all_task_step_payloads() -> list[str]:
    from agentdesk.models import TaskStep

    def read(session: Any) -> list[str]:
        return [row.payload_json for row in session.query(TaskStep).all()]

    return db.with_session(read)


def test_camera_frames_reach_a_vision_model_and_are_not_stored(client: TestClient) -> None:
    _set_concierge_model("mock:mock")
    response = client.post(
        "/api/chat",
        json={"text": "What am I holding?", "channel": "chat", "images": [FRAME]},
    )
    assert response.status_code == 200, response.text
    reply = response.json()["reply"]
    assert reply.startswith(MOCK_VISION_PREFIX) and "1 image" in reply

    messages = client.get("/api/messages").json()
    assert messages[0]["role"] == "user"
    assert messages[0]["content"] == "What am I holding?\n\n📷 1 camera frame attached"
    assert PNG_B64 not in messages[0]["content"]

    # Neither the task row nor the journal keeps the pixels.
    task = db.with_session(store.get_task, response.json()["task_id"])
    body = json.dumps(task)
    assert PNG_B64 not in body and "camera frame attached" in body
    steps = _all_task_step_payloads()
    assert steps, "the run journaled at least one checkpoint"
    assert all(PNG_B64 not in payload for payload in steps)
    assert any(agent_runner.IMAGE_DROPPED_NOTE in payload for payload in steps)
    assert not agent_runner._TASK_IMAGES


def test_frames_alone_get_a_default_question(client: TestClient) -> None:
    _set_concierge_model("mock:mock")
    response = client.post("/api/chat", json={"text": "", "images": [FRAME, FRAME]})
    assert response.status_code == 200, response.text
    assert "2 images" in response.json()["reply"]
    stored = client.get("/api/messages").json()[0]["content"]
    assert stored.startswith(concierge.DEFAULT_CAMERA_PROMPT)
    assert stored.endswith("📷 2 camera frames attached")


def test_a_text_only_concierge_model_is_refused_with_the_requirement(client: TestClient) -> None:
    _set_concierge_model("deepseek:deepseek-chat")
    response = client.post("/api/chat", json={"text": "look", "images": [FRAME]})
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "cannot view images" in detail
    assert "deepseek" in detail and "Settings" in detail and "Concierge" in detail
    # Nothing was stored and no task started for the refused turn.
    assert client.get("/api/messages").json() == []
    assert "task_id" not in response.json()
    # Plain text still works on the same model configuration path.
    config.update_settings({"default_model": "mock:mock"})
    _set_concierge_model("default")
    assert client.post("/api/chat", json={"text": "hello"}).status_code == 200


def test_vision_status_names_the_agent_and_model(client: TestClient) -> None:
    _set_concierge_model("mock:mock")
    status = client.get("/api/chat/vision").json()
    assert status["available"] is True
    assert status["agent"] == "Concierge" and status["model"] == "mock:mock"

    _set_concierge_model("deepseek:deepseek-chat")
    status = client.get("/api/chat/vision").json()
    assert status["available"] is False
    assert "deepseek:deepseek-chat" in status["reason"] and "Concierge" in status["reason"]

    # Voice turns run on the Administrator, so its model is the one that matters.
    agents = db.with_session(store.ensure_core_agents)
    db.with_session(store.update_agent, agents["administrator"]["id"], model="mock:mock")
    assert client.get("/api/chat/vision?channel=voice").json()["available"] is True


def test_request_limits(client: TestClient) -> None:
    _set_concierge_model("mock:mock")
    too_many = client.post("/api/chat", json={"text": "x", "images": [FRAME] * 5})
    assert too_many.status_code == 422
    bad_type = client.post("/api/chat", json={"text": "x", "images": [{"media_type": "image/bmp", "data": PNG_B64}]})
    assert bad_type.status_code == 422
    empty = client.post("/api/chat", json={"text": "   ", "images": []})
    assert empty.status_code == 400


def test_first_turn_and_journal_helpers() -> None:
    task = {"id": 7, "title": "T", "instructions": "hello"}
    assert agent_runner.first_turn(task, []) == {"role": "user", "content": "hello"}
    frame = image_part("image/jpeg", base64.b64encode(b"jpg").decode())
    turn = agent_runner.first_turn(task, [frame])
    assert turn["content"][0] == {"type": "text", "text": "hello"}
    assert turn["content"][1] is frame
    scrubbed = agent_runner.without_images([turn, {"role": "assistant", "content": "ok"}])
    assert scrubbed[0]["content"] == [
        {"type": "text", "text": "hello"},
        {"type": "text", "text": agent_runner.IMAGE_DROPPED_NOTE},
    ]
    assert scrubbed[1] == {"role": "assistant", "content": "ok"}
    # attach/take is one-shot, and non-image parts are ignored.
    agent_runner.attach_images(7, [frame, {"type": "text", "text": "no"}])
    assert agent_runner.take_images(7) == [frame]
    assert agent_runner.take_images(7) == []
    assert journal  # imported for the DB-side assertion above
