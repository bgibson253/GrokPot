"""Voice commands relay once and preserve the Administrator's actual answer."""
from unittest.mock import AsyncMock

import pytest

from agentdesk import db, store
from agentdesk.runtime import concierge


@pytest.mark.asyncio
async def test_voice_relays_directly_and_returns_complete_answer(data_dir, core_agents, monkeypatch):
    answer = 'I will check the microphone.\nThe complete Administrator answer, including its last sentence.'
    run = AsyncMock(return_value=({'id': 123}, answer))
    monkeypatch.setattr(concierge.agent_runner, 'run_task_now', run)
    response = await concierge.handle_user_message('Fix the microphone', 'voice')
    args, kwargs = run.call_args
    assert args == (core_agents['administrator']['id'], 'Voice request from the user', 'Fix the microphone')
    assert kwargs == {'timeout': None, 'sender_agent_id': core_agents['concierge']['id']}
    assert response['reply'] == answer
    assert run.await_count == 1
    messages = db.with_session(store.list_messages, None, core_agents['concierge']['id'])
    assert [(m['role'], m['channel']) for m in messages] == [('user', 'voice'), ('assistant', 'voice')]
    assert messages[-1]['content'] == answer
    assert messages[-1]['id'] == response['message_id']


@pytest.mark.asyncio
async def test_typed_chat_keeps_concierge_routing(data_dir, core_agents, monkeypatch):
    run = AsyncMock(return_value=({'id': 123}, 'Hello'))
    monkeypatch.setattr(concierge.agent_runner, 'run_task_now', run)
    await concierge.handle_user_message('Hello', 'chat')
    assert run.call_args.args[0] == core_agents['concierge']['id']
    assert run.call_args.kwargs['timeout'] == concierge.REPLY_TIMEOUT
