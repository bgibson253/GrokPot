"""Regression checks for recovery and F1-F4; no real providers or Git commands."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from sqlalchemy import text

from agentdesk import db, store, config
from agentdesk.app import create_app
from agentdesk.events import bus
from agentdesk.runtime import agent_runner, control, checkpoints, scheduler, usage
from agentdesk.runtime.inbox import orchestrator
from agentdesk.providers import health
from agentdesk.providers.base import ProviderError


@pytest.fixture
async def isolated(data_dir, monkeypatch):
    health.reset()
    events = []
    monkeypatch.setattr(bus, 'publish', lambda kind, **fields: events.append({'type':kind, **fields}))
    await orchestrator.shutdown()
    agent = db.with_session(store.create_agent, name='Reliability', model='mock:mock')
    yield agent, events
    await orchestrator.shutdown()
    health.reset()


def task_for(agent, name='Task'):
    return db.with_session(store.create_task, agent['id'], name, 'Say hello.', agent['project_id'])


async def terminal(task_id):
    for _ in range(200):
        row = await db.run_db(store.get_task, task_id)
        if row['status'] in {'done','failed','cancelled'}:
            return row
        await asyncio.sleep(.01)
    raise AssertionError('Task did not settle')


async def test_startup_closes_interrupted_and_restores_queued_in_order(isolated):
    agent, events = isolated
    running, blocked, queued1, queued2 = [task_for(agent, x) for x in ['running','blocked','one','two']]
    db.with_session(store.update_task, running['id'], 'running')
    db.with_session(store.update_task, blocked['id'], 'blocked')
    db.with_session(store.set_agent_status, agent['id'], 'green', 'stale', 99)
    db.with_session(store.update_agent, agent['id'], paused=True)
    queued = await control.settle_orphaned_tasks()
    assert [t['id'] for t in queued] == [queued1['id'],queued2['id']]
    for t in [running, blocked]:
        row = db.with_session(store.get_task, t['id'])
        assert row['status']=='failed' and row['finished_at'] and row['result'].startswith('[interrupted]')
    restored = db.with_session(store.get_agent, agent['id'])
    assert restored['status']=='red' and restored['status_detail']=='Paused'
    assert restored['waiting_on_agent_id'] is None
    assert restored['last_error']['task_id']==blocked['id']
    assert len([e for e in events if e['type']=='task'])==2
    assert not orchestrator.gate(agent['id']).is_set()


def test_lifespan_requeues_persisted_work(data_dir, monkeypatch):
    agent = db.with_session(store.create_agent, name='startup', model='mock:mock')
    db.with_session(store.update_agent, agent['id'], paused=True)
    row = task_for(agent)
    interrupted = task_for(agent)
    db.with_session(store.update_task, interrupted['id'], 'running')
    with TestClient(create_app(), base_url='http://127.0.0.1') as client:
        assert client.get(f'/api/tasks/{interrupted["id"]}').json()['status']=='failed'
        assert client.get(f'/api/tasks/{row["id"]}').json()['status']=='queued'
        client.post(f'/api/agents/{agent["id"]}/resume')
        # Poll read-only API; model is mock and checkpoint hooks are disabled.
        import time
        for _ in range(100):
            current=client.get(f'/api/tasks/{row["id"]}').json()
            if current['status']=='done':break
            time.sleep(.02)
        assert current['status']=='done'


async def test_before_checkpoint_exception_settles_task_and_serialized_error(isolated, monkeypatch):
    agent, events=isolated; row=task_for(agent)
    monkeypatch.setattr(checkpoints,'take_for_task',AsyncMock(side_effect=RuntimeError('secret-sk-token')))
    await agent_runner.execute_task(row['id'],agent['id'])
    current=db.with_session(store.get_task,row['id']); saved=db.with_session(store.get_agent,agent['id'])
    assert current['status']=='failed' and current['finished_at']
    assert saved['status']=='red' and saved['last_error']['task_id']==row['id']
    datetime.fromisoformat(saved['last_error']['at'])
    assert 'secret-sk-token' not in str(events)
    assert any(e['type']=='agent_status' and e['last_error']==saved['last_error'] for e in events)
    await agent_runner._settle(agent['id'])
    assert db.with_session(store.get_agent,agent['id'])['last_error']==saved['last_error']
    monkeypatch.setattr(checkpoints,'take_for_task',AsyncMock())
    success=task_for(agent)
    await agent_runner.execute_task(success['id'],agent['id'])
    assert db.with_session(store.get_task,success['id'])['status']=='done'
    assert db.with_session(store.get_agent,agent['id'])['last_error'] is None
    transport=httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport,base_url='http://127.0.0.1') as client:
        state=(await client.get('/api/state')).json()
        assert next(a for a in state['agents'] if a['id']==agent['id'])['last_error'] is None


async def test_worker_outer_exception_and_notification_failure_settle(isolated,monkeypatch):
    agent,events=isolated; row=task_for(agent)
    monkeypatch.setattr(agent_runner,'execute_task',AsyncMock(side_effect=RuntimeError('secret')))
    monkeypatch.setattr(agent_runner.notify,'notify',AsyncMock(side_effect=RuntimeError('notify unavailable')))
    result=await asyncio.wait_for(orchestrator.submit(row['id'],agent['id']),2)
    assert result.startswith('[failed]')
    assert db.with_session(store.get_task,row['id'])['status']=='failed'
    assert db.with_session(store.get_agent,agent['id'])['status']=='red'


async def test_circuit_parks_queue_respects_pause_then_cancel(isolated,monkeypatch):
    agent,events=isolated
    health.failure('mock','default',ProviderError('quota',kind='quota'),down=True)
    row=task_for(agent)
    execute=AsyncMock(); monkeypatch.setattr(agent_runner,'execute_task',execute)
    orchestrator.submit(row['id'],agent['id'])
    for _ in range(100):
        if db.with_session(store.get_agent,agent['id'])['status']=='yellow':break
        await asyncio.sleep(.01)
    assert db.with_session(store.get_task,row['id'])['status']=='queued'
    assert db.with_session(store.get_agent,agent['id'])['status']=='yellow'
    execute.assert_not_awaited()
    await control.pause_agent(agent['id']); health.reset()
    await asyncio.sleep(1.05)
    execute.assert_not_awaited()
    await control.cancel_task(row['id'])
    assert db.with_session(store.get_task,row['id'])['status']=='cancelled'
    assert db.with_session(store.get_agent,agent['id'])['status_detail']=='Paused'


async def test_circuit_reset_releases_queued_task(isolated):
    agent,_=isolated
    health.failure('mock','default',ProviderError('quota',kind='quota'),down=True)
    row=task_for(agent); future=orchestrator.submit(row['id'],agent['id'])
    await asyncio.sleep(.05); health.reset()
    await asyncio.wait_for(future,2)
    assert db.with_session(store.get_task,row['id'])['status']=='done'


async def test_cron_concurrent_fires_destack_and_health_skip(isolated,monkeypatch):
    agent,events=isolated
    job=db.with_session(store.create_cron,agent['id'],'*/5 * * * *','hello','every 5 min')
    monkeypatch.setattr(orchestrator,'submit',lambda *a:None)
    await asyncio.gather(*(scheduler.fire(job['id']) for _ in range(5)))
    assert len(db.with_session(store.list_tasks,agent['id']))==1
    assert len([e for e in events if e['type']=='trace' and e['trace']['meta'].get('skipped')])==4
    first=db.with_session(store.list_tasks,agent['id'])[0]
    db.with_session(store.update_task,first['id'],'done','ok',True)
    health.failure('mock','default',ProviderError('quota',kind='quota'),down=True)
    await scheduler.fire(job['id'])
    assert len(db.with_session(store.list_tasks,agent['id']))==1
    assert db.with_session(store.get_cron,job['id'])['last_run_at']
    health.reset(); await scheduler.fire(job['id'])
    assert len(db.with_session(store.list_tasks,agent['id']))==2


async def test_usage_task_endpoint_event_totals_and_null_legacy(isolated):
    agent,events=isolated; row=task_for(agent); other=task_for(agent)
    for tid in [row['id'],row['id'],other['id'],None]:
        await usage.record(agent=agent,provider='mock',model='mock',task_id=tid,
                           usage={'input_tokens':3,'output_tokens':2,'cached_tokens':1})
    assert [e['task_id'] for e in events if e['type']=='usage']==[row['id'],row['id'],other['id'],None]
    transport=httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport,base_url='http://127.0.0.1') as client:
        response=await client.get(f'/api/usage/tasks/{row["id"]}?limit=1')
        payload=response.json()
        assert response.status_code==200 and payload['task_id']==row['id']
        assert len(payload['rows'])==1 and payload['rows'][0]['task_id']==row['id']
        assert payload['totals']=={'input':6,'output':4,'cached_tokens':2,'calls':2,'cost_usd':0.0}
        assert (await client.get('/api/usage/tasks/99999')).status_code==404
        empty=task_for(agent)
        assert (await client.get(f'/api/usage/tasks/{empty["id"]}')).json()['totals']['calls']==0


async def test_transcript_task_filter_respects_agent_and_before_id(isolated):
    agent,_=isolated; one,two=task_for(agent),task_for(agent)
    second=db.with_session(store.create_agent,name='Other')
    rows=[]
    for aid,tid in [(agent['id'],one['id']),(agent['id'],two['id']),(second['id'],one['id']),(agent['id'],one['id'])]:
        rows.append(db.with_session(store.add_trace,agent_id=aid,task_id=tid,kind='assistant',content='text'))
    transport=httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport,base_url='http://127.0.0.1') as client:
        payload=(await client.get(f'/api/agents/{agent["id"]}/transcript?task_id={one["id"]}&before_id={rows[-1]["id"]}')).json()
        assert payload['agent_id']==agent['id']
        assert [r['id'] for r in payload['traces']]==[rows[0]['id']]


async def test_checkpoint_patch_additive_bounded_and_errors(isolated,monkeypatch,tmp_path):
    # Fake history at the Git I/O boundary; exercise actual runtime diff and HTTP serialization.
    project={'id':7}; checkpoint={'id':8,'project_id':7,'commit_sha':'a'*40}
    monkeypatch.setattr(checkpoints,'git_available',lambda:True)
    monkeypatch.setattr(checkpoints,'_resolve',AsyncMock(return_value=(project,checkpoint)))
    monkeypatch.setattr(checkpoints,'_workspace_path',lambda p:tmp_path)
    monkeypatch.setattr(checkpoints,'_repo_state',AsyncMock(return_value=None))
    monkeypatch.setattr(checkpoints,'external_actions',AsyncMock(return_value=[]))
    run=AsyncMock(return_value=(True,'--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+new\n',''))
    monkeypatch.setattr(checkpoints,'_History',lambda *a:SimpleNamespace(ensure=AsyncMock(return_value=True),stage=AsyncMock(return_value=True),numstat=AsyncMock(return_value={'x':(1,1)}),name_status=AsyncMock(return_value=[('M','x')]),run=run))
    transport=httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport,base_url='http://127.0.0.1') as client:
        old=(await client.get('/api/checkpoints/8/diff')).json()
        assert set(old)=={'checkpoint','files','repo','external'}
        new=(await client.get('/api/checkpoints/8/diff?patch=1')).json()
        assert {k:new[k] for k in old}==old
        assert '+new' in new['patch'] and new['patch_truncated'] is False
        assert '--no-ext-diff' in run.call_args.args and '--no-textconv' in run.call_args.args
        run.return_value=(True,'x'*200_001,'')
        limited=(await client.get('/api/checkpoints/8/diff?patch=1')).json()
        assert len(limited['patch'])==200_000 and limited['patch_truncated'] is True
        run.return_value=(False,'','secret')
        failed=await client.get('/api/checkpoints/8/diff?patch=1')
        assert failed.status_code==400 and 'secret' not in failed.text


@pytest.mark.parametrize('host',['evil.example','localhost.evil','localhost:bad','localhost@evil','127.evil.example','[::1]:bad','localhost,evil','localhost:','localhost/path'])
def test_untrusted_host_refused_for_reads_writes_and_ws(client,host):
    assert client.get('/api/state',headers={'Host':host}).status_code==403
    assert client.post('/api/agents',headers={'Host':host,'Origin':'http://'+host},json={}).status_code==403
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect('/ws',headers={'Host':host,'Origin':'http://'+host}):pass
    assert exc.value.code==1008


@pytest.mark.parametrize('host,origin',[('127.0.0.1:8765','http://127.0.0.1:8765'),('localhost:8765','http://localhost:5173'),('[::1]:8765','http://[::1]:8765'),('localhost:8765',None)])
def test_loopback_hosts_and_origins_work(client,host,origin):
    headers={'Host':host}
    if origin:headers['Origin']=origin
    assert client.put('/api/settings',headers=headers,json={'default_model':'mock:mock'}).status_code==200
    with client.websocket_connect('/ws',headers=headers) as ws:
        snapshot=ws.receive_json()
        assert snapshot['type']=='state_snapshot'
        assert all('last_error' in a for a in snapshot['state']['agents'])


def test_additive_columns_migrate_old_isolated_database(data_dir):
    from agentdesk.models import Base
    engine=db.init()
    with engine.begin() as conn:
        conn.exec_driver_sql('ALTER TABLE agents DROP COLUMN last_error_json')
        conn.exec_driver_sql('ALTER TABLE tasks DROP COLUMN source_cron_id')
        conn.exec_driver_sql('PRAGMA user_version=0')
    db.reset(); engine=db.init()
    with engine.connect() as conn:
        assert 'last_error_json' in {r[1] for r in conn.exec_driver_sql('PRAGMA table_info(agents)')}
        assert 'source_cron_id' in {r[1] for r in conn.exec_driver_sql('PRAGMA table_info(tasks)')}
    agent=db.with_session(store.create_agent,name='Migrated')
    assert agent['last_error'] is None
