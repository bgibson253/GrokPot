"""Hierarchy/tier acceptance with disposable data and no app lifespan/providers."""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentdesk import config, db, store
from agentdesk.routers import agents, templates
from agentdesk.runtime import tools, operate


@pytest.fixture
def api(data_dir):
    app = FastAPI()
    app.include_router(agents.router)
    app.include_router(templates.router)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def family(data_dir):
    project = db.with_session(store.create_project, 'Project', '', 'active', is_general=True)
    parent = db.with_session(store.create_agent, name='Coder', project_id=project['id'])
    child = db.with_session(store.create_agent, name='Helper', project_id=project['id'], parent_agent_id=parent['id'])
    grandchild = db.with_session(store.create_agent, name='Nested helper', project_id=project['id'], parent_agent_id=child['id'])
    return project, parent, child, grandchild


def test_hierarchy_round_trip_and_detach(api, family):
    project, parent, child, nested = family
    assert api.get(f'/api/agents/{child["id"]}').json()['parent_agent_id'] == parent['id']
    rows = api.get('/api/agents').json()
    assert next(a for a in rows if a['id'] == nested['id'])['parent_agent_id'] == child['id']
    assert next(a for a in db.with_session(store.list_agents, project['id']) if a['id'] == child['id'])['parent_agent_id'] == parent['id']
    snapshot = db.with_session(store.build_state)
    assert snapshot["projects"][0]["agents"][1]["parent_agent_id"] == parent["id"]
    response = api.patch(f'/api/agents/{child["id"]}', json={'parent_agent_id': None})
    assert response.status_code == 200
    assert response.json()['parent_agent_id'] is None
    assert db.with_session(store.get_agent, nested['id'])['parent_agent_id'] == child['id']


@pytest.mark.parametrize('bad_parent', ['self', 'descendant', 'missing', 'other_project', 'builtin'])
def test_invalid_ancestry_is_atomic(api, family, bad_parent):
    project, parent, child, nested = family
    if bad_parent == 'self':
        target = parent['id']
    elif bad_parent == 'descendant':
        target = nested['id']
    elif bad_parent == 'missing':
        target = 99999
    elif bad_parent == 'builtin':
        target = db.with_session(store.ensure_core_agents)['administrator']['id']
    else:
        other = db.with_session(store.create_project, 'Other')
        target = db.with_session(store.create_agent, name='Other coder', project_id=other['id'])['id']
    response = api.patch(f'/api/agents/{parent["id"]}', json={'parent_agent_id': target, 'name': 'Must roll back'})
    assert response.status_code == 400
    assert db.with_session(store.get_agent, parent['id'])['name'] == 'Coder'


def test_parent_deletion_keeps_helpers(family):
    _, parent, child, nested = family
    db.with_session(store.delete_agent, parent['id'])
    assert db.with_session(store.get_agent, child['id'])['parent_agent_id'] is None
    assert db.with_session(store.get_agent, nested['id'])['parent_agent_id'] == child['id']


def test_parent_cannot_move_while_children_attached(family):
    _, parent, _, _ = family
    other = db.with_session(store.create_project, 'Other')
    with pytest.raises(ValueError, match='Detach'):
        db.with_session(store.update_agent, parent['id'], project_id=other['id'])


@pytest.mark.parametrize('tier', ['frontier', 'standard', 'fast', 'local'])
def test_tier_changes_resolve_the_configured_model(api, family, tier):
    _, _, child, _ = family
    config.update_settings({'tier_models': {tier: 'mock:mock'}})
    db.with_session(store.update_agent, child['id'], model='openai:pinned')
    response = api.patch(f'/api/agents/{child["id"]}', json={'recommended_tier': tier, 'model': 'auto'})
    assert response.status_code == 200
    assert response.json()['recommended_tier'] == tier
    assert response.json()['model_mode'] == 'auto'
    assert response.json()['resolved_model'] == 'mock:mock'
    assert api.get(f'/api/agents/{child["id"]}').json()['recommended_tier'] == tier


def test_bad_tier_rejected_without_model_change(api, family):
    _, _, child, _ = family
    before = db.with_session(store.get_agent, child['id'])
    response = api.patch(f'/api/agents/{child["id"]}', json={'recommended_tier': 'unknown', 'model': 'auto'})
    assert response.status_code == 422
    assert db.with_session(store.get_agent, child['id'])['model'] == before['model']


def test_rest_creation_records_parent(api, family):
    project, parent, _, _ = family
    response = api.post(f'/api/projects/{project["id"]}/agents', json={
        'name': 'New helper', 'parent_agent_id': parent['id'], 'recommended_tier': 'standard'})
    assert response.status_code == 200
    assert response.json()['parent_agent_id'] == parent['id']


@pytest.mark.asyncio
async def test_administrator_helper_creation_and_reparenting(family):
    project, parent, child, _ = family
    admin = db.with_session(store.ensure_core_agents)['administrator']
    ctx = tools.ToolContext(agent=admin)
    result = json.loads(await tools._create_agent(ctx, {'project_id': project['id'], 'name': 'Tool helper', 'parent_agent_id': parent['id']}))
    assert result['parent_agent_id'] == parent['id']
    operated = await operate._create_agent(ctx, {'project_id': project['id'], 'name': 'Operate helper', 'parent_agent_id': parent['id']})
    helper_id = operated['agent']['id']
    await operate._update_agent(ctx, {'agent_id': helper_id, 'parent_agent_id': child['id']})
    assert db.with_session(store.get_agent, helper_id)['parent_agent_id'] == child['id']
    await operate._update_agent(ctx, {'agent_id': helper_id, 'parent_agent_id': None})
    assert db.with_session(store.get_agent, helper_id)['parent_agent_id'] is None


def test_legacy_schema_adds_nullable_parent_without_losing_agents(data_dir):
    agent = db.with_session(store.create_agent, name='Legacy')
    engine = db.init()
    with engine.begin() as connection:
        connection.exec_driver_sql('ALTER TABLE agents DROP COLUMN parent_agent_id')
    db._migrate(engine)
    db._migrate(engine)
    restored = db.with_session(store.get_agent, agent['id'])
    assert restored['name'] == 'Legacy'
    assert restored['parent_agent_id'] is None
