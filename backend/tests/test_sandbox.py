"""The sandboxed shell backend (SPEC-v3 §7).

Docker is not assumed to be present, so the tests pin the two things that must hold
either way: the argv GrokPot builds, and the clear error a missing (or stopped)
Docker produces instead of a confusing exit code.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentdesk import config, db, store
from agentdesk.runtime import sandbox, tools


def _context(agent: dict[str, Any]) -> tools.ToolContext:
    return tools.ToolContext(agent=agent, task_id=1, scratch={})


@pytest.fixture(autouse=True)
def fresh_probe() -> Any:
    sandbox.reset_cache()
    yield
    sandbox.reset_cache()
    config.update_settings({"shell_backend": "local"})


# --------------------------------------------------------------------------- #
# Command construction
# --------------------------------------------------------------------------- #


def test_the_docker_argv_matches_the_spec(data_dir: Path) -> None:
    config.update_settings(
        {"shell_backend": "docker", "docker_image": "python:3.12-slim", "docker_network": "none"}
    )
    workspace = data_dir / "workspaces" / "project-1"
    workspace.mkdir(parents=True, exist_ok=True)
    skills = config.get_settings().resolved_skills_root().resolve()

    argv = sandbox.docker_argv(
        "echo hi",
        workspace=workspace,
        env={"AGENTDESK_WORKSPACE": str(workspace), "AGENTDESK_SKILLS_DIR": str(skills), "HOME": "/root"},
        name="agentdesk-1-abcd",
    )
    assert argv[0].endswith("docker")
    assert argv[1:4] == ["run", "--rm", "-i"]
    assert "--name" in argv and "agentdesk-1-abcd" in argv
    assert argv[argv.index("--network") + 1] == "none"
    assert f"{workspace.resolve()}:/workspace" in argv
    assert argv[argv.index("-w") + 1] == "/workspace"
    assert f"{skills}:/skills:ro" in argv
    assert argv[-4:] == ["python:3.12-slim", "sh", "-lc", "echo hi"]

    # Host paths are remapped to the mounts, and nothing else leaks in.
    env_values = [argv[i + 1] for i, part in enumerate(argv) if part == "-e"]
    assert "AGENTDESK_WORKSPACE=/workspace" in env_values
    assert "AGENTDESK_SKILLS_DIR=/skills" in env_values
    assert not any(value.startswith("HOME=") for value in env_values)


def test_a_loaded_skill_dir_is_remapped_into_the_container(data_dir: Path) -> None:
    config.update_settings({"shell_backend": "docker"})
    skills = config.get_settings().resolved_skills_root().resolve()
    (skills / "web-research").mkdir(parents=True, exist_ok=True)
    argv = sandbox.docker_argv(
        "ls",
        workspace=data_dir,
        env={"AGENTDESK_SKILL_DIR": str(skills / "web-research")},
    )
    assert "AGENTDESK_SKILL_DIR=/skills/web-research" in argv


def test_the_network_setting_is_honoured(data_dir: Path) -> None:
    config.update_settings({"shell_backend": "docker", "docker_network": "bridge"})
    argv = sandbox.docker_argv("ls", workspace=data_dir, env={})
    assert argv[argv.index("--network") + 1] == "bridge"


# --------------------------------------------------------------------------- #
# Missing docker
# --------------------------------------------------------------------------- #


async def test_run_shell_reports_a_missing_docker_clearly(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config.update_settings({"shell_backend": "docker", "approval_mode": "off"})
    monkeypatch.setattr(sandbox, "_which_docker", lambda: None)
    sandbox.reset_cache()

    agent = db.with_session(store.create_agent, name="Sandboxed")
    outcome = await tools.execute(_context(agent), "run_shell", {"command": "echo hi"})
    assert outcome.startswith("[error] run_shell:")
    assert "docker" in outcome and "Settings" in outcome
    assert "exit_code" not in outcome


async def test_run_shell_reports_a_stopped_daemon_clearly(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config.update_settings({"shell_backend": "docker", "approval_mode": "off"})
    monkeypatch.setattr(sandbox, "_which_docker", lambda: "/usr/bin/docker")
    monkeypatch.setattr(
        sandbox,
        "_probe",
        lambda: (False, "Docker is installed but not usable: the daemon is not responding", ""),
    )
    sandbox.reset_cache()

    agent = db.with_session(store.create_agent, name="Sandboxed")
    outcome = await tools.execute(_context(agent), "run_shell", {"command": "echo hi"})
    assert "not usable" in outcome and outcome.startswith("[error]")


async def test_an_unavailable_sandbox_notifies_once(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentdesk.events import bus

    config.update_settings({"shell_backend": "docker", "approval_mode": "off"})
    monkeypatch.setattr(sandbox, "_which_docker", lambda: None)
    sandbox.reset_cache()
    bus.bind_loop(asyncio.get_running_loop())
    queue = bus.subscribe()
    agent = db.with_session(store.create_agent, name="Sandboxed")
    try:
        await tools.execute(_context(agent), "run_shell", {"command": "echo one"})
        await tools.execute(_context(agent), "run_shell", {"command": "echo two"})
    finally:
        bus.unsubscribe(queue)

    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    notifications = [e for e in events if e["type"] == "notify"]
    assert len(notifications) == 1, "the same sandbox problem must not be announced twice"
    assert notifications[0]["level"] == "error"


# --------------------------------------------------------------------------- #
# The local backend and the endpoint
# --------------------------------------------------------------------------- #


async def test_the_docker_path_runs_the_argv_it_built(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a stand-in for the docker binary, the sandbox branch really executes.

    ``/bin/echo`` prints the argv it was handed, which proves the command is passed as a
    list (no shell, so no quoting to get wrong) and that the result is reported normally.
    """
    config.update_settings({"shell_backend": "docker", "approval_mode": "off"})
    monkeypatch.setattr(sandbox, "_which_docker", lambda: "/bin/echo")
    monkeypatch.setattr(sandbox, "_probe", lambda: (True, "", "27.1.1"))
    sandbox.reset_cache()

    agent = db.with_session(store.create_agent, name="Sandboxed")
    outcome = await tools.execute(_context(agent), "run_shell", {"command": "echo hello world"})
    assert "exit_code: 0" in outcome
    assert "run --rm -i" in outcome
    assert "sh -lc echo hello world" in outcome
    assert ":/workspace" in outcome


async def test_the_local_backend_still_runs_commands(data_dir: Path) -> None:
    config.update_settings({"shell_backend": "local", "approval_mode": "off"})
    agent = db.with_session(store.create_agent, name="Local")
    outcome = await tools.execute(_context(agent), "run_shell", {"command": "echo sandbox-off"})
    assert "sandbox-off" in outcome and "exit_code: 0" in outcome


def test_the_sandbox_endpoint(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "_which_docker", lambda: None)
    sandbox.reset_cache()
    payload = client.get("/api/system/sandbox").json()
    assert payload["docker_available"] is False
    assert payload["docker_version"] is None
    assert payload["backend"] == "local"
    assert payload["image"] == "python:3.12-slim"
    assert "docker" in payload["error"]

    monkeypatch.setattr(sandbox, "_probe", lambda: (True, "", "27.1.1"))
    sandbox.reset_cache()
    config.update_settings({"shell_backend": "docker"})
    payload = client.get("/api/system/sandbox").json()
    assert payload == {
        "docker_available": True,
        "docker_version": "27.1.1",
        "backend": "docker",
        "image": "python:3.12-slim",
        "network": "none",
        "error": None,
    }
