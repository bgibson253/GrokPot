"""Regression checks for uncapped execution; isolated data and fake providers only."""
import asyncio
import inspect
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentdesk import config, db, schemas, store
from agentdesk.providers.base import LLMReply
from agentdesk.providers.claude_provider import ClaudeProvider
from agentdesk.runtime import agent_context, agent_runner, claudecode, codexserver, tools


def test_saved_legacy_caps_are_ignored(data_dir):
    path = config.settings_path()
    saved = json.loads(path.read_text())
    saved.update(max_iterations=1, claude_max_turns=1, claude_turn_timeout=1)
    path.write_text(json.dumps(saved))
    settings = config.load_settings(force=True)
    for key in ("max_iterations", "claude_max_turns", "claude_turn_timeout"):
        assert key not in settings.model_dump()
        assert key not in schemas.SettingsPatch.model_fields
    assert settings.default_model == saved["default_model"]


@pytest.mark.parametrize("email_agent", [False, True])
async def test_native_tools_continue_past_both_old_caps_and_stop_after_finish(data_dir, monkeypatch, email_agent):
    agent = db.with_session(store.create_agent, name="Long native task", model="mock:mock")
    if email_agent:
        config.update_settings({"email_agent_id": agent["id"]})
    task = db.with_session(store.create_task, agent["id"], "Long task", "Finish it.")
    monkeypatch.setattr(agent_runner, "_system_prompt", AsyncMock(return_value="Finish the task."))
    monkeypatch.setattr(agent_runner.checkpoints, "take_for_task", AsyncMock())
    # Real tool dispatch/journaling; only the provider is a fake.
    async def provider(*args):
        execute = agent_context.get_tool_executor()
        for i in range(155):
            result = await execute("list_skills", {}, str(i))
            assert not result.startswith("[error]")
        assert await execute("finish", {"result": "All 155 calls completed."}, "done") == "All 155 calls completed."
        assert "already finished" in await execute("list_skills", {}, "late")
        return LLMReply(text="Provider returned."), "default", None
    monkeypatch.setattr(agent_runner.failover, "chat_with_failover", provider)
    assert await agent_runner.execute_task(task["id"], agent["id"]) == "All 155 calls completed."
    assert db.with_session(store.get_task, task["id"])["status"] == "done"


async def test_uncapped_runner_still_cancels(data_dir, monkeypatch):
    # Exercise user cancellation, independent of earlier app-shutdown fixtures.
    monkeypatch.setattr(agent_runner.orchestrator, "shutting_down", False)
    agent = db.with_session(store.create_agent, name="Cancelable", model="mock:mock")
    task = db.with_session(store.create_task, agent["id"], "Cancel", "Wait.")
    entered = asyncio.Event()
    async def provider(*args):
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(agent_runner, "_system_prompt", AsyncMock(return_value="Wait."))
    monkeypatch.setattr(agent_runner.checkpoints, "take_for_task", AsyncMock())
    monkeypatch.setattr(agent_runner.failover, "chat_with_failover", provider)
    running = asyncio.create_task(agent_runner.execute_task(task["id"], agent["id"]))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert db.with_session(store.get_task, task["id"])["status"] == "cancelled"
    finally:
        if not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)


async def test_codex_has_no_default_deadline_but_remains_cancelable(monkeypatch):
    assert inspect.signature(codexserver.run_turn).parameters["timeout"].default is None
    def unexpected_clock():
        raise AssertionError("An uncapped turn must not consult a deadline")
    monkeypatch.setattr(codexserver, "time", SimpleNamespace(monotonic=unexpected_clock))
    queue = asyncio.Queue()
    await queue.put({"method": codexserver.N_TURN_COMPLETED, "params": {"turn": {"id": "turn", "status": "completed"}}})
    result = await codexserver._collect_turn(queue, "thread", "turn", None, None)
    assert result.status == "completed"
    running = asyncio.create_task(codexserver._collect_turn(queue, "thread", "turn", None, None))
    await asyncio.sleep(0)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running


async def test_claude_adapter_does_not_pass_legacy_caps(data_dir, monkeypatch):
    config.update_settings({"claude_max_turns": 1, "claude_turn_timeout": 1})
    run = AsyncMock(return_value=claudecode.TurnResult(text="Complete."))
    monkeypatch.setattr(claudecode, "run_turn", run)
    result = await ClaudeProvider().chat("fixture", "Finish.", [{"role": "user", "content": "Work"}])
    assert result.text == "Complete."
    assert "timeout" not in run.call_args.kwargs
    assert "max_turns" not in run.call_args.kwargs


async def test_claude_sdk_options_omit_max_turns(data_dir, monkeypatch):
    options_seen = {}
    def options(**kwargs):
        options_seen.update(kwargs)
        return SimpleNamespace(**kwargs)
    class Client:
        def __init__(self, options): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def query(self, prompt): pass
        async def receive_response(self):
            yield type("ResultMessage", (), {"result": "Finished.", "is_error": False})()
    sdk = SimpleNamespace(ClaudeAgentOptions=options, ClaudeSDKClient=Client)
    monkeypatch.setattr(claudecode, "_sdk", lambda: sdk)
    monkeypatch.setattr(claudecode, "binary", lambda: SimpleNamespace(argv=["fake-claude"]))
    monkeypatch.setattr(claudecode, "signed_in", lambda: True)
    monkeypatch.setattr(claudecode, "_mcp_tools", lambda *args: (None, []))
    monkeypatch.setattr(claudecode, "publish", lambda: None)
    result = await claudecode.run_turn("Work", model="fixture", cwd=str(data_dir))
    assert result.text == "Finished."
    assert "max_turns" not in options_seen
    assert options_seen["permission_mode"] == "default"
    assert callable(options_seen["can_use_tool"])
    assert options_seen["setting_sources"] == ["project"]
    assert json.loads(options_seen["settings"]) == {"disableAllHooks": True}
