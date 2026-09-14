"""Auto agents see current routing and task effort before their instructions."""
from unittest.mock import AsyncMock

import pytest

from agentdesk.runtime import agent_context, auto_effort


@pytest.mark.parametrize('role', ['administrator', 'concierge', 'lead', 'worker'])
def test_context_precedes_instructions_and_refreshes(role):
    agent = {'id': 42, 'kind': role, 'effort': 'auto'}
    for level in ('low', 'high'):
        with agent_context.calling(agent=agent, effort=level):
            system = auto_effort.request_system('Saved instructions', agent, 'chatgpt', 'resolved-model')
        assert system.startswith('[GrokPot runtime context]\nCurrent model: chatgpt:resolved-model')
        assert f'Current task effort: {level} (requested;' in system
        assert system.index('Current task effort:') < system.index('Saved instructions')
        assert 'Otherwise call set_effort' in system
        assert 'proceed with the task without a selection-only reply' in system
    assert agent['effort'] == 'auto'


@pytest.mark.parametrize('agent', [None, {}, {'effort': 'high'}, {'effort': ''}])
def test_manual_effort_is_unchanged(agent):
    assert auto_effort.request_system('original', agent, 'mock', 'mock') == 'original'


@pytest.mark.asyncio
async def test_resolved_route_context_reaches_provider(data_dir, monkeypatch):
    from agentdesk.providers import failover
    from agentdesk.providers.base import LLMReply
    from agentdesk.runtime import budget

    invoke = AsyncMock(return_value=LLMReply(text='done'))
    monkeypatch.setattr(budget, 'invoke', invoke)
    agent = {'id': 42, 'effort': 'auto', 'model': 'mock:old-model'}
    messages = [{'role': 'user', 'content': 'Assigned task'}]
    with agent_context.calling(agent=agent, effort='medium'):
        await failover._chat_accounts('mock:actual-route', agent, 'instructions', messages)
    args = invoke.await_args.args
    assert args[1] == 'actual-route'
    assert 'Current model: mock:actual-route' in args[2]
    assert 'Current task effort: medium' in args[2]
    assert args[3] == messages
    assert agent['model'] == 'mock:old-model'


@pytest.mark.asyncio
async def test_same_effort_handoff_is_once_and_invalid_selection_does_not_resume(data_dir, monkeypatch):
    from agentdesk.runtime import tools

    agent = {'id': 42, 'effort': 'auto'}
    monkeypatch.setattr(auto_effort.db, 'run_db', AsyncMock(return_value=agent))
    ctx = tools.ToolContext(agent=agent)
    assert '[error]' in await auto_effort.select_effort(ctx, {'level': 'invalid', 'reason': 'Invalid'})
    assert not ctx.scratch
    await auto_effort.select_effort(ctx, {'level': 'low', 'reason': 'Simple task'})
    assert ctx.scratch.pop('effort_continue') is True
    assert ctx.scratch.get('effort_changes', 0) == 0
    # Even at the change cap, keeping the selected level must permit real work.
    ctx.scratch['effort_changes'] = 4
    result = await auto_effort.select_effort(ctx, {'level': 'low', 'reason': 'Still simple'})
    assert 'already active' in result and 'Continue and complete' in result
    assert not ctx.scratch.get('effort_continue')
    assert '[error]' in await auto_effort.select_effort(ctx, {'level': 'high', 'reason': 'Change again'})
    assert ctx.scratch['auto_effort'] == 'low'


@pytest.mark.asyncio
@pytest.mark.parametrize('level', ['low', 'high'])
async def test_resume_preserves_pending_effort_handoff(data_dir, monkeypatch, level):
    from agentdesk import db, store
    from agentdesk.providers.base import LLMReply
    from agentdesk.runtime import agent_runner, journal, tools

    agent = db.with_session(store.create_agent, name='Resume effort', model='mock:mock', effort='auto')
    task = db.with_session(store.create_task, agent['id'], 'Resume', 'Complete the original work')
    await journal.record(task['id'], 'checkpoint', phase='ready', iteration=1, system='Test',
                         messages=[{'role': 'user', 'content': task['instructions']},
                                   {'role': 'assistant', 'content': 'Effort selected.'}],
                         scratch={'effort_assessed': True, 'auto_effort': level, 'effort_continue': True})
    seen = []

    async def request(*args):
        seen.append(agent_context.get_call()['effort'])
        assert args[3][0]['content'] == task['instructions']
        assert 'Continue and complete the original task now' in args[3][-1]['content']
        saved = db.with_session(journal.last_checkpoint, task['id'])
        assert not saved['scratch'].get('effort_continue')
        assert saved['messages'][-1] == args[3][-1]
        return LLMReply(text='Original work completed.'), 'default', None

    monkeypatch.setattr(agent_runner.failover, 'chat_with_failover', request)
    ctx = tools.ToolContext(agent=agent, task_id=task['id'])
    result = await agent_runner._run_loop(ctx, {**task, 'resume': True})
    assert result == 'Original work completed.'
    assert seen == [level]


@pytest.mark.asyncio
async def test_sufficient_effort_can_finish_without_selection(data_dir, monkeypatch):
    from agentdesk import db, store
    from agentdesk.providers.base import LLMReply
    from agentdesk.runtime import agent_runner, tools

    agent = db.with_session(store.create_agent, name='Simple task', model='mock:mock', effort='auto')
    task = db.with_session(store.create_task, agent['id'], 'Simple task', 'Answer the question')
    monkeypatch.setattr(agent_runner, '_system_prompt', AsyncMock(return_value='Test'))
    request = AsyncMock(return_value=(LLMReply(text='The answer.'), 'default', None))
    monkeypatch.setattr(agent_runner.failover, 'chat_with_failover', request)
    result = await agent_runner._run_loop(tools.ToolContext(agent=agent, task_id=task['id']), task)
    assert result == 'The answer.'
    request.assert_awaited_once()
