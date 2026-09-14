"""Project Leads (SPEC-v3.7 §28).

The lead is the one agent a project always has: created first (so it owns the lowest id
and heads the tree), given the worker toolkit plus four project-scoped coordination tools,
and deliberately unable to create agents or reach outside its own project.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentdesk import config, db, store
from agentdesk.runtime import administrator, approvals, prompts, tools
from agentdesk.runtime.inbox import orchestrator

# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture()
def led_project(data_dir: Path) -> dict[str, Any]:
    """A project with a lead and two workers, made the way the Administrator makes them."""
    db.with_session(store.ensure_core_agents)
    project = db.with_session(store.create_project, "Beacon", "Ship the beacon", "active")
    lead = db.with_session(
        store.create_agent, name="Beacon Lead", kind="lead", project_id=project["id"]
    )
    scribe = db.with_session(store.create_agent, name="Scribe", project_id=project["id"])
    builder = db.with_session(store.create_agent, name="Builder", project_id=project["id"])
    return {"project": project, "lead": lead, "scribe": scribe, "builder": builder}


def _ctx(agent: dict[str, Any]) -> tools.ToolContext:
    return tools.ToolContext(agent=agent)


# --------------------------------------------------------------------------- #
# Creation order and project ordering
# --------------------------------------------------------------------------- #


def test_the_first_planned_agent_also_leads(client: TestClient) -> None:
    body = client.post("/api/projects", json={"name": "Atlas", "goal": "Map it"}).json()
    agents = body["agents"]
    planned = body["plan"]["json"]["agents"]
    assert len(agents) == len(planned)
    lead = agents[0]
    assert lead["kind"] == "lead"
    assert lead["name"] == planned[0]["name"]
    assert lead["role"] == planned[0]["role"]
    assert lead["recommended_tier"] == planned[0]["recommended_tier"]
    assert body["lead_agent_id"] == lead["id"]


def test_list_agents_and_state_put_the_lead_first(led_project: dict[str, Any], client: TestClient) -> None:
    project_id = led_project["project"]["id"]
    lead = led_project["lead"]

    # A lead created *after* its workers still leads the list.
    late = db.with_session(store.create_project, "Late", "", "active")
    late_lead = db.with_session(store.create_agent, name="W", project_id=late["id"]) and db.with_session(
        store.create_agent, name="Late Lead", kind="lead", project_id=late["id"]
    )
    assert [a["kind"] for a in db.with_session(store.list_agents, late["id"])] == ["lead", "worker"]
    assert late_lead["id"] > db.with_session(store.list_agents, late["id"])[1]["id"]

    assert [a["name"] for a in db.with_session(store.list_agents, project_id)] == [
        "Beacon Lead",
        "Scribe",
        "Builder",
    ]
    # The global list is still plain id order, so the two core agents stay at the top.
    every = db.with_session(store.list_agents)
    assert [a["kind"] for a in every[:2]] == ["concierge", "administrator"]

    state = client.get("/api/state").json()
    entry = next(p for p in state["projects"] if p["id"] == project_id)
    assert entry["lead_agent_id"] == lead["id"]
    assert entry["is_general"] is False
    assert entry["agents"][0]["id"] == lead["id"]

    detail = client.get(f"/api/projects/{project_id}").json()
    assert detail["agents"][0]["kind"] == "lead"
    assert detail["lead_agent_id"] == lead["id"]


def test_a_general_project_gets_no_lead(client: TestClient, data_dir: Path) -> None:
    body = client.post("/api/projects", json={"name": "Odds", "goal": "Loose ends", "general": True}).json()
    assert body["is_general"] is True
    assert body["lead_agent_id"] is None
    assert [a["kind"] for a in body["agents"]] == ["worker"] * len(body["agents"])

    # Adding a worker to it does not invent a lead either.
    added = client.post(f"/api/projects/{body['id']}/agents", json={"name": "Odd Job"})
    assert added.status_code == 200
    assert db.with_session(store.get_lead, body["id"]) is None

    # And asking for one is refused, by every route in.
    assert client.post(f"/api/projects/{body['id']}/lead").status_code == 409
    assert (
        client.post(f"/api/projects/{body['id']}/agents", json={"name": "Nope", "kind": "lead"}).status_code
        == 409
    )
    with pytest.raises(ValueError, match="general project"):
        db.with_session(store.create_agent, name="Nope", kind="lead", project_id=body["id"])


def test_a_second_lead_is_refused(led_project: dict[str, Any], client: TestClient) -> None:
    project_id = led_project["project"]["id"]

    with pytest.raises(ValueError, match="already has a Project Lead"):
        db.with_session(store.create_agent, name="Rival", kind="lead", project_id=project_id)

    refused = client.post(f"/api/projects/{project_id}/agents", json={"name": "Rival", "kind": "lead"})
    assert refused.status_code == 409
    assert "already has a Project Lead" in refused.json()["detail"]
    assert client.post(f"/api/projects/{project_id}/lead").status_code == 409

    # A lead needs a project at all.
    with pytest.raises(ValueError, match="needs a project"):
        db.with_session(store.create_agent, name="Floating", kind="lead")

    assert len(db.with_session(store.list_agents, project_id, "lead")) == 1


def test_deleting_the_lead_clears_the_pointer_and_one_can_be_recreated(
    led_project: dict[str, Any], client: TestClient
) -> None:
    project_id = led_project["project"]["id"]
    assert client.delete(f"/api/agents/{led_project['lead']['id']}").status_code == 200
    assert db.with_session(store.get_project, project_id)["lead_agent_id"] is None
    assert db.with_session(store.get_lead, project_id) is None

    again = client.post(f"/api/projects/{project_id}/lead")
    assert again.status_code == 200
    recreated = again.json()
    assert recreated["kind"] == "lead" and recreated["name"] == "Beacon Lead"
    assert db.with_session(store.get_project, project_id)["lead_agent_id"] == recreated["id"]


# --------------------------------------------------------------------------- #
# The lead's tools
# --------------------------------------------------------------------------- #


def test_a_lead_gets_the_worker_set_plus_coordination(led_project: dict[str, Any]) -> None:
    lead, worker = led_project["lead"], led_project["scribe"]
    lead_names = {s["name"] for s in tools.tools_for(lead)}
    worker_names = {s["name"] for s in tools.tools_for(worker)}

    assert worker_names < lead_names  # a strict superset of the worker toolkit
    assert lead_names - worker_names == {
        "assign_task",
        "get_status_summary",
        "list_workflows",
        "run_workflow",
    }
    # Planning stays the Administrator's.
    for name in ("create_agent", "create_project", "create_plan", "schedule_cron", "operate_agentdesk"):
        assert name not in lead_names
    assert "ask_administrator" in lead_names  # how it asks for more people

    # Plug-ins that a worker gets, a lead gets: same kinds list, same approval rules.
    from agentdesk.runtime import toolkit

    assert "lead" in toolkit.ALL_KINDS
    for name in ("git", "github", "browser"):
        entry = toolkit.entry(name)
        assert entry is not None and "lead" in entry.kinds
    assert approvals.reason_for("assign_task") is None
    assert store.DEFAULT_TOOL_KINDS == ("worker", "lead", "administrator")
    assert "lead" in store.VALID_TOOL_KINDS


async def test_a_lead_assigns_only_inside_its_own_project(led_project: dict[str, Any]) -> None:
    config.update_settings({"approval_mode": "off"})
    lead = led_project["lead"]
    other = db.with_session(store.create_project, "Elsewhere", "", "active")
    outsider = db.with_session(store.create_agent, name="Outsider", project_id=other["id"])

    started = await tools.execute(
        _ctx(lead), "assign_task", {"agent_name": "Scribe", "title": "Draft", "instructions": "Write it."}
    )
    payload = json.loads(started)
    assert payload["agent"] == "Scribe" and payload["status"] == "started"
    task = db.with_session(store.get_task, payload["task_id"])
    assert task["agent_id"] == led_project["scribe"]["id"]
    assert task["project_id"] == led_project["project"]["id"]

    refused = await tools.execute(
        _ctx(lead), "assign_task", {"agent_name": "Outsider", "title": "No", "instructions": "No."}
    )
    assert refused.startswith("[error]") and "your project" in refused
    assert db.with_session(store.list_tasks, outsider["id"]) == []

    # The Administrator and the Concierge are asked, not tasked.
    for name in ("Administrator", "Concierge"):
        reply = await tools.execute(
            _ctx(lead), "assign_task", {"agent_name": name, "title": "Do", "instructions": "Do it."}
        )
        assert "ask_administrator" in reply

    # And it cannot task itself.
    assert (
        await tools.execute(
            _ctx(lead), "assign_task", {"agent_name": "Beacon Lead", "title": "Me", "instructions": "Me."}
        )
    ).startswith("[error]")
    await orchestrator.shutdown()


async def test_the_leads_status_summary_is_its_own_project(led_project: dict[str, Any]) -> None:
    config.update_settings({"approval_mode": "off"})
    other = db.with_session(store.create_project, "Elsewhere", "", "active")
    db.with_session(store.create_agent, name="Outsider", project_id=other["id"])

    summary = await tools.execute(_ctx(led_project["lead"]), "get_status_summary", {})
    assert "Scribe" in summary and "Builder" in summary
    assert "Outsider" not in summary
    assert "Administrator" not in summary and "Concierge" not in summary
    assert "Beacon Lead" not in summary  # itself is not news

    # The Concierge still sees everything.
    concierge = db.with_session(store.get_agent_by_kind, "concierge")
    everything = await tools.execute(_ctx(concierge), "get_status_summary", {})
    assert "Outsider" in everything and "Administrator" in everything


async def test_a_lead_only_sees_and_runs_its_own_workflows(led_project: dict[str, Any]) -> None:
    from agentdesk.runtime import workflows

    config.update_settings({"approval_mode": "off"})
    lead = led_project["lead"]
    mine = await workflows.create(
        led_project["project"]["id"],
        name="Mine",
        graph=administrator.linear_workflow_graph(
            [{"title": "Step", "agent": "Scribe", "instructions": "Do it."}]
        ),
    )
    other = db.with_session(store.create_project, "Elsewhere", "", "active")
    db.with_session(store.create_agent, name="Outsider", project_id=other["id"])
    theirs = await workflows.create(
        other["id"],
        name="Theirs",
        graph=administrator.linear_workflow_graph(
            [{"title": "Step", "agent": "Outsider", "instructions": "Do it."}]
        ),
    )

    listed = json.loads(await tools.execute(_ctx(lead), "list_workflows", {"project_id": other["id"]}))
    assert [w["name"] for w in listed] == ["Mine"], "a lead's list is its own project, whatever it asks for"

    refused = await tools.execute(_ctx(lead), "run_workflow", {"workflow_id": theirs["id"]})
    assert refused.startswith("[error]") and "another project" in refused

    started = json.loads(await tools.execute(_ctx(lead), "run_workflow", {"workflow_id": mine["id"]}))
    assert started["ok"] is True and started["workflow_id"] == mine["id"]
    await workflows.shutdown()
    await orchestrator.shutdown()


# --------------------------------------------------------------------------- #
# Prompts
# --------------------------------------------------------------------------- #


def test_the_prompts_know_about_leads(led_project: dict[str, Any]) -> None:
    planning = administrator.planning_system_prompt()
    assert "No separate lead agent is required" in planning
    assert "Default to one capable implementation" in planning
    assert "set_project_lead" in planning
    assert "Plan for 2-5 agents" not in planning

    assert prompts.leads_section({"kind": "lead"}) == prompts.LEAD_HINT
    assert "Beacon Lead" in prompts.leads_section({"kind": "worker"}, "Beacon Lead")
    assert "send_message_to_agent" in prompts.worker_lead_line("Beacon Lead")
    assert prompts.worker_lead_line("") == ""

    body = prompts.lead_system_prompt("Beacon Lead", "Beacon", "Ship the beacon")
    assert "Project Lead" in body and "Beacon" in body
    assert "cannot create agents" in body and "ask_administrator" in body


async def test_a_workers_runtime_prompt_names_its_lead(led_project: dict[str, Any]) -> None:
    from agentdesk.runtime.agent_runner import _system_prompt

    task = db.with_session(
        store.create_task, led_project["scribe"]["id"], "Write", "Write it.", led_project["project"]["id"]
    )
    worker_prompt = await _system_prompt(led_project["scribe"], task)
    assert "Project Lead: Beacon Lead" in worker_prompt
    assert "Your Project Lead is Beacon Lead" in worker_prompt

    lead_task = db.with_session(
        store.create_task, led_project["lead"]["id"], "Plan", "Plan it.", led_project["project"]["id"]
    )
    lead_prompt = await _system_prompt(led_project["lead"], lead_task)
    assert prompts.LEAD_HINT in lead_prompt
    assert "Your Project Lead is" not in lead_prompt  # it *is* the lead


# --------------------------------------------------------------------------- #
# Templates, channels and the HTTP surface
# --------------------------------------------------------------------------- #


def test_the_lead_template_exists_and_can_make_an_agent(client: TestClient) -> None:
    from agentdesk.runtime import templates as templates_runtime

    template = next(t for t in client.get("/api/templates").json() if t["id"] == "lead")
    assert template["name"] == "Project Lead"
    assert template["recommended_tier"] == "frontier"
    assert "{name}" in template["system_prompt"] and "{project}" in template["system_prompt"]
    assert templates_runtime.LEAD_TEMPLATE_ID == "lead"

    project = db.with_session(store.create_project, "Templated", "Use the template", "active")
    created = client.post(
        f"/api/projects/{project['id']}/agents", json={"kind": "lead", "model": "mock:mock"}
    )
    assert created.status_code == 200, created.text
    agent = created.json()
    assert agent["kind"] == "lead"
    assert agent["name"] == "Templated Lead"  # `<Project> Lead` when no name is given
    assert agent["recommended_tier"] == "frontier"
    assert "Project Lead" in agent["system_prompt"] and "{project}" not in agent["system_prompt"]
    assert db.with_session(store.get_project, project["id"])["lead_agent_id"] == agent["id"]


async def test_create_agent_from_template_is_the_path_the_lead_endpoint_takes(data_dir: Path) -> None:
    from agentdesk.runtime import templates as templates_runtime

    db.with_session(store.ensure_core_agents)
    project = db.with_session(store.create_project, "Helper", "", "active")
    lead = await templates_runtime.create_agent_from_template(project["id"], "lead", kind="lead")
    assert lead["kind"] == "lead" and lead["name"] == "Project Lead"

    with pytest.raises(LookupError):
        await templates_runtime.create_agent_from_template(project["id"], "no-such-template")


def test_a_lead_is_bindable_like_a_worker(led_project: dict[str, Any], client: TestClient) -> None:
    lead = led_project["lead"]
    created = client.post(
        f"/api/agents/{lead['id']}/bindings", json={"channel_id": "telegram", "thread_key": "42"}
    )
    assert created.status_code == 200, created.text
    assert [b["agent_id"] for b in client.get(f"/api/agents/{lead['id']}/bindings").json()] == [lead["id"]]
    state = client.get("/api/state").json()
    row = next(a for a in state["agents"] if a["id"] == lead["id"])
    assert [b["channel_id"] for b in row["bindings"]] == ["telegram"]


def test_marking_a_project_general_and_back(led_project: dict[str, Any], client: TestClient) -> None:
    project_id = led_project["project"]["id"]
    patched = client.patch(f"/api/projects/{project_id}", json={"is_general": True})
    assert patched.status_code == 200
    assert patched.json()["is_general"] is True
    # The existing lead is left alone — the user decides whether to delete it.
    assert db.with_session(store.get_lead, project_id) is not None

    back = client.patch(f"/api/projects/{project_id}", json={"is_general": False})
    assert back.json()["is_general"] is False


def test_the_lead_endpoint_404s_for_an_unknown_project(client: TestClient) -> None:
    assert client.post("/api/projects/999999/lead").status_code == 404


# --------------------------------------------------------------------------- #
# operate_agentdesk
# --------------------------------------------------------------------------- #


async def test_operate_add_lead_and_set_project_general(data_dir: Path) -> None:
    from agentdesk.runtime import operate

    config.update_settings({"approval_mode": "off"})
    admin = db.with_session(store.ensure_core_agents)["administrator"]
    project = db.with_session(store.create_project, "Operated", "Run it", "active")

    async def call(action: str, **params: Any) -> dict[str, Any]:
        raw = await tools.execute(_ctx(admin), "operate_agentdesk", {"action": action, "params": params})
        return json.loads(raw)

    assert {"add_lead", "set_project_general"} <= set(operate.ACTIONS)

    added = await call("add_lead", project_id=project["id"])
    assert added["ok"] is True
    assert added["lead"]["name"] == "Operated Lead"
    assert db.with_session(store.get_project, project["id"])["lead_agent_id"] == added["lead"]["id"]

    twice = await call("add_lead", project_id=project["id"])
    assert twice["ok"] is False and "already has a Project Lead" in twice["error"]

    general = await call("set_project_general", project_id=project["id"], general=True)
    assert general["ok"] is True and general["is_general"] is True
    assert "still has a lead" in general["note"]
    assert (await call("add_lead", project_id=project["id"]))["ok"] is False

    back = await call("set_project_general", project_id=project["id"], general=False)
    assert back["is_general"] is False and back["note"] == ""

    missing = await call("add_lead", project_id=999999)
    assert missing["ok"] is False and "no project 999999" in missing["error"]
