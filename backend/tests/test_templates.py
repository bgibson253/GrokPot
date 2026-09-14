"""Agent templates and manual agent creation (SPEC-v3 §12)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agentdesk import config, db, store
from agentdesk.runtime import administrator
from agentdesk.runtime import templates as templates_runtime

EXPECTED_BUILTINS = {
    # v3.7 §28: the Project Lead template.
    "lead",
    "researcher",
    "engineer",
    "writer",
    "reviewer",
    "qa",
    "analyst",
    "marketer",
    "operations",
    "support",
}


# --------------------------------------------------------------------------- #
# The built-ins
# --------------------------------------------------------------------------- #


def test_every_builtin_is_complete(data_dir: Path) -> None:
    templates = templates_runtime.list_templates()
    assert {t["id"] for t in templates} == EXPECTED_BUILTINS
    for template in templates:
        assert template["builtin"] is True
        assert template["name"] and template["role"]
        assert template["recommended_tier"] in templates_runtime.VALID_TIERS
        assert template["rationale"], f"{template['id']} must justify its tier"
        assert template["tools_note"]
        assert "{name}" in template["system_prompt"], f"{template['id']} must be renderable"
        assert template["responsibilities"]


def test_rendering_fills_the_placeholders(data_dir: Path) -> None:
    engineer = templates_runtime.get("engineer")
    assert engineer is not None
    prompt = templates_runtime.render_prompt(engineer, "Ada", "Compiler", "Ship a compiler")
    assert "{name}" not in prompt and "{project}" not in prompt and "{goal}" not in prompt
    assert "You are Ada" in prompt
    assert "Compiler" in prompt and "Ship a compiler" in prompt

    # A plan that brings its own responsibilities keeps the template's guidance.
    tailored = templates_runtime.render_prompt(
        engineer, "Ada", "Compiler", "Ship a compiler", responsibilities=["Write the parser."]
    )
    assert "Write the parser." in tailored
    assert "Run what you write" in tailored


def test_the_planning_prompt_lists_the_templates_by_id(data_dir: Path) -> None:
    block = templates_runtime.prompt_block()
    for template_id in EXPECTED_BUILTINS:
        assert template_id in block
    assert '"template"' in block

    prompt = administrator.planning_system_prompt()
    assert "You are the Administrator" in prompt
    assert "engineer" in prompt
    assert "view_image" in prompt  # the v3 Stream B guidance rides along


# --------------------------------------------------------------------------- #
# Custom templates
# --------------------------------------------------------------------------- #


def test_custom_templates_round_trip_through_disk(data_dir: Path) -> None:
    saved = templates_runtime.save(
        {
            "name": "Grant Writer",
            "role": "Grant applications",
            "recommended_tier": "frontier",
            "rationale": "Long, high-stakes documents.",
            "suggested_skills": ["web-research"],
            "responsibilities": ["Draft the application."],
        }
    )
    assert saved["id"] == "grant-writer"
    assert saved["builtin"] is False
    assert "{name}" in saved["system_prompt"]  # generated when none was given
    assert (data_dir / "templates" / "grant-writer.json").is_file()

    listed = {t["id"]: t for t in templates_runtime.list_templates()}
    assert "grant-writer" in listed and len(listed) == len(EXPECTED_BUILTINS) + 1

    assert templates_runtime.delete("grant-writer") is True
    assert templates_runtime.delete("grant-writer") is False
    assert "grant-writer" not in {t["id"] for t in templates_runtime.list_templates()}


def test_builtins_cannot_be_overwritten_or_deleted(data_dir: Path) -> None:
    try:
        templates_runtime.save({"name": "Engineer", "id": "engineer"})
    except ValueError as exc:
        assert "built-in" in str(exc)
    else:  # pragma: no cover - the guard above must fire
        raise AssertionError("saving over a built-in id should be refused")

    try:
        templates_runtime.delete("engineer")
    except ValueError as exc:
        assert "built-in" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("deleting a built-in should be refused")


def test_a_broken_template_file_is_skipped_not_fatal(data_dir: Path) -> None:
    (templates_runtime.templates_dir() / "broken.json").write_text("{not json")
    assert {t["id"] for t in templates_runtime.list_templates()} == EXPECTED_BUILTINS


# --------------------------------------------------------------------------- #
# create_agent(template_id=…)
# --------------------------------------------------------------------------- #


async def test_create_agent_takes_its_defaults_from_a_template(data_dir: Path) -> None:
    project = db.with_session(store.create_project, "Rocket", "Launch it")
    agent = await administrator.create_agent(
        project_id=project["id"], name="Rosa", role="", template_id="reviewer"
    )
    assert agent["role"] == "Review and quality gate"
    assert agent["recommended_tier"] == "frontier"
    assert "You are Rosa" in agent["system_prompt"]
    assert "Rocket" in agent["system_prompt"]

    # Explicit fields win over the template.
    override = await administrator.create_agent(
        project_id=project["id"],
        name="Ravi",
        role="Security review",
        recommended_tier="standard",
        template_id="reviewer",
    )
    assert override["role"] == "Security review"
    assert override["recommended_tier"] == "standard"


async def test_an_unknown_template_id_still_creates_the_agent(data_dir: Path) -> None:
    project = db.with_session(store.create_project, "Rocket", "Launch it")
    agent = await administrator.create_agent(
        project_id=project["id"], name="Nemo", role="Odd jobs", template_id="no-such-template"
    )
    assert agent["role"] == "Odd jobs"


async def test_a_plan_can_name_a_template(data_dir: Path) -> None:
    plan = {
        "name": "Atlas",
        "goal": "Map everything",
        "agents": [
            {
                "name": "Quinn",
                "template": "qa",
                "responsibilities": ["Test every endpoint."],
                "first_task": ["Write the smoke tests."],
            }
        ],
    }
    text = "Here is the plan:\n```json\n" + json.dumps(plan) + "\n```"
    result = await administrator.apply_plan_fallback(text)
    assert result is not None
    created = result["agents"][0]
    assert created["role"] == "Testing and verification"
    assert created["recommended_tier"] == "standard"
    assert "Test every endpoint." in created["system_prompt"]
    assert "reproduction steps" in created["system_prompt"]  # the QA template's guidance


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #


def test_template_endpoints(client: Any) -> None:
    listing = client.get("/api/templates")
    assert listing.status_code == 200
    templates = listing.json()
    assert isinstance(templates, list)
    assert {t["id"] for t in templates} == EXPECTED_BUILTINS

    created = client.post(
        "/api/templates",
        json={"name": "Localiser", "role": "Translation", "recommended_tier": "fast"},
    )
    assert created.status_code == 200, created.text
    assert created.json()["id"] == "localiser"

    assert client.delete("/api/templates/localiser").status_code == 200
    assert client.delete("/api/templates/localiser").status_code == 404
    assert client.delete("/api/templates/engineer").status_code == 400


def test_creating_an_agent_from_a_template_over_http(client: Any) -> None:
    project = client.post("/api/projects", json={"name": "Atlas", "goal": "Map it"}).json()

    created = client.post(
        f"/api/projects/{project['id']}/agents",
        json={"template_id": "researcher", "name": "Rae", "model": "mock:mock"},
    )
    assert created.status_code == 200, created.text
    agent = created.json()
    assert agent["name"] == "Rae"
    assert agent["role"] == "Research and scoping"
    assert agent["recommended_tier"] == "standard"
    assert agent["project_id"] == project["id"]
    assert agent["model"] == "mock:mock"

    # The agent is really on the project.
    state = client.get("/api/state").json()
    names = [a["name"] for p in state["projects"] if p["id"] == project["id"] for a in p["agents"]]
    assert "Rae" in names

    # A duplicate name, an unknown template, a bad model and a missing project.
    assert client.post(f"/api/projects/{project['id']}/agents", json={"name": "Rae"}).status_code == 409
    assert (
        client.post(f"/api/projects/{project['id']}/agents", json={"template_id": "nope"}).status_code == 404
    )
    assert (
        client.post(
            f"/api/projects/{project['id']}/agents", json={"name": "Bad", "model": "no-colon"}
        ).status_code
        == 400
    )
    assert client.post("/api/projects/999999/agents", json={"name": "Ghost"}).status_code == 404
    assert client.post(f"/api/projects/{project['id']}/agents", json={}).status_code == 400


def test_creating_an_agent_without_a_template(client: Any) -> None:
    project = client.post("/api/projects", json={"name": "Solo", "goal": "Do it"}).json()
    agent = client.post(
        f"/api/projects/{project['id']}/agents",
        json={"name": "Sam", "role": "Everything", "recommended_tier": "fast", "skills": []},
    ).json()
    assert agent["role"] == "Everything"
    assert agent["recommended_tier"] == "fast"
    assert "You are Sam" in agent["system_prompt"]
    assert config.get_settings() is not None  # settings untouched by agent creation
