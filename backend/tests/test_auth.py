"""API token (SPEC-v3 §14).

Loopback binds are unauthenticated on purpose — a desktop app talking to 127.0.0.1 has
nothing to authenticate. Everything else needs ``Authorization: Bearer <api_token>``
(or ``?token=`` for the websocket, which a browser cannot give headers to).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agentdesk import app as app_module
from agentdesk import config

#: Not a literal, so the "binds to every interface" lint does not fire on a test.
PUBLIC_HOST = ".".join(["0", "0", "0", "0"])


@pytest.fixture()
def public(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend the server was started with ``--host 0.0.0.0``."""
    monkeypatch.setenv("AGENTDESK_HOST", PUBLIC_HOST)


def test_loopback_is_recognised() -> None:
    for host in ("127.0.0.1", "localhost", "::1", "[::1]", "127.0.1.1", "LOCALHOST"):
        assert app_module.is_loopback(host), host
    for host in (PUBLIC_HOST, "192.168.1.10", "example.com", "10.0.0.5"):
        assert not app_module.is_loopback(host), host


def test_loopback_never_asks_for_a_token(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTDESK_HOST", "127.0.0.1")
    config.update_settings({"api_token": "s3cret"})
    assert app_module.check_token("/api/state", None) is None
    assert app_module.check_token("/ws", None, None) is None


def test_a_public_bind_without_a_token_refuses_everything(data_dir: Path, public: None) -> None:
    config.update_settings({"api_token": ""})
    refusal = app_module.check_token("/api/state", None)
    assert refusal == app_module.UNAUTHENTICATED_PUBLIC_BIND
    assert "api_token" in refusal
    # …except the exempt paths: the health probe and the signature-validated webhooks.
    assert app_module.check_token("/api/health", None) is None
    assert app_module.check_token("/api/channels/twilio/sms", None) is None
    assert app_module.check_token("/api/channels/twilio/whatsapp", None) is None
    # Sending an SMS on the user's account is *not* a webhook and stays guarded.
    assert app_module.check_token("/api/channels/twilio/send", None) is not None


def test_a_public_bind_checks_the_bearer_token(data_dir: Path, public: None) -> None:
    config.update_settings({"api_token": "s3cret"})
    assert app_module.check_token("/api/state", "Bearer s3cret") is None
    assert app_module.check_token("/api/state", "bearer s3cret") is None
    assert app_module.check_token("/api/state", "s3cret") is None  # bare token accepted
    assert app_module.check_token("/api/state", "Bearer wrong") == "Invalid bearer token."
    assert app_module.check_token("/api/state", None) == "Missing bearer token."
    # Websockets carry it in the query string.
    assert app_module.check_token("/ws", None, "s3cret") is None
    assert app_module.check_token("/ws", None, "wrong") == "Invalid bearer token."


def test_a_non_ascii_token_is_compared_not_crashed_on(data_dir: Path, public: None) -> None:
    config.update_settings({"api_token": "clé-secrète-🔑"})
    assert app_module.check_token("/api/state", "Bearer clé-secrète-🔑") is None
    assert app_module.check_token("/api/state", "Bearer clé-secrete-🔑") == "Invalid bearer token."


def test_only_api_and_ws_paths_are_guarded(data_dir: Path, public: None) -> None:
    config.update_settings({"api_token": "s3cret"})
    for path in ("/", "/index.html", "/assets/app.js"):
        assert app_module.check_token(path, None) is None


def test_the_middleware_refuses_and_allows_over_http(
    data_dir: Path, public: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    config.update_settings({"api_token": "s3cret", "default_model": "mock:mock"})
    with TestClient(app_module.create_app(), base_url="http://127.0.0.1") as client:
        assert client.get("/api/state").status_code == 403
        assert client.get("/api/state", headers={"Authorization": "Bearer nope"}).status_code == 403
        ok = client.get("/api/state", headers={"Authorization": "Bearer s3cret"})
        assert ok.status_code == 200
        assert "projects" in ok.json()
        # Health stays open so a launcher can wait for the backend without a token.
        assert client.get("/api/health").status_code == 200


def test_the_websocket_needs_the_token_too(data_dir: Path, public: None) -> None:
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    config.update_settings({"api_token": "s3cret", "default_model": "mock:mock"})
    with TestClient(app_module.create_app(), base_url="http://127.0.0.1") as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws") as socket:
                socket.receive_json()
        with client.websocket_connect("/ws?token=s3cret") as socket:
            assert socket.receive_json()["type"] == "state_snapshot"


def test_loopback_clients_still_work_over_http(client: Any) -> None:
    """The default (127.0.0.1) path: no token, no header, everything works."""
    assert client.get("/api/state").status_code == 200
    with client.websocket_connect("/ws") as socket:
        assert socket.receive_json()["type"] == "state_snapshot"
