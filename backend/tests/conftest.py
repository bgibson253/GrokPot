"""Test fixtures: every test gets its own data dir and the mock provider."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient


def _prepare_data_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "settings.json").write_text(
        json.dumps(
            {
                "default_model": "mock:mock",
                # Model discovery must never reuse the developer's real subscription.
                # ChatGPT integration tests explicitly replace this with their fake.
                "codex_binary": str(path / "no-real-codex"),
                "codex_auto_start": False,
                "claude_binary": str(path / "no-real-claude"),
                "workspace_root": str(path / "workspaces"),
                "twilio_allowed_numbers": ["+15551234567"],
            },
            indent=2,
        )
    )


@pytest.fixture()
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    from agentdesk import config, db
    from agentdesk.providers import health
    health.reset()

    root = tmp_path / "agentdesk-data"
    _prepare_data_dir(root)
    monkeypatch.setenv("AGENTDESK_DATA_DIR", str(root))
    monkeypatch.delenv("AGENTDESK_SKILL_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(root / "claude-config"))
    config.set_data_dir(root)
    db.reset()
    db.init()
    yield root
    db.reset()
    config.set_data_dir(None)


@pytest.fixture()
def client(data_dir: Path) -> Iterator[TestClient]:
    from agentdesk.app import create_app

    with TestClient(create_app(), base_url="http://127.0.0.1") as test_client:
        test_client.headers["host"] = "127.0.0.1"
        yield test_client


@pytest.fixture()
def core_agents(data_dir: Path) -> dict[str, dict[str, Any]]:
    from agentdesk import db, store

    return db.with_session(store.ensure_core_agents)
