"""Lean project creation and non-destructive lead transfers against disposable data."""
import asyncio
import json

from agentdesk import db, store, config
from agentdesk.runtime import administrator, tools
from agentdesk.runtime.inbox import orchestrator


async def test_one_agent_plan_keeps_implementation_and_does_not_add_coordinator(data_dir):
    spec = {"name": "Builder", "role": "Build and verify the app", "system_prompt": "Own implementation.",
            "recommended_tier": "standard", "rationale": "One owner minimizes handoffs.",
            "responsibilities": ["Implement and verify the app."], "first_task": "Ship the app."}
    outcome = await administrator.apply_plan_fallback('```json\n' + json.dumps({
        "name": "Solo", "goal": "Ship it", "agents": [spec]}) + '\n```')
    rows = db.with_session(store.list_agents, outcome['project']['id'])
    assert len(rows) == 1
    lead = rows[0]
    assert lead['kind'] == 'lead' and outcome['lead']['id'] == lead['id']
    for key in ('name', 'role', 'system_prompt', 'recommended_tier', 'rationale'):
        assert lead[key] == spec[key]
    tasks = db.with_session(store.list_tasks, lead['id'])
    assert len(tasks) == 1 and tasks[0]['instructions'] == 'Ship the app.'
    await orchestrator.shutdown()


async def test_explicit_lead_spec_preserves_coding_prompt_and_tier(data_dir):
    spec = {"name": "Builder", "kind": "lead", "role": "Coding", "system_prompt": "Keep coding.",
            "recommended_tier": "fast", "rationale": "Mechanical change."}
    result = await administrator.apply_plan_fallback('```json\n' + json.dumps({
        "name": "Explicit", "agents": [spec, {"name": "Writer", "role": "Docs"}]}) + '\n```')
    assert len(result['agents']) == 2
    assert result['lead']['system_prompt'] == spec['system_prompt']
    assert result['lead']['recommended_tier'] == 'fast'
    await orchestrator.shutdown()


def test_manual_creation_makes_first_agent_lead_without_replacing_its_config(client):
    project = db.with_session(store.create_project, 'Manual', '', 'active')
    made = client.post(f"/api/projects/{project['id']}/agents", json={
        'name': 'Coder', 'role': 'Coding', 'system_prompt': 'Implement it.', 'model': 'mock:mock',
        'recommended_tier': 'standard'}).json()
    assert made['kind'] == 'lead'
    assert made['role'] == 'Coding' and made['system_prompt'] == 'Implement it.'
    assert len(db.with_session(store.list_agents, project['id'])) == 1
    second = client.post(f"/api/projects/{project['id']}/agents", json={'name': 'Writer'}).json()
    assert second['kind'] == 'worker'
    assert db.with_session(store.get_project, project['id'])['lead_agent_id'] == made['id']


def test_lead_transfer_preserves_both_agents_and_owned_work(client):
    project = db.with_session(store.create_project, 'Transfer', '', 'active')
    first = db.with_session(store.create_agent, name='First', project_id=project['id'], kind='lead')
    second = db.with_session(store.create_agent, name='Coder', project_id=project['id'],
        role='Implement', system_prompt='Keep working', model='mock:mock', recommended_tier='frontier')
    helper = db.with_session(store.create_agent, name='Helper', project_id=project['id'], parent_agent_id=second['id'])
    task = db.with_session(store.create_task, second['id'], 'Owned work', 'Continue', project['id'])
    path = f"/api/projects/{project['id']}/lead/{second['id']}"
    for _ in range(2):
        response = client.put(path)
        assert response.status_code == 200, response.text
    updated = db.with_session(store.get_agent, second['id'])
    for key, value in second.items():
        if key not in ('kind', 'effective_tools'):
            assert updated[key] == value, key
    assert updated['kind'] == 'lead'
    assert db.with_session(store.get_agent, first['id'])['kind'] == 'worker'
    assert db.with_session(store.get_agent, helper['id'])['parent_agent_id'] == second['id']
    assert db.with_session(store.get_task, task['id']) == {k: v for k, v in task.items() if k != 'event_seq'}
    # A lead that codes can still own a helper.
    db.with_session(store.create_agent, name='Another helper', project_id=project['id'], parent_agent_id=second['id'])
    snapshot = client.get('/api/state').json()
    entry = next(p for p in snapshot['projects'] if p['id'] == project['id'])
    assert entry['lead_agent_id'] == second['id'] and entry['agents'][0]['id'] == second['id']


def test_invalid_transfer_does_not_change_current_lead(client):
    p = db.with_session(store.create_project, 'Own', '', 'active')
    lead = db.with_session(store.create_agent, name='Lead', project_id=p['id'], kind='lead')
    other = db.with_session(store.create_project, 'Other', '', 'active')
    outsider = db.with_session(store.create_agent, name='Outsider', project_id=other['id'])
    helper = db.with_session(store.create_agent, name='Helper', project_id=p['id'], parent_agent_id=lead['id'])
    for agent_id, code in ((outsider['id'], 409), (helper['id'], 409), (99999, 404)):
        assert client.put(f"/api/projects/{p['id']}/lead/{agent_id}").status_code == code
        assert db.with_session(store.get_lead, p['id'])['id'] == lead['id']
    assert client.put(f"/api/projects/99999/lead/{lead['id']}").status_code == 404


async def test_concurrent_creations_have_exactly_one_lead(data_dir):
    p = db.with_session(store.create_project, 'Concurrent', '', 'active')
    await asyncio.gather(*(administrator.create_agent(p['id'], name, 'Coding') for name in ('A', 'B')))
    agents = db.with_session(store.list_agents, p['id'])
    assert len(agents) == 2
    assert [a['kind'] for a in agents] == ['lead', 'worker']
    assert db.with_session(store.get_project, p['id'])['lead_agent_id'] == agents[0]['id']
    await asyncio.gather(*(administrator.select_lead(p['id'], a['id']) for a in agents))
    final = db.with_session(store.list_agents, p['id'])
    assert [a['kind'] for a in final] == ['lead', 'worker']
    assert db.with_session(store.get_project, p['id'])['lead_agent_id'] == final[0]['id']


async def test_general_flag_only_removes_lead_designation(data_dir):
    from agentdesk.routers.projects import _drop_lead
    p = db.with_session(store.create_project, 'General', '', 'active')
    a = await administrator.create_agent(p['id'], 'Coder', 'Coding')
    t = db.with_session(store.create_task, a['id'], 'Work', 'Do it', p['id'])
    db.with_session(store.set_project_general, p['id'], True)
    await _drop_lead(p['id'])
    assert db.with_session(store.get_agent, a['id'])['kind'] == 'worker'
    assert db.with_session(store.get_task, t['id']) == {k: v for k, v in t.items() if k != 'event_seq'}
    assert db.with_session(store.get_project, p['id'])['lead_agent_id'] is None


async def test_supported_operation_selects_existing_agent(data_dir):
    config.update_settings({'approval_mode': 'off'})
    admin = db.with_session(store.ensure_core_agents)['administrator']
    p = db.with_session(store.create_project, 'Operated', '', 'active')
    a = await administrator.create_agent(p['id'], 'Coder', 'Coding')
    b = await administrator.create_agent(p['id'], 'Writer', 'Docs')
    result = json.loads(await tools.execute(tools.ToolContext(agent=admin), 'operate_agentdesk',
        {'action': 'set_project_lead', 'params': {'project_id': p['id'], 'agent_id': b['id']}}))
    assert result['ok'] and result['lead']['id'] == b['id']
    assert db.with_session(store.get_agent, a['id'])['kind'] == 'worker'
    assert len(db.with_session(store.list_agents, p['id'])) == 2
