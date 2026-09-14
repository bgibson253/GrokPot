"""``POST /api/agents/{id}/copy`` — duplicate an agent's configuration into a project."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentdesk import db, store
from agentdesk.routers import agents


@pytest.fixture
def api(data_dir):
    app = FastAPI()
    app.include_router(agents.router)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def source(data_dir):
    home = db.with_session(store.create_project, "Home", "", "active", is_general=True)
    agent = db.with_session(
        store.create_agent,
        name="Scout",
        role="Researcher",
        system_prompt="Find things.",
        project_id=home["id"],
        model="auto",
        recommended_tier="fast",
        rationale="Cheap and quick",
        effort="high",
    )
    db.with_session(store.set_agent_tools, agent["id"], None, ["run_shell", "browser"])
    db.with_session(store.update_agent, agent["id"], per_task_budget_usd=1.5, per_task_budget_tokens=4000)
    return home, db.with_session(store.get_agent, agent["id"])


def test_copy_into_other_project_keeps_configuration_only(api, source):
    home, scout = source
    other = db.with_session(store.create_project, "Other", "", "active", is_general=True)
    db.with_session(store.create_task, scout["id"], "Old work", "do it", home["id"])

    response = api.post(f"/api/agents/{scout['id']}/copy", json={"project_id": other["id"]})
    assert response.status_code == 200, response.text
    copy = response.json()

    assert copy["id"] != scout["id"]
    assert copy["project_id"] == other["id"]
    assert copy["kind"] == "worker"
    assert copy["parent_agent_id"] is None
    for key in ("name", "role", "system_prompt", "model", "recommended_tier", "rationale", "effort",
                "disabled_tools", "custom_tools", "per_task_budget_usd", "per_task_budget_tokens"):
        assert copy[key] == scout[key], key
    assert copy["status"] == "red"
    assert api.get(f"/api/agents/{copy['id']}/tasks").json() == []
    # The source is untouched and still lives in its own project.
    assert db.with_session(store.get_agent, scout["id"])["project_id"] == home["id"]


def test_copy_into_same_project_gets_a_suffix_and_custom_name_wins(api, source):
    home, scout = source
    first = api.post(f"/api/agents/{scout['id']}/copy", json={"project_id": home["id"]}).json()
    assert first["name"] == "Scout (copy)"
    second = api.post(f"/api/agents/{scout['id']}/copy", json={"project_id": home["id"]}).json()
    assert second["name"] == "Scout (copy 2)"
    named = api.post(
        f"/api/agents/{scout['id']}/copy", json={"project_id": home["id"], "name": "  Scout II "}
    ).json()
    assert named["name"] == "Scout II"
    names = {a["name"] for a in db.with_session(store.list_agents, home["id"])}
    assert names == {"Scout", "Scout (copy)", "Scout (copy 2)", "Scout II"}


def test_copy_of_lead_becomes_plain_worker_or_first_lead(api, source):
    _, scout = source
    target = db.with_session(store.create_project, "Fresh", "", "active")
    copy = api.post(f"/api/agents/{scout['id']}/copy", json={"project_id": target["id"]}).json()
    # The first agent of an empty non-general project serves as its lead.
    assert copy["kind"] == "lead"
    assert db.with_session(store.get_project, target["id"])["lead_agent_id"] == copy["id"]
    again = api.post(f"/api/agents/{scout['id']}/copy", json={"project_id": target["id"]}).json()
    assert again["kind"] == "worker"
    assert again["name"] == "Scout (copy)"


def test_copy_refuses_builtins_and_missing_targets(api, source):
    _, scout = source
    core = db.with_session(store.ensure_core_agents)
    for kind in ("concierge", "administrator"):
        response = api.post(f"/api/agents/{core[kind]['id']}/copy", json={"project_id": scout["project_id"]})
        assert response.status_code == 400
    assert api.post(f"/api/agents/{scout['id']}/copy", json={"project_id": 99999}).status_code == 404
    assert api.post("/api/agents/99999/copy", json={"project_id": scout["project_id"]}).status_code == 404
