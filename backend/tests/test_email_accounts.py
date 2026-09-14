"""Email account workflow, secret boundaries and persisted prompt navigation."""
import json
import re
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from agentdesk import config, db, store, email_vault
from agentdesk.runtime import browser, email_tools, tools

PASSPHRASE = 'isolated-email-vault-test'


@pytest.fixture(autouse=True)
def reset_vault():
    email_vault.lock()
    yield
    email_vault.lock()


def prepared(data_dir):
    config.update_settings({'email_agent_id': 40})
    email_vault.unlock(PASSPHRASE)
    return email_vault.create('gmail', 'test.person')


def test_encrypted_roundtrip_and_sharing(data_dir):
    record = prepared(data_dir)
    password = email_vault.get(record['id'])['password']
    raw = (data_dir / 'email-accounts.enc').read_bytes()
    assert password.encode() not in raw and b'test.person' not in raw
    assert (data_dir / 'email-accounts.enc').stat().st_mode & 0o777 == 0o600
    assert password not in json.dumps(email_vault.status())
    with pytest.raises(ValueError, match='not shared'):
        email_vault.get(record['id'], 41)
    email_vault.update(record['id'], status='ready')
    assert email_vault.get(record['id'], 41)['password'] == password
    email_vault.update(record['id'], shared=False)
    with pytest.raises(ValueError, match='not shared'):
        email_vault.get(record['id'], 41)
    email_vault.lock()
    with pytest.raises(ValueError, match='locked'):
        email_vault.get(record['id'], 40)
    with pytest.raises(ValueError, match='Incorrect'):
        email_vault.unlock('incorrect-password')
    assert email_vault.status()['locked']
    email_vault.unlock(PASSPHRASE)
    assert email_vault.get(record['id'])['password'] == password
    with pytest.raises(ValueError, match='already'):
        email_vault.create('gmail', 'TEST.person@gmail.com')


def test_import_existing_login_from_arbitrary_provider(data_dir):
    email_vault.unlock(PASSPHRASE)
    secret = 'provider-password-123!'
    record = email_vault.import_login('Person@Example.technology', secret,
                                      'https://Login.Example.technology/sign-in', False)
    assert record['provider'] == 'custom'
    assert record['provider_label'] == 'login.example.technology'
    assert record['login_url'] == 'https://login.example.technology'
    assert record['username'] == 'Person@example.technology'
    assert record['status'] == 'ready' and record['imported'] and not record['shared']
    assert secret not in json.dumps(email_vault.status())
    assert secret.encode() not in (data_dir / 'email-accounts.enc').read_bytes()
    assert email_vault.get(record['id'])['password'] == secret
    with pytest.raises(ValueError, match='already saved'):
        email_vault.import_login('person@example.technology', 'another',
                                 'https://login.example.technology', True)
    for invalid in ('http://login.example.com', 'https://user:pass@login.example.com',
                    'https://login.example.com?token=secret'):
        with pytest.raises(ValueError, match='HTTPS provider website'):
            email_vault.import_login('other@example.technology', secret, invalid)


def test_imported_login_can_be_granted_to_one_agent(data_dir):
    config.update_settings({'email_agent_id': 40})
    email_vault.unlock(PASSPHRASE)
    record = email_vault.import_login(
        'private@example.com', 'private-password', 'https://login.example.com',
        shared=False, agent_ids=[41],
    )
    assert record['agent_ids'] == [41]
    assert email_vault.get(record['id'], 41)['username'] == 'private@example.com'
    with pytest.raises(ValueError, match='not available'):
        email_vault.get(record['id'], 42)
    # The dedicated email creator retains vault-management access.
    assert email_vault.get(record['id'], 40)['username'] == 'private@example.com'


@pytest.mark.parametrize('provider,username', [('yahoo', 'test'), ('gmail', 'test@evil.example'), ('proton', 'bad/../name'), ('gmail', 'a')])
def test_invalid_username_and_provider(data_dir, provider, username):
    email_vault.unlock(PASSPHRASE)
    with pytest.raises(ValueError):
        email_vault.create(provider, username)
    assert not email_vault.status()['accounts']


@pytest.mark.asyncio
async def test_secure_fill_and_completion(data_dir, monkeypatch):
    record = prepared(data_dir)
    password = email_vault.get(record['id'])['password']
    handle = SimpleNamespace(count=AsyncMock(return_value=1), fill=AsyncMock(), is_visible=AsyncMock(return_value=True),
                             evaluate=AsyncMock(side_effect=lambda code: 'password' if code == '(el) => el.type' else 'input'))
    handle.nth = lambda _: handle
    handle.element_handle = AsyncMock(return_value=handle)
    page = SimpleNamespace(url='https://accounts.google.com/signup', locator=lambda selector: handle,
                           content=AsyncMock(return_value=record['username']),
                           evaluate=AsyncMock(return_value=record['username']))
    session = browser.BrowserSession(key=-40, page=page)
    monkeypatch.setattr(browser, '_SESSIONS', {-40: session})
    ctx = tools.ToolContext(agent={'id': 40, 'kind': 'worker'}, task_id=90)
    call = {'action': 'fill', 'account_id': record['id'], 'fields': {'password': '#password'}}
    result = await email_tools.email_account(ctx, call)
    assert 'fields filled' in result and password not in result
    handle.fill.assert_awaited_once_with(password)
    handle.fill.side_effect = RuntimeError(password)
    assert password not in await email_tools.email_account(ctx, call)
    handle.fill.side_effect = None
    handle.fill.reset_mock()
    page.url = 'https://accounts.google.com.evil.example/signup'
    assert '[error]' in await email_tools.email_account(ctx, call)
    handle.fill.assert_not_awaited()
    page.url = 'https://accounts.google.com/signup'
    handle.evaluate.side_effect = lambda code: 'text' if code == '(el) => el.type' else 'input'
    assert 'masked' in await email_tools.email_account(ctx, call)
    complete = {'action': 'complete', 'account_id': record['id'], 'verified_username': record['username']}
    assert '[error]' in await email_tools.email_account(ctx, complete)
    page.url = 'https://mail.google.com/mail/u/0/#inbox'
    assert '[error]' in await email_tools.email_account(ctx, {**complete, 'verified_username': 'different@gmail.com'})
    assert json.loads(await email_tools.email_account(ctx, complete))['status'] == 'ready'
    other = tools.ToolContext(agent={'id': 41, 'kind': 'worker'}, task_id=91)
    assert json.loads(await email_tools.email_account(other, {'action': 'list'}))[0]['username'] == record['username']
    assert 'Only the email' in await email_tools.email_account(other, complete)
    assert '[error]' in await email_tools.email_account(ctx, {'action': 'rename', 'account_id': record['id'], 'username': 'different'})


@pytest.mark.asyncio
async def test_imported_login_fills_only_configured_provider_site(data_dir, monkeypatch):
    config.update_settings({'email_agent_id': 40})
    email_vault.unlock(PASSPHRASE)
    secret = 'existing-provider-secret!'
    record = email_vault.import_login('person@anymail.example', secret,
                                      'https://auth.anymail.example/login')
    handle = SimpleNamespace(count=AsyncMock(return_value=1), fill=AsyncMock(),
                             is_visible=AsyncMock(return_value=True),
                             evaluate=AsyncMock(side_effect=lambda code: 'password' if code == '(el) => el.type' else 'input'))
    handle.nth = lambda _: handle
    handle.element_handle = AsyncMock(return_value=handle)
    page = SimpleNamespace(url='https://auth.anymail.example/session', locator=lambda selector: handle)
    monkeypatch.setattr(browser, '_SESSIONS', {91: browser.BrowserSession(key=91, page=page)})
    ctx = tools.ToolContext(agent={'id': 41}, task_id=91)
    listed = json.loads(await email_tools.email_account(ctx, {'action': 'list'}))
    assert listed[0]['login_url'] == 'https://auth.anymail.example'
    result = await email_tools.email_account(ctx, {
        'action': 'fill', 'account_id': record['id'], 'fields': {'password': '#password'},
    })
    assert 'fields filled' in result and secret not in result
    handle.fill.assert_awaited_once_with(secret)
    handle.fill.reset_mock()
    page.url = 'https://evil.example/login'
    assert '[error]' in await email_tools.email_account(ctx, {
        'action': 'fill', 'account_id': record['id'], 'fields': {'password': '#password'},
    })
    handle.fill.assert_not_awaited()


@pytest.mark.asyncio
async def test_navigation_and_revocation_checked_between_fields(data_dir, monkeypatch):
    record = prepared(data_dir)
    handles = {}
    page = SimpleNamespace(url='https://accounts.google.com/signup')
    for selector in ('#username', '#password'):
        handle = SimpleNamespace(count=AsyncMock(return_value=1), fill=AsyncMock(), is_visible=AsyncMock(return_value=True),
                                 evaluate=AsyncMock(side_effect=lambda code: 'password' if code == '(el) => el.type' else 'input'))
        handle.nth = lambda _, item=handle: item
        handle.element_handle = AsyncMock(return_value=handle)
        handles[selector] = handle
    page.locator = handles.__getitem__
    monkeypatch.setattr(browser, '_SESSIONS', {-40: browser.BrowserSession(key=-40, page=page)})
    ctx = tools.ToolContext(agent={'id': 40})
    args = {'action': 'fill', 'account_id': record['id'], 'fields': {'username': '#username', 'password': '#password'}}
    handles['#username'].fill.side_effect = lambda _: setattr(page, 'url', 'https://evil.example')
    assert '[error]' in await email_tools.email_account(ctx, args)
    handles['#password'].fill.assert_not_awaited()
    page.url = 'https://accounts.google.com/signup'
    handles['#username'].fill.side_effect = lambda _: email_vault.lock()
    assert 'locked' in await email_tools.email_account(ctx, args)
    handles['#password'].fill.assert_not_awaited()


@pytest.mark.asyncio
async def test_signup_session_survives_task_completion(data_dir, monkeypatch):
    prepared(data_dir)
    ctx = tools.ToolContext(agent={'id': 40}, task_id=999)
    assert browser._key(ctx) == -40
    assert browser._key(tools.ToolContext(agent={'id': 41}, task_id=1000)) == 1000
    session = SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr(browser, '_SESSIONS', {-40: session})
    await browser.cleanup(999)
    session.close.assert_not_awaited()
    await browser.cleanup(-40)
    session.close.assert_awaited_once()


def test_api_setup_jobs_masking_and_retry(client, monkeypatch):
    from agentdesk.routers import email
    from agentdesk.runtime.control import orchestrator
    monkeypatch.setattr(orchestrator, 'submit', lambda *args: None)
    monkeypatch.setattr(browser, 'status', AsyncMock(return_value={'available': True}))
    assert client.get('/api/email').json()['agent'] is None
    setup = client.post('/api/email/agent', json={'model': 'mock:mock'})
    assert setup.status_code == 200
    agent = setup.json()['agent']
    assert client.post('/api/email/agent', json={'model': 'default'}).json()['agent']['id'] == agent['id']
    assert client.post('/api/email/accounts', json={'provider': 'gmail', 'username': 'test.person'}).status_code == 409
    response = client.post('/api/email/unlock', json={'password': PASSPHRASE})
    assert response.headers['cache-control'] == 'no-store' and PASSPHRASE not in response.text
    invalid = client.post('/api/email/unlock', json={'password': {'secret': PASSPHRASE}})
    assert invalid.status_code == 422 and PASSPHRASE not in invalid.text
    create = client.post('/api/email/accounts', json={'provider': 'gmail', 'username': 'test.person'})
    assert create.status_code == 200, create.text
    ident, task_id = create.json()['account_id'], create.json()['task_id']
    password = email_vault.get(ident)['password']
    state = client.get('/api/email')
    assert password not in state.text and state.json()['signups'][0]['status'] == 'draft'
    assert state.json()['busy']
    task = db.with_session(store.get_task, task_id)
    assert password not in json.dumps(task) and ident in task['instructions']
    first = email_vault.get(ident)['username']
    assert first == 'test.person@gmail.com' and first in task['instructions']
    assert 'rename without a username' in task['instructions']
    assert client.post(f'/api/email/accounts/{ident}/continue').status_code == 409
    assert client.delete(f'/api/email/accounts/{ident}').status_code == 409
    db.with_session(store.update_task, task_id, 'failed', result='Fixture failure')
    retry = client.post(f'/api/email/accounts/{ident}/continue')
    assert retry.status_code == 200 and retry.json()['task_id'] != task_id
    assert email_vault.get(ident)['password'] == password
    db.with_session(store.update_task, retry.json()['task_id'], 'done', result='Needs verification')
    assert client.get('/api/email').json()['signups'][0]['status'] == 'draft'
    # A task that ends does not silently certify signup or discard credentials.
    second = client.post('/api/email/accounts', json={'provider': 'gmail', 'username': 'test.person'})
    assert second.status_code == 200
    alternative = email_vault.get(second.json()['account_id'])['username']
    assert re.fullmatch(r'test\.person\d{4}@gmail\.com', alternative) and alternative != first
    assert email_vault.get(ident)['password'] == password
    assert client.post('/api/email/accounts', json={'provider': 'gmail', 'username': 'third.person'}).status_code == 409
    db.with_session(store.update_task, second.json()['task_id'], 'done', result='Fixture finished')
    assert client.delete(f"/api/email/accounts/{second.json()['account_id']}").status_code == 200
    assert client.put(f'/api/email/accounts/{ident}/sharing', json={'shared': False}).status_code == 200
    assert client.delete(f'/api/email/accounts/{ident}').status_code == 200
    assert client.get('/api/email').json()['accounts'] == []
    # Scheduling failures leave a recoverable draft, never false completion.
    monkeypatch.setattr(email.agent_runner, 'start_task', AsyncMock(side_effect=ValueError('Fixture scheduling failure')))
    failure = client.post('/api/email/accounts', json={'provider': 'proton', 'username': 'retry.person'})
    assert failure.status_code == 409 and 'Signup saved' in failure.text
    assert client.get('/api/email').json()['signups'][0]['status'] == 'draft'


def test_api_adds_existing_login_without_email_agent(client):
    secret = 'manual-login-password!'
    target = db.with_session(store.create_agent, name='Login target')
    locked = client.post('/api/email/logins', json={
        'email': 'me@provider.example', 'password': secret,
        'login_url': 'https://signin.provider.example', 'shared': True,
    })
    assert locked.status_code == 409 and secret not in locked.text
    client.post('/api/email/unlock', json={'password': PASSPHRASE})
    response = client.post('/api/email/logins', json={
        'email': 'me@provider.example', 'password': secret,
        'login_url': 'https://signin.provider.example/login', 'shared': True,
    })
    assert response.status_code == 200 and secret not in response.text
    saved = response.json()
    assert saved['status'] == 'ready' and saved['provider'] == 'custom' and saved['imported']
    state = client.get('/api/email')
    assert secret not in state.text and state.json()['accounts'][0]['id'] == saved['id']
    assert state.json()['signups'] == [] and state.json()['agent'] is None
    targeted = client.post('/api/email/logins', json={
        'email': 'private@provider.example', 'password': secret,
        'login_url': 'https://signin.provider.example', 'shared': False,
        'agent_id': target['id'],
    })
    assert targeted.status_code == 200 and targeted.json()['agent_ids'] == [target['id']]
    assert email_vault.get(targeted.json()['id'], target['id'])['username'] == 'private@provider.example'
    assert client.post('/api/email/logins', json={
        'email': 'missing@provider.example', 'password': secret,
        'login_url': 'https://signin.provider.example', 'shared': False,
        'agent_id': target['id'] + 9999,
    }).status_code == 404
    invalid = client.post('/api/email/logins', json={
        'email': 'not-an-email', 'password': secret,
        'login_url': 'https://signin.provider.example', 'shared': True,
    })
    assert invalid.status_code == 400 and secret not in invalid.text


def test_latest_prompt_excludes_delegation_and_searches_beyond_window(client):
    a = db.with_session(store.create_agent, name='Test agent')
    b = db.with_session(store.create_agent, name='Other agent')
    human = db.with_session(store.create_task, a['id'], 'Human task', 'Human instruction', origin='user')
    prompt = db.with_session(store.add_trace, agent_id=a['id'], task_id=human['id'], kind='user', content='Human instruction')
    delegated = db.with_session(store.create_task, a['id'], 'Delegated', sender_agent_id=b['id'])
    db.with_session(store.add_trace, agent_id=a['id'], task_id=delegated['id'], kind='user', content='Agent instruction')
    for i in range(410):
        db.with_session(store.add_trace, agent_id=a['id'], kind='assistant', content=f'Reply {i}')
    response = client.get(f"/api/chat/latest-user-prompt?agent_id={a['id']}")
    assert response.json()['trace']['id'] == prompt['id']
    assert client.get(f"/api/chat/latest-user-prompt?agent_id={b['id']}").json() is None
    message = db.with_session(store.add_message, content='Concierge request', role='user', channel='chat')
    db.with_session(store.add_message, content='Internal delegation', role='user', channel='internal', from_agent_id=b['id'])
    assert client.get('/api/chat/latest-user-prompt').json()['message']['id'] == message['id']


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['blocked', 'needs_user'])
async def test_blocked_signup_retains_credentials_without_handoff(data_dir, action):
    record = prepared(data_dir)
    password = email_vault.get(record['id'])['password']
    ctx = tools.ToolContext(agent={'id': 40})
    result = await email_tools.email_account(ctx, {'action': action, 'account_id': record['id']})
    assert 'Signup blocked' in result and 'click Continue' not in result
    assert email_vault.get(record['id'])['status'] == 'blocked'
    assert email_vault.get(record['id'])['password'] == password
    assert json.loads(await email_tools.email_account(tools.ToolContext(agent={'id': 41}), {'action': 'list'})) == []


def test_signup_chooses_username_when_omitted(client, monkeypatch):
    from agentdesk.runtime.control import orchestrator
    monkeypatch.setattr(orchestrator, 'submit', lambda *args: None)
    monkeypatch.setattr(browser, 'status', AsyncMock(return_value={'available': True}))
    client.post('/api/email/agent', json={'model': 'mock:mock'})
    client.post('/api/email/unlock', json={'password': PASSPHRASE})
    response = client.post('/api/email/accounts', json={'provider': 'proton'})
    assert response.status_code == 200, response.text
    record = email_vault.get(response.json()['account_id'])
    assert re.fullmatch(r'agent[a-z0-9]{18}@proton\.me', record['username'])
    assert record['status'] == 'draft'


def test_username_extension_stays_within_provider_limits(monkeypatch):
    # A random suffix may itself start with 'a'; make this boundary assertion
    # deterministic instead of failing approximately once every alphabet length.
    monkeypatch.setattr(email_vault.secrets, 'choice', lambda alphabet: alphabet[-1])
    longer = email_vault.extend('gmail', 'river.stone@gmail.com', 4, True)
    assert re.fullmatch(r'river\.stone\d{4}@gmail\.com', longer)
    more = email_vault.extend('gmail', longer)
    assert more.startswith(longer.split('@')[0]) and len(more.split('@')[0]) == len(longer.split('@')[0]) + 3
    capped = email_vault.extend('gmail', 'a' * 30)
    assert len(capped.split('@')[0]) == 30 and capped.startswith('a' * 27) and not capped.startswith('a' * 28)
    assert len(email_vault.extend('proton', 'b' * 45).split('@')[0]) == 40
    with pytest.raises(ValueError):
        email_vault.extend('yahoo', 'test')


@pytest.mark.asyncio
async def test_rename_without_username_appends_more_and_skips_saved(data_dir, monkeypatch):
    record = prepared(data_dir)
    ctx = tools.ToolContext(agent={'id': 40})
    original = record['username'].split('@')[0]
    first = json.loads(await email_tools.email_account(ctx, {'action': 'rename', 'account_id': record['id']}))
    assert re.fullmatch(re.escape(original) + r'\d{4}@gmail\.com', first['username'])
    assert 'Fill the username field again' in first['next']
    second = json.loads(await email_tools.email_account(ctx, {'action': 'rename', 'account_id': record['id']}))
    assert re.fullmatch(re.escape(first['username'].split('@')[0]) + r'\d{4}@gmail\.com', second['username'])
    # A candidate already saved locally is skipped rather than returned as an error.
    other = email_vault.create('gmail', 'taken.name')
    calls = iter([other['username'], 'fresh.name@gmail.com'])
    monkeypatch.setattr(email_vault, 'extend', lambda provider, current, length=3, digits=False: next(calls))
    third = json.loads(await email_tools.email_account(ctx, {'action': 'rename', 'account_id': record['id']}))
    assert third['username'] == 'fresh.name@gmail.com'
    assert 'already saved' in await email_tools.email_account(ctx, {'action': 'rename', 'account_id': record['id'], 'username': 'taken.name'})


@pytest.mark.asyncio
async def test_email_browser_session_is_headless(monkeypatch):
    prepared_settings = SimpleNamespace(browser_headless=True, email_agent_id=40)
    monkeypatch.setattr(browser.config, 'get_settings', lambda: prepared_settings)
    launch = AsyncMock(return_value=SimpleNamespace(new_page=AsyncMock(return_value=SimpleNamespace(
        set_default_timeout=lambda *_: None, set_default_navigation_timeout=lambda *_: None))))
    driver = SimpleNamespace(chromium=SimpleNamespace(launch=launch))
    monkeypatch.setitem(sys.modules, 'playwright.async_api', SimpleNamespace(async_playwright=lambda: SimpleNamespace(start=AsyncMock(return_value=driver))))
    monkeypatch.setitem(sys.modules, 'playwright', SimpleNamespace(async_api=sys.modules['playwright.async_api']))
    monkeypatch.setattr(browser, '_SESSIONS', {})
    monkeypatch.setattr(browser, '_ensure_cleanup', lambda: None)
    session = await browser.session_for(tools.ToolContext(agent={'id': 40}, task_id=5))
    assert session.key == -40
    launch.assert_awaited_once_with(headless=True)


@pytest.mark.asyncio
async def test_existing_email_agent_receives_current_workflow(data_dir):
    from agentdesk.runtime import agent_runner
    agent = db.with_session(store.create_agent, name='Existing Email', system_prompt='Legacy signup instructions')
    config.update_settings({'email_agent_id': agent['id']})
    prompt = await agent_runner._system_prompt(agent, {})
    assert 'Legacy signup instructions' in prompt
    assert email_tools.CREATION_PROMPT in prompt
    assert 'supersedes earlier signup handoff instructions' in prompt
    assert 'Built-in provider guidance' in prompt
    assert 'no separately attached signup skill is required' in prompt
    other = db.with_session(store.create_agent, name='Unrelated')
    assert email_tools.CREATION_PROMPT not in await agent_runner._system_prompt(other, {})
