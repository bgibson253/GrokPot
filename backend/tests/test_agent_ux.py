"""Task attribution and autonomy checks with a disposable database."""
import asyncio
import pytest
from agentdesk import db, store
from agentdesk.runtime import administrator, agent_runner, control, inbox, tools, operate, prompts

@pytest.fixture
def team(data_dir, monkeypatch):
    project=db.with_session(store.create_project, 'UX', '', 'active')
    admin=db.with_session(store.ensure_core_agents)['administrator']
    lead=db.with_session(store.create_agent, name='Project Lead', kind='lead', project_id=project['id'])
    coder=db.with_session(store.create_agent, name='Frontend Coder', project_id=project['id'], recommended_tier='frontier')
    def submit(*args):
        future=asyncio.get_running_loop().create_future();future.set_result('Done');return future
    monkeypatch.setattr(inbox.orchestrator,'submit',submit)
    return project,admin,lead,coder

@pytest.mark.asyncio
@pytest.mark.parametrize('sender_index', [1,2,3])
@pytest.mark.parametrize('entry', ['assignment','nonblocking','delegation','operate'])
async def test_agent_entrypoints_preserve_origin(team, sender_index, entry):
    _,admin,lead,coder=team
    sender=team[sender_index];target=coder if sender!=coder else lead
    ctx=tools.ToolContext(agent=sender)
    if entry=='assignment':
        await tools._assign_task(ctx,{'agent_name':target['name'],'title':'Fix','instructions':'Correct this'})
    elif entry=='nonblocking':
        await tools._send_message_to_agent(ctx,{'agent_name':target['name'],'message':'Correct this','wait_for_reply':False})
    elif entry=='delegation':
        await inbox.request_from_agent(sender_agent_id=sender['id'],sender_task_id=None,target=target,title='Fix',instructions='Correct this')
    else:
        await operate._assign_task(ctx,{'agent_id':target['id'],'title':'Fix','instructions':'Correct this'})
    task=db.with_session(store.list_tasks,target['id'])[0]
    assert task['origin']=={'origin':'agent','sender_agent_id':sender['id'],'sender_name':sender['name'],'recipient_agent_id':target['id'],'recipient_name':target['name']}
    for kind in ['user','assistant','final']:
        await agent_runner.trace(target['id'],kind,'text',task_id=task['id'],meta={'model':'mock'})
    traces=db.with_session(store.list_traces,target['id'])
    assert len(traces)==3
    assert all(t['meta']['route']==task['origin'] and t['meta']['model']=='mock' for t in traces)

@pytest.mark.asyncio
async def test_human_and_automation_origins(team):
    coder=team[3]
    human=await agent_runner.start_task(coder['id'],'Human','Message')
    automated=db.with_session(store.create_task,coder['id'],'Scheduled','Message')
    assert human['origin']['sender_name']=='You'
    assert human['origin']['origin']=='user'
    assert automated['origin']['sender_name']=='Automation'

@pytest.mark.asyncio
async def test_retry_and_helper_deletion_preserve_names(team):
    _,_,lead,coder=team
    task=await administrator.assign_task(lead,'Report','Accepted',sender_agent_id=coder['id'])
    db.with_session(store.update_task,task['id'],'done')
    db.with_session(store.delete_agent,coder['id'])
    retried=await control.retry_task(task['id'])
    assert retried['origin']==task['origin']
    await agent_runner.trace(lead['id'],'user','Accepted',task_id=retried['id'])
    traces=db.with_session(store.list_traces,lead['id'])
    assert traces[-1]['meta']['route']['sender_name']=='Frontend Coder'

def test_legacy_tasks_migrate_without_becoming_human(team):
    coder=team[3]
    task=db.with_session(store.create_task,coder['id'],'Legacy','Old input')
    engine=db.init()
    with engine.begin() as connection: connection.exec_driver_sql('ALTER TABLE tasks DROP COLUMN origin_json')
    db._migrate(engine);db._migrate(engine)
    restored=db.with_session(store.get_task,task['id'])
    assert restored['origin']=={}
    assert restored['instructions']=='Old input'

@pytest.mark.asyncio
async def test_custom_prompts_get_current_policies(team):
    for agent in team[1:]:
        agent={**agent,'system_prompt':'Legacy policy: ask Lead before coding.'}
        text=await agent_runner._system_prompt(agent,{})
        assert text.endswith(prompts.TEAM_EXECUTION_POLICY)
        assert 'do not need Lead or Administrator permission for coding changes' in text
        assert 'Before creating a tool or skill, search the web' in text
        assert 'delete them through supported agent controls instead of pausing them' in text
    assert administrator.planning_system_prompt().endswith(prompts.TEAM_EXECUTION_POLICY)
