"""Vision (SPEC-v3 §10): content parts, provider payloads, and ``view_image``.

Everything here is offline: the payload builders are pure functions, and the end-to-end
path uses the mock provider, which the catalog lists as vision-capable.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest

from agentdesk import config, db, store
from agentdesk.providers import catalog, registry
from agentdesk.providers.anthropic_provider import _to_anthropic
from agentdesk.providers.base import ProviderError, ensure_can_see, flatten_text, has_image, image_part, text_part
from agentdesk.providers.mock_provider import MOCK_VISION_PREFIX, MockProvider
from agentdesk.providers.openai_provider import to_openai_messages
from agentdesk.runtime import tools, vision

#: A 1×1 red PNG.
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="
)
PNG_B64 = base64.b64encode(PNG_BYTES).decode("ascii")


def _multimodal() -> list[dict[str, Any]]:
    return [{"role": "user", "content": [text_part("what is this?"), image_part("image/png", PNG_B64)]}]


@pytest.fixture()
def looker(data_dir: Path) -> dict[str, Any]:
    config.update_settings({"approval_mode": "off", "default_model": "mock:mock"})
    project = db.with_session(store.create_project, "Eyes", "Look at things")
    return db.with_session(store.create_agent, name="Looker", project_id=project["id"], model="mock:mock")


# --------------------------------------------------------------------------- #
# Neutral content parts
# --------------------------------------------------------------------------- #


def test_content_part_helpers() -> None:
    parts = [text_part("hi"), image_part("image/png", PNG_B64)]
    assert has_image(parts)
    assert not has_image("plain string")
    assert not has_image([text_part("no picture here")])
    # flatten_text keeps the words and drops the pixels.
    assert flatten_text(parts) == "hi"
    assert flatten_text("plain string") == "plain string"
    assert flatten_text(None) == ""


# --------------------------------------------------------------------------- #
# Provider payloads (unit-level, no network)
# --------------------------------------------------------------------------- #


def test_anthropic_builds_base64_image_blocks() -> None:
    payload = _to_anthropic(_multimodal())
    assert len(payload) == 1
    blocks = payload[0]["content"]
    assert blocks[0] == {"type": "text", "text": "what is this?"}
    assert blocks[1] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": PNG_B64},
    }


def test_openai_builds_image_url_data_urls() -> None:
    payload = to_openai_messages("sys", _multimodal())
    content = payload[1]["content"]
    assert content[0] == {"type": "text", "text": "what is this?"}
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"] == f"data:image/png;base64,{PNG_B64}"


def test_text_only_turns_stay_plain_strings() -> None:
    """Only build parts when an image is present — some servers reject a parts array."""
    messages = [
        {"role": "user", "content": "just words"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "name": "t", "arguments": {}}]},
        {"role": "tool", "tool_call_id": "1", "content": "result"},
    ]
    payload = to_openai_messages("sys", messages)
    assert payload[1]["content"] == "just words"
    assert isinstance(payload[1]["content"], str)
    assert payload[3]["content"] == "result"

    anthropic = _to_anthropic(messages)
    assert anthropic[0]["content"] == [{"type": "text", "text": "just words"}]


def test_a_model_that_cannot_see_is_refused_not_silently_stripped(data_dir: Path) -> None:
    with pytest.raises(ProviderError) as caught:
        ensure_can_see("deepseek", "deepseek-chat", _multimodal())
    assert "cannot view images" in str(caught.value)
    # A vision model passes, and so does a text-only conversation on any model.
    ensure_can_see("anthropic", "claude-sonnet-4-5", _multimodal())
    ensure_can_see("deepseek", "deepseek-chat", [{"role": "user", "content": "no image"}])


# --------------------------------------------------------------------------- #
# Catalog tags
# --------------------------------------------------------------------------- #


def test_catalog_tags_vision_models(data_dir: Path) -> None:
    for spec in (
        "anthropic:claude-sonnet-4-5",
        "anthropic:claude-3-5-haiku-latest",
        "openai:gpt-4o",
        "openai:gpt-5-nano",
        "openai:o4-mini",
        "gemini:gemini-2.5-flash",
        "xai:grok-4",
        "ollama:llava:7b",
        "ollama:llama3.2-vision:11b",
        "ollama:qwen2.5-vl:7b",
        "ollama:minicpm-v",
        "ollama:moondream",
        "ollama:gemma3",
        "mistral:pixtral-12b",
        "mock:mock",
    ):
        provider, model = spec.split(":", 1)
        assert catalog.is_vision_model(provider, model), spec
    for spec in ("deepseek:deepseek-chat", "groq:llama-3.3-70b-versatile", "xai:grok-3"):
        provider, model = spec.split(":", 1)
        assert not catalog.is_vision_model(provider, model), spec

    tagged = catalog.model_info("openai", "gpt-4o")
    assert tagged["vision"] is True and "vision" in tagged["tags"]
    assert registry.is_vision("mock:mock") and not registry.is_vision("deepseek:deepseek-chat")


async def test_models_payload_carries_the_vision_flags(client: Any) -> None:
    payload = client.get("/api/models").json()
    mock = next(p for p in payload["providers"] if p["id"] == "mock")
    assert all(m["vision"] for m in mock["models"])
    assert "mock:mock" in payload["vision_models"]

    listing = client.get("/api/models/vision").json()
    assert "mock:mock" in listing["vision_models"]
    assert listing["default"] == "mock:mock"


# --------------------------------------------------------------------------- #
# The mock provider can see
# --------------------------------------------------------------------------- #


async def test_mock_provider_describes_an_image(data_dir: Path) -> None:
    reply = await MockProvider().chat("mock", "sys", _multimodal(), [])
    assert reply.text.startswith(MOCK_VISION_PREFIX)
    assert "image/png" in reply.text
    assert "what is this?" in reply.text


# --------------------------------------------------------------------------- #
# view_image
# --------------------------------------------------------------------------- #


async def test_view_image_reads_a_workspace_png(looker: dict[str, Any]) -> None:
    ctx = tools.ToolContext(agent=looker)
    (ctx.workspace() / "shot.png").write_bytes(PNG_BYTES)

    assert "view_image" in {t["name"] for t in tools.tools_for(looker)}
    out = await tools.execute(ctx, "view_image", {"path_or_url": "shot.png", "question": "what colour?"})
    assert MOCK_VISION_PREFIX in out
    assert "what colour?" in out
    assert "via mock:mock" in out


async def test_view_image_refuses_paths_outside_the_workspace(looker: dict[str, Any]) -> None:
    ctx = tools.ToolContext(agent=looker)
    escape = await tools.execute(ctx, "view_image", {"path_or_url": "../../secret.png"})
    assert escape.startswith("[error]") and "outside" in escape

    absolute = await tools.execute(ctx, "view_image", {"path_or_url": "/etc/hostname"})
    assert absolute.startswith("[error]")

    missing = await tools.execute(ctx, "view_image", {"path_or_url": "nope.png"})
    assert missing.startswith("[error]") and "no such image" in missing


async def test_view_image_refuses_a_file_that_is_not_an_image(looker: dict[str, Any]) -> None:
    ctx = tools.ToolContext(agent=looker)
    (ctx.workspace() / "notes.txt").write_text("not a picture")
    out = await tools.execute(ctx, "view_image", {"path_or_url": "notes.txt"})
    assert out.startswith("[error]") and "PNG" in out


async def test_view_image_is_safe_and_never_asks_for_approval(looker: dict[str, Any]) -> None:
    from agentdesk.runtime import approvals

    config.update_settings({"approval_mode": "all"})
    assert "view_image" in approvals.NEVER_APPROVE | set(approvals.toolkit.safe_names())
    assert approvals.reason_for("view_image", {"path_or_url": "shot.png"}) is None


def test_pick_model_prefers_the_agents_own_vision_model(looker: dict[str, Any]) -> None:
    assert vision.pick_model(looker) == "mock:mock"

    blind = {**looker, "model": "deepseek:deepseek-chat"}
    config.update_settings({"vision_model": "mock:mock"})
    assert vision.pick_model(blind) == "mock:mock"

    config.update_settings({"vision_model": ""})
    assert vision.pick_model(blind) == "mock:mock"  # falls back to a configured vision model


def test_media_type_comes_from_the_bytes_not_the_extension(data_dir: Path, tmp_path: Path) -> None:
    lying = tmp_path / "actually.jpg"
    lying.write_bytes(PNG_BYTES)
    assert vision.load_file(lying).media_type == "image/png"

    too_big = tmp_path / "huge.png"
    too_big.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * (vision.MAX_IMAGE_BYTES + 1))
    with pytest.raises(vision.VisionError) as caught:
        vision.load_file(too_big)
    assert "limit" in str(caught.value)


# --------------------------------------------------------------------------- #
# POST /api/vision/describe
# --------------------------------------------------------------------------- #


async def test_describe_endpoint(client: Any, data_dir: Path) -> None:
    project = db.with_session(store.create_project, "Eyes", "Look")
    workspace = config.get_settings().resolved_workspace_root() / f"project-{project['id']}"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "chart.png").write_bytes(PNG_BYTES)

    response = client.post(
        "/api/vision/describe",
        json={"path": "chart.png", "project_id": project["id"], "question": "read the axis labels"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert MOCK_VISION_PREFIX in body["text"]
    assert body["text"] == body["answer"]
    assert body["model"] == "mock:mock"
    assert body["media_type"] == "image/png"

    bad = client.post("/api/vision/describe", json={"path": "../../etc/hostname", "project_id": project["id"]})
    assert bad.status_code == 400
    assert "workspace" in json.loads(bad.text)["detail"]

    empty = client.post("/api/vision/describe", json={})
    assert empty.status_code == 400


async def test_vision_status_endpoint(client: Any) -> None:
    body = client.get("/api/vision/status").json()
    assert body["available"] is True
    assert body["model"] == "mock:mock"
    assert "image/png" in body["media_types"]
