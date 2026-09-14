"""Workflows (SPEC-v3 §27): the graph rules, the engine, the approvals and the API.

Everything here runs offline against the mock provider. Its two scripted workflow
behaviours are what makes that possible: an agent whose system prompt mentions a
"workflow step" answers ``Step done: <title>``, and the branch judge answers ``yes`` when
its question contains the word "yes".
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from agentdesk import config, db, store
from agentdesk.events import bus
from agentdesk.runtime import agent_runner, approvals, scheduler, tools, workflows
from agentdesk.runtime.inbox import orchestrator

#: Any agent with this prompt reports every workflow step as done (mock provider).
STEP_PROMPT = "You are {name}. You run one workflow step at a time and report on it."

#: …and this one fails every task, so ``on_fail`` is testable without a network.
FLAKY_PROMPT = "You are Flaky, a workflow step worker. fail account `default`."

SCHEDULE = {"type": "schedule", "cron_expr": "0 9 * * 1"}


# --------------------------------------------------------------------------- #
# Fixtures & helpers
# --------------------------------------------------------------------------- #


@pytest.fixture()
async def wired(data_dir: Path) -> AsyncIterator[dict[str, Any]]:
    """A project with three step workers, and everything torn down afterwards."""
    config.update_settings({"approval_mode": "off", "approval_timeout_seconds": 30})
    bus.bind_loop(asyncio.get_running_loop())
    core = db.with_session(store.ensure_core_agents)
    project = db.with_session(store.create_project, "Newsletter", "Ship the weekly letter", "active")
    agents = {
        name: db.with_session(
            store.create_agent,
            name=name,
            project_id=project["id"],
            system_prompt=STEP_PROMPT.format(name=name),
        )
        for name in ("Alpha", "Beta", "Gamma")
    }
    try:
        yield {"project": project, "agents": agents, "core": core, "project_id": int(project["id"])}
    finally:
        await workflows.shutdown()
        await orchestrator.shutdown()
        await scheduler.service.shutdown()


@pytest.fixture()
async def app_client(wired: dict[str, Any]) -> AsyncIterator[httpx.AsyncClient]:
    from agentdesk.app import create_app

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        yield client


def node(node_id: str, kind: str, title: str, **extra: Any) -> dict[str, Any]:
    return {"id": node_id, "type": kind, "title": title, **extra}


def step(node_id: str, title: str, agent: str, instructions: str = "Do your part.", **extra: Any) -> dict[str, Any]:
    return node(node_id, "step", title, agent_name=agent, instructions=instructions, **extra)


def edge(source: str, target: str, label: str | None = None) -> dict[str, Any]:
    return {"id": f"{source}->{target}", "from": source, "to": target, "label": label}


def linear_graph(agents: tuple[str, str] = ("Alpha", "Beta")) -> dict[str, Any]:
    return {
        "nodes": [
            node("start", "start", "Start"),
            step("step-1", "Draft", agents[0], "Draft the letter."),
            step("step-2", "Review", agents[1], "Review the draft."),
            node("end", "end", "Done"),
        ],
        "edges": [edge("start", "step-1"), edge("step-1", "step-2"), edge("step-2", "end")],
    }


async def wait_for_run(run_id: int, statuses: set[str], timeout: float = 15.0) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        run = await db.run_db(store.get_workflow_run, run_id)
        if run is not None and run["status"] in statuses:
            return run
        await asyncio.sleep(0.02)
    run = await db.run_db(store.get_workflow_run, run_id)
    raise AssertionError(f"run {run_id} stayed {run and run['status']}, wanted one of {statuses}")


async def wait_for_node(run_id: int, node_id: str, statuses: set[str], timeout: float = 15.0) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        run = await db.run_db(store.get_workflow_run, run_id)
        state = ((run or {}).get("state") or {}).get("nodes") or {}
        if state.get(node_id, {}).get("status") in statuses:
            return run  # type: ignore[return-value]
        await asyncio.sleep(0.02)
    raise AssertionError(f"node {node_id} of run {run_id} never reached {statuses}")


async def wait_for_approval(tool: str, timeout: float = 10.0) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        for approval in await db.run_db(store.list_approvals, "pending"):
            if approval["tool"] == tool:
                return approval
        await asyncio.sleep(0.02)
    raise AssertionError(f"no pending {tool} approval")


async def tasks_of(agent: dict[str, Any]) -> list[dict[str, Any]]:
    """That agent's tasks, oldest first."""
    return list(reversed(await db.run_db(store.list_tasks, int(agent["id"]))))


# --------------------------------------------------------------------------- #
# 27.1 — the graph rules
# --------------------------------------------------------------------------- #


def test_validate_reports_what_is_wrong_with_a_graph() -> None:
    assert workflows.validate({}) == ["The workflow has no nodes — add a start and an end."]

    errors = workflows.validate(
        {"nodes": [node("only", "step", "Lonely")], "edges": []}
    )
    assert any("exactly one start" in e for e in errors)
    assert any("at least one end" in e for e in errors)
    assert any("Step 'Lonely' has no agent." in e for e in errors)

    unreachable = workflows.validate(
        {
            "nodes": [
                node("start", "start", "Start"),
                node("end", "end", "Done"),
                step("orphan", "Orphan", "Alpha"),
            ],
            "edges": [edge("start", "end")],
        }
    )
    assert unreachable == ["'Orphan' cannot be reached from the start."]

    cyclic = workflows.validate(
        {
            "nodes": [
                node("start", "start", "Start"),
                step("a", "A", "Alpha"),
                step("b", "B", "Beta"),
                node("end", "end", "Done"),
            ],
            "edges": [edge("start", "a"), edge("a", "b"), edge("b", "a"), edge("b", "end")],
        }
    )
    assert any("loop" in e for e in cyclic)

    branchless = workflows.validate(
        {
            "nodes": [
                node("start", "start", "Start"),
                node("pick", "branch", "Pick"),
                node("end", "end", "Done"),
            ],
            "edges": [edge("start", "pick"), edge("pick", "end")],
        }
    )
    assert any("no condition" in e for e in branchless)
    assert any("labelled 'yes' and 'no'" in e for e in branchless)

    assert workflows.validate(workflows.normalise(linear_graph())) == []


def test_normalise_assigns_ids_and_resolves_agents_by_name(wired: dict[str, Any]) -> None:
    agents = db.with_session(store.list_agents, wired["project_id"])
    raw = {
        "nodes": [
            {"type": "start"},
            {"type": "step", "agent_name": "alpha", "instructions": "Write it."},
            {"type": "end"},
        ],
        "edges": [{"from": "start-1", "to": "step-2"}, {"from": "step-2", "to": "end-3"}],
    }
    normalised = workflows.normalise(raw, agents)

    ids = [n["id"] for n in normalised["nodes"]]
    assert ids == ["start-1", "step-2", "end-3"]
    assert [n["title"] for n in normalised["nodes"]] == ["Start", "Step 2", "End"]
    resolved = normalised["nodes"][1]
    assert resolved["agent_id"] == wired["agents"]["Alpha"]["id"]
    assert resolved["agent_name"] == "Alpha"
    assert (resolved["on_fail"], resolved["retries"], resolved["position"]) == ("stop", 1, None)
    assert [e["id"] for e in normalised["edges"]] == ["e1", "e2"]
    assert workflows.validate(normalised) == []


def test_templates_build_starter_graphs_from_the_projects_agents(wired: dict[str, Any]) -> None:
    agents = db.with_session(store.list_agents, wired["project_id"])
    assert [t["id"] for t in workflows.TEMPLATES] == [
        "blank",
        "linear",
        "review-loop",
        "parallel-merge",
    ]
    for template in workflows.TEMPLATE_IDS:
        graph = workflows.template_graph(template, agents)
        assert workflows.validate(graph) == [], template
        assert all(n["position"] is None for n in graph["nodes"]), template

    review = workflows.template_graph("review-loop", agents)
    assert {n["type"] for n in review["nodes"]} == {"start", "step", "branch", "gate", "end"}
    parallel = workflows.template_graph("parallel-merge", agents)
    assert [n["id"] for n in parallel["nodes"] if n["type"] == "join"] == ["merge"]

    # No agents to own a step → the blank pipeline, which still validates.
    blank = workflows.template_graph("linear", [])
    assert [n["type"] for n in blank["nodes"]] == ["start", "end"]


# --------------------------------------------------------------------------- #
# 27.2 — the engine
# --------------------------------------------------------------------------- #


async def test_a_linear_run_passes_each_output_into_the_next_step(wired: dict[str, Any]) -> None:
    workflow = await workflows.create(wired["project_id"], name="Weekly letter", graph=linear_graph())
    run = await workflows.start_run(workflow["id"])
    assert run is not None and run["status"] == "queued"

    finished = await wait_for_run(run["id"], {"done", "failed", "cancelled"})
    assert finished["status"] == "done"
    state = finished["state"]
    assert [state["nodes"][n]["status"] for n in ("start", "step-1", "step-2", "end")] == ["done"] * 4
    assert state["current"] == []
    # Outputs in order, from the mock's canned per-step reply.
    assert list(state["outputs"]) == ["step-1", "step-2"]
    assert state["outputs"]["step-1"] == "Step done: Draft"
    assert state["outputs"]["step-2"] == "Step done: Review"

    # The second step's task carries the first step's output as context.
    beta_tasks = await tasks_of(wired["agents"]["Beta"])
    assert [t["title"] for t in beta_tasks] == ["Workflow Weekly letter · Review"]
    instructions = beta_tasks[0]["instructions"]
    assert instructions.startswith("Workflow step: Review")
    assert "Review the draft." in instructions
    assert "Context from previous steps:" in instructions
    assert "--- Draft ---\nStep done: Draft" in instructions
    assert instructions.endswith("Reply with the result of this step only.")
    assert state["nodes"]["step-2"]["task_id"] == beta_tasks[0]["id"]

    detail = await workflows.detail(workflow["id"])
    assert detail is not None
    assert detail["runs_count"] == 1
    assert detail["last_run"]["id"] == run["id"]
    assert detail["last_run_at"] is not None


async def test_parallel_steps_run_together_and_a_join_waits_for_both(wired: dict[str, Any]) -> None:
    graph = {
        "nodes": [
            node("start", "start", "Start"),
            step("left", "Left", "Alpha", "Research the left half."),
            step("right", "Right", "Beta", "Research the right half."),
            node("merge", "join", "Merge"),
            step("write", "Write-up", "Gamma", "Merge both halves."),
            node("end", "end", "Done"),
        ],
        "edges": [
            edge("start", "left"),
            edge("start", "right"),
            edge("left", "merge"),
            edge("right", "merge"),
            edge("merge", "write"),
            edge("write", "end"),
        ],
    }
    workflow = await workflows.create(wired["project_id"], name="Research", graph=graph)
    run = await workflows.start_run(workflow["id"])
    assert run is not None
    finished = await wait_for_run(run["id"], {"done", "failed", "cancelled"})

    assert finished["status"] == "done"
    nodes = finished["state"]["nodes"]
    assert all(nodes[n]["status"] == "done" for n in ("left", "right", "merge", "write", "end"))
    assert set(finished["state"]["outputs"]) == {"left", "right", "write"}

    # The join fed both branches into the write-up.
    written = (await tasks_of(wired["agents"]["Gamma"]))[0]["instructions"]
    assert "--- Left ---\nStep done: Left" in written
    assert "--- Right ---\nStep done: Right" in written


def branch_graph(condition: str) -> dict[str, Any]:
    return {
        "nodes": [
            node("start", "start", "Start"),
            step("draft", "Draft", "Alpha", "Draft it."),
            node("pick", "branch", "Ready?", condition=condition),
            step("publish", "Publish", "Beta", "Publish it."),
            step("revise", "Revise", "Gamma", "Revise it."),
            node("end", "end", "Done"),
        ],
        "edges": [
            edge("start", "draft"),
            edge("draft", "pick"),
            edge("pick", "publish", "yes"),
            edge("pick", "revise", "no"),
            edge("publish", "end"),
            edge("revise", "end"),
        ],
    }


@pytest.mark.parametrize(
    ("condition", "taken", "skipped"),
    [
        ("Does the review say yes to publishing?", "publish", "revise"),
        ("Is the draft still full of holes?", "revise", "publish"),
    ],
)
async def test_a_branch_takes_one_path_and_skips_the_other(
    wired: dict[str, Any], condition: str, taken: str, skipped: str
) -> None:
    workflow = await workflows.create(wired["project_id"], name="Decide", graph=branch_graph(condition))
    run = await workflows.start_run(workflow["id"])
    assert run is not None
    finished = await wait_for_run(run["id"], {"done", "failed", "cancelled"})

    assert finished["status"] == "done"
    nodes = finished["state"]["nodes"]
    assert nodes["pick"]["decision"] == ("yes" if taken == "publish" else "no")
    assert nodes[taken]["status"] == "done"
    assert nodes[skipped]["status"] == "skipped"
    assert nodes["end"]["status"] == "done"
    assert skipped not in finished["state"]["outputs"]


async def test_a_gate_waits_for_the_user_and_then_the_run_continues(wired: dict[str, Any]) -> None:
    graph = {
        "nodes": [
            node("start", "start", "Start"),
            step("draft", "Draft", "Alpha", "Draft it."),
            node("gate", "gate", "Publish the newsletter?"),
            step("publish", "Publish", "Beta", "Publish it."),
            node("end", "end", "Done"),
        ],
        "edges": [
            edge("start", "draft"),
            edge("draft", "gate"),
            edge("gate", "publish"),
            edge("publish", "end"),
        ],
    }
    workflow = await workflows.create(wired["project_id"], name="Publish", graph=graph)
    run = await workflows.start_run(workflow["id"])
    assert run is not None

    waiting = await wait_for_run(run["id"], {"waiting"})
    gate_state = waiting["state"]["nodes"]["gate"]
    assert gate_state["status"] == "waiting"
    approval = await wait_for_approval(workflows.GATE_TOOL)
    assert gate_state["approval_id"] == approval["id"]
    assert approval["arguments"]["title"] == "Publish the newsletter?"
    assert approval["arguments"]["run_id"] == run["id"]
    assert "Step done: Draft" in approval["arguments"]["summary"]
    assert approvals.reason_for(workflows.GATE_TOOL, approval["arguments"]) is None

    assert await approvals.decide(int(approval["id"]), "approved") is not None
    finished = await wait_for_run(run["id"], {"done", "failed", "cancelled"})
    assert finished["status"] == "done"
    assert finished["state"]["nodes"]["gate"]["decision"] == "approved"
    assert finished["state"]["nodes"]["publish"]["status"] == "done"


async def test_a_denied_gate_cancels_the_run(wired: dict[str, Any]) -> None:
    graph = {
        "nodes": [
            node("start", "start", "Start"),
            node("gate", "gate", "Send it?"),
            step("send", "Send", "Alpha", "Send it."),
            node("end", "end", "Done"),
        ],
        "edges": [edge("start", "gate"), edge("gate", "send"), edge("send", "end")],
    }
    workflow = await workflows.create(wired["project_id"], name="Send", graph=graph)
    run = await workflows.start_run(workflow["id"])
    assert run is not None
    await wait_for_run(run["id"], {"waiting"})
    approval = await wait_for_approval(workflows.GATE_TOOL)

    await approvals.decide(int(approval["id"]), "denied")

    finished = await wait_for_run(run["id"], {"done", "failed", "cancelled"})
    assert finished["status"] == "cancelled"
    assert finished["state"]["nodes"]["gate"]["decision"] == "denied"
    assert finished["state"]["nodes"]["send"]["status"] == "skipped"
    assert await tasks_of(wired["agents"]["Alpha"]) == []


async def test_on_fail_retries_the_step_and_then_stops_the_run(wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    # This tests workflow retry policy. Account outages now intentionally hold queued
    # work, so use a task-specific failure rather than a shared provider rate limit.
    from agentdesk.providers.base import ProviderError
    from agentdesk.providers.mock_provider import MockProvider
    original_fail = MockProvider._maybe_fail
    def task_failure(self, system):
        if FLAKY_PROMPT in system:
            raise ProviderError("Unsupported request for this step.", kind="bad_request")
        original_fail(self, system)
    monkeypatch.setattr(MockProvider, "_maybe_fail", task_failure)
    flaky = db.with_session(
        store.create_agent, name="Flaky", project_id=wired["project_id"], system_prompt=FLAKY_PROMPT
    )
    graph = {
        "nodes": [
            node("start", "start", "Start"),
            step("flaky", "Flaky bit", "Flaky", "Try it.", on_fail="retry", retries=1),
            step("after", "After", "Alpha", "Carry on."),
            node("end", "end", "Done"),
        ],
        "edges": [edge("start", "flaky"), edge("flaky", "after"), edge("after", "end")],
    }
    workflow = await workflows.create(wired["project_id"], name="Flaky pipeline", graph=graph)
    run = await workflows.start_run(workflow["id"])
    assert run is not None
    finished = await wait_for_run(run["id"], {"done", "failed", "cancelled"})

    assert finished["status"] == "failed"
    assert "Flaky bit" in finished["error"]
    assert finished["state"]["nodes"]["flaky"]["status"] == "failed"
    assert "[failed]" in finished["state"]["nodes"]["flaky"]["error"]
    assert finished["state"]["nodes"]["after"]["status"] == "skipped"
    # One attempt, then the single retry: two tasks and no more.
    assert len(await tasks_of(flaky)) == 2

    # `continue` keeps going instead, with the failed step marked red.
    graph["nodes"][1]["on_fail"] = "continue"
    forgiving = await workflows.create(wired["project_id"], name="Forgiving", graph=graph)
    second = await workflows.start_run(forgiving["id"])
    assert second is not None
    done = await wait_for_run(second["id"], {"done", "failed", "cancelled"})
    assert done["status"] == "done"
    assert done["state"]["nodes"]["flaky"]["status"] == "failed"
    assert done["state"]["nodes"]["after"]["status"] == "done"


async def test_a_step_whose_agent_is_gone_fails_the_run(wired: dict[str, Any]) -> None:
    """An `agent_name` is resolved at run time, so it can be a name nobody has yet."""
    graph = {
        "nodes": [
            node("start", "start", "Start"),
            step("ghosted", "Ghosted", "Ghost", "Nobody can do this."),
            node("end", "end", "Done"),
        ],
        "edges": [edge("start", "ghosted"), edge("ghosted", "end")],
    }
    workflow = await workflows.create(wired["project_id"], name="Ghosted", graph=graph)
    assert workflow["graph"]["nodes"][1]["agent_id"] is None
    assert workflow["graph"]["nodes"][1]["agent_name"] == "Ghost"

    run = await workflows.start_run(workflow["id"])
    assert run is not None
    finished = await wait_for_run(run["id"], {"done", "failed", "cancelled"})

    assert finished["status"] == "failed"
    assert "no agent 'Ghost'" in finished["state"]["nodes"]["ghosted"]["error"]


async def test_cancelling_a_run_stops_the_step_it_was_on(wired: dict[str, Any]) -> None:
    # A paused agent holds its task at the gate, so the step really is in flight.
    db.with_session(store.update_agent, wired["agents"]["Alpha"]["id"], paused=True)
    workflow = await workflows.create(wired["project_id"], name="Stoppable", graph=linear_graph())
    run = await workflows.start_run(workflow["id"])
    assert run is not None
    running = await wait_for_node(run["id"], "step-1", {"running"})
    task_id = int(running["state"]["nodes"]["step-1"]["task_id"])
    assert workflows.active_runs() == [run["id"]]

    cancelled = await workflows.cancel_run(run["id"])

    assert cancelled is not None and cancelled["status"] == "cancelled"
    assert cancelled["state"]["nodes"]["step-1"]["status"] == "failed"
    assert cancelled["state"]["nodes"]["step-2"]["status"] == "skipped"
    assert cancelled["finished_at"] is not None
    task = db.with_session(store.get_task, task_id)
    assert task is not None and task["status"] == "cancelled"
    assert workflows.active_runs() == []
    # Cancelling twice is a no-op, not an error.
    assert (await workflows.cancel_run(run["id"]))["status"] == "cancelled"
    assert await workflows.cancel_run(9999) is None


async def test_a_run_left_mid_flight_by_a_restart_is_settled_at_startup(wired: dict[str, Any]) -> None:
    """The engine task dies with the process, so the run must not stay 'running'."""
    workflow = await workflows.create(wired["project_id"], name="Interrupted", graph=linear_graph())
    stranded = db.with_session(
        store.create_workflow_run,
        workflow["id"],
        "manual",
        {"nodes": {"start": {"status": "done"}, "step-1": {"status": "running", "task_id": 1}}, "outputs": {}},
        "running",
    )
    assert stranded is not None

    assert await workflows.settle_orphaned_runs() == [stranded["id"]]

    settled = db.with_session(store.get_workflow_run, stranded["id"])
    assert settled is not None
    assert settled["status"] == "cancelled"
    assert "restarted" in settled["error"]
    assert settled["state"]["nodes"]["step-1"]["status"] == "failed"
    assert settled["finished_at"] is not None
    assert await workflows.settle_orphaned_runs() == []


async def test_the_websocket_sees_every_workflow_transition(wired: dict[str, Any]) -> None:
    queue = bus.subscribe()
    try:
        workflow = await workflows.create(wired["project_id"], name="Watched", graph=linear_graph())
        run = await workflows.start_run(workflow["id"])
        assert run is not None
        await wait_for_run(run["id"], {"done", "failed", "cancelled"})
        await asyncio.sleep(0.05)
    finally:
        bus.unsubscribe(queue)

    events: list[dict[str, Any]] = []
    while not queue.empty():
        events.append(queue.get_nowait())
    created = [e for e in events if e["type"] == "workflow"]
    runs = [e for e in events if e["type"] == "workflow_run"]
    assert created and created[0]["workflow"]["name"] == "Watched"
    assert len(runs) >= 4  # queued, running, then a save per node transition
    assert runs[-1]["run"]["status"] == "done"
    assert runs[-1]["run"]["workflow_id"] == workflow["id"]
    assert set(runs[-1]["run"]) == {
        "id",
        "workflow_id",
        "project_id",
        "status",
        "trigger",
        "state",
        "error",
        "started_at",
        "finished_at",
    }


# --------------------------------------------------------------------------- #
# 27.3 — schedules wait for the user
# --------------------------------------------------------------------------- #


async def test_an_administrator_schedule_waits_for_approval_then_registers(wired: dict[str, Any]) -> None:
    scheduler.service.start()
    workflow = await workflows.create(
        wired["project_id"],
        name="Monday letter",
        graph=linear_graph(),
        trigger=SCHEDULE,
        created_by="administrator",
    )
    job_id = scheduler.workflow_job_id(workflow["id"])
    assert workflow["schedule_approved"] is False
    assert workflow["trigger"] == {
        "type": "schedule",
        "cron_expr": "0 9 * * 1",
        "human_freq": "weekly Mon 09:00",
    }
    assert not scheduler.service.has_named(job_id)

    approval = await wait_for_approval(workflows.SCHEDULE_TOOL)
    assert approval["arguments"]["workflow_id"] == workflow["id"]
    assert approval["arguments"]["human_freq"] == "weekly Mon 09:00"
    assert approval["reason"] == "schedules recurring work"

    await approvals.decide(int(approval["id"]), "approved")

    approved = await workflows.detail(workflow["id"])
    assert approved is not None and approved["schedule_approved"] is True
    assert scheduler.service.has_named(job_id)

    # And the timer really starts a run.
    run = await workflows.fire_schedule(workflow["id"])
    assert run is not None and run["trigger"] == "schedule"
    await wait_for_run(run["id"], {"done", "failed", "cancelled"})


async def test_a_rejected_schedule_reverts_the_trigger_to_manual(wired: dict[str, Any]) -> None:
    scheduler.service.start()
    workflow = await workflows.create(
        wired["project_id"],
        name="Rejected letter",
        graph=linear_graph(),
        trigger=SCHEDULE,
        created_by="administrator",
    )
    approval = await wait_for_approval(workflows.SCHEDULE_TOOL)

    await approvals.decide(int(approval["id"]), "denied")

    reverted = await workflows.detail(workflow["id"])
    assert reverted is not None
    assert reverted["trigger"] == {"type": "manual"}
    assert reverted["schedule_approved"] is False
    assert not scheduler.service.has_named(scheduler.workflow_job_id(workflow["id"]))
    assert await workflows.fire_schedule(workflow["id"]) is None


async def test_a_paused_workflow_or_project_skips_its_schedule(wired: dict[str, Any]) -> None:
    scheduler.service.start()
    workflow = await workflows.create(
        wired["project_id"], name="Paused letter", graph=linear_graph(), trigger=SCHEDULE
    )
    assert workflow["schedule_approved"] is True  # the user made it, so it is live
    assert scheduler.service.has_named(scheduler.workflow_job_id(workflow["id"]))
    assert await workflows.sync_schedules() == [workflow["id"]]

    await workflows.set_status(workflow["id"], "paused")
    assert await workflows.fire_schedule(workflow["id"]) is None

    await workflows.set_status(workflow["id"], "active")
    db.with_session(store.update_project, wired["project_id"], status="paused")
    assert await workflows.fire_schedule(workflow["id"]) is None
    assert await db.run_db(store.list_workflow_runs, workflow["id"], 10) == []


async def test_schedule_cron_files_an_approval_instead_of_starting(wired: dict[str, Any]) -> None:
    """The Administrator's cron tool no longer switches a schedule on by itself."""
    scheduler.service.start()
    ctx = tools.ToolContext(agent=wired["core"]["administrator"])
    raw = await tools.execute(
        ctx,
        "schedule_cron",
        {"agent_name": "Alpha", "cron_expr": "0 9 * * *", "instructions": "Check the inbox."},
    )
    payload = json.loads(raw)
    assert payload["status"] == "awaiting your approval"
    assert payload["human_freq"] == "daily at 09:00"

    job = db.with_session(store.get_cron, payload["cron_id"])
    assert job is not None and job["approved"] is False and job["enabled"] is False
    assert not _cron_registered(payload["cron_id"])

    approval = await db.run_db(store.get_approval, payload["approval_id"])
    assert approval is not None and approval["tool"] == "schedule_cron"
    assert approval["arguments"]["agent"] == "Alpha"

    await approvals.decide(int(payload["approval_id"]), "approved")

    job = db.with_session(store.get_cron, payload["cron_id"])
    assert job is not None and job["approved"] is True and job["enabled"] is True
    assert _cron_registered(payload["cron_id"])


async def test_a_denied_cron_schedule_is_removed(wired: dict[str, Any]) -> None:
    scheduler.service.start()
    ctx = tools.ToolContext(agent=wired["core"]["administrator"])
    payload = json.loads(
        await tools.execute(
            ctx,
            "schedule_cron",
            {"agent_name": "Beta", "cron_expr": "*/15 * * * *", "instructions": "Poll."},
        )
    )

    await approvals.decide(int(payload["approval_id"]), "denied")

    assert db.with_session(store.get_cron, payload["cron_id"]) is None
    assert not _cron_registered(payload["cron_id"])


def _cron_registered(cron_id: int) -> bool:
    assert scheduler.service._scheduler is not None
    return scheduler.service._scheduler.get_job(f"cron-{cron_id}") is not None


# --------------------------------------------------------------------------- #
# 27.4 — the Administrator
# --------------------------------------------------------------------------- #


async def test_the_administrator_creates_a_workflow_through_its_tool(wired: dict[str, Any]) -> None:
    """A scripted task: the model calls `create_workflow`, the engine saves the graph."""
    payload = {
        "project_id": wired["project_id"],
        "name": "Scripted pipeline",
        "description": "Drafted by the Administrator.",
        "trigger": SCHEDULE,
        "nodes": [
            node("start", "start", "Start"),
            step("draft", "Draft", "Alpha", "Draft it."),
            node("gate", "gate", "Ship it?"),
            step("ship", "Ship", "Beta", "Ship it."),
            node("end", "end", "Done"),
        ],
        "edges": [edge("start", "draft"), edge("draft", "gate"), edge("gate", "ship"), edge("ship", "end")],
    }
    administrator = wired["core"]["administrator"]
    db.with_session(
        store.update_agent,
        administrator["id"],
        system_prompt=(
            "You are the Administrator. Set the project up: "
            f"create workflow `{json.dumps(payload)}`"
        ),
    )
    scheduler.service.start()

    _task, reply = await agent_runner.run_task_now(
        int(administrator["id"]), "Set up the pipeline", "Define the newsletter pipeline.", timeout=30.0
    )

    assert '"ok": true' in reply.lower()
    rows = await workflows.list_for_project(wired["project_id"])
    assert [w["name"] for w in rows] == ["Scripted pipeline"]
    created = rows[0]
    assert created["created_by"] == "administrator"
    assert [n["id"] for n in created["graph"]["nodes"]] == ["start", "draft", "gate", "ship", "end"]
    assert created["graph"]["nodes"][1]["agent_id"] == wired["agents"]["Alpha"]["id"]
    # The schedule it proposed is inert until the user allows it.
    assert created["schedule_approved"] is False
    assert "awaiting your approval" in reply
    approval = await wait_for_approval(workflows.SCHEDULE_TOOL)
    assert approval["arguments"]["workflow_id"] == created["id"]

    # Running it is one tool call away, and the graph's errors come back as data.
    ctx = tools.ToolContext(agent=administrator)
    started = json.loads(await tools.execute(ctx, "run_workflow", {"workflow_id": created["id"]}))
    assert started["ok"] is True
    await wait_for_run(int(started["run_id"]), {"waiting"})

    listed = json.loads(await tools.execute(ctx, "list_workflows", {"project_id": wired["project_id"]}))
    assert [w["name"] for w in listed] == ["Scripted pipeline"]
    assert listed[0]["runs"] == 1

    broken = json.loads(
        await tools.execute(
            ctx,
            "create_workflow",
            {"project_id": wired["project_id"], "name": "Broken", "nodes": [node("s", "start", "S")]},
        )
    )
    assert broken["ok"] is False
    assert any("at least one end" in e for e in broken["errors"])

    renamed = json.loads(
        await tools.execute(
            ctx, "update_workflow", {"workflow_id": created["id"], "name": "Renamed", "status": "paused"}
        )
    )
    assert renamed["name"] == "Renamed" and renamed["status"] == "paused"


async def test_the_plan_fallback_builds_a_workflow_from_the_plan_json(wired: dict[str, Any]) -> None:
    from agentdesk.runtime import administrator

    plan = {
        "name": "Inbox Triage",
        "goal": "Keep the inbox at zero.",
        "agents": [
            {"name": "Sorter", "role": "Sort mail", "recommended_tier": "fast", "rationale": "volume"},
            {"name": "Replier", "role": "Draft replies", "recommended_tier": "standard", "rationale": "writing"},
        ],
        "workflows": [
            {
                "name": "Daily triage",
                "description": "Sort, then reply behind a gate.",
                "trigger": {"type": "schedule", "cron_expr": "0 9 * * *"},
                "steps": [
                    {"title": "Sort", "agent": "Sorter", "instructions": "Label everything new."},
                    {
                        "title": "Reply",
                        "agent": "Replier",
                        "instructions": "Draft replies for anything urgent.",
                        "gate_before": True,
                    },
                ],
            },
            {"name": "  ", "steps": [{"title": "Nameless", "agent": "Sorter"}]},
        ],
    }
    text = "Here is the plan.\n\n```json\n" + json.dumps(plan) + "\n```"

    outcome = await administrator.apply_plan_fallback(text)

    assert outcome is not None
    assert [a["name"] for a in outcome["agents"]] == ["Sorter", "Replier"]
    # The entry without a name is skipped, not fatal.
    assert [w["name"] for w in outcome["workflows"]] == ["Daily triage"]
    built = outcome["workflows"][0]
    assert built["created_by"] == "administrator"
    assert [n["id"] for n in built["graph"]["nodes"]] == ["start", "step-1", "gate-2", "step-2", "end"]
    assert built["graph"]["nodes"][2]["title"] == "Approve: Reply"
    assert built["graph"]["nodes"][1]["agent_name"] == "Sorter"
    assert workflows.validate(built["graph"]) == []
    # A schedule the Administrator planned waits for the user.
    assert built["schedule_approved"] is False
    assert (await wait_for_approval(workflows.SCHEDULE_TOOL))["arguments"]["workflow_id"] == built["id"]


async def test_operate_agentdesk_drives_workflows(wired: dict[str, Any]) -> None:
    from agentdesk.runtime import operate

    workflow = await workflows.create(wired["project_id"], name="Operated", graph=linear_graph())
    ctx = tools.ToolContext(agent=wired["core"]["administrator"])

    async def call(action: str, **params: Any) -> dict[str, Any]:
        raw = await tools.execute(ctx, "operate_agentdesk", {"action": action, "params": params})
        assert not raw.startswith("[error]"), raw
        return json.loads(raw)

    assert {"list_workflows", "run_workflow", "pause_workflow", "resume_workflow", "delete_workflow"} <= set(
        operate.action_names()
    )
    assert operate.is_destructive("delete_workflow") is True

    listed = await call("list_workflows", project_id=wired["project_id"])
    assert [w["name"] for w in listed["workflows"]] == ["Operated"]
    assert listed["workflows"][0]["trigger"] == "manual"

    started = await call("run_workflow", workflow_id=workflow["id"])
    assert started["ok"] is True
    await wait_for_run(int(started["run_id"]), {"done", "failed", "cancelled"})

    paused = await call("pause_workflow", workflow_id=workflow["id"])
    assert paused["status"] == "paused"
    assert (await call("resume_workflow", workflow_id=workflow["id"]))["status"] == "active"

    deleted = await call("delete_workflow", workflow_id=workflow["id"])
    assert deleted == {"action": "delete_workflow", "ok": True, "deleted_workflow": workflow["id"], "name": "Operated"}
    assert await workflows.list_for_project(wired["project_id"]) == []
    assert (await call("run_workflow", workflow_id=workflow["id"]))["ok"] is False


def test_the_planning_prompt_asks_for_pipelines() -> None:
    from agentdesk.runtime import administrator, prompts

    assert prompts.workflows_section({"kind": "worker"}) == ""
    assert "create_workflow" in prompts.workflows_section({"kind": "administrator"})
    assert "gate" in administrator.planning_system_prompt({"kind": "administrator"})


# --------------------------------------------------------------------------- #
# 27.5 — the API
# --------------------------------------------------------------------------- #


async def test_the_api_covers_the_whole_workflow_lifecycle(
    app_client: httpx.AsyncClient, wired: dict[str, Any]
) -> None:
    project_id = wired["project_id"]
    templates = (await app_client.get("/api/workflows/templates")).json()
    assert [t["id"] for t in templates] == ["blank", "linear", "review-loop", "parallel-merge"]

    created = await app_client.post(
        f"/api/projects/{project_id}/workflows",
        json={"name": "From a template", "description": "Starter", "template": "linear"},
    )
    assert created.status_code == 200, created.text
    workflow = created.json()
    assert workflow["created_by"] == "user"
    assert workflow["status"] == "active"
    assert workflow["version"] == 1
    assert workflow["trigger"] == {"type": "manual"}
    assert workflow["runs_count"] == 0 and workflow["last_run"] is None
    assert [n["type"] for n in workflow["graph"]["nodes"]][0] == "start"
    assert set(workflow) == {
        "id",
        "project_id",
        "name",
        "description",
        "trigger",
        "graph",
        "status",
        "version",
        "created_by",
        "schedule_approved",
        "created_at",
        "updated_at",
        "last_run_at",
        "last_run",
        "runs_count",
    }

    listed = (await app_client.get(f"/api/projects/{project_id}/workflows")).json()
    assert [w["id"] for w in listed] == [workflow["id"]]
    assert (await app_client.get(f"/api/workflows/{workflow['id']}")).json()["name"] == "From a template"

    # A graph the editor has not saved yet, checked both ways.
    checked = await app_client.post(
        f"/api/workflows/{workflow['id']}/validate", json={"graph": {"nodes": [], "edges": []}}
    )
    assert checked.json() == {"ok": False, "errors": ["The workflow has no nodes — add a start and an end."]}
    good = await app_client.post(f"/api/workflows/{workflow['id']}/validate", json={"graph": linear_graph()})
    assert good.json() == {"ok": True, "errors": []}

    # Saving a new graph bumps the version; a schedule the user sets is live at once.
    saved = await app_client.put(
        f"/api/workflows/{workflow['id']}",
        json={"name": "Weekly letter", "graph": linear_graph(), "trigger": SCHEDULE},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["version"] == 2
    assert saved.json()["schedule_approved"] is True
    assert saved.json()["trigger"]["human_freq"] == "weekly Mon 09:00"

    refused = await app_client.put(
        f"/api/workflows/{workflow['id']}", json={"graph": {"nodes": [node("s", "start", "S")], "edges": []}}
    )
    assert refused.status_code == 400
    assert any("at least one end" in e for e in refused.json()["detail"]["errors"])
    assert (
        await app_client.put(f"/api/workflows/{workflow['id']}", json={"trigger": {"type": "schedule"}})
    ).status_code == 400

    # Pause / resume / schedule decisions.
    assert (await app_client.post(f"/api/workflows/{workflow['id']}/pause")).json()["status"] == "paused"
    assert (await app_client.post(f"/api/workflows/{workflow['id']}/resume")).json()["status"] == "active"
    rejected = await app_client.post(f"/api/workflows/{workflow['id']}/schedule/reject")
    assert rejected.json()["trigger"] == {"type": "manual"}
    resaved = await app_client.put(f"/api/workflows/{workflow['id']}", json={"trigger": SCHEDULE})
    assert resaved.json()["schedule_approved"] is True
    assert (await app_client.post(f"/api/workflows/{workflow['id']}/schedule/approve")).json()[
        "schedule_approved"
    ] is True

    # Run it, read the run back, and see it in the run history.
    run = (await app_client.post(f"/api/workflows/{workflow['id']}/run")).json()
    assert run["trigger"] == "manual"
    finished = await wait_for_run(run["id"], {"done", "failed", "cancelled"})
    assert finished["status"] == "done"
    fetched = (await app_client.get(f"/api/workflow-runs/{run['id']}")).json()
    assert fetched["state"]["outputs"]["step-1"] == "Step done: Draft"
    runs = (await app_client.get(f"/api/workflows/{workflow['id']}/runs?limit=5")).json()
    assert [r["id"] for r in runs] == [run["id"]]
    assert (await app_client.get(f"/api/workflows/{workflow['id']}")).json()["runs_count"] == 1

    # /api/state carries the summaries the Workflows tab lists.
    state = (await app_client.get("/api/state")).json()
    project = next(p for p in state["projects"] if p["id"] == project_id)
    assert project["workflows"] == [
        {
            "id": workflow["id"],
            "name": "Weekly letter",
            "status": "active",
            "trigger_type": "schedule",
            "schedule_approved": True,
            "last_run_status": "done",
        }
    ]

    # 404s and the delete.
    assert (await app_client.get("/api/workflows/999")).status_code == 404
    assert (await app_client.get("/api/workflow-runs/999")).status_code == 404
    assert (await app_client.post("/api/workflow-runs/999/cancel")).status_code == 404
    assert (await app_client.get("/api/projects/999/workflows")).status_code == 404
    assert (
        await app_client.post("/api/projects/999/workflows", json={"name": "Nowhere"})
    ).status_code == 404
    assert (
        await app_client.post(f"/api/projects/{project_id}/workflows", json={"name": "  "})
    ).status_code == 400

    deleted = await app_client.delete(f"/api/workflows/{workflow['id']}")
    assert deleted.json() == {"ok": True, "deleted": workflow["id"]}
    assert (await app_client.delete(f"/api/workflows/{workflow['id']}")).status_code == 404
    assert (await app_client.get(f"/api/projects/{project_id}/workflows")).json() == []
    assert await db.run_db(store.list_workflow_runs, workflow["id"], 10) == []


async def test_cancelling_through_the_api_and_deleting_a_project_clean_up(
    app_client: httpx.AsyncClient, wired: dict[str, Any]
) -> None:
    db.with_session(store.update_agent, wired["agents"]["Alpha"]["id"], paused=True)
    workflow = await workflows.create(wired["project_id"], name="Doomed", graph=linear_graph())
    run = (await app_client.post(f"/api/workflows/{workflow['id']}/run")).json()
    await wait_for_node(run["id"], "step-1", {"running"})

    cancelled = (await app_client.post(f"/api/workflow-runs/{run['id']}/cancel")).json()
    assert cancelled["status"] == "cancelled"

    removed = await app_client.delete(f"/api/projects/{wired['project_id']}")
    assert removed.status_code == 200
    assert removed.json()["workflow_ids"] == [workflow["id"]]
    assert db.with_session(store.list_workflows) == []
    assert db.with_session(store.get_workflow_run, run["id"]) is None
