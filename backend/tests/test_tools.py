"""Tool behaviour that matters when a model misbehaves: timeouts and path limits."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest

from agentdesk import config, db, store
from agentdesk.runtime import tools


@pytest.fixture()
def worker(data_dir: Path) -> dict[str, Any]:
    config.update_settings({"approval_mode": "off"})
    project = db.with_session(store.create_project, "Toolbox", "Exercise the tools")
    return db.with_session(store.create_agent, name="Handy", project_id=project["id"])


async def test_run_shell_kills_the_whole_process_tree_on_timeout(worker: dict[str, Any]) -> None:
    """A backgrounded child must not outlive the timeout — nor hold the tool open.

    ``subprocess.run(timeout=…)`` kills only the shell and then blocks in
    ``communicate()`` until every grandchild closes the inherited pipe, so a command
    that spawns something in the background used to hang the agent and still run.
    """
    ctx = tools.ToolContext(agent=worker)
    marker = ctx.workspace() / "leaked.txt"
    command = f"(sleep 2; echo leaked > {marker!s}) & sleep 5"

    started = time.monotonic()
    output = await tools.execute(ctx, "run_shell", {"command": command, "timeout": 1})
    elapsed = time.monotonic() - started

    assert "[timeout]" in output
    assert elapsed < 4, f"run_shell blocked for {elapsed:.1f}s after the timeout"

    await asyncio.sleep(2.5)  # past the point where the background child would write
    assert not marker.exists(), "the backgrounded child survived the timeout"


async def test_run_shell_returns_output_and_exit_code(worker: dict[str, Any]) -> None:
    ctx = tools.ToolContext(agent=worker)
    output = await tools.execute(ctx, "run_shell", {"command": "echo hello && exit 3"})
    assert "exit_code: 3" in output
    assert "hello" in output
    assert "[timeout]" not in output


async def test_file_tools_cannot_leave_the_workspace(worker: dict[str, Any]) -> None:
    ctx = tools.ToolContext(agent=worker)
    workspace = ctx.workspace().resolve()

    assert "[error]" in await tools.execute(ctx, "write_file", {"path": "../escaped.txt", "content": "x"})
    assert "[error]" in await tools.execute(ctx, "write_file", {"path": "/tmp/escaped.txt", "content": "x"})
    assert "[error]" in await tools.execute(ctx, "read_file", {"path": "/etc/hostname"})
    assert "[error]" in await tools.execute(ctx, "read_file", {"path": "../../settings.json"})
    assert "[error]" in await tools.execute(ctx, "list_files", {"path": ".."})
    assert not (workspace.parent / "escaped.txt").exists()

    ok = await tools.execute(ctx, "write_file", {"path": "notes/inside.txt", "content": "fine"})
    assert "[error]" not in ok
    assert (workspace / "notes" / "inside.txt").read_text() == "fine"


async def test_unknown_tools_and_missing_arguments_are_reported_not_raised(
    worker: dict[str, Any],
) -> None:
    ctx = tools.ToolContext(agent=worker)
    assert "not available" in await tools.execute(ctx, "create_project", {"name": "x", "goal": "y"})
    assert "not available" in await tools.execute(ctx, "no_such_tool", {})
    assert "[error]" in await tools.execute(ctx, "run_shell", {"command": "   "})
    assert "[error]" in await tools.execute(ctx, "web_fetch", {"url": "ftp://example.com"})
