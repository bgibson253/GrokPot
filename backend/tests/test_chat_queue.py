"""Direct chat acceptance must not wait for an agent's current task."""
import asyncio
from unittest.mock import AsyncMock

import pytest
from agentdesk import db, store
from agentdesk.routers.agents import agent_chat
from agentdesk.runtime import agent_runner
from agentdesk.runtime.inbox import orchestrator


async def test_enqueue_chat_returns_persisted_task_without_waiting(data_dir, monkeypatch):
    db.with_session(store.ensure_core_agents)
    project = db.with_session(store.create_project, 'Queue test', 'Chat', 'active')
    agent = db.with_session(store.create_agent, name='Busy', project_id=project['id'])
    pending = asyncio.get_running_loop().create_future()
    submitted = []
    monkeypatch.setattr(orchestrator, 'submit', lambda task_id, agent_id: submitted.append((task_id, agent_id)) or pending)
    monkeypatch.setattr(agent_runner, 'run_task_now', AsyncMock(side_effect=AssertionError('Must not wait')))
    response = await asyncio.wait_for(agent_chat(agent['id'], {'text': 'Next request', 'enqueue_only': True}), 1)
    assert not pending.done()
    assert response['queued'] is True and response['reply'] is None
    task = response['task']
    assert response['task_id'] == task['id']
    assert task['instructions'] == 'Next request' and task['status'] == 'queued'
    assert submitted == [(task['id'], agent['id'])]
    persisted = await db.run_db(store.get_task, task['id'])
    assert persisted['instructions'] == 'Next request'


async def test_default_chat_contract_still_waits(data_dir, monkeypatch):
    db.with_session(store.ensure_core_agents)
    agent = db.with_session(store.create_agent, name='Default')
    run = AsyncMock(return_value=({'id': 123}, 'Done'))
    monkeypatch.setattr(agent_runner, 'run_task_now', run)
    assert await agent_chat(agent['id'], {'text': 'Hello'}) == {'reply': 'Done', 'task_id': 123, 'queued': False}
    run.assert_awaited_once()


async def test_enqueue_rejects_paused_agent(data_dir):
    from fastapi import HTTPException
    db.with_session(store.ensure_core_agents)
    agent = db.with_session(store.create_agent, name='Paused')
    await db.run_db(store.update_agent, agent['id'], paused=True)
    with pytest.raises(HTTPException) as error:
        await agent_chat(agent['id'], {'text': 'Hello', 'enqueue_only': True})
    assert error.value.status_code == 409
