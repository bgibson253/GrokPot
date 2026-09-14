"""Typed provider failures, bounded retries, circuits and Codex quota behavior."""
import asyncio
from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentdesk import db,store
from agentdesk.events import bus
from agentdesk.providers import failover,health,registry,mesh
from agentdesk.providers.base import LLMReply,ProviderError
from agentdesk.providers.errors import from_exception,retry_seconds
from agentdesk.providers.chatgpt_provider import ChatGPTProvider,quota_error
from agentdesk.runtime import codexserver,agent_runner


@pytest.fixture
async def setup_provider(data_dir,monkeypatch):
    health.reset(); events=[]
    monkeypatch.setattr(bus,'publish',lambda kind,**fields:events.append({'type':kind,**fields}))
    provider=SimpleNamespace(chat=AsyncMock(return_value=LLMReply(text='ok')))
    monkeypatch.setattr(registry,'resolve_full',lambda *a:('openai','default','model',provider))
    monkeypatch.setattr(registry,'resolve_spec3',lambda *a:('openai','','model'))
    monkeypatch.setattr(failover,'usable_accounts',lambda p:['default'])
    # These tests isolate same-provider retries; mesh has separate integration tests.
    monkeypatch.setattr(mesh,'plan',lambda *a:SimpleNamespace(eligible=(), candidates=()))
    yield provider,events
    health.reset()


@pytest.mark.parametrize('status,code,kind',[(402,'','quota'),(429,'insufficient_quota','quota'),(401,'','auth'),(403,'','auth'),(429,'','rate_limit'),(529,'','overloaded'),(500,'','overloaded'),(504,'','timeout'),(400,'','bad_request')])
def test_sdk_classification_and_redaction(status,code,kind):
    exc=RuntimeError('sk-secret Authorization: Bearer token https://name:pass@provider/?api_key=secret')
    exc.status_code=status; exc.body={'error':{'code':code,'message':str(exc)}}
    exc.response=SimpleNamespace(headers={'retry-after':'8'})
    error=from_exception(exc)
    assert error.kind==kind and error.status==status and error.retry_after==8
    assert not any(word in str(error) for word in ['sk-secret','token','pass@','api_key='])


def test_anthropic_credit_400_is_quota_and_unrelated_credit_request_is_not():
    exc=RuntimeError('opaque')
    exc.status_code=400; exc.body={'error':{'type':'invalid_request_error','message':'Your credit balance is too low to access the Anthropic API.'}}
    assert from_exception(exc).kind=='quota'
    exc.body={'error':{'message':'The credit_report model does not exist'}}
    assert from_exception(exc).kind=='bad_request'


def test_raw_cli_error_is_kept_for_trace_meta_but_not_the_message():
    from agentdesk.providers.errors import normalized, trace_meta
    cli = RuntimeError('Claude Code failed: Your organization has disabled Claude subscription access · use an API key sk-ant-abcdef1234567890 (Authorization: Bearer eyJhbGciOiJIUzI1NiJ9abc)')
    error = from_exception(cli, opaque=True)
    assert str(error) == 'Provider request failed. Check the account and model in Settings, then retry.'
    assert 'organization has disabled Claude subscription access' in error.raw
    assert 'sk-ant-abcdef' not in error.raw and 'eyJhbGci' not in error.raw
    # Re-wrapping through normalized() must not lose the raw text.
    again = normalized(ProviderError(str(error), kind='unknown', raw=error.raw))
    meta = trace_meta(again)['provider_error']
    assert meta['kind'] == 'unknown' and 'subscription access' in meta['raw']
    # Legacy ProviderError with only a message: its message is the raw text.
    legacy = normalized(ProviderError('Codex did not complete this turn. Check the account and retry.'))
    assert trace_meta(legacy)['provider_error']['raw'].startswith('Codex did not complete')


@pytest.mark.parametrize('name,kind',[('APITimeoutError','timeout'),('APIConnectionError','network'),('ConnectError','network')])
def test_sdk_transport_classification(name,kind):
    assert from_exception(type(name,(Exception,),{})('secret')).kind==kind


async def test_transient_retries_three_times_on_same_account(setup_provider,monkeypatch):
    provider,events=setup_provider
    provider.chat.side_effect=[ProviderError('temporarily unavailable',kind='overloaded',status=529),ProviderError('temporarily unavailable',kind='overloaded',status=529),LLMReply(text='ok')]
    sleeps=[]
    async def backoff(seconds):sleeps.append(seconds)
    monkeypatch.setattr(failover.asyncio,'sleep',backoff)
    reply,account,meta=await failover.chat_with_failover('openai:model',None,'',[])
    assert reply.text=='ok' and account=='default' and provider.chat.await_count==3
    assert meta['attempt']==3 and meta['kind']=='overloaded' and meta['from']==meta['to']=='default'
    assert len(sleeps)==2 and 1<=sleeps[0]<=1.25 and 4<=sleeps[1]<=4.25
    assert [e['state'] for e in events if e['type']=='provider_health']==['degraded','degraded','ok']


async def test_auth_not_retried_quota_opens_circuit_and_skips_second_call(setup_provider):
    provider,events=setup_provider
    provider.chat.side_effect=ProviderError('quota',kind='quota',status=402)
    with pytest.raises(ProviderError) as exc:await failover.chat_with_failover(None,None,'',[])
    assert exc.value.kind=='quota' and provider.chat.await_count==1
    assert health.remaining('openai','default')>0
    with pytest.raises(ProviderError):await failover.chat_with_failover(None,None,'',[])
    assert provider.chat.await_count==1
    state=[e for e in events if e['type']=='provider_health'][-1]
    assert state['state']=='down' and datetime.fromisoformat(state['retry_at']).tzinfo
    assert set(state)=={'type','provider','account','state','reason','retry_at'}
    health.reset(); provider.chat.side_effect=ProviderError('auth',kind='auth',status=401)
    with pytest.raises(ProviderError):await failover.chat_with_failover(None,None,'',[])
    assert provider.chat.await_count==2


async def test_failover_uses_next_account_and_records_kind(setup_provider,monkeypatch):
    provider,_=setup_provider
    provider.chat.side_effect=ProviderError('quota',kind='quota')
    other=SimpleNamespace(chat=AsyncMock(return_value=LLMReply(text='other')))
    monkeypatch.setattr(failover,'usable_accounts',lambda p:['default','work'])
    monkeypatch.setattr(registry,'get_provider',lambda *a:other)
    reply,account,meta=await failover.chat_with_failover(None,None,'',[])
    assert reply.text=='other' and account=='work'
    assert meta['kind']=='quota' and meta['attempt']==1 and meta['from']=='default'
    assert failover.blocked_for(None,None)[0]==0


async def test_cancel_during_backoff_propagates_without_retry(setup_provider,monkeypatch):
    provider,_=setup_provider
    provider.chat.side_effect=ProviderError('overloaded',kind='overloaded')
    entered=asyncio.Event()
    async def sleep(seconds):
        entered.set(); await asyncio.Event().wait()
    monkeypatch.setattr(failover.asyncio,'sleep',sleep)
    runner=asyncio.create_task(failover.chat_with_failover(None,None,'',[]))
    await asyncio.wait_for(entered.wait(),1)
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):await asyncio.wait_for(runner,.05)
    assert provider.chat.await_count==1


async def test_retry_after_too_long_opens_circuit_without_sleep(setup_provider):
    provider,_=setup_provider
    provider.chat.side_effect=ProviderError('limited',kind='rate_limit',retry_after=600)
    with pytest.raises(ProviderError):await failover.chat_with_failover(None,None,'',[])
    assert provider.chat.await_count==1 and health.remaining('openai','default')>590


async def test_only_one_probe_after_cooldown(setup_provider,monkeypatch):
    provider,_=setup_provider
    now=[1000.0]; monkeypatch.setattr(health.time,'time',lambda:now[0])
    health.failure('openai','default',ProviderError('quota',kind='quota'),down=True)
    now[0]+=61
    entered=asyncio.Event(); release=asyncio.Event()
    async def chat(*a):entered.set();await release.wait();return LLMReply(text='ok')
    provider.chat.side_effect=chat
    first=asyncio.create_task(failover.chat_with_failover(None,None,'',[]))
    await entered.wait()
    with pytest.raises(ProviderError):await failover.chat_with_failover(None,None,'',[])
    assert provider.chat.await_count==1
    release.set(); await first
    assert health.remaining('openai','default')==0


async def test_cancelled_probe_can_be_retried(setup_provider,monkeypatch):
    provider,_=setup_provider
    now=[1000.0]; monkeypatch.setattr(health.time,'time',lambda:now[0])
    health.failure('openai','default',ProviderError('quota',kind='quota'),down=True);now[0]+=61
    entered=asyncio.Event()
    async def chat(*a):entered.set();await asyncio.Event().wait()
    provider.chat.side_effect=chat
    first=asyncio.create_task(failover.chat_with_failover(None,None,'',[]));await entered.wait();first.cancel()
    with pytest.raises(asyncio.CancelledError):await first
    assert health.acquire('openai','default') is True
    health.release('openai','default')


async def test_subscription_turns_never_auto_retry(setup_provider,monkeypatch):
    provider,_=setup_provider
    monkeypatch.setattr(registry,'resolve_full',lambda *a:('chatgpt','default','model',provider))
    monkeypatch.setattr(registry,'resolve_spec3',lambda *a:('chatgpt','','model'))
    provider.chat.side_effect=ProviderError('network',kind='network')
    with pytest.raises(ProviderError):await failover.chat_with_failover(None,None,'',[])
    assert provider.chat.await_count==1


async def test_sdk_adapters_preserve_types_and_do_not_leak(data_dir,monkeypatch):
    from agentdesk.providers.anthropic_provider import AnthropicProvider
    from agentdesk.providers.openai_provider import OpenAIProvider
    error=RuntimeError('secret api key and prompt')
    error.status_code=529
    client=SimpleNamespace(messages=SimpleNamespace(create=AsyncMock(side_effect=error)),chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=error))))
    for provider in [AnthropicProvider(),OpenAIProvider()]:
        monkeypatch.setattr(provider,'_client',lambda:client)
        with pytest.raises(ProviderError) as exc:await provider.chat('model','',[])
        assert exc.value.kind=='overloaded' and exc.value.status==529
        assert 'secret' not in str(exc.value)


async def test_codex_quota_text_fails_task_with_warning(data_dir,monkeypatch):
    events=[];monkeypatch.setattr(bus,'publish',lambda kind,**fields:events.append({'type':kind,**fields}))
    monkeypatch.setattr(codexserver,'rate_limits',lambda:None)
    turn=AsyncMock(return_value=codexserver.TurnResult(text="You've hit your usage limit. Try again tomorrow."))
    monkeypatch.setattr(codexserver,'run_turn',turn)
    agent=db.with_session(store.create_agent,name='Codex quota',model='chatgpt:model')
    row=db.with_session(store.create_task,agent['id'],'test','hello')
    monkeypatch.setattr(registry,'resolve_full',lambda *a:('chatgpt','default','model',ChatGPTProvider()))
    monkeypatch.setattr(registry,'resolve_spec3',lambda *a:('chatgpt','','model'))
    monkeypatch.setattr(failover,'usable_accounts',lambda p:['default'])
    await agent_runner.execute_task(row['id'],agent['id'])
    assert db.with_session(store.get_task,row['id'])['status']=='failed'
    assert db.with_session(store.get_agent,agent['id'])['last_error']['task_id']==row['id']
    assert turn.await_count==1
    assert any(e['type']=='notify' and e['level']=='warning' for e in events)
    assert not any(e['type']=='task' and e['task']['status']=='done' for e in events)
    health.reset()


async def test_codex_exhausted_window_prevents_turn_but_last_success_is_kept(data_dir,monkeypatch):
    future=(datetime.now(timezone.utc)+timedelta(minutes=5)).isoformat()
    old=(datetime.now(timezone.utc)-timedelta(minutes=5)).isoformat()
    limits={'primary':{'used_percent':100,'resets_at':future}}
    monkeypatch.setattr(codexserver,'rate_limits',lambda:limits)
    turn=AsyncMock(return_value=codexserver.TurnResult(text='A useful answer about usage limits.'))
    monkeypatch.setattr(codexserver,'run_turn',turn)
    with pytest.raises(ProviderError) as exc:await ChatGPTProvider().chat('model','',[])
    assert exc.value.kind=='quota' and exc.value.retry_after>0
    turn.assert_not_awaited()
    limits['primary']['resets_at']=old
    async def final_call(*a,**kw):
        limits['primary']['resets_at']=future
        return codexserver.TurnResult(text='The requested work is complete.')
    turn.side_effect=final_call
    assert (await ChatGPTProvider().chat('model','',[])).text=='The requested work is complete.'


@pytest.mark.parametrize('value',[None,'bad','nan','inf','-inf'])
def test_retry_after_invalid_values_are_ignored(value):
    assert retry_seconds(value) is None


async def test_codex_whole_turn_timeout_is_specific_and_never_replayed(monkeypatch):
    monkeypatch.setattr(codexserver, 'rate_limits', lambda: {})
    monkeypatch.setattr(codexserver, 'run_turn', AsyncMock(side_effect=
        codexserver.CodexTurnTimeout('Codex did not finish the turn within 5400 s.', 504)))
    with pytest.raises(ProviderError) as caught:
        await ChatGPTProvider().chat('gpt-6-astra', '', [{'role': 'user', 'content': 'continue'}])
    error = caught.value
    assert error.kind == 'turn_timeout' and error.status == 504
    assert 'execution time limit' in str(error)
    assert '5400 s' in error.raw
    assert not failover.is_retryable(error)
    assert codexserver.run_turn.await_count == 1


async def test_codex_deadline_interrupts_and_reports_turn_timeout(monkeypatch):
    # Advance only the collector clock, without changing asyncio's own clock.
    ticks = iter([0.0, 6.0])
    monkeypatch.setattr(codexserver, 'time', SimpleNamespace(monotonic=lambda: next(ticks)))
    interrupt = AsyncMock()
    monkeypatch.setattr(codexserver, '_interrupt', interrupt)
    with pytest.raises(codexserver.CodexTurnTimeout) as caught:
        await codexserver._collect_turn(asyncio.Queue(), 'thread', 'turn', None, 5.0)
    assert caught.value.status == 504
    interrupt.assert_awaited_once_with('thread', 'turn')
