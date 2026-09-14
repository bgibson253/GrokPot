"""Guided New Project starters."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agentdesk import db, store
from agentdesk.runtime import project_starters


def test_catalogue_covers_common_agent_programs(client: TestClient) -> None:
    rows = client.get("/api/project-starters")
    assert rows.status_code == 200
    starters = rows.json()
    assert [row["id"] for row in starters] == [
        "website",
        "software",
        "research",
        "content",
        "video",
        "data",
        "automation",
        "custom",
    ]
    website = starters[0]
    assert website["integrations"] == ["github", "vercel", "cloudflare"]
    assert [agent["name"] for agent in [website["lead"], *website["agents"]]] == [
        "Web Engineer",
        "QA & Release",
    ]
    assert "vercel" in website["lead"]["tools"]
    assert website["lead"]["skills"] == ["code-review", "deploy-to-vercel"]
    assert "browser" in website["agents"][0]["tools"]


@pytest.mark.parametrize(
    ("starter_id", "names"),
    [
        ("website", ["Web Engineer", "QA & Release"]),
        ("software", ["Product Engineer", "QA Engineer"]),
        ("research", ["Research Lead", "Report Editor"]),
        ("content", ["Content Strategist", "Content Writer"]),
        ("video", ["Video Producer"]),
        ("data", ["Data Analyst", "Analysis Reviewer"]),
        ("automation", ["Automation Engineer", "Automation Operator"]),
    ],
)
def test_every_starter_creates_its_previewed_team(
    client: TestClient, starter_id: str, names: list[str]
) -> None:
    starter = next(row for row in project_starters.list_starters() if row["id"] == starter_id)
    response = client.post(
        "/api/projects",
        json={
            "name": f"{starter['title']} project",
            "goal": f"Deliver a {starter_id} outcome",
            "starter_id": starter_id,
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["plan"]["json"]["starter_id"] == starter_id
    assert [agent["name"] for agent in body["agents"]] == names
    assert [agent["skills"] for agent in body["agents"]] == [
        role["skills"] for role in [starter["lead"], *starter["agents"]]
    ]
    assert body["lead_agent_id"] == body["agents"][0]["id"]

    tasks = db.with_session(store.list_tasks, project_id=body["id"])
    assert {task["agent_id"] for task in tasks} == {agent["id"] for agent in body["agents"]}


def test_website_starter_creates_the_exact_roster_plan_and_first_tasks(client: TestClient) -> None:
    response = client.post(
        "/api/projects",
        json={
            "name": "Acme Site",
            "goal": "Launch an accessible product site with a contact form.",
            "starter_id": "website",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["starter_id"] == "website"
    assert body["status"] == "active"
    assert body["plan"]["json"]["starter_id"] == "website"
    assert body["plan"]["json"]["goal"].startswith("Launch an accessible")
    assert [(agent["name"], agent["kind"]) for agent in body["agents"]] == [
        ("Web Engineer", "lead"),
        ("QA & Release", "worker"),
    ]
    assert body["lead_agent_id"] == body["agents"][0]["id"]
    assert "accessibility" in body["agents"][0]["system_prompt"].lower()
    assert "browser" in body["agents"][1]["system_prompt"].lower()
    assert body["agents"][0]["skills"] == ["code-review", "deploy-to-vercel"]
    assert body["agents"][1]["skills"] == ["code-review"]

    tasks = db.with_session(store.list_tasks, project_id=body["id"])
    assert len(tasks) == 2
    assert {task["agent_id"] for task in tasks} == {agent["id"] for agent in body["agents"]}


def test_template_skills_are_attached_and_bad_starters_do_not_create_projects(client: TestClient) -> None:
    before = db.with_session(store.list_projects)
    bad = client.post(
        "/api/projects",
        json={"name": "Nope", "goal": "Nothing", "starter_id": "not-real"},
    )
    assert bad.status_code == 400
    assert db.with_session(store.list_projects) == before

    content = client.post(
        "/api/projects",
        json={"name": "Launch", "goal": "Create a launch campaign", "starter_id": "content"},
    ).json()
    strategist = content["agents"][0]
    assert strategist["name"] == "Content Strategist"
    assert strategist["skills"] == ["web-research"]


def test_generated_plan_carries_the_optional_vercel_choice(data_dir) -> None:
    starter = project_starters.get("website")
    assert starter is not None
    plan = project_starters.plan(starter, "Site", "Ship it", vercel=True)
    assert plan["vercel"] is True
    assert plan["agents"][0]["template"] == "engineer"
    assert plan["agents"][0]["lead"] is True
    assert plan["agents"][1]["template"] == "qa"
    assert plan["agents"][0]["recommended_tier"] == "frontier"


def test_website_starter_records_when_vercel_still_needs_setup(client: TestClient) -> None:
    response = client.post(
        "/api/projects",
        json={
            "name": "Preview Site",
            "goal": "Publish a preview",
            "starter_id": "website",
            "vercel": True,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert "Vercel is not connected" in body["vercel_note"]
    assert body["plan"]["json"]["vercel"] is True


def test_custom_project_creates_only_chosen_agents_and_first_selected_lead(client):
    response = client.post('/api/projects', json={'name': 'Chosen team', 'goal': 'Investigate and write', 'starter_id': 'custom',
        'custom_agents': [{'key': 'writer', 'name': 'My Writer', 'template': 'writer'},
                          {'key': 'research', 'name': 'My Researcher', 'template': 'researcher'}]})
    assert response.status_code == 200, response.text
    body = response.json()
    assert [a['name'] for a in body['agents']] == ['My Writer', 'My Researcher']
    assert body['lead_agent_id'] == body['agents'][0]['id']
    assert body['agents'][0]['skills'] == next(a for a in project_starters.custom_options() if a['template'] == 'writer')['skills']
    assert len(db.with_session(store.list_tasks, project_id=body['id'])) == 2
    assert body['plan']['json']['agents'][0]['key'] == 'writer'


@pytest.mark.parametrize('choices', [[], [{'key': 'x', 'name': 'A', 'template': 'unknown'}],
    [{'key': 'x', 'name': '  ', 'template': 'writer'}],
    [{'key': 'x', 'name': 'A', 'template': 'writer'}, {'key': 'x', 'name': 'B', 'template': 'researcher'}],
    [{'key': 'x', 'name': 'A', 'template': 'writer'}, {'key': 'y', 'name': ' a ', 'template': 'researcher'}]])
def test_invalid_custom_teams_create_nothing(client, choices):
    before = db.with_session(store.list_projects)
    response = client.post('/api/projects', json={'name': 'Invalid', 'starter_id': 'custom', 'custom_agents': choices})
    assert response.status_code == 400
    assert db.with_session(store.list_projects) == before


def test_account_grants_precede_first_tasks_and_target_only_selected_new_agents(client, monkeypatch):
    from agentdesk import social_vault
    from agentdesk.runtime import administrator
    social_vault.unlock('project-social-test-password')
    account = social_vault.add('youtube', 'UC1', '', 'token', {'access_token': 'test-token'}, agent_ids=[999], user_id='UC1')
    original = administrator.assign_task
    inspected = []
    async def assign(agent, title, instructions, **kwargs):
        grants = social_vault.get(account['id'])['agent_ids']
        assert (agent['id'] in grants) == (agent['name'] == 'Content Writer')
        if agent['name'] == 'Content Writer':
            assert 'youtube @UC1' in instructions
        inspected.append(agent['id'])
        return await original(agent, title, instructions, **kwargs)
    monkeypatch.setattr(administrator, 'assign_task', assign)
    response = client.post('/api/projects', json={'name': 'Social launch', 'starter_id': 'content',
        'social_accounts': [{'account_id': account['id'], 'agent_keys': ['agent-1']}]})
    assert response.status_code == 200, response.text
    body = response.json()
    writer = next(a for a in body['agents'] if a['name'] == 'Content Writer')
    assert social_vault.get(account['id'])['agent_ids'] == sorted([999, writer['id']])
    assert len(inspected) == 2
    assert body['plan']['json']['social_accounts'][0]['agent_ids'] == [writer['id']]
    assert 'test-token' not in response.text
    social_vault.lock()


@pytest.mark.parametrize('invalid', ['locked', 'missing', 'foreign-agent', 'duplicate-account'])
def test_invalid_account_choices_fail_before_project_creation(client, invalid):
    from agentdesk import social_vault
    social_vault.unlock('project-social-test-password')
    account = social_vault.add('linkedin', 'member', '', 'token', {'access_token': 'test-token'}, user_id='member')
    grant = {'account_id': account['id'], 'agent_keys': ['agent-0']}
    if invalid == 'locked': social_vault.lock()
    elif invalid == 'missing': grant['account_id'] = 'removed'
    elif invalid == 'foreign-agent': grant['agent_keys'] = ['existing-agent-999']
    grants = [grant, grant] if invalid == 'duplicate-account' else [grant]
    before = db.with_session(store.list_projects)
    response = client.post('/api/projects', json={'name': 'Invalid social', 'starter_id': 'content', 'social_accounts': grants})
    assert response.status_code == 400
    assert db.with_session(store.list_projects) == before
    social_vault.lock()


def test_vault_lock_during_creation_returns_created_project_with_setup_warning(client, monkeypatch):
    from agentdesk import social_vault
    social_vault.unlock('project-social-test-password')
    account = social_vault.add('linkedin', 'member', '', 'token', {'access_token': 'test-token'}, user_id='member')
    def late_lock(grants):
        social_vault.lock()
        raise ValueError('Social vault is locked')
    monkeypatch.setattr(social_vault, 'grant_project_accounts', late_lock)
    response = client.post('/api/projects', json={'name': 'Still created', 'starter_id': 'content',
        'social_accounts': [{'account_id': account['id'], 'agent_keys': ['agent-0']}]})
    assert response.status_code == 200, response.text
    body = response.json()
    assert 'not attached' in body['social_note']
    assert body['plan']['json']['social_accounts'] == []
    assert body['social_note'] in body['plan']['json']['risks']
    social_vault.unlock('project-social-test-password')
    assert social_vault.get(account['id'])['agent_ids'] == []
    social_vault.lock()


def test_social_or_custom_options_cannot_be_silently_ignored(client):
    before = db.with_session(store.list_projects)
    for payload in [
        {'social_accounts': [{'account_id': 'x', 'agent_keys': ['a']}]},
        {'starter_id': 'website', 'custom_agents': [{'key': 'a', 'name': 'A', 'template': 'writer'}]},
    ]:
        response = client.post('/api/projects', json={'name': 'Invalid extras', **payload})
        assert response.status_code == 400
    assert db.with_session(store.list_projects) == before


def test_video_references_reach_saved_goal_plan_and_agent(client):
    links = ["https://www.youtube.com/watch?v=example", "https://vimeo.com/123"]
    response = client.post('/api/projects', json={'name': 'Video brief', 'goal': 'Make a tutorial',
        'starter_id': 'video', 'reference_urls': [*links, links[0]]})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['plan']['json']['reference_urls'] == links
    saved = db.with_session(store.get_project, body['id'])
    for link in links:
        assert link in saved['goal']
        assert link in body['agents'][0]['system_prompt']
    assert project_starters.get('video')['integrations'] == ['social']


@pytest.mark.parametrize('links', [['javascript:alert(1)'], ['file:///tmp/movie'],
    ['https://user:password@example.com'], ['not a url'], ['https://example.com/a b'],
    ['https://example.com/' + 'a' * 2048], ['https://example.com'] * 21])
def test_invalid_reference_links_create_nothing(client, links):
    before = db.with_session(store.list_projects)
    response = client.post('/api/projects', json={'name': 'Bad links', 'starter_id': 'video', 'reference_urls': links})
    assert response.status_code == 422
    assert db.with_session(store.list_projects) == before
