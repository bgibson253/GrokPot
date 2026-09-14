"""Context compaction and the iteration budget (SPEC-v3 §3)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agentdesk import config, db, store
from agentdesk.providers import registry
from agentdesk.providers.base import LLMProvider, LLMReply, ToolCall
from agentdesk.runtime import compaction
from agentdesk.runtime.inbox import orchestrator


class ScriptedProvider(LLMProvider):
    """Emits a long ``run_shell`` result over and over, then finishes on demand."""

    name = "scripted"

    def __init__(self, turns: int) -> None:
        self.turns = turns
        self.calls = 0
        self.seen: list[list[dict[str, Any]]] = []
        self.summary_requests = 0
        #: The tool it calls on every turn — swapped by the end-to-end test.
        self.tool: tuple[str, dict[str, Any]] = ("list_files", {"path": "."})

    def configured(self) -> bool:
        return True

    async def chat(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMReply:
        if tools is None:  # the compaction summary call passes no tools
            self.summary_requests += 1
            return LLMReply(text="Ran the report script a few times; nothing failed yet.")
        self.calls += 1
        self.seen.append([dict(m) for m in messages])
        if self.calls > self.turns:
            return LLMReply(text="All done.")
        name, arguments = self.tool
        return LLMReply(
            text="", tool_calls=[ToolCall(id=f"c{self.calls}", name=name, arguments=dict(arguments))]
        )


def _conversation(tool_results: int, chars: int) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [{"role": "user", "content": "Investigate the thing."}]
    for index in range(tool_results):
        messages.append(
            {
                "role": "assistant",
                "content": f"step {index}",
                "tool_calls": [{"id": f"c{index}", "name": "run_shell", "arguments": {}}],
            }
        )
        messages.append(
            {"role": "tool", "tool_call_id": f"c{index}", "name": "run_shell", "content": "x" * chars}
        )
    return messages


def test_estimate_is_about_four_characters_per_token() -> None:
    messages = [{"role": "user", "content": "a" * 4000}]
    assert compaction.estimate_tokens(messages) == 1000
    assert compaction.estimate_tokens(messages, "b" * 400) == 1100


def test_should_compact_respects_the_budget_and_the_gap(data_dir: Path) -> None:
    config.update_settings({"context_budget_tokens": 1000})
    small = [{"role": "user", "content": "hi"}]
    big = _conversation(10, 2000)
    assert compaction.should_compact(small) is False
    assert compaction.should_compact(big) is True
    assert compaction.should_compact(big, iteration=4, last_iteration=3) is False, (
        "no more than one compaction per three iterations"
    )
    assert compaction.should_compact(big, iteration=6, last_iteration=3) is True


async def test_compact_shrinks_older_tool_output_and_keeps_the_shape(data_dir: Path) -> None:
    db.with_session(store.ensure_core_agents)
    agent = db.with_session(store.create_agent, name="Compacted")
    provider = ScriptedProvider(turns=0)
    messages = _conversation(10, 5_000)
    before = compaction.estimate_tokens(messages)

    compacted = await compaction.compact(messages, provider, "scripted", "", agent_id=agent["id"])
    after = compaction.estimate_tokens(compacted)

    assert after < before / 2
    assert compacted[0] == messages[0], "the first user message is kept verbatim"
    assert compacted[1]["role"] == "assistant" and compacted[1]["content"].startswith("Progress so far")
    assert compacted[-6:] == messages[-6:], "the last six turns are untouched"

    placeholders = [m for m in compacted if str(m.get("content", "")).startswith("[compacted:")]
    assert placeholders, "older tool output should have been replaced"
    assert "run_shell output, 5000 chars" in placeholders[0]["content"]
    # Every tool result still answers a call, so a strict provider still accepts this.
    for message in compacted:
        if message.get("role") == "tool":
            assert message["tool_call_id"]

    traces = db.with_session(store.list_traces, agent["id"])
    entry = next(t for t in traces if t["kind"] == "compaction")
    assert entry["meta"]["before_tokens"] == before
    assert entry["meta"]["after_tokens"] == after


async def test_a_short_conversation_is_returned_unchanged(data_dir: Path) -> None:
    provider = ScriptedProvider(turns=0)
    messages = _conversation(2, 100)
    assert await compaction.compact(messages, provider, "scripted", "s") is messages
    assert provider.summary_requests == 0


async def test_the_runner_compacts_a_long_tool_transcript(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """End to end: a provider that keeps producing huge tool output stays inside budget."""
    from agentdesk.runtime import agent_runner

    config.update_settings({"context_budget_tokens": 6_000, "max_iterations": 12})
    db.with_session(store.ensure_core_agents)
    agent = db.with_session(store.create_agent, name="Chatty", model="scripted:big")

    # A file of a known size, so each `read_file` result adds exactly 6 000 characters
    # (1 500 tokens) to the transcript — the budget is crossed on the fifth turn.
    workspace = config.get_settings().resolved_workspace_root() / "shared"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "big.txt").write_text("x" * 6_000)

    provider = ScriptedProvider(turns=8)
    provider.tool = ("read_file", {"path": "big.txt"})
    monkeypatch.setattr(registry, "resolve", lambda spec, agent=None: (provider, "big"))

    try:
        _, result = await agent_runner.run_task_now(
            agent["id"], "Look around", "Keep listing files.", timeout=30.0
        )
    finally:
        await orchestrator.shutdown()

    assert result == "All done."
    assert provider.summary_requests == 0, "task compaction must not make unreserved provider calls"
    traces = db.with_session(store.list_traces, agent["id"])
    assert any(t["kind"] == "compaction" for t in traces)
    # The last prompt the provider saw must be smaller than the raw transcript would be.
    last = provider.seen[-1]
    assert any(str(m.get("content", "")).startswith("[compacted:") for m in last)


async def test_legacy_step_limit_is_ignored_without_wrap_up_nudges(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentdesk.runtime import agent_runner

    config.update_settings({"max_iterations": 5, "context_budget_tokens": 500_000})

    db.with_session(store.ensure_core_agents)
    agent = db.with_session(store.create_agent, name="Loopy")
    provider = ScriptedProvider(turns=8)
    monkeypatch.setattr(registry, "resolve", lambda spec, agent=None: (provider, "loop"))
    try:
        _, result = await agent_runner.run_task_now(agent["id"], "Spin", "Spin forever", timeout=30.0)
    finally:
        await orchestrator.shutdown()

    assert provider.calls == 9
    assert result == "All done."
    nudges = [
        m
        for turn in provider.seen
        for m in turn
        if m.get("role") == "user" and "near the step limit" in str(m.get("content"))
    ]
    assert not nudges, "legacy limits must not pressure the agent to stop"
    traces = db.with_session(store.list_traces, agent["id"])
    assert not any(t["kind"] == "error" for t in traces)
