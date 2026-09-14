"""User deletion hides built-ins durably and refuses stale agent calls."""
import json
from agentdesk import config, db, store
from agentdesk.runtime import tools


def test_delete_restore_catalogue_and_agent_tools(client, data_dir):
    agent = next(a for a in client.get('/api/agents').json() if a['kind'] == 'administrator')
    for name in ['web_search', 'finish', 'operate_agentdesk']:
        assert client.delete(f'/api/tools/builtin/{name}').status_code == 200
        payload = client.get('/api/tools').json()
        assert name in payload['deleted_builtin']
        assert name not in {row['name'] for row in payload['builtin']}
        offered = client.get(f"/api/agents/{agent['id']}/tools").json()['effective_tools']
        assert name not in {row['name'] for row in offered}
        assert name in json.loads((data_dir / 'settings.json').read_text())['deleted_builtin_tools']
        # A normal settings update must not revive a deleted built-in.
        config.update_settings({'disabled_tools': []})
        assert name in tools.disabled_names(agent)
        assert client.post(f'/api/tools/builtin/{name}/restore').status_code == 200
        assert name in {row['name'] for row in client.get('/api/tools').json()['builtin']}
        assert name in {row['name'] for row in tools.tools_for(agent)}
    assert client.delete('/api/tools/builtin/no_such_tool').status_code == 404
    assert client.post('/api/tools/builtin/no_such_tool/restore').status_code == 404


async def test_deleted_builtin_stale_call_never_executes(data_dir, monkeypatch):
    project = db.with_session(store.create_project, 'Delete', 'Verify')
    agent = db.with_session(store.create_agent, name='Reader', project_id=project['id'])
    def forbidden(*args, **kwargs):
        raise AssertionError('Deleted handler must not run')
    monkeypatch.setitem(tools._HANDLERS, 'read_file', forbidden)
    config.update_settings({'deleted_builtin_tools': ['read_file']})
    assert 'switched off' in await tools.execute(tools.ToolContext(agent=agent), 'read_file', {'path': 'anything'})
    assert db.with_session(store.tool_use_counts).get('read_file', 0) == 0


def test_workflow_save_preserves_dragged_agent_and_position(client):
    project = client.post('/api/projects', json={'name': 'Workflow', 'goal': 'Verify'}).json()
    agent = db.with_session(store.create_agent, name='Step owner', project_id=project['id'])
    created = client.post(f"/api/projects/{project['id']}/workflows", json={'name':'Drag flow','template':'blank'}).json()
    graph = {'nodes': [
        {'id':'start','type':'start','title':'Start'},
        {'id':'agent','type':'step','title':'Step owner','agent_id':agent['id'],'agent_name':agent['name'],'instructions':'Do the task','position':{'x':251,'y':109}},
        {'id':'end','type':'end','title':'End'},
    ],'edges':[{'id':'a','from':'start','to':'agent'},{'id':'b','from':'agent','to':'end'}]}
    response = client.put(f"/api/workflows/{created['id']}",json={'graph':graph})
    assert response.status_code == 200, response.text
    saved = client.get(f"/api/workflows/{created['id']}").json()['graph']
    step = next(n for n in saved['nodes'] if n['id']=='agent')
    assert step['agent_id']==agent['id'] and step['position']=={'x':251,'y':109}
    assert len(saved['edges'])==2
