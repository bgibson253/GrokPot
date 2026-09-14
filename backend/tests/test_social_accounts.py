"""Connected social accounts: vault, provider clients, per-agent grants and the approval gate."""
import asyncio
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from agentdesk import config, db, social_vault, store
from agentdesk.runtime import approvals, social_providers, social_tools, tools

PASSPHRASE = 'isolated-social-vault-test'
TOKEN = 'mastodon-secret-token-value'


@pytest.fixture(autouse=True)
def reset_vault():
    social_vault.lock()
    social_providers.PROVIDERS['bluesky']._sessions.clear()
    yield
    social_vault.lock()
    social_providers.transport = None


class Fake:
    """A scripted provider backend: records every request, answers by (method, path)."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []
        self.transport = httpx.MockTransport(self)

    def __call__(self, request):
        self.calls.append(request)
        handler = self.routes.get((request.method, request.url.path))
        if handler is None:
            return httpx.Response(404, json={'error': f'unexpected {request.method} {request.url.path}'})
        result = handler(request) if callable(handler) else handler
        return result if isinstance(result, httpx.Response) else httpx.Response(200, json=result)


def install(routes):
    fake = Fake(routes)
    social_providers.transport = fake.transport
    return fake


def connect_mastodon(agent_ids=(7,)):
    social_vault.unlock(PASSPHRASE)
    return social_vault.add('mastodon', 'ben', 'https://mastodon.example', 'token', {'access_token': TOKEN},
                            display_name='Ben', agent_ids=agent_ids, user_id='1')


# --------------------------------------------------------------------------- #
# Vault
# --------------------------------------------------------------------------- #


def test_vault_encrypts_and_gates_by_agent(data_dir):
    record = connect_mastodon()
    raw = (data_dir / 'social-accounts.enc').read_bytes()
    assert TOKEN.encode() not in raw and b'mastodon.example' not in raw
    assert (data_dir / 'social-accounts.enc').stat().st_mode & 0o777 == 0o600
    assert 'credentials' not in record and TOKEN not in json.dumps(social_vault.status())
    assert social_vault.get(record['id'], 7)['credentials']['access_token'] == TOKEN
    with pytest.raises(ValueError, match='not enabled'):
        social_vault.get(record['id'], 8)
    social_vault.set_agent(record['id'], 8, True)
    assert social_vault.get(record['id'], 8)['agent_ids'] == [7, 8]
    social_vault.set_agent(record['id'], 7, False)
    with pytest.raises(ValueError, match='not enabled'):
        social_vault.get(record['id'], 7)
    with pytest.raises(ValueError, match='already connected'):
        social_vault.add('mastodon', 'BEN', 'mastodon.example', 'token', {'access_token': 'other'})
    assert social_vault.label(record['id']) == '@ben (Mastodon)'
    social_vault.lock()
    assert social_vault.label(record['id']) == 'a connected social account'
    with pytest.raises(ValueError, match='locked'):
        social_vault.get(record['id'])
    with pytest.raises(ValueError, match='Incorrect'):
        social_vault.unlock('incorrect-password')
    social_vault.unlock(PASSPHRASE)
    social_vault.update_credentials(record['id'], {'access_token': 'rotated'})
    assert social_vault.get(record['id'])['credentials'] == {'access_token': 'rotated'}
    assert social_vault.remove(record['id']) == {'removed': record['id']}
    assert social_vault.status()['accounts'] == []


@pytest.mark.parametrize('provider,instance', [('yahoo', ''), ('mastodon', ''), ('mastodon', 'http://plain.example'), ('bluesky', 'https://user:pw@pds.example')])
def test_invalid_provider_or_instance(data_dir, provider, instance):
    with pytest.raises(ValueError):
        social_vault.instance_url(provider, instance)
    assert social_vault.instance_url('x', 'https://ignored.example') == 'https://api.x.com'
    assert social_vault.instance_url('bluesky', '') == 'https://bsky.social'
    assert social_vault.instance_url('mastodon', 'Mastodon.Social/') == 'https://mastodon.social'


def test_credential_shapes():
    assert social_providers.check_credentials('mastodon', 'token', {'access_token': ' t '}) == {'access_token': 't'}
    with pytest.raises(ValueError, match='Missing identifier, app_password'):
        social_providers.check_credentials('bluesky', 'app_password', {})
    with pytest.raises(ValueError, match='connect with'):
        social_providers.check_credentials('mastodon', 'oauth1', {})
    with pytest.raises(ValueError, match='Missing api_secret'):
        social_providers.check_credentials('x', 'oauth1', {'api_key': 'k', 'access_token': 't', 'access_token_secret': 's'})


# --------------------------------------------------------------------------- #
# Provider clients (scripted HTTP, no network)
# --------------------------------------------------------------------------- #


async def test_mastodon_client_calls_documented_endpoints(data_dir):
    status = {'id': '42', 'content': '<p>Hello <b>world</b></p><p>bye</p>', 'created_at': '2026-09-13T00:00:00Z',
              'url': 'https://mastodon.example/@ben/42', 'account': {'acct': 'ben', 'display_name': 'Ben'}, 'in_reply_to_id': None}
    fake = install({
        ('GET', '/api/v1/accounts/verify_credentials'): {'id': '1', 'acct': 'ben', 'display_name': 'Ben'},
        ('GET', '/api/v1/timelines/home'): [status],
        ('GET', '/api/v1/notifications'): [{'type': 'mention', 'status': {**status, 'id': '43', 'in_reply_to_id': '42'}}, {'type': 'follow'}],
        ('POST', '/api/v1/statuses'): lambda req: {**status, 'id': '44', 'content': json.loads(req.content)['status'], 'in_reply_to_id': json.loads(req.content).get('in_reply_to_id')},
        ('DELETE', '/api/v1/statuses/44'): {},
    })
    provider = social_providers.get('mastodon')
    assert await provider.verify('https://mastodon.example', 'token', {'access_token': TOKEN}) == {'handle': 'ben', 'display_name': 'Ben', 'user_id': '1'}
    record = connect_mastodon()
    account = social_vault.get(record['id'])
    posts = await provider.timeline(account, 5)
    assert posts == [{'id': '42', 'author': 'Ben', 'handle': 'ben', 'text': 'Hello world\n\nbye', 'created_at': '2026-09-13T00:00:00Z',
                      'url': 'https://mastodon.example/@ben/42', 'reply_to': None}]
    mentions = await provider.mentions(account, 5)
    assert [m['id'] for m in mentions] == ['43'] and mentions[0]['reply_to'] == '42'
    posted = await provider.post(account, 'Hi there', reply_to='42')
    assert posted['id'] == '44' and posted['text'] == 'Hi there' and posted['reply_to'] == '42'
    await provider.delete_post(account, '44')
    assert all(c.headers['Authorization'] == f'Bearer {TOKEN}' for c in fake.calls)
    assert fake.calls[1].url.params['limit'] == '5'
    assert fake.calls[2].url.params['types[]'] == 'mention'
    assert json.loads(fake.calls[3].content) == {'status': 'Hi there', 'in_reply_to_id': '42'}
    with pytest.raises(ValueError, match='Supply the text'):
        await provider.post(account, '   ')


async def test_provider_errors_are_short_and_secret_free(data_dir):
    install({('GET', '/api/v1/timelines/home'): httpx.Response(401, json={'error': 'The access token is invalid'})})
    account = social_vault.get(connect_mastodon()['id'])
    with pytest.raises(ValueError) as failure:
        await social_providers.get('mastodon').timeline(account, 5)
    assert 'HTTP 401' in str(failure.value) and TOKEN not in str(failure.value)


async def test_bluesky_sessions_replies_and_own_post_deletion(data_dir):
    did = 'did:plc:abc'
    logins = []
    post_view = {'uri': f'at://{did}/app.bsky.feed.post/3k1', 'cid': 'cid1', 'author': {'handle': 'ben.bsky.social', 'displayName': 'Ben'},
                 'record': {'text': 'first', 'createdAt': '2026-09-13T00:00:00Z'}}
    other = {**post_view, 'uri': 'at://did:plc:other/app.bsky.feed.post/9z9', 'cid': 'cid9', 'author': {'handle': 'other.bsky.social'},
             'record': {'text': 'root post', 'createdAt': '2026-09-12T00:00:00Z', 'reply': {'root': {'uri': 'at://did:plc:root/app.bsky.feed.post/1', 'cid': 'cidroot'}}}}

    def login(req):
        logins.append(json.loads(req.content))
        return {'accessJwt': f'jwt{len(logins)}', 'refreshJwt': 'r', 'did': did, 'handle': 'ben.bsky.social'}

    def timeline(req):
        if req.headers['Authorization'] == 'Bearer jwt2':  # the first tool session expired early
            return httpx.Response(401, json={'error': 'ExpiredToken'})
        return {'feed': [{'post': post_view}]}

    fake = install({
        ('POST', '/xrpc/com.atproto.server.createSession'): login,
        ('GET', '/xrpc/app.bsky.actor.getProfile'): {'displayName': 'Ben'},
        ('GET', '/xrpc/app.bsky.feed.getTimeline'): timeline,
        ('GET', '/xrpc/app.bsky.notification.listNotifications'): {'notifications': [{**other, 'reason': 'mention'}, {**other, 'reason': 'like'}]},
        ('GET', '/xrpc/app.bsky.feed.getPosts'): {'posts': [other]},
        ('POST', '/xrpc/com.atproto.repo.createRecord'): lambda req: {'uri': f'at://{did}/app.bsky.feed.post/new1', 'cid': 'cidnew'},
        ('POST', '/xrpc/com.atproto.repo.deleteRecord'): {},
    })
    provider = social_providers.get('bluesky')
    identity = await provider.verify('https://bsky.social', 'app_password', {'identifier': 'ben.bsky.social', 'app_password': 'app-pw'})
    assert identity == {'handle': 'ben.bsky.social', 'display_name': 'Ben', 'user_id': did}
    social_vault.unlock(PASSPHRASE)
    record = social_vault.add('bluesky', identity['handle'], '', 'app_password', {'identifier': 'ben.bsky.social', 'app_password': 'app-pw'},
                              display_name='Ben', agent_ids=[7], user_id=did)
    account = social_vault.get(record['id'])
    assert record['instance'] == 'https://bsky.social'
    posts = await provider.timeline(account, 10)
    assert posts[0]['url'] == 'https://bsky.app/profile/ben.bsky.social/post/3k1' and posts[0]['id'].startswith('at://')
    assert len(logins) == 3  # verify, first tool session, renewed once after the 401
    await provider.timeline(account, 10)
    assert len(logins) == 3  # the renewed session is cached
    mentions = await provider.mentions(account, 10)
    assert len(mentions) == 1 and mentions[0]['handle'] == 'other.bsky.social'
    reply = await provider.post(account, 'thanks', reply_to=other['uri'])
    body = json.loads(next(c for c in fake.calls if c.url.path == '/xrpc/com.atproto.repo.createRecord').content)
    assert body['repo'] == did and body['record']['text'] == 'thanks'
    assert body['record']['reply'] == {'root': {'uri': 'at://did:plc:root/app.bsky.feed.post/1', 'cid': 'cidroot'}, 'parent': {'uri': other['uri'], 'cid': 'cid9'}}
    assert reply['id'] == f'at://{did}/app.bsky.feed.post/new1' and reply['url'].endswith('/post/new1')
    with pytest.raises(ValueError, match='own posts'):
        await provider.delete_post(account, other['uri'])
    await provider.delete_post(account, reply['id'])
    deletion = json.loads(fake.calls[-1].content)
    assert deletion == {'repo': did, 'collection': 'app.bsky.feed.post', 'rkey': 'new1'}
    assert all('app-pw' not in json.dumps(dict(c.headers)) for c in fake.calls)


async def test_x_oauth1_signature_and_oauth2_refresh(data_dir, monkeypatch):
    creds = {'api_key': 'ck', 'api_secret': 'cs', 'access_token': 'at', 'access_token_secret': 'ats'}
    header = social_providers.oauth1_header('GET', 'https://api.x.com/2/users/me', {'user.fields': 'username,name'}, creds)
    assert header.startswith('OAuth ') and 'oauth_consumer_key="ck"' in header and 'oauth_token="at"' in header and 'oauth_signature=' in header
    assert 'cs' not in header.split('oauth_signature')[0] and 'ats' not in header
    tokens = []
    fake = install({
        ('GET', '/2/users/me'): {'data': {'id': '99', 'username': 'benx', 'name': 'Ben'}},
        ('GET', '/2/users/99/timelines/reverse_chronological'): {'data': [{'id': '5', 'text': 'hello', 'author_id': '2', 'created_at': 'now',
                                                                            'referenced_tweets': [{'type': 'replied_to', 'id': '4'}]}],
                                                                  'includes': {'users': [{'id': '2', 'username': 'friend', 'name': 'Friend'}]}},
        ('GET', '/2/users/99/mentions'): {'data': []},
        ('POST', '/2/tweets'): lambda req: {'data': {'id': '6', 'text': json.loads(req.content)['text']}},
        ('DELETE', '/2/tweets/6'): {'data': {'deleted': True}},
        ('POST', '/2/oauth2/token'): lambda req: tokens.append(parse_qs(req.content.decode())) or {'access_token': 'fresh', 'refresh_token': 'r2', 'expires_in': 7200},
    })
    provider = social_providers.get('x')
    assert await provider.verify('https://api.x.com', 'oauth1', creds) == {'handle': 'benx', 'display_name': 'Ben', 'user_id': '99'}
    assert fake.calls[0].headers['Authorization'].startswith('OAuth ')
    social_vault.unlock(PASSPHRASE)
    keyed = social_vault.add('x', 'benx', '', 'oauth1', creds, display_name='Ben', agent_ids=[7], user_id='99')
    account = social_vault.get(keyed['id'])
    posts = await provider.timeline(account, 3)
    assert posts == [{'id': '5', 'author': 'Friend', 'handle': 'friend', 'text': 'hello', 'created_at': 'now', 'url': 'https://x.com/friend/status/5', 'reply_to': '4'}]
    assert fake.calls[-1].url.params['max_results'] == '5'  # X's minimum
    assert await provider.mentions(account, 3) == []
    posted = await provider.post(account, 'hi', reply_to='5')
    assert json.loads(fake.calls[-1].content) == {'text': 'hi', 'reply': {'in_reply_to_tweet_id': '5'}}
    assert posted['url'] == 'https://x.com/benx/status/6'
    await provider.delete_post(account, '6')
    # OAuth 2.0: a stale token is refreshed, persisted and used as the bearer.
    stale = {'access_token': 'old', 'refresh_token': 'r1', 'expires_at': 1.0, 'client_id': 'cid', 'client_secret': 'csec'}
    with pytest.raises(ValueError, match='already connected'):  # same handle on the same instance: remove first
        social_vault.add('x', 'benx', '', 'oauth2', stale, agent_ids=[7], user_id='99')
    social_vault.remove(keyed['id'])
    oauth = social_vault.add('x', 'benx', '', 'oauth2', stale, agent_ids=[7], user_id='99')
    account = social_vault.get(oauth['id'])
    await provider.mentions(account, 5)
    assert tokens == [{'grant_type': ['refresh_token'], 'refresh_token': ['r1'], 'client_id': ['cid']}]
    assert fake.calls[-2].headers['Authorization'].startswith('Basic ')
    assert fake.calls[-1].headers['Authorization'] == 'Bearer fresh'
    stored = social_vault.get(oauth['id'])['credentials']
    assert stored['access_token'] == 'fresh' and stored['refresh_token'] == 'r2' and stored['expires_at'] > 1.0
    await provider.mentions(account, 5)
    assert len(tokens) == 1  # fresh tokens are not refreshed again
    url = provider.authorize_url('cid', 'http://127.0.0.1:8765/api/social/oauth/x/callback', 'st', 'verifier-value')
    query = parse_qs(urlsplit(url).query)
    assert urlsplit(url).netloc == 'x.com' and query['code_challenge_method'] == ['S256'] and query['state'] == ['st']
    assert 'offline.access' in query['scope'][0] and 'verifier-value' not in url


# --------------------------------------------------------------------------- #
# The tool and the approval gate
# --------------------------------------------------------------------------- #


def test_posting_always_needs_approval_reads_never_do(data_dir):
    record = connect_mastodon()
    for mode in ('off', 'risky', 'all'):
        config.update_settings({'approval_mode': mode})
        for action in ('post', 'reply', 'delete_post'):
            reason = approvals.reason_for('social_account', {'action': action, 'account_id': record['id'], 'text': 'hi'})
            assert reason and '@ben (Mastodon)' in reason and action in reason, (mode, action)
        for action in ('list_accounts', 'read_timeline', 'read_mentions'):
            reason = approvals.reason_for('social_account', {'action': action, 'account_id': record['id']})
            assert (reason is None) == (mode != 'all'), (mode, action)
    assert 'permanently deletes' in approvals.reason_for('social_account', {'action': 'delete_post', 'account_id': 'missing'})


async def test_tool_lists_only_enabled_accounts_and_reads(data_dir):
    record = connect_mastodon(agent_ids=(7,))
    install({('GET', '/api/v1/timelines/home'): [{'id': '1', 'content': 'x', 'account': {'acct': 'a'}}]})
    mine = tools.ToolContext(agent={'id': 7, 'kind': 'worker'})
    other = tools.ToolContext(agent={'id': 8, 'kind': 'worker'})
    listed = json.loads(await social_tools.social_account(mine, {'action': 'list_accounts'}))
    assert listed == [{'account_id': record['id'], 'provider': 'mastodon', 'handle': 'ben', 'display_name': 'Ben', 'instance': 'https://mastodon.example', **social_providers.capabilities('mastodon')}]
    assert json.loads(await social_tools.social_account(other, {'action': 'list_accounts'})) == []
    assert 'not enabled' in await social_tools.social_account(other, {'action': 'read_timeline', 'account_id': record['id']})
    assert json.loads(await social_tools.social_account(mine, {'action': 'read_timeline', 'account_id': record['id']}))[0]['id'] == '1'
    assert '[error] Use list_accounts' in await social_tools.social_account(mine, {'action': 'follow'})
    assert 'Supply the post_id' in await social_tools.social_account(mine, {'action': 'reply', 'account_id': record['id'], 'text': 'x'})
    social_vault.lock()
    assert 'locked' in await social_tools.social_account(mine, {'action': 'list_accounts'})


async def test_execute_waits_for_the_user_before_posting(data_dir):
    from agentdesk.events import bus
    bus.bind_loop(asyncio.get_running_loop())
    config.update_settings({'approval_mode': 'off', 'approval_timeout_seconds': 30})
    agent = db.with_session(store.create_agent, name='Poster', role='Social')
    record = connect_mastodon(agent_ids=(agent['id'],))
    fake = install({('POST', '/api/v1/statuses'): lambda req: {'id': '9', 'content': json.loads(req.content)['status'], 'account': {'acct': 'ben'}}})
    ctx = tools.ToolContext(agent=agent)
    call = {'action': 'post', 'account_id': record['id'], 'text': 'Approved announcement'}

    async def pending():
        for _ in range(200):
            rows = await db.run_db(store.list_approvals, 'pending')
            if rows:
                return rows[0]
            await asyncio.sleep(0.02)
        raise AssertionError('no approval was filed')

    denied_run = asyncio.create_task(tools.execute(ctx, 'social_account', call))
    approval = await pending()
    assert approval['tool'] == 'social_account' and approval['arguments']['text'] == 'Approved announcement'
    assert '@ben (Mastodon)' in approval['reason']
    await approvals.decide(approval['id'], 'denied')
    assert await denied_run == approvals.DENIED
    assert fake.calls == []  # nothing was posted

    approved_run = asyncio.create_task(tools.execute(ctx, 'social_account', call))
    approval = await pending()
    await approvals.decide(approval['id'], 'approved')
    result = json.loads(await approved_run)
    assert result['posted']['id'] == '9' and result['posted']['text'] == 'Approved announcement'
    assert [c.url.path for c in fake.calls] == ['/api/v1/statuses']
    # A read on the same account never asks.
    install({('GET', '/api/v1/timelines/home'): []})
    assert await tools.execute(ctx, 'social_account', {'action': 'read_timeline', 'account_id': record['id']}) == '[]'
    assert await db.run_db(store.list_approvals, 'pending') == []


# --------------------------------------------------------------------------- #
# HTTP API
# --------------------------------------------------------------------------- #


def test_api_connect_grant_and_remove_never_expose_credentials(client):
    fake = install({
        ('GET', '/api/v1/accounts/verify_credentials'): {'id': '1', 'acct': 'ben', 'display_name': 'Ben'},
        ('POST', '/xrpc/com.atproto.server.createSession'): httpx.Response(401, json={'error': 'AuthenticationRequired', 'message': 'Invalid identifier or password'}),
    })
    agent = db.with_session(store.create_agent, name='Poster')
    initial = client.get('/api/social')
    assert initial.status_code == 200 and initial.headers['cache-control'] == 'no-store'
    assert initial.json()['locked'] and [p['id'] for p in initial.json()['providers']] == ['x', 'bluesky', 'mastodon', 'linkedin', 'youtube']
    body = {'provider': 'mastodon', 'auth': 'token', 'instance': 'mastodon.example', 'credentials': {'access_token': TOKEN}, 'agent_ids': [agent['id']]}
    assert client.post('/api/social/accounts', json=body).status_code == 409
    unlocked = client.post('/api/social/unlock', json={'password': PASSPHRASE})
    assert unlocked.status_code == 200 and PASSPHRASE not in unlocked.text
    invalid = client.post('/api/social/unlock', json={'password': {'secret': PASSPHRASE}})
    assert invalid.status_code == 422 and PASSPHRASE not in invalid.text
    assert client.post('/api/social/accounts', json={**body, 'credentials': {}}).status_code == 400
    assert client.post('/api/social/accounts', json={**body, 'instance': 'http://insecure.example'}).status_code == 400
    created = client.post('/api/social/accounts', json=body)
    assert created.status_code == 200, created.text
    account = created.json()
    assert account['handle'] == 'ben' and account['agent_ids'] == [agent['id']] and TOKEN not in created.text
    assert fake.calls[0].headers['Authorization'] == f'Bearer {TOKEN}'
    listing = client.get('/api/social')
    assert TOKEN not in listing.text and listing.json()['accounts'][0]['id'] == account['id']
    bad = client.post('/api/social/accounts', json={'provider': 'bluesky', 'auth': 'app_password', 'credentials': {'identifier': 'x', 'app_password': 'wrong-pw'}})
    assert bad.status_code == 400 and 'HTTP 401' in bad.text and 'wrong-pw' not in bad.text
    assert client.post('/api/social/accounts', json={'provider': 'x', 'auth': 'oauth2', 'credentials': {'access_token': 'a', 'refresh_token': 'r', 'client_id': 'c'}}).status_code == 400
    assert client.put(f"/api/social/accounts/{account['id']}/agents/{agent['id']}", json={'enabled': False}).json()['agent_ids'] == []
    assert client.put(f"/api/social/accounts/{account['id']}/agents/{agent['id'] + 1}", json={'enabled': True}).json()['agent_ids'] == [agent['id'] + 1]
    assert client.delete('/api/social/accounts/nope').status_code == 400
    assert client.delete(f"/api/social/accounts/{account['id']}").status_code == 200
    assert client.get('/api/social').json()['accounts'] == []
    assert client.post('/api/social/lock').json()['locked']


def test_api_x_oauth_flow(client):
    exchanged = []
    install({
        ('POST', '/2/oauth2/token'): lambda req: exchanged.append(parse_qs(req.content.decode())) or {'access_token': 'ua', 'refresh_token': 'ur', 'expires_in': 7200},
        ('GET', '/2/users/me'): {'data': {'id': '99', 'username': 'benx', 'name': 'Ben'}},
    })
    assert client.post('/api/social/oauth/x/start', json={'client_id': 'cid'}).status_code == 409
    client.post('/api/social/unlock', json={'password': PASSPHRASE})
    started = client.post('/api/social/oauth/x/start', json={'client_id': 'cid', 'client_secret': 'csec', 'agent_ids': [3]})
    assert started.status_code == 200 and 'csec' not in started.text
    query = parse_qs(urlsplit(started.json()['url']).query)
    assert query['redirect_uri'] == ['http://127.0.0.1/api/social/oauth/x/callback'] == [started.json()['redirect_uri']]
    assert client.get('/api/social').json()['oauth_pending'] is True
    wrong = client.get('/api/social/oauth/x/callback', params={'state': 'bogus', 'code': 'c'})
    assert wrong.status_code == 400 and 'expired' in wrong.text
    denied = client.get('/api/social/oauth/x/callback', params={'state': query['state'][0], 'error': 'access_denied'})
    assert denied.status_code == 400 and 'not completed' in denied.text
    # A denied callback consumed the state; start again and complete it.
    started = client.post('/api/social/oauth/x/start', json={'client_id': 'cid', 'client_secret': 'csec', 'agent_ids': [3]})
    state_token = parse_qs(urlsplit(started.json()['url']).query)['state'][0]
    done = client.get('/api/social/oauth/x/callback', params={'state': state_token, 'code': 'the-code'})
    assert done.status_code == 200 and 'Connected @benx' in done.text and 'ua' not in done.text.split('Connected')[1][:5]
    assert exchanged[0]['grant_type'] == ['authorization_code'] and exchanged[0]['code'] == ['the-code'] and 'code_verifier' in exchanged[0]
    accounts = client.get('/api/social').json()['accounts']
    assert accounts[0]['provider'] == 'x' and accounts[0]['auth'] == 'oauth2' and accounts[0]['agent_ids'] == [3]
    stored = social_vault.get(accounts[0]['id'])['credentials']
    assert stored['access_token'] == 'ua' and stored['client_secret'] == 'csec'
    assert client.get('/api/social').json()['oauth_pending'] is False


async def test_linkedin_identity_posts_and_encoded_delete(data_dir):
    fake = install({
        ('GET', '/v2/userinfo'): {'sub': 'member-1', 'name': 'Member One'},
        ('POST', '/rest/posts'): httpx.Response(201, headers={'x-restli-id': 'urn:li:share:123'}),
        ('DELETE', '/rest/posts/urn:li:share:123'): httpx.Response(204),
    })
    provider = social_providers.get('linkedin')
    identity = await provider.verify('https://api.linkedin.com', 'token', {'access_token': TOKEN})
    social_vault.unlock(PASSPHRASE)
    record = social_vault.add('linkedin', identity['handle'], '', 'token', {'access_token': TOKEN},
                             user_id=identity['user_id'], display_name=identity['display_name'], agent_ids=[7])
    account = social_vault.get(record['id'])
    posted = await provider.post(account, 'Member update')
    assert posted['id'] == 'urn:li:share:123'
    body = json.loads(fake.calls[-1].content)
    assert body['author'] == 'urn:li:person:member-1'
    assert body['commentary'] == 'Member update' and body['visibility'] == 'PUBLIC'
    assert fake.calls[-1].headers['Linkedin-Version'] == '202604'
    await provider.delete_post(account, posted['id'])
    assert b'urn%3Ali%3Ashare%3A123' in fake.calls[-1].url.raw_path
    assert fake.calls[-1].headers['Authorization'] == f'Bearer {TOKEN}'
    with pytest.raises(ValueError, match='URN'):
        await provider.delete_post(account, '../userinfo')
    assert TOKEN not in json.dumps(social_vault.status())


async def test_youtube_identifies_channel_reads_comments_replies_and_deletes(data_dir):
    comment = {'id': 'comment1', 'snippet': {'textOriginal': 'Hello', 'authorDisplayName': 'Viewer',
        'authorChannelId': {'value': 'viewer1'}, 'videoId': 'video1', 'publishedAt': '2026-09-14T00:00:00Z'}}
    fake = install({
        ('GET', '/youtube/v3/channels'): {'items': [{'id': 'UC123', 'snippet': {'title': 'My Channel'}}]},
        ('GET', '/youtube/v3/commentThreads'): {'items': [{'snippet': {'topLevelComment': comment}}]},
        ('POST', '/youtube/v3/comments'): {'id': 'reply1', 'snippet': {'textOriginal': 'Thanks', 'parentId': 'comment1'}},
        ('DELETE', '/youtube/v3/comments'): httpx.Response(204),
    })
    provider = social_providers.get('youtube')
    identity = await provider.verify('https://www.googleapis.com', 'token', {'access_token': TOKEN})
    assert identity['user_id'] == 'UC123' and fake.calls[-1].url.params['mine'] == 'true'
    social_vault.unlock(PASSPHRASE)
    record = social_vault.add('youtube', identity['handle'], '', 'token', {'access_token': TOKEN}, user_id='UC123')
    account = social_vault.get(record['id'])
    comments = await provider.timeline(account, 1000)
    assert comments[0]['id'] == 'comment1' and comments[0]['url'].endswith('v=video1&lc=comment1')
    assert fake.calls[-1].url.params['maxResults'] == '50'
    assert fake.calls[-1].url.params['allThreadsRelatedToChannelId'] == 'UC123'
    reply = await provider.post(account, 'Thanks', reply_to='comment1')
    assert reply['reply_to'] == 'comment1'
    assert json.loads(fake.calls[-1].content) == {'snippet': {'parentId': 'comment1', 'textOriginal': 'Thanks'}}
    await provider.delete_post(account, 'reply1')
    assert fake.calls[-1].url.params['id'] == 'reply1'
    assert all(TOKEN not in str(req.url) for req in fake.calls)


@pytest.mark.parametrize(('provider_id', 'unsupported'), [('linkedin', ['read_timeline', 'read_mentions', 'reply']), ('youtube', ['read_mentions', 'post'])])
async def test_capabilities_reject_unsupported_actions_before_network(data_dir, provider_id, unsupported):
    social_vault.unlock(PASSPHRASE)
    record = social_vault.add(provider_id, 'member', '', 'token', {'access_token': TOKEN}, agent_ids=[7], user_id='member')
    fake = install({})
    ctx = tools.ToolContext(agent={'id': 7, 'kind': 'worker'})
    listed = json.loads(await social_tools.social_account(ctx, {'action': 'list_accounts'}))[0]
    for action in unsupported:
        assert action not in listed['actions']
        result = await social_tools.social_account(ctx, {'action': action, 'account_id': record['id'], 'post_id': '1', 'text': 'hi'})
        assert 'does not support' in result
    assert fake.calls == []
    assert 'not enabled' in await social_tools.social_account(tools.ToolContext(agent={'id': 8, 'kind': 'worker'}), {'action': 'delete_post', 'account_id': record['id'], 'post_id': '1'})
    for mode in ('off', 'risky', 'all'):
        config.update_settings({'approval_mode': mode})
        for action in set(listed['actions']) & {'post', 'reply', 'delete_post'}:
            assert approvals.reason_for('social_account', {'action': action, 'account_id': record['id']})


@pytest.mark.parametrize(('provider_id', 'path', 'identity'), [
    ('linkedin', '/v2/userinfo', {'sub': 'member', 'name': 'A member'}),
    ('youtube', '/youtube/v3/channels', {'items': [{'id': 'UC1', 'snippet': {'title': 'A channel'}}]}),
])
def test_new_provider_connect_and_expired_token_are_private(client, provider_id, path, identity):
    fake = install({('GET', path): identity})
    client.post('/api/social/unlock', json={'password': PASSPHRASE})
    body = {'provider': provider_id, 'credentials': {'access_token': TOKEN}}
    response = client.post('/api/social/accounts', json=body)
    assert response.status_code == 200 and TOKEN not in response.text
    assert response.json()['agent_ids'] == []
    fake.routes[('GET', path)] = httpx.Response(401, json={'error': TOKEN, 'message': f'Expired token {TOKEN}'})
    denied = client.post('/api/social/accounts', json=body)
    assert denied.status_code == 400 and 'HTTP 401' in denied.text and TOKEN not in denied.text
    assert len(social_vault.status()['accounts']) == 1


def test_bulk_project_grants_are_atomic_and_preserve_existing(data_dir):
    one = connect_mastodon(agent_ids=[7])
    two = social_vault.add('youtube', 'UC1', '', 'token', {'access_token': TOKEN}, agent_ids=[8])
    with pytest.raises(ValueError, match='no longer connected'):
        social_vault.grant_project_accounts({one['id']: [9], 'missing': [10]})
    assert social_vault.get(one['id'])['agent_ids'] == [7]
    social_vault.grant_project_accounts({one['id']: [9], two['id']: [10]})
    assert social_vault.get(one['id'])['agent_ids'] == [7, 9]
    assert social_vault.get(two['id'])['agent_ids'] == [8, 10]
