"""Regressions for the September security review; fake credentials and no network."""
import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from agentdesk import config, db, store
from agentdesk.runtime import approvals, custom_tools, mcp, vision


@pytest.mark.skipif(os.name == 'nt', reason='POSIX file permissions')
def test_settings_are_private_and_ignore_predictable_temp_symlinks(data_dir, tmp_path):
    victim = tmp_path / 'unrelated.txt'
    victim.write_text('preserve me')
    config.settings_path().with_name('settings.json.tmp').symlink_to(victim)
    config.update_settings({'openai_api_key': 'fixture-key'})
    assert config.settings_path().stat().st_mode & 0o777 == 0o600
    assert victim.read_text() == 'preserve me'
    config.settings_path().chmod(0o644)
    config.load_settings(force=True)
    assert config.settings_path().stat().st_mode & 0o777 == 0o600


def test_failed_settings_write_keeps_previous_in_memory_state(data_dir, monkeypatch):
    original = config.get_settings()
    replacement = original.model_copy(update={'context_budget_tokens': 11})
    monkeypatch.setattr(config, '_write', lambda _: (_ for _ in ()).throw(OSError('disk full')))
    with pytest.raises(OSError):
        config.save_settings(replacement)
    assert config.get_settings() is original


async def test_concurrent_decisions_fire_exactly_one_handler(data_dir, core_agents, monkeypatch):
    row = db.with_session(store.create_approval, agent_id=core_agents['administrator']['id'], tool='review-fixture')
    handler = AsyncMock()
    monkeypatch.setitem(approvals._DECISION_HANDLERS, 'review-fixture', handler)
    waiter = asyncio.get_running_loop().create_future()
    monkeypatch.setitem(approvals._waiters, row['id'], waiter)
    results = await asyncio.gather(*(
        approvals.decide(row['id'], status)
        for status in ['denied', 'approved', 'expired', 'approved'] * 5
    ))
    saved = db.with_session(store.get_approval, row['id'])
    assert {result['status'] for result in results} == {saved['status']}
    assert waiter.result() == saved['status']
    handler.assert_awaited_once()
    assert handler.await_args.args[1] == saved['status']


def test_terminal_decisions_cannot_be_rewritten(data_dir, core_agents):
    row = db.with_session(store.create_approval, agent_id=core_agents['administrator']['id'], tool='fixture')
    denied = db.with_session(store.set_approval_status, row['id'], 'denied', 'ui', 'Do not run')
    assert db.with_session(store.set_approval_status, row['id'], 'approved') is None
    assert db.with_session(store.set_approval_status, row['id'], 'expired') is None
    assert db.with_session(store.get_approval, row['id']) == denied
    with pytest.raises(ValueError):
        db.with_session(store.set_approval_status, row['id'], 'pending')


async def test_timeout_respects_a_decision_that_already_committed(data_dir, core_agents, monkeypatch):
    monkeypatch.setattr(approvals, 'set_status', AsyncMock())
    monkeypatch.setattr(approvals, 'notify', AsyncMock())
    from agentdesk.runtime import notify
    monkeypatch.setattr(notify, 'notify', AsyncMock())

    async def race(future, timeout):
        row = db.with_session(store.list_approvals, 'pending')[0]
        await approvals.decide(row['id'], 'approved')
        raise TimeoutError

    monkeypatch.setattr(asyncio, 'wait_for', race)
    result = await approvals.gate_raw(
        agent_id=core_agents['administrator']['id'], tool='fixture', arguments={}, reason='review')
    assert result is None
    assert db.with_session(store.list_approvals)[0]['status'] == 'approved'


def mcp_settings():
    config.update_settings({'mcp_servers': [{
        'id': 'fixture', 'transport': 'http', 'url': 'https://mcp.example.test/tools',
        'env': {'API_KEY': 'fixture-environment-secret', 'EMPTY': ''},
        'headers': {'Authorization': 'Bearer fixture-header-secret'},
    }]})


def test_mcp_masks_roundtrip_replace_and_remove_values(data_dir):
    mcp_settings()
    redacted = config.get_settings().redacted()
    assert 'fixture-environment-secret' not in str(redacted)
    assert 'fixture-header-secret' not in str(redacted)
    saved = config.update_settings({'mcp_servers': redacted['mcp_servers']})
    assert saved.mcp_servers[0].env['API_KEY'] == 'fixture-environment-secret'
    assert saved.mcp_servers[0].headers['Authorization'] == 'Bearer fixture-header-secret'
    edited = redacted['mcp_servers'][0]
    edited['env'] = {'API_KEY': 'replacement'}
    edited['headers'] = {}
    saved = config.update_settings({'mcp_servers': [edited]})
    assert saved.mcp_servers[0].env == {'API_KEY': 'replacement'}
    assert saved.mcp_servers[0].headers == {}
    unknown = config.merge_mcp_server({'id': 'other', 'env': {'API_KEY': '***'}})
    assert unknown['env']['API_KEY'] == ''


def test_settings_api_never_returns_mcp_credentials(client):
    response = client.put('/api/settings', json={'mcp_servers': [{
        'id': 'fixture', 'enabled': False, 'env': {'API_KEY': 'fixture-secret'},
        'headers': {'Authorization': 'fixture-header-secret'},
    }]})
    for result in [response, client.get('/api/settings')]:
        assert result.status_code == 200
        assert 'fixture-secret' not in result.text and 'fixture-header-secret' not in result.text
        assert result.json()['mcp_servers'][0]['env']['API_KEY'] == '***'


def test_app_and_api_responses_have_security_headers(client):
    response = client.get('/')
    assert response.headers['X-Content-Type-Options'] == 'nosniff'
    assert response.headers['Referrer-Policy'] == 'no-referrer'
    assert response.headers['X-Frame-Options'] == 'DENY'
    csp = response.headers['Content-Security-Policy']
    assert "script-src 'self';" in csp
    assert "object-src 'none'" in csp and "frame-ancestors 'none'" in csp
    assert 'ws://127.0.0.1' in csp
    assert client.get('/api/settings').headers['Cache-Control'] == 'no-store'


def test_svg_uploads_are_sandboxed_even_when_opened_as_documents(client):
    created = client.post('/api/tools/custom', json={'name': 'Security Icon Fixture', 'kind': 'http'})
    assert created.status_code == 200
    slug = created.json()['slug']
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    response = client.post(f'/api/tools/custom/{slug}/icon', files={'file': ('icon.svg', svg, 'image/svg+xml')})
    assert response.status_code == 200
    icon = client.get(f'/api/tools/custom/{slug}/icon')
    assert icon.status_code == 200
    assert icon.headers['Content-Security-Policy'] == "sandbox; default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
    assert icon.headers['X-Content-Type-Options'] == 'nosniff'


async def test_mcp_connection_test_resolves_masks_without_persisting(data_dir, monkeypatch):
    mcp_settings()
    seen = []

    async def start(runner):
        seen.append(runner.cfg)
        runner.status = 'running'

    monkeypatch.setattr(mcp.ServerRunner, 'start', start)
    monkeypatch.setattr(mcp.ServerRunner, 'stop', AsyncMock())
    payload = config.get_settings().redacted()['mcp_servers'][0]
    payload['name'] = 'unsaved edit'
    result = await mcp.McpManager().test(payload)
    assert result['ok']
    assert seen[0].headers['Authorization'] == 'Bearer fixture-header-secret'
    assert config.get_settings().mcp_servers[0].name != 'unsaved edit'


@pytest.mark.parametrize('scope', ['invalid', 12, {'ids': [1]}, False])
def test_malformed_mcp_scope_does_not_grant_access(scope):
    assert not mcp._agent_allowed(config.McpServer(agents=scope), 1)


async def test_mcp_error_does_not_expose_credentials(data_dir, monkeypatch, caplog):
    runner = mcp.ServerRunner(config.McpServer(id='fixture'))

    async def broken(stack):
        raise ValueError('https://example.test/?key=fixture-secret')

    monkeypatch.setattr(runner, '_connect', broken)
    await runner.start()
    assert runner.status == 'error'
    assert 'fixture-secret' not in str(runner.payload()) + caplog.text
    await runner.stop()
    result = await mcp.McpManager().test({'headers': {'Authorization': ['fixture-secret']}})
    assert not result['ok'] and 'fixture-secret' not in str(result)


def test_vision_cannot_read_a_sibling_project(data_dir, tmp_path):
    root = config.get_settings().resolved_workspace_root()
    own, other = root / 'project-1', root / 'project-2'
    own.mkdir(parents=True)
    other.mkdir()
    picture = other / 'private.png'
    picture.write_bytes(b'private fixture')
    (own / 'escape.png').symlink_to(picture)
    for path in [str(picture), '../project-2/private.png', 'escape.png']:
        with pytest.raises(vision.VisionError):
            vision.resolve_path(path, own)
    (own / 'mine.png').write_bytes(b'own fixture')
    assert vision.resolve_path('mine.png', own) == own / 'mine.png'
    skills = config.get_settings().resolved_skills_root()
    skills.mkdir(parents=True, exist_ok=True)
    (skills / 'reference.png').write_bytes(b'skill fixture')
    assert vision.resolve_path(str(skills / 'reference.png'), own) == skills / 'reference.png'


def test_vision_endpoint_does_not_fall_back_to_other_projects(client):
    project = db.with_session(store.create_project, 'Empty image workspace', '')
    root = config.get_settings().resolved_workspace_root()
    picture = root / 'another-project' / 'private.png'
    picture.parent.mkdir(parents=True)
    picture.write_bytes(b'private fixture')
    response = client.post('/api/vision/describe', json={'path': str(picture), 'project_id': project['id']})
    assert response.status_code == 400 and 'outside' in response.text
    assert client.post('/api/vision/describe', json={'path': str(picture), 'project_id': 999999}).status_code == 404


def http_fixture(monkeypatch, handler):
    real = httpx.AsyncClient
    seen = []

    def dispatch(request):
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: real(transport=httpx.MockTransport(dispatch), **kw))
    return seen


@pytest.mark.parametrize('destination', ['https://attacker.example.test/steal', 'http://api.example.test/steal', 'https://api.example.test:444/steal'])
async def test_http_tools_refuse_cross_origin_credential_redirects(data_dir, monkeypatch, destination):
    seen = http_fixture(monkeypatch, lambda req: httpx.Response(307, headers={'location': destination}))
    record = {'slug': 'fixture', 'config': {'url': 'https://api.example.test/start', 'method': 'POST',
        'headers': {'X-API-Key': 'fixture-secret'}, 'body': {'sensitive': 'fixture-body'}}}
    output = await custom_tools.run_http(record, {})
    assert output.startswith('[error]') and 'origin' in output
    assert len(seen) == 1
    assert 'fixture-secret' not in output and 'fixture-body' not in output


async def test_http_tools_follow_same_origin_redirects(data_dir, monkeypatch):
    seen = http_fixture(monkeypatch, lambda req: (
        httpx.Response(307, headers={'location': '/next'}) if req.url.path == '/start'
        else httpx.Response(200, json={'ok': True})))
    output = await custom_tools.run_http({'slug': 'fixture', 'config': {'url': 'https://api.example.test/start'}}, {})
    assert '"ok": true' in output
    assert len(seen) == 2


async def test_http_tools_stop_reading_oversized_responses(data_dir, monkeypatch):
    class Stream(httpx.AsyncByteStream):
        read = 0
        closed = False

        async def __aiter__(self):
            for _ in range(100):
                self.read += 1
                yield b'x' * 65536

        async def aclose(self):
            self.closed = True

    stream = Stream()
    http_fixture(monkeypatch, lambda req: httpx.Response(200, stream=stream))
    output = await custom_tools.run_http({'slug': 'fixture', 'config': {'url': 'https://api.example.test/start'}}, {})
    assert '2 MB limit' in output
    assert stream.read < 100 and stream.closed
