"""Cloudflare hosting with mocked provider/CLI and disposable app data."""
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from agentdesk import config, db, store
from agentdesk.runtime import approvals, cloudflare, operate, project_starters

TOKEN = 'cf-test-secret-token-never-return'
ACCOUNT = 'a' * 32

class FakeCloudflare:
    def __init__(self):
        self.requests = []
        self.projects = {}
        self.deployments = []
        self.domains = []
        self.failure = False
        self.branch = 'main'

    def __call__(self, request):
        self.requests.append(request)
        if self.failure:
            return httpx.Response(403, json={'success': False, 'errors': [{'code': 10000, 'message': TOKEN}], 'token': TOKEN})
        path = request.url.path.split('/pages/projects', 1)[1]
        if not path and request.method == 'GET':
            result = list(self.projects.values())
        elif not path and request.method == 'POST':
            name = json.loads(request.content)['name']
            result = self.projects[name] = {'name': name, 'subdomain': name + '.pages.dev', 'production_branch': self.branch,
                                           'deployment_configs': {'production': {'env_vars': {'SECRET': {'value': TOKEN}}}}}
        elif path.endswith('/deployments'):
            result = self.deployments
        elif path.endswith('/domains'):
            if request.method == 'POST':
                self.domains.append({'name': json.loads(request.content)['name'], 'status': 'pending'})
            result = self.domains
        else:
            result = {**self.projects[path[1:]], 'production_branch': self.branch}
        return httpx.Response(200, json={'success': True, 'result': result})

@pytest.fixture
def fake(data_dir, monkeypatch):
    fake = FakeCloudflare()
    config.update_settings({'cloudflare_token': TOKEN, 'cloudflare_account_id': ACCOUNT})
    monkeypatch.setattr(cloudflare, 'TRANSPORT', httpx.MockTransport(fake))
    cloudflare._locks.clear()
    return fake

@pytest.fixture
def project(data_dir):
    p = db.with_session(store.create_project, 'Cloud Site', 'Static website')
    root = Path(p['workspace_path']) / 'dist'
    root.mkdir()
    (root / 'index.html').write_text('<h1>Cloud site</h1>')
    return p

@pytest.mark.asyncio
async def test_link_status_filters_provider_secrets_preserves_vercel_and_pins_account(fake, project):
    db.with_session(store.set_project_vercel, project['id'], project_id_v='v-old', name='old')
    state = await cloudflare.link_project(project['id'], create=True)
    assert state['linked'] and state['name'] == f"cloud-site-{project['id']}"
    assert not state['url']
    assert TOKEN not in json.dumps(state)
    assert db.with_session(store.get_project, project['id'])['vercel_project_id'] == 'v-old'
    config.update_settings({'cloudflare_account_id': 'b' * 32})
    await cloudflare.project_status(project['id'])
    assert all('/accounts/' + ACCOUNT + '/' in r.url.path for r in fake.requests)
    await cloudflare.unlink_project(project['id'])
    assert len(fake.projects) == 1
    assert not db.with_session(store.get_project, project['id'])['cloudflare_project_name']

@pytest.mark.asyncio
async def test_secret_errors_and_invalid_account(fake):
    fake.failure = True
    status = await cloudflare.connection_status()
    assert status['configured'] and not status['verified']
    assert TOKEN not in status['error']
    assert '403' in status['error']
    with pytest.raises(cloudflare.CloudflareError):
        cloudflare.Client(account='../wrong')
    assert config.get_settings().redacted()['cloudflare_token'] == config.MASK

@pytest.mark.asyncio
@pytest.mark.parametrize('production,branch', [(False,'main'), (False,'grokpot-preview'), (True,'release')])
async def test_deploy_snapshot_credentials_branch_and_exact_receipt(fake, project, monkeypatch, production, branch):
    await cloudflare.link_project(project['id'], create=True)
    fake.branch = branch
    source = Path(project['workspace_path']) / 'dist'
    (source / '.env').write_text('PRIVATE')
    (source / '.env.production').write_text('PRIVATE')
    (source / '_headers').write_text('/*\n  X-Content-Type-Options: nosniff')
    calls = []
    monkeypatch.setattr(cloudflare.shutil, 'which', lambda _: '/usr/bin/npm')
    async def cli(args, cwd, env):
        calls.append((args, dict(env)))
        assert not (cwd / 'assets/.env').exists()
        assert (cwd / 'assets/index.html').read_text() == '<h1>Cloud site</h1>'
        assert (cwd / 'assets/_headers').exists()
        if args[-1] == '--version':
            assert 'CLOUDFLARE_API_TOKEN' not in env
            return cloudflare.WRANGLER_VERSION
        assert env['CLOUDFLARE_API_TOKEN'] == TOKEN
        assert '--offline' in args and '--ignore-scripts' in args and '--force' in args
        target = next(a.removeprefix('--branch=') for a in args if a.startswith('--branch='))
        assert (target == branch) is production
        url = 'https://123.cloud-site.pages.dev'
        fake.deployments = [{'id': 'd1', 'url': url, 'environment': 'production' if production else 'preview',
                             'latest_stage': {'name': 'deploy', 'status': 'success'}}]
        return 'Success! ' + url
    monkeypatch.setattr(cloudflare, '_process', cli)
    result = await cloudflare.deploy(project['id'], production=production)
    assert len(calls) == 2 and result['id'] == 'd1'
    assert bool(db.with_session(store.get_project, project['id'])['cloudflare_url']) is production

@pytest.mark.asyncio
async def test_failed_cli_cannot_create_success_url(fake, project, monkeypatch):
    await cloudflare.link_project(project['id'], create=True)
    monkeypatch.setattr(cloudflare.shutil, 'which', lambda _: '/usr/bin/npm')
    async def fail(*args):
        raise cloudflare.CloudflareError('failed')
    monkeypatch.setattr(cloudflare, '_process', fail)
    with pytest.raises(cloudflare.CloudflareError):
        await cloudflare.deploy(project['id'], production=True)
    assert not db.with_session(store.get_project, project['id'])['cloudflare_url']

@pytest.mark.asyncio
async def test_refuses_unconfirmed_deployment(fake, project, monkeypatch):
    await cloudflare.link_project(project['id'], create=True)
    monkeypatch.setattr(cloudflare.shutil, 'which', lambda _: '/usr/bin/npm')
    async def cli(*args):
        return 'https://unknown.pages.dev'
    monkeypatch.setattr(cloudflare, '_process', cli)
    with pytest.raises(cloudflare.CloudflareError, match='could not be confirmed'):
        await cloudflare.deploy(project['id'])

@pytest.mark.asyncio
async def test_worker_scope_and_approval_gates(fake, project):
    ctx = SimpleNamespace(kind='worker', project_id=project['id'])
    assert 'only operate your assigned project' in await cloudflare.run(ctx, {'action':'link','project_id':project['id']+1, 'create':True})
    assert not fake.requests
    config.update_settings({'approval_mode':'risky'})
    assert approvals.reason_for('cloudflare', {'action':'deploy','production':True})
    assert approvals.reason_for('cloudflare', {'action':'deploy','production':False}) is None
    assert approvals.reason_for('cloudflare', {'action':'add_domain','name':'example.com'})
    assert operate.is_destructive('deploy_cloudflare', {'production':True})
    assert not operate.is_destructive('deploy_cloudflare', {'production':False})

@pytest.mark.parametrize('directory', ['../', '/tmp', 'absent'])
def test_output_root_boundaries(project, directory):
    with pytest.raises(cloudflare.CloudflareError):
        cloudflare._root(project, directory)

@pytest.mark.parametrize('filename', ['_worker.js', 'functions', '.next', '.vercel'])
def test_rejects_server_builds(project, filename):
    (Path(project['workspace_path'])/'dist'/filename).mkdir()
    with pytest.raises(cloudflare.CloudflareError, match='static builds'):
        cloudflare._root(project,'dist')


def test_snapshot_links_hidden_secrets_and_cloudflare_metadata(tmp_path):
    source = tmp_path/'source'; source.mkdir()
    target = tmp_path/'target'; target.mkdir()
    (source/'index.html').write_text('ok')
    (source/'private.pem').write_text('secret')
    (source/'.env.local').write_text('secret')
    (source/'_redirects').write_text('/old /new 301')
    (source/'.well-known').mkdir()
    (source/'.well-known/security.txt').write_text('contact')
    cloudflare.snapshot(source, target)
    assert sorted(str(p.relative_to(target)) for p in target.rglob('*') if p.is_file()) == ['.well-known/security.txt', '_redirects', 'index.html']
    (source/'linked').symlink_to(tmp_path)
    with pytest.raises(cloudflare.CloudflareError, match='symbolic link'):
        cloudflare.snapshot(source, target)


def test_connect_and_disconnect_routes(client, monkeypatch):
    fake = FakeCloudflare()
    monkeypatch.setattr(cloudflare, 'TRANSPORT', httpx.MockTransport(fake))
    response = client.post('/api/cloudflare/connect', json={'token':TOKEN, 'account_id':ACCOUNT})
    assert response.status_code == 200 and response.json()['verified']
    assert TOKEN not in response.text
    fake.failure = True
    failed = client.post('/api/cloudflare/connect', json={'token':'replacement-secret','account_id':'b'*32})
    assert failed.status_code == 400
    assert config.get_settings().cloudflare_token == TOKEN
    assert client.delete('/api/cloudflare/token').json()['configured'] is False


def test_guided_cloudflare_selection_reaches_plan_agents_tasks_and_disconnected_note(client):
    result = client.post('/api/projects', json={'name':'CF Website','goal':'Ship static site', 'starter_id':'website','cloudflare':True})
    assert result.status_code == 200, result.text
    body = result.json()
    assert 'Connect Cloudflare' in body['cloudflare_note']
    assert body['plan']['json']['cloudflare'] and not body['plan']['json']['vercel']
    assert 'deploy-to-vercel' not in body['agents'][0]['skills']
    assert 'Cloudflare Pages' in body['agents'][0]['system_prompt']
    tasks = db.with_session(store.list_tasks, project_id=body['id'])
    assert tasks and all('Cloudflare Pages' in t['instructions'] for t in tasks)
    assert 'deploy-to-vercel' in project_starters.get('website')['lead']['skills']

@pytest.mark.asyncio
async def test_custom_domain_validation_and_pending_state(fake, project):
    await cloudflare.link_project(project['id'], create=True)
    state = await cloudflare.add_domain(project['id'], 'www.example.com')
    assert state['domains'] == [{'name':'www.example.com','status':'pending'}]
    with pytest.raises(cloudflare.CloudflareError):
        await cloudflare.add_domain(project['id'], 'https://bad.example/path')

@pytest.mark.asyncio
async def test_link_changes_blocked_during_upload(fake, project):
    state = await cloudflare.link_project(project['id'], create=True)
    lock = cloudflare._locks.setdefault(f"{ACCOUNT}/{state['name']}", __import__('asyncio').Lock())
    async with lock:
        with pytest.raises(cloudflare.CloudflareError, match='current upload'):
            await cloudflare.unlink_project(project['id'])
        with pytest.raises(cloudflare.CloudflareError, match='current upload'):
            await cloudflare.link_project(project['id'], create=True)


def test_upgrade_v3_keeps_existing_project(tmp_path):
    from sqlalchemy import create_engine, inspect
    from agentdesk import migrations
    engine = create_engine('sqlite:///' + str(tmp_path/'v3.db'))
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT, vercel_project_id TEXT)")
        conn.exec_driver_sql("INSERT INTO projects VALUES (1, 'Legacy website', 'v-existing')")
        conn.exec_driver_sql('PRAGMA user_version=3')
    assert migrations.upgrade(engine) == 4
    assert {'cloudflare_project_name', 'cloudflare_account_id', 'cloudflare_deploy_root', 'cloudflare_url'} <= {c['name'] for c in inspect(engine).get_columns('projects')}
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT name, vercel_project_id, cloudflare_project_name FROM projects').one() == ('Legacy website','v-existing','')
    engine.dispose()


def test_intermediate_success_is_not_a_finished_deployment():
    assert cloudflare._deployment({'latest_stage':{'name':'initialize','status':'success'}})['status']=='active'
    assert cloudflare._deployment({'latest_stage':{'name':'deploy','status':'success'}})['status']=='success'
