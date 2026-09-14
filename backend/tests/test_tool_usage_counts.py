"""Usage shown in Settings is persisted, scoped by kind, and survives cleanup."""
from agentdesk import config, db, store
from agentdesk.routers import tools as tools_router
from agentdesk.runtime import tools


def test_catalogue_counts_all_tool_sources_and_preserves_zero(client, monkeypatch):
    name = client.get('/api/tools').json()['builtin'][0]['name']
    mcp_name = 'mcp__example__read'
    monkeypatch.setattr(tools_router, '_mcp_entries', lambda: [{'name': mcp_name}])
    db.with_session(store.record_uses, [(3, 'tool', name), (4, 'tool', name),
                                      (3, 'skill', name), (0, 'mcp_server', 'example'),
                                      (3, 'tool', mcp_name)])
    custom = db.with_session(store.upsert_custom_tool, slug='counted-custom', name='Counted', kind='script')
    db.with_session(store.touch_custom_tool, custom['slug'])
    payload = client.get('/api/tools').json()
    counts = {r['name']: r['use_count'] for r in payload['builtin']}
    assert counts[name] == 2
    assert counts[mcp_name] == 1
    assert any(count == 0 for count in counts.values())
    assert next(r for r in payload['custom'] if r['slug'] == custom['slug'])['use_count'] == 1
    assert client.get('/api/tools').json() == payload  # reads do not increment


async def test_dispatch_counts_failed_calls_but_not_unavailable_or_disabled(data_dir):
    config.update_settings({'approval_mode': 'off'})
    project = db.with_session(store.create_project, 'Counts', 'Verify dispatch')
    agent = db.with_session(store.create_agent, name='Counter', project_id=project['id'])
    ctx = tools.ToolContext(agent=agent)
    assert '[error]' in await tools.execute(ctx, 'read_file', {'path': 'missing.txt'})
    assert db.with_session(store.tool_use_counts)['read_file'] == 1
    await tools.execute(ctx, 'no_such_tool', {})
    config.update_settings({'disabled_tools': ['read_file']})
    await tools.execute(ctx, 'read_file', {'path': 'missing.txt'})
    assert db.with_session(store.tool_use_counts) == {'read_file': 1}


async def test_skill_loads_are_persisted_and_visible(client):
    skill = client.post('/api/skills', json={'name': 'Usage example', 'body': 'Read this.', 'scope': 'all'}).json()
    config.update_settings({'approval_mode': 'off'})
    project = db.with_session(store.create_project, 'Skills', 'Verify skill loads')
    agent = db.with_session(store.create_agent, name='Skill user', project_id=project['id'])
    ctx = tools.ToolContext(agent=agent)
    assert '[error]' not in await tools.execute(ctx, 'use_skill', {'name': skill['slug']})
    assert '[error]' not in await tools.execute(ctx, 'read_skill_file', {'name': skill['slug'], 'path': 'SKILL.md'})
    await tools.execute(ctx, 'list_skills', {})
    listed = next(r for r in client.get('/api/skills').json() if r['slug'] == skill['slug'])
    assert listed['use_count'] == 2
    assert listed['last_used_at']
    assert client.get('/api/skills/' + skill['slug']).json()['use_count'] == 2


def test_deleting_agents_keeps_totals_without_double_counting(data_dir):
    project = db.with_session(store.create_project, 'Cleanup', 'Keep counts')
    a = db.with_session(store.create_agent, name='First', project_id=project['id'])
    b = db.with_session(store.create_agent, name='Second', project_id=project['id'])
    db.with_session(store.record_uses, [(a['id'], 'tool', 'read_file'), (b['id'], 'tool', 'read_file')])
    db.with_session(store.delete_agent, a['id'])
    assert db.with_session(store.tool_use_counts) == {'read_file': 2}
    db.with_session(store.delete_agent, b['id'])
    db.with_session(store.delete_agent, b['id'])
    assert db.with_session(store.tool_use_counts) == {'read_file': 2}
    rows = db.with_session(store.list_tool_usage, 'tool')
    assert len(rows) == 1 and rows[0]['agent_id'] == 0

    db.reset()
    db.init()
    assert db.with_session(store.tool_use_counts) == {'read_file': 2}
