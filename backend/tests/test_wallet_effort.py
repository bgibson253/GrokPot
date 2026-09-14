import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from agentdesk import wallet

CARD = '4242424242424242'
PASSWORD = 'test-wallet-passphrase'
FIELDS = {'card_number': CARD, 'expiry': '12/2035', 'billing': {'name': 'Test Buyer', 'address1': '1 Test Lane', 'country': 'US'}, 'origins': ['https://shop.example.com']}

@pytest.fixture(autouse=True)
def reset_wallet():
    wallet.lock()
    yield
    wallet.lock()

def test_encrypted_masked_roundtrip(data_dir):
    wallet.unlock(PASSWORD)
    saved = wallet.save(FIELDS)
    assert saved['card_number'] == wallet.MASK
    raw = (data_dir / 'wallet.enc').read_bytes()
    assert CARD.encode() not in raw and b'Test Buyer' not in raw
    assert (data_dir / 'wallet.enc').stat().st_mode & 0o777 == 0o600
    wallet.lock()
    with pytest.raises(ValueError, match='Incorrect'):
        wallet.unlock('wrong-password')
    wallet.unlock(PASSWORD)
    wallet.save({k:v for k,v in FIELDS.items() if k != 'card_number'})
    wallet.attach(12, True)
    assert wallet.for_checkout(12, 'https://shop.example.com')['card_number'] == CARD
    with pytest.raises(ValueError, match='not allowed'):
        wallet.for_checkout(12, 'https://evil.example.com')
    with pytest.raises(ValueError, match='No wallet'):
        wallet.for_checkout(13, 'https://shop.example.com')
    wallet.attach(12, False)
    with pytest.raises(ValueError, match='No wallet'):
        wallet.for_checkout(12, 'https://shop.example.com')
    wallet.lock()
    with pytest.raises(ValueError, match='locked'):
        wallet.for_checkout(12, 'https://shop.example.com')

@pytest.mark.parametrize('field,value', [('card_number','1234567890123456'),('expiry','01/2000'),('origins',['http://shop.example.com']),('origins',['https://shop.example.com/checkout']),('billing',{'cvv':'123'})])
def test_invalid_fields(data_dir, field, value):
    wallet.unlock(PASSWORD)
    with pytest.raises(ValueError):
        wallet.save({**FIELDS, field:value})

def test_api_masking_and_validation(client):
    assert client.post('/api/wallet/unlock', json={'password':PASSWORD}).status_code == 200
    response = client.put('/api/wallet', json=FIELDS)
    assert response.status_code == 200 and CARD not in response.text
    assert client.get('/api/wallet').headers['cache-control'] == 'no-store'
    response = client.put('/api/wallet', json={**FIELDS,'expiry':CARD})
    assert response.status_code == 422 and CARD not in response.text
    response = client.put('/api/wallet', json={**FIELDS,'cvv':'123'})
    assert response.status_code == 422 and '123' not in response.text
    assert client.put('/api/wallet/agents/99999',json={'attached':True}).status_code == 404

@pytest.mark.asyncio
async def test_effort_is_task_local_and_bounded(data_dir, core_agents, monkeypatch):
    from agentdesk.runtime import auto_effort, tools
    agent = {'id':core_agents['administrator']['id'], 'effort':'auto'}
    monkeypatch.setattr(auto_effort.db, 'run_db', AsyncMock(return_value=agent))
    ctx = tools.ToolContext(agent=agent)
    assert 'selected: high' in await auto_effort.select_effort(ctx, {'level':'high','reason':'Complex architecture'})
    assert agent['effort'] == 'auto' and ctx.scratch['auto_effort'] == 'high'
    other = tools.ToolContext(agent=agent)
    assert not other.scratch
    assert '[error]' in await auto_effort.select_effort(ctx, {'level':'ultra','reason':'bad'})
    auto_effort.db.run_db.return_value = {**agent, 'effort':'low'}
    assert '[error]' in await auto_effort.select_effort(ctx, {'level':'high','reason':'not allowed'})

@pytest.mark.asyncio
async def test_checkout_no_secret_result_and_attachment_gate(data_dir, monkeypatch):
    from agentdesk.runtime import wallet_tools, browser
    monkeypatch.setattr(wallet_tools.config,'get_settings',lambda:SimpleNamespace(browser_enabled=True))
    wallet.unlock(PASSWORD); wallet.save(FIELDS); wallet.attach(5,True)
    locator = SimpleNamespace(count=AsyncMock(return_value=1), evaluate=AsyncMock(return_value='input'), fill=AsyncMock())
    locator.element_handle = AsyncMock(return_value=locator)
    page = SimpleNamespace(url='https://shop.example.com/checkout', locator=lambda _:locator)
    monkeypatch.setattr(browser,'_key',lambda ctx:99)
    monkeypatch.setattr(browser,'_SESSIONS',{99:SimpleNamespace(page=page)})
    ctx = SimpleNamespace(agent_id=5)
    result = await wallet_tools.checkout(ctx, {'fields':{'card_number':'#card'}})
    assert CARD not in result and 'filled' in result
    locator.fill.assert_awaited_once_with(CARD)
    locator.fill.side_effect = RuntimeError(CARD)
    assert CARD not in await wallet_tools.checkout(ctx, {'fields':{'card_number':'#card'}})
    wallet.attach(5,False)
    locator.fill.reset_mock()
    assert 'No wallet' in await wallet_tools.checkout(ctx, {'fields':{'card_number':'#card'}})
    locator.fill.assert_not_awaited()

@pytest.mark.asyncio
@pytest.mark.parametrize('native',[False,True])
@pytest.mark.parametrize('level', ['low', 'high'])
@pytest.mark.parametrize('early_finish', [False, True])
async def test_runner_applies_selected_effort_to_next_request(data_dir, monkeypatch, native, level, early_finish):
    from agentdesk import db, store
    from agentdesk.providers.base import LLMReply, ToolCall
    from agentdesk.runtime import agent_runner, agent_context
    agent = db.with_session(store.create_agent, name='Auto test', model='mock:mock', effort='auto')
    task = db.with_session(store.create_task, agent['id'], 'Auto test', 'Complete the test')
    monkeypatch.setattr(agent_runner, '_system_prompt', AsyncMock(return_value='Test'))
    monkeypatch.setattr(agent_runner.orchestrator, 'task_scratch', lambda _: {})
    seen=[]
    async def request(*args):
        seen.append(agent_context.get_call()['effort'])
        if len(seen)==1:
            if native:
                executor=agent_context.get_tool_executor()
                result=await executor('set_effort', {'level':level,'reason':'Task assessment'}, 'e1')
                assert f'selected: {level}' in result
                if early_finish:
                    assert (await executor('finish', {'result':'Effort selected.'}, 'f1')).startswith('[error]')
                return LLMReply(text='Effort selected.'), 'default', None
            calls = [ToolCall('e1','set_effort',{'level':level,'reason':'Task assessment'})]
            if early_finish:
                calls.append(ToolCall('f1','finish',{'result':'Effort selected.'}))
            return LLMReply(tool_calls=calls), 'default', None
        assert db.with_session(store.get_task, task['id'])['status'] == 'running'
        messages = args[3]
        assert messages[0]['content'] == 'Complete the test'
        assert messages[-1]['role'] == 'user'
        assert 'Continue and complete the original task now' in messages[-1]['content']
        assert level in messages[-1]['content']
        return LLMReply(text='Task completed.'), 'default', None
    monkeypatch.setattr(agent_runner.failover,'chat_with_failover',request)
    assert await agent_runner.execute_task(task['id'], agent['id']) == 'Task completed.'
    assert seen == ['low',level]
    completed = db.with_session(store.get_task, task['id'])
    assert completed['status'] == 'done' and completed['result'] == 'Task completed.'
    assert db.with_session(store.get_agent,agent['id'])['effort']=='auto'


def test_codex_low_uses_lowest_advertised_supported_effort(data_dir, monkeypatch):
    from agentdesk.runtime import codexserver
    monkeypatch.setattr(codexserver,'_efforts',{'test':['high','medium']})
    assert codexserver.effort_for('test','low') == 'medium'


def test_cvv_is_ephemeral_single_use_and_lock_clears(data_dir, monkeypatch):
    wallet.unlock(PASSWORD); wallet.save(FIELDS); wallet.attach(5, True)
    original=(data_dir/'wallet.enc').read_bytes()
    wallet.set_cvv('987')
    assert (data_dir/'wallet.enc').read_bytes() == original
    assert 'cvv' not in wallet.status()
    assert wallet.take_cvv(5,'https://shop.example.com') == '987'
    with pytest.raises(ValueError, match='one-time'):
        wallet.take_cvv(5,'https://shop.example.com')
    wallet.set_cvv('987'); wallet.lock(); wallet.unlock(PASSWORD)
    with pytest.raises(ValueError, match='one-time'):
        wallet.take_cvv(5,'https://shop.example.com')
    wallet.set_cvv('987')
    monkeypatch.setattr(wallet.time,'monotonic',lambda:float('inf'))
    with pytest.raises(ValueError, match='one-time'):
        wallet.take_cvv(5,'https://shop.example.com')

@pytest.mark.asyncio
async def test_checkout_requires_payment_iframe_origin(data_dir, monkeypatch):
    from agentdesk.runtime import wallet_tools, browser
    monkeypatch.setattr(wallet_tools.config,'get_settings',lambda:SimpleNamespace(browser_enabled=True))
    wallet.unlock(PASSWORD); wallet.save(FIELDS); wallet.attach(5,True)
    field = SimpleNamespace(count=AsyncMock(return_value=1), evaluate=AsyncMock(return_value='input'), fill=AsyncMock())
    field.element_handle=AsyncMock(return_value=field)
    frame = SimpleNamespace(url='https://payments.example.com/frame', locator=lambda _:field)
    element=SimpleNamespace(content_frame=AsyncMock(return_value=frame))
    page=SimpleNamespace(url='https://shop.example.com/checkout',locator=lambda _:SimpleNamespace(element_handle=AsyncMock(return_value=element)))
    monkeypatch.setattr(browser,'_key',lambda ctx:99)
    monkeypatch.setattr(browser,'_SESSIONS',{99:SimpleNamespace(page=page)})
    ctx=SimpleNamespace(agent_id=5)
    args={'frame':'#payment-frame','fields':{'card_number':'#card'}}
    assert 'not allowed' in await wallet_tools.checkout(ctx,args)
    field.fill.assert_not_awaited()
    wallet.save({**FIELDS,'origins':FIELDS['origins']+['https://payments.example.com']})
    assert 'filled' in await wallet_tools.checkout(ctx,args)
    field.fill.assert_awaited_once_with(CARD)


def test_cvv_api_never_echoes_code(client):
    client.post('/api/wallet/unlock',json={'password':PASSWORD})
    result=client.post('/api/wallet/security-code',json={'code':'983'})
    assert result.status_code==200 and '983' not in result.text
    assert '983' not in client.get('/api/wallet').text
    result=client.post('/api/wallet/security-code',json={'code':{'invalid':'983'}})
    assert result.status_code==422 and '983' not in result.text


def test_runtime_capability_and_auto_setting_roundtrip(client, core_agents):
    assert client.get('/api/models/effort-capabilities').json()['auto'] is True
    agent_id = core_agents['administrator']['id']
    response = client.patch(f'/api/agents/{agent_id}',json={'effort':'auto'})
    assert response.status_code == 200 and response.json()['effort'] == 'auto'
    assert client.get(f'/api/agents/{agent_id}').json()['effort'] == 'auto'
