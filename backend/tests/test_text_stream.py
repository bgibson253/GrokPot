"""Real chunk publication, attempt separation and offline adapter wiring."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentdesk import db, store
from agentdesk.providers.base import LLMReply, ProviderError
from agentdesk.providers.chatgpt_provider import ChatGPTProvider
from agentdesk.providers import openai_provider, anthropic_provider
from agentdesk.runtime import agent_context, budget, codexserver, journal, text_stream


def deltas():
    return [e for e in db.with_session(journal.events_since)["events"] if e["type"] == "trace_delta"]


async def test_chunks_are_live_durable_and_coalesced(data_dir):
    with text_stream.capture(agent_id=1, task_id=2, project_id=None):
        receive = text_stream.callback()
        receive("Hello")
        receive(" world")
        await asyncio.sleep(0.08)
        live = deltas()
        assert len(live) == 1 and live[0]["text"] == "Hello world"
        assert live[0]["reset"] and live[0]["status"] == "streaming"
        receive("!")
    rows = deltas()
    assert len(rows) == 2
    assert rows[1]["status"] == "complete" and rows[1]["text"] == "!"
    assert not rows[1]["reset"]
    assert rows[1]["stream_id"] == rows[0]["stream_id"]
    assert rows[1]["seq"] > rows[0]["seq"]
    assert text_stream.callback() is None
    receive("late callback")
    assert len(deltas()) == 2


async def test_cancel_flushes_and_retry_replaces_partial_preview(data_dir):
    with pytest.raises(asyncio.CancelledError):
        with text_stream.capture(agent_id=1, task_id=2, project_id=None):
            text_stream.callback()("partial")
            raise asyncio.CancelledError
    with text_stream.capture(agent_id=1, task_id=2, project_id=None):
        text_stream.callback()("replacement")
    rows = deltas()
    assert [row["status"] for row in rows] == ["incomplete", "complete"]
    assert all(row["reset"] for row in rows)
    assert len({row["stream_id"] for row in rows}) == 2


async def test_buffered_provider_emits_no_artificial_chunks(data_dir):
    with text_stream.capture(agent_id=1, task_id=2, project_id=None):
        pass
    assert deltas() == []


async def test_concurrent_streams_keep_task_identity(data_dir):
    async def run(task_id):
        with text_stream.capture(agent_id=task_id, task_id=task_id, project_id=None):
            text_stream.callback()(str(task_id))
            await asyncio.sleep(0)
            text_stream.callback()(str(task_id))
    await asyncio.gather(run(1), run(2))
    assert {row["task_id"]: row["text"] for row in deltas()} == {1: "11", 2: "22"}


async def test_budget_attempt_forwards_codex_chunks_without_network(data_dir, monkeypatch):
    agent = db.with_session(store.create_agent, name="Stream acceptance", model="chatgpt:test")
    task = db.with_session(store.create_task, agent["id"], "Stream", "Say hello")
    monkeypatch.setattr(codexserver, "rate_limits", lambda: {})

    async def turn(prompt, **kwargs):
        assert kwargs["on_text"] is not None
        kwargs["on_text"]("live text")
        return SimpleNamespace(status="completed", text="live text", items=[], usage={})

    monkeypatch.setattr(codexserver, "run_turn", turn)
    with agent_context.calling(agent=agent, task_id=task["id"]):
        reply = await budget.invoke(ChatGPTProvider(), "test", "test", [], [],
                                    provider_name="chatgpt", account="default", agent=agent)
    assert reply.text == "live text" and reply.accounted
    row, = deltas()
    assert row["task_id"] == task["id"] and row["text"] == reply.text


class FakeStream:
    def __init__(self, chunks):
        self.chunks = iter(chunks)
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            chunk = next(self.chunks)
        except StopIteration:
            raise StopAsyncIteration
        if isinstance(chunk, BaseException):
            raise chunk
        return chunk

    async def close(self):
        self.closed = True


def chunk(text=None, *, calls=None, finish=None, usage=None):
    return SimpleNamespace(usage=usage, choices=[SimpleNamespace(
        index=0, finish_reason=finish, delta=SimpleNamespace(content=text, tool_calls=calls))])


async def test_openai_stream_preserves_tools_usage_and_completion(data_dir):
    stream = FakeStream([
        chunk("hello ", calls=[SimpleNamespace(index=0, id="call-1", function=SimpleNamespace(name="read_file", arguments='{"path":'))]),
        chunk("world", calls=[SimpleNamespace(index=0, id=None, function=SimpleNamespace(name=None, arguments='"x"}'))]),
        chunk(finish="tool_calls", usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10)),
    ])
    create = AsyncMock(return_value=stream)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    with text_stream.capture(agent_id=1, task_id=2, project_id=None):
        reply = await openai_provider.complete(client, "test", "system", [], None)
    assert create.call_args.kwargs["stream"] is True and stream.closed
    assert reply.text == "hello world"
    assert reply.tool_calls[0].id == "call-1" and reply.tool_calls[0].arguments == {"path": "x"}
    assert reply.usage == {"input_tokens": 20, "output_tokens": 10}
    assert reply.stop_reason == "tool_calls"
    assert deltas()[0]["text"] == reply.text


@pytest.mark.parametrize("ending", [None, asyncio.CancelledError()])
async def test_openai_incomplete_stream_never_returns_success(data_dir, ending):
    stream = FakeStream([chunk("partial"), *([ending] if ending is not None else [])])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=stream))))
    with pytest.raises((ProviderError, asyncio.CancelledError)):
        with text_stream.capture(agent_id=1, task_id=2, project_id=None):
            await openai_provider.complete(client, "test", "system", [], None)
    assert stream.closed and deltas()[0]["status"] == "incomplete"


async def test_anthropic_stream_uses_sdk_final_message(data_dir, monkeypatch):
    response = SimpleNamespace(content=[SimpleNamespace(type="text", text="hello world")],
                               stop_reason="end_turn", usage=SimpleNamespace(input_tokens=3, output_tokens=2))
    class Manager:
        text_stream = FakeStream(["hello ", "world"])
        closed = False
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            self.closed = True
        async def get_final_message(self):
            return response
    manager = Manager()
    provider = anthropic_provider.AnthropicProvider()
    monkeypatch.setattr(provider, "_client", lambda: SimpleNamespace(messages=SimpleNamespace(stream=lambda **kwargs: manager)))
    with text_stream.capture(agent_id=1, task_id=2, project_id=None):
        reply = await provider.chat("test", "system", [], None)
    assert manager.closed and reply.text == "hello world" and reply.usage["output_tokens"] == 2
    assert deltas()[0]["text"] == reply.text
