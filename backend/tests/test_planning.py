"""POST /api/projects must go through the Administrator and produce a real plan."""

from __future__ import annotations

import json
from typing import Any

from fastapi.testclient import TestClient

from agentdesk import db, store
from agentdesk.runtime import administrator
from agentdesk.runtime.inbox import orchestrator

TIERS = {"frontier", "standard", "fast", "local"}


def _create_project(client: TestClient) -> dict[str, Any]:
    response = client.post(
        "/api/projects",
        json={"name": "Rain Radar", "goal": "Warn me before it rains on my commute."},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_project_creation_produces_plan_agents_and_tasks(client: TestClient) -> None:
    body = _create_project(client)

    assert body["name"] == "Rain Radar"
    assert body["status"] == "active"

    plan = body["plan"]
    assert plan is not None
    assert plan["version"] == 1
    assert plan["markdown"].strip()
    planned = plan["json"]["agents"]
    assert len(planned) >= 2
    for spec in planned:
        assert spec["recommended_tier"] in TIERS
        assert spec["rationale"].strip()

    agents = body["agents"]
    # v3.7 §28: the Project Lead was created first and is listed first; the workers are
    # exactly the agents the plan named.
    lead = agents[0]
    assert lead["kind"] == "lead"
    assert lead["name"] == planned[0]["name"]
    assert lead["id"] == min(a["id"] for a in agents)
    assert body["lead_agent_id"] == lead["id"]
    assert body["is_general"] is False
    workers = [a for a in agents if a["kind"] == "worker"]
    assert len(agents) == len(planned)
    assert len(workers) == len(planned) - 1
    assert {a["name"] for a in agents} == {p["name"] for p in planned}
    for agent in agents:
        assert agent["kind"] in ("worker", "lead")
        assert agent["recommended_tier"] in TIERS
        assert agent["rationale"].strip()
        assert agent["system_prompt"].strip()

    # At least one initial task was assigned.
    tasks = db.with_session(store.list_tasks, None, body["id"])
    assert tasks, "the Administrator assigned no tasks"

    # The plan is a record: every version stays available.
    plans = client.get(f"/api/projects/{body['id']}/plans").json()
    assert [p["version"] for p in plans] == [1]
    assert client.get(f"/api/projects/{body['id']}/plan").json()["id"] == plan["id"]


def test_state_reflects_the_new_project(client: TestClient) -> None:
    body = _create_project(client)
    state = client.get("/api/state").json()

    assert state["concierge"]["kind"] == "concierge"
    assert state["administrator"]["kind"] == "administrator"

    project = next(p for p in state["projects"] if p["id"] == body["id"])
    assert project["current_plan"]["version"] == 1
    assert len(project["agents"]) >= 2
    assert project["tasks_summary"]["total"] >= 1
    # v3.7 §28: the state's project entry carries the lead, first in its agent list.
    assert project["agents"][0]["kind"] == "lead"
    assert project["lead_agent_id"] == project["agents"][0]["id"]
    assert project["is_general"] is False


def test_changing_an_agent_model_does_not_change_the_plan(client: TestClient) -> None:
    body = _create_project(client)
    agent = next(a for a in body["agents"] if a["kind"] == "worker")
    recommended = agent["recommended_tier"]

    patched = client.patch(f"/api/agents/{agent['id']}", json={"model": "mock:mock"})
    assert patched.status_code == 200
    assert patched.json()["recommended_tier"] == recommended

    plan = client.get(f"/api/projects/{body['id']}/plan").json()
    planned = next(p for p in plan["json"]["agents"] if p["name"] == agent["name"])
    assert planned["recommended_tier"] == recommended


PLAIN_TEXT_PLAN = """Here is the plan I propose.

```json
{
  "name": "Inbox Triage",
  "goal": "Keep the inbox at zero without missing anything important.",
  "summary": "Two agents: one classifies, one drafts replies.",
  "phases": [{"name": "Phase 1", "deliverables": ["Classifier rules"]}],
  "agents": [
    {
      "name": "Classifier",
      "role": "Sort incoming mail",
      "responsibilities": ["Label every new message by urgency."],
      "recommended_tier": "fast",
      "rationale": "High volume, mechanical labelling — fast is the right cost point.",
      "tools": ["read_file"]
    },
    {
      "name": "Drafter",
      "role": "Draft replies",
      "responsibilities": ["Draft replies for anything urgent."],
      "recommended_tier": "standard",
      "rationale": "Ordinary writing work, so standard is enough.",
      "tools": ["write_file"]
    }
  ],
  "risks": ["Mislabelled urgent mail"]
}
```

Say the word and I will start it."""


def test_parse_plan_block_ignores_unrelated_json() -> None:
    assert administrator.parse_plan_block('```json\n{"foo": 1}\n```') is None
    parsed = administrator.parse_plan_block(PLAIN_TEXT_PLAN)
    assert parsed is not None
    assert parsed["name"] == "Inbox Triage"


async def test_plain_text_plan_fallback_creates_everything(data_dir) -> None:
    outcome = await administrator.apply_plan_fallback(PLAIN_TEXT_PLAN)
    assert outcome is not None

    assert outcome["project"]["name"] == "Inbox Triage"
    assert outcome["plan"]["version"] == 1
    assert json.loads(json.dumps(outcome["plan"]["json"]))["agents"]

    created = outcome["agents"]
    assert [a["name"] for a in created] == ["Classifier", "Drafter"]
    assert [a["recommended_tier"] for a in created] == ["fast", "standard"]

    # v3.7 §28: the fallback synthesised the Project Lead, first and lowest-id.
    lead = outcome["lead"]
    assert lead is not None and lead["kind"] == "lead"
    assert lead["name"] == "Classifier"
    listed = db.with_session(store.list_agents, outcome["project"]["id"])
    assert [a["kind"] for a in listed] == ["lead", "worker"]
    assert lead["id"] == min(a["id"] for a in listed)

    tasks = db.with_session(store.list_tasks, None, outcome["project"]["id"])
    assert len(tasks) == 2  # one per implementation agent, including the lead

    # v3.6 §27.4: this plan named no pipeline, so no workflow was invented for it.
    assert outcome["workflows"] == []

    await orchestrator.shutdown()


# --- v3.6 §27.4: the plan may define workflows, and schedules wait for the user --- #


def test_the_planning_prompt_asks_for_pipelines_and_says_schedules_wait() -> None:
    from agentdesk.runtime import prompts

    prompt = administrator.planning_system_prompt()
    assert "create_workflow" in prompt
    assert "schedules wait for the user's approval" in prompt
    assert "One-off projects need no workflow." in prompt
    assert prompts.workflows_section({"kind": "worker"}) == ""


def test_a_plan_step_list_becomes_a_linear_graph_with_gates() -> None:
    graph = administrator.linear_workflow_graph(
        [
            {"title": "Research", "agent": "Researcher", "instructions": "Gather the facts."},
            {"title": "Publish", "agent": "Writer", "gate_before": True},
        ]
    )
    assert [n["id"] for n in graph["nodes"]] == ["start", "step-1", "gate-2", "step-2", "end"]
    assert [n["type"] for n in graph["nodes"]] == ["start", "step", "gate", "step", "end"]
    assert graph["nodes"][2]["title"] == "Approve: Publish"
    # Instructions default to the step's title, so a terse plan still runs.
    assert graph["nodes"][3]["instructions"] == "Publish"
    assert [(e["from"], e["to"]) for e in graph["edges"]] == [
        ("start", "step-1"),
        ("step-1", "gate-2"),
        ("gate-2", "step-2"),
        ("step-2", "end"),
    ]


async def test_the_fallback_builds_the_plans_workflow_and_asks_about_its_schedule(data_dir) -> None:
    from agentdesk.runtime import workflows

    db.with_session(store.ensure_core_agents)  # the schedule approval is asked in its name
    payload = json.loads(PLAIN_TEXT_PLAN.split("```json", 1)[1].rsplit("```", 1)[0])
    payload["workflows"] = [
        {
            "name": "Daily triage",
            "trigger": {"type": "schedule", "cron_expr": "0 9 * * *"},
            "steps": [
                {"title": "Classify", "agent": "Classifier", "instructions": "Label the new mail."},
                {"title": "Reply", "agent": "Drafter", "instructions": "Draft the replies.", "gate_before": True},
            ],
        }
    ]
    text = "Plan:\n\n```json\n" + json.dumps(payload) + "\n```"

    outcome = await administrator.apply_plan_fallback(text)
    assert outcome is not None

    assert [w["name"] for w in outcome["workflows"]] == ["Daily triage"]
    built = outcome["workflows"][0]
    assert built["created_by"] == "administrator"
    assert built["trigger"]["human_freq"] == "daily at 09:00"
    assert built["schedule_approved"] is False  # it waits for the user
    assert workflows.validate(built["graph"]) == []
    steps = [n for n in built["graph"]["nodes"] if n["type"] == "step"]
    assert [s["agent_name"] for s in steps] == ["Classifier", "Drafter"]
    assert all(s["agent_id"] for s in steps)  # resolved to the agents the plan created

    pending = db.with_session(store.list_approvals, "pending")
    assert [a["tool"] for a in pending] == ["workflow_schedule"]
    assert pending[0]["arguments"]["workflow_id"] == built["id"]

    await orchestrator.shutdown()
