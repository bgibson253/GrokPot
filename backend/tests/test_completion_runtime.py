"""Offline acceptance checks for durable execution, graph scheduling and budgets."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import func, select

from agentdesk import config, db, migrations, store
from agentdesk.app import create_app
from agentdesk.events import EventBus
from agentdesk.models import Trace
from agentdesk.providers.base import LLMReply, ToolCall
from agentdesk.runtime import agent_context, agent_runner, budget, control, graph, journal, tools
from agentdesk.runtime.inbox import orchestrator


@pytest.fixture()
async def runtime(data_dir, monkeypatch):
    await orchestrator.shutdown()
    monkeypatch.setattr(agent_runner, "_system_prompt", AsyncMock(return_value="Complete the task."))
    monkeypatch.setattr(agent_runner.checkpoints, "take_for_task", AsyncMock())
    agent = db.with_session(store.create_agent, name="Runtime acceptance", model="mock:mock")
    yield agent
    await orchestrator.shutdown()


def new_task(agent, **kwargs):
    return db.with_session(store.create_task, agent["id"], "Acceptance task", "Complete it.", **kwargs)


async def test_restart_keeps_task_id_and_does_not_repeat_uncertain_tool(runtime, monkeypatch):
    task = new_task(runtime)
    replies = iter([
        LLMReply(tool_calls=[ToolCall(id="side-effect", name="write_file", arguments={"path": "x", "content": "y"})]),
        LLMReply(text="Recovered without repeating the write."),
    ])
    calls = []

    async def provider(*args):
        return next(replies), "default", None

    async def interrupted_tool(ctx, name, arguments):
        calls.append(name)
        orchestrator.shutting_down = True
        raise asyncio.CancelledError

    monkeypatch.setattr(agent_runner.failover, "chat_with_failover", provider)
    monkeypatch.setattr(tools, "execute", interrupted_tool)
    with pytest.raises(asyncio.CancelledError):
        await agent_runner.execute_task(task["id"], runtime["id"])
    saved = db.with_session(store.get_task, task["id"])
    assert saved["status"] == "queued" and saved["resume"]
    orchestrator.shutting_down = False
    result = await agent_runner.execute_task(task["id"], runtime["id"])
    assert result == "Recovered without repeating the write."
    assert calls == ["write_file"]
    recovered = db.with_session(store.get_task, task["id"])
    assert recovered["id"] == task["id"] and recovered["status"] == "done"
    checkpoint = db.with_session(journal.last_checkpoint, task["id"])
    outputs = [m["content"] for m in checkpoint["messages"] if m["role"] == "tool"]
    assert len(outputs) == 1 and outputs[0].startswith("[interrupted]")
    assert db.with_session(journal.replay, task["id"])["final_text"] == result


async def test_restart_preserves_completed_tool_results(runtime, monkeypatch):
    task = new_task(runtime)
    attempts = 0
    received = []

    async def provider(spec, agent, system, messages, schemas):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return LLMReply(tool_calls=[ToolCall("done-once", "read_file", {"path": "x"})]), "default", None
        if attempts == 2:
            orchestrator.shutting_down = True
            raise asyncio.CancelledError
        received.extend(messages)
        return LLMReply(text="Finished."), "default", None

    executor = AsyncMock(return_value="Recorded tool output")
    monkeypatch.setattr(agent_runner.failover, "chat_with_failover", provider)
    monkeypatch.setattr(tools, "execute", executor)
    with pytest.raises(asyncio.CancelledError):
        await agent_runner.execute_task(task["id"], runtime["id"])
    orchestrator.shutting_down = False
    assert await agent_runner.execute_task(task["id"], runtime["id"]) == "Finished."
    executor.assert_awaited_once()
    assert any(m.get("tool_call_id") == "done-once" and m["content"] == "Recorded tool output" for m in received)


async def test_graph_orders_ready_tasks_and_enforces_project_cap(runtime, monkeypatch):
    project = db.with_session(store.create_project, name="Graph acceptance")
    db.with_session(store.update_project, project["id"], max_parallel_agents=1)
    agents = [db.with_session(store.create_agent, name=f"Worker {i}", project_id=project["id"], model="mock:mock") for i in range(3)]
    root = new_task(agents[0], priority=10)
    cheap = new_task(agents[1], priority=-10)
    dependent = new_task(agents[2], depends_on=[root["id"], cheap["id"]], priority=-100)
    order, active = [], set()

    async def execute(ident, aid):
        active.add(ident)
        assert len(active) == 1
        order.append(ident)
        await db.run_db(store.update_task, ident, "running")
        await asyncio.sleep(0)
        active.remove(ident)
        await db.run_db(store.update_task, ident, "done", "ok", True)
        return "ok"

    monkeypatch.setattr(agent_runner, "execute_task", execute)
    futures = [orchestrator.submit(row["id"], row["agent_id"]) for row in (dependent, root, cheap)]
    await asyncio.wait_for(asyncio.gather(*futures), 3)
    assert order == [cheap["id"], root["id"], dependent["id"]]


def test_graph_cycles_failure_policy_and_cross_project_refs(data_dir):
    project = db.with_session(store.create_project, name="Graph")
    agent = db.with_session(store.create_agent, name="Worker", project_id=project["id"])
    root = new_task(agent)
    child = new_task(agent, depends_on=[root["id"]], parent_task_id=root["id"])
    tolerant = new_task(agent, depends_on=[root["id"]], on_failure="continue")
    with pytest.raises(ValueError, match="cycle"):
        db.with_session(graph.set_graph, root["id"], [child["id"]])
    outsider = db.with_session(store.create_agent, name="Other")
    with pytest.raises(ValueError, match="same project"):
        new_task(outsider, depends_on=[root["id"]])
    db.with_session(store.update_task, root["id"], "failed", "failed", True)
    rows = {r["id"]: r for r in db.with_session(graph.readiness, [child["id"], tolerant["id"]])}
    assert rows[child["id"]]["status"] == "failed"
    assert rows[tolerant["id"]]["runnable"]


async def test_parent_cancellation_cascades_to_queued_descendants(runtime):
    parent = new_task(runtime)
    child = new_task(runtime, parent_task_id=parent["id"])
    grandchild = new_task(runtime, parent_task_id=child["id"])
    await control.cancel_task(parent["id"])
    assert [db.with_session(store.get_task, t["id"])["status"] for t in (parent, child, grandchild)] == ["cancelled"] * 3


async def test_pre_call_budget_refuses_provider_and_reservations_serialize(runtime, monkeypatch):
    from agentdesk.providers import pricing
    monkeypatch.setattr(pricing, "estimate_cost", lambda *args, **kwargs: 0.1)
    capped = new_task(runtime, budget_usd=0)
    provider = type("Stub", (), {"chat": AsyncMock(return_value=LLMReply(text="ok"))})()
    with agent_context.calling(agent=runtime, task_id=capped["id"]):
        with pytest.raises(budget.BudgetExceeded):
            await budget.invoke(provider, "mock", "", [], [], provider_name="mock", account="default", agent=runtime)
    provider.chat.assert_not_awaited()
    limited = new_task(runtime, budget_usd=0.15)
    results = await asyncio.gather(*(db.run_db(budget._reserve, limited["id"], "mock", "mock", 1, 1) for _ in range(2)), return_exceptions=True)
    assert sum(isinstance(r, dict) for r in results) == 1
    assert sum(isinstance(r, budget.BudgetExceeded) for r in results) == 1


def test_concurrent_writes_preserve_all_trace_rows(data_dir):
    agent = db.with_session(store.create_agent, name="Concurrency")
    task = new_task(agent)

    def write_batch(worker):
        for item in range(200):
            db.with_session(store.add_trace, agent_id=agent["id"], task_id=task["id"], kind="assistant", content=f"{worker}:{item}")

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write_batch, range(8)))
    assert db.with_session(lambda s: s.scalar(select(func.count()).select_from(Trace).where(Trace.task_id == task["id"]))) == 1600


async def test_migration_failure_is_atomic_and_health_remains_available(data_dir, monkeypatch):
    with db.engine().begin() as conn:
        conn.exec_driver_sql("PRAGMA user_version=1")
    db.reset()

    def fail(conn):
        conn.exec_driver_sql("CREATE TABLE incomplete_upgrade (id INTEGER)")
        raise RuntimeError("injected failure")

    monkeypatch.setattr(migrations, "MIGRATIONS", ((2, fail),))
    with pytest.raises(RuntimeError, match="injected failure"):
        db.init()
    with db._engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == 1
        assert not conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE name='incomplete_upgrade'").fetchall()
    assert list(data_dir.glob("agentdesk.db.bak-1*"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://127.0.0.1") as client:
        response = await client.get("/api/health")
        assert response.json()["schema"]["ok"] is False
        assert (await client.get("/api/state")).status_code == 503


async def test_event_recovery_survives_database_reopen(data_dir):
    bus = EventBus(durable=True)
    bus.bind_loop()
    queue = bus.subscribe()
    bus.publish("acceptance", value=1)
    first = await queue.get()
    bus.publish("acceptance", value=2)
    second = await queue.get()
    assert second["seq"] > first["seq"]
    db.reset()
    db.init()
    page = db.with_session(journal.events_since, first["seq"], 1, write=False)
    assert page["events"] == [second]
    assert page["latest_seq"] == second["seq"] and not page["reset_required"]


async def test_submission_during_readiness_query_is_not_lost(runtime, monkeypatch):
    first = new_task(runtime)
    second = new_task(runtime)
    entered, release = asyncio.Event(), asyncio.Event()
    original = db.run_db

    async def delayed(fn, *args, **kwargs):
        if fn is graph.readiness and not entered.is_set():
            entered.set()
            await release.wait()
        return await original(fn, *args, **kwargs)

    monkeypatch.setattr(db, 'run_db', delayed)
    one = orchestrator.submit(first['id'], runtime['id'])
    await asyncio.wait_for(entered.wait(), 2)
    two = orchestrator.submit(second['id'], runtime['id'])
    release.set()
    results = await asyncio.wait_for(asyncio.gather(one, two), 3)
    assert all(not result.startswith('[cancelled]') for result in results)
    assert all(db.with_session(store.get_task, t['id'])['status'] == 'done' for t in (first, second))


async def test_unknown_price_is_refused_before_dollar_capped_call(runtime, monkeypatch):
    from agentdesk.providers import pricing
    task = new_task(runtime, budget_usd=1)
    monkeypatch.setattr(pricing, 'estimate_cost', lambda *args: None)
    provider = type('Fake', (), {'chat': AsyncMock(return_value=LLMReply(text='no'))})()
    with agent_context.calling(agent=runtime, task_id=task['id']):
        with pytest.raises(budget.BudgetExceeded, match='known model pricing'):
            await budget.invoke(provider, 'unpriced', '', [], [], provider_name='unknown', account='default', agent=runtime)
    provider.chat.assert_not_awaited()


async def test_deleted_agent_cannot_dispatch_from_stale_readiness(runtime, monkeypatch):
    removed = new_task(runtime)
    survivor_agent = db.with_session(store.create_agent, name="Surviving dispatcher")
    survivor = new_task(survivor_agent)
    entered, release = asyncio.Event(), asyncio.Event()
    original = db.run_db

    async def delayed(fn, *args, **kwargs):
        rows = await original(fn, *args, **kwargs)
        if fn is graph.readiness and not entered.is_set():
            entered.set()
            await release.wait()
        return rows

    monkeypatch.setattr(db, "run_db", delayed)
    deleted_future = orchestrator.submit(removed["id"], runtime["id"])
    survivor_future = orchestrator.submit(survivor["id"], survivor_agent["id"])
    await asyncio.wait_for(entered.wait(), 2)
    assert await orchestrator.forget_agent(runtime["id"]) == [removed["id"]]
    release.set()
    assert "cancelled" in await asyncio.wait_for(deleted_future, 2)
    await asyncio.wait_for(survivor_future, 3)
    assert db.with_session(store.get_task, survivor["id"])["status"] == "done"
    assert db.with_session(store.get_task, removed["id"])["status"] == "queued"
    assert runtime["id"] not in orchestrator._workers
    assert not orchestrator._dispatch_task.done()


@pytest.mark.parametrize("same_project", [False, True])
async def test_administrator_assignment_inherits_parent_only_in_target_project(runtime, monkeypatch, same_project):
    import json
    from agentdesk.runtime import administrator

    core = db.with_session(store.ensure_core_agents)["administrator"]
    project = await administrator.create_project("New assignment project")
    target = db.with_session(store.create_agent, name="Assigned worker", project_id=project["id"])
    parent = new_task(target if same_project else core)
    ctx = tools.ToolContext(agent=core, task_id=parent["id"])
    monkeypatch.setattr(orchestrator, "submit", lambda *args: None)
    result = json.loads(await tools._assign_task(ctx, {
        "agent_name": target["name"], "title": "First project task", "instructions": "Work",
    }))
    child = db.with_session(store.get_task, result["task_id"])
    assert child["project_id"] == project["id"]
    assert child["parent_task_id"] == (parent["id"] if same_project else None)
    if not same_project:
        with pytest.raises(ValueError, match="same project"):
            await tools._assign_task(ctx, {"agent_name": target["name"], "parent_task_id": parent["id"]})


async def test_usage_rows_and_events_distinguish_unknown_from_zero_cost(runtime, monkeypatch):
    from agentdesk.runtime import usage

    published = []
    monkeypatch.setattr(usage.bus, "publish", lambda kind, **payload: published.append((kind, payload)))
    unknown = await usage.record(agent=runtime, provider="openai", model="unpriced-test-model",
                                 usage={"input_tokens": 50, "output_tokens": 10})
    free = await usage.record(agent=runtime, provider="mock", model="mock",
                              usage={"input_tokens": 50, "output_tokens": 10})
    assert unknown["cost_usd"] is None
    assert free["cost_usd"] == 0.0
    rows = {row["id"]: row for row in db.with_session(store.list_usage)}
    assert rows[unknown["id"]]["cost_usd"] is None
    assert rows[free["id"]]["cost_usd"] == 0.0
    assert [payload["cost_usd"] for kind, payload in published if kind == "usage"] == [None, 0.0]


async def test_parent_wait_releases_the_project_slot_for_children(runtime, monkeypatch):
    import json
    project = db.with_session(store.create_project, name="Fan out")
    db.with_session(store.update_project, project["id"], max_parallel_agents=1)
    parent_agent = db.with_session(store.create_agent, name="Parent", project_id=project["id"], kind="lead")
    parent = new_task(parent_agent, priority=-100)
    children = [new_task(db.with_session(store.create_agent, name=f"Child {i}", project_id=project["id"]), parent_task_id=parent["id"]) for i in range(3)]
    observed = []

    async def execute(ident, aid):
        await db.run_db(store.update_task, ident, "running")
        if ident == parent["id"]:
            ctx = tools.ToolContext(agent=parent_agent, task_id=ident)
            result = json.loads(await tools._wait_for_tasks(ctx, {"ids": [row["id"] for row in children], "timeout": 2}))
            assert all(row["status"] == "done" for row in result["tasks"])
        else:
            observed.append(ident)
        await db.run_db(store.update_task, ident, "done", "ok", True)
        return "ok"

    monkeypatch.setattr(agent_runner, "execute_task", execute)
    futures = [orchestrator.submit(row["id"], row["agent_id"]) for row in [parent, *children]]
    assert await asyncio.wait_for(asyncio.gather(*futures), 3) == ["ok"] * 4
    assert observed == [row["id"] for row in children]


@pytest.mark.parametrize("second_reason", ["", "max_tokens"])
async def test_truncated_reply_continues_once_without_running_partial_tools(runtime, monkeypatch, second_reason):
    task = new_task(runtime)
    request = AsyncMock(side_effect=[
        (LLMReply(text="First ", stop_reason="max_tokens", tool_calls=[ToolCall("partial", "write_file", {})]), "default", None),
        (LLMReply(text="second", stop_reason=second_reason), "default", None),
    ])
    executor = AsyncMock(side_effect=AssertionError("partial tool executed"))
    monkeypatch.setattr(agent_runner.failover, "chat_with_failover", request)
    monkeypatch.setattr(tools, "execute", executor)
    result = await agent_runner.execute_task(task["id"], runtime["id"])
    assert result.startswith("First second")
    assert ("[truncated]" in result) == bool(second_reason)
    assert request.await_count == 2
    executor.assert_not_awaited()
