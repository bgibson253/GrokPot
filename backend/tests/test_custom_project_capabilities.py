"""Custom project configuration is persisted before first-task dispatch."""
import pytest
from agentdesk import db, store
from agentdesk.runtime import administrator


def test_capabilities_saved_before_tasks(client, monkeypatch):
    skills = client.get('/api/skills').json()
    selected = next(s['slug'] for s in skills if s['enabled'])
    custom = client.get('/api/tools').json()['custom']
    selected_tool = custom[0]['slug'] if custom else None
    seen = []
    original = administrator.assign_task

    async def inspect(agent, *args, **kwargs):
        saved = await db.run_db(store.get_agent, agent['id'])
        seen.append(saved)
        return await original(agent, *args, **kwargs)

    monkeypatch.setattr(administrator, 'assign_task', inspect)
    choices = [
        {'key': 'one', 'name': 'One', 'template': 'engineer', 'skills': [],
         'disabled_tools': ['web_search'], 'custom_tools': [selected_tool] if selected_tool else []},
        {'key': 'two', 'name': 'Two', 'template': 'writer', 'skills': [selected],
         'disabled_tools': [], 'custom_tools': []},
    ]
    response = client.post('/api/projects', json={'name': 'Configured', 'starter_id': 'custom', 'custom_agents': choices})
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(seen) == 2
    for index, choice in enumerate(choices):
        for field in ('skills', 'disabled_tools', 'custom_tools'):
            assert body['agents'][index][field] == choice[field]
            assert body['plan']['json']['agents'][index][field] == choice[field]
            assert seen[index][field] == choice[field]
    assert 'web_search' not in {t['name'] for t in body['agents'][0]['effective_tools']}


@pytest.mark.parametrize('field', ['skills', 'disabled_tools', 'custom_tools'])
def test_unknown_capability_rejected_before_project_creation(client, field):
    before = db.with_session(store.list_projects)
    response = client.post('/api/projects', json={'name': 'Invalid', 'starter_id': 'custom',
        'custom_agents': [{'key': 'a', 'name': 'A', 'template': 'engineer', field: ['nonexistent-capability']}]})
    assert response.status_code == 400, response.text
    assert db.with_session(store.list_projects) == before
