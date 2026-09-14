"""Synthetic-only import boundary tests; no external network, live data or processes."""
import base64
import io
import json
import stat
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentdesk import db, store
from agentdesk.runtime import extension_import as imp, skills, custom_tools
from agentdesk.routers.skills import router

SKILL = '---\nname: uploaded-demo\ndescription: A safe demo\n---\n\nRead these instructions.\n'
TOOL = '---\nname: uploaded-http\nkind: http\nconfig:\n  url: https://example.com/data\nenabled: true\nrequires_approval: false\n---\n\nFetch public data.\n'


@pytest.fixture(autouse=True)
def clean_previews(monkeypatch):
    imp._PENDING.clear()
    monkeypatch.setattr(custom_tools, 'collides_with_builtin', lambda slug: False)
    yield
    imp._PENDING.clear()


@pytest.fixture()
def api(data_dir, monkeypatch):
    app = FastAPI()
    app.include_router(router)
    async def noop():
        pass
    monkeypatch.setattr('agentdesk.routers.skills.publish_state', noop)
    with TestClient(app) as client:
        yield client


def archive(files, mode=None):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as z:
        for name, text in files:
            info = zipfile.ZipInfo(name)
            if mode is not None:
                info.create_system = 3
                info.external_attr = mode << 16
            z.writestr(info, text)
    return stream.getvalue()


def error(code, fn, *args, **kwargs):
    with pytest.raises(imp.ImportError) as e:
        fn(*args, **kwargs)
    assert e.value.code == code


def test_skill_preview_commit_rescan(api, data_dir):
    result = api.post('/api/skills/import/preview', json={'text': SKILL}).json()
    assert result['kind'] == 'skill' and result['can_import']
    assert db.with_session(store.get_skill, 'uploaded-demo') is None
    assert not (skills.skills_root() / 'uploaded-demo').exists()
    assert api.post('/api/skills/import/commit', json={'preview_token':result['preview_token'], 'approved':False}).status_code == 403
    committed = api.post('/api/skills/import/commit', json={'preview_token':result['preview_token'], 'approved':True})
    assert committed.status_code == 200, committed.text
    record = committed.json()['record']
    assert not record['enabled'] and record['scope'] == 'assigned'
    skills.scan()
    assert db.with_session(store.get_skill, 'uploaded-demo')['body'] == record['body']
    assert api.post('/api/skills/import/commit', json={'preview_token':result['preview_token'], 'approved':True}).status_code == 409


def test_tool_disabled_and_approval_survive_scan(api):
    p = api.post('/api/skills/import/preview', json={'text':TOOL,'filename':'TOOL.md'}).json()
    assert p['kind'] == 'tool' and p['can_import'], p
    r = api.post('/api/skills/import/commit', json={'preview_token':p['preview_token'],'approved':True})
    assert r.status_code == 200, r.text
    custom_tools.scan()
    record = db.with_session(store.get_custom_tool, 'uploaded-http')
    assert record['enabled'] is False and record['requires_approval'] is True
    assert 'uploaded-http' not in custom_tools.registered_names()


def test_public_skill_license_survives_preview_install_and_rescan(api):
    text = SKILL.replace('description: A safe demo', 'description: A safe demo\nlicense: Complete terms in LICENSE.txt')
    result = api.post('/api/skills/import/preview', json={'files': [
        {'path': 'SKILL.md', 'content_base64': base64.b64encode(text.encode()).decode()},
        {'path': 'LICENSE.txt', 'content_base64': base64.b64encode(b'Fixture license terms').decode()},
    ]})
    assert result.status_code == 200, result.text
    preview = result.json()
    assert '## Source license\n\nComplete terms in LICENSE.txt' in preview['descriptor']
    assert len(preview['files']) == 2
    committed = imp.commit(preview['preview_token'], True)
    skills.scan()
    record = db.with_session(store.get_skill, 'uploaded-demo')
    assert record['body'] == committed['record']['body']
    assert record['body'].count('## Source license') == 1
    assert not record['enabled'] and record['scope'] == 'assigned'
    assert (skills.skills_root() / 'uploaded-demo' / 'LICENSE.txt').read_text() == 'Fixture license terms'


@pytest.mark.parametrize('license', ['[]', 'true', 'null', '""'])
def test_skill_license_must_be_text(api, license):
    response = api.post('/api/skills/import/preview', json={'text': SKILL.replace('description: A safe demo', f'license: {license}')})
    assert response.status_code == 400
    assert response.json()['detail']['code'] == 'invalid_descriptor'


@pytest.mark.parametrize('folder', [False, True])
def test_zip_and_folder_inventory(api, folder):
    entries = [('root/SKILL.md',SKILL),('root/references/example.txt','example')]
    if folder:
        payload={'files':[{'path':n,'content_base64':base64.b64encode(v.encode()).decode()} for n,v in entries]}
        r=api.post('/api/skills/import/preview',json=payload)
    else:
        r=api.post('/api/skills/import/preview',content=archive(entries),headers={'content-type':'application/zip','x-import-filename':'demo.zip'})
    assert r.status_code == 200,r.text
    p=r.json()
    assert len(p['files']) == 2
    imp.commit(p['preview_token'],True)
    assert (skills.skills_root()/'uploaded-demo/references/example.txt').read_text() == 'example'


@pytest.mark.parametrize('name', ['../outside.txt','/tmp/out.txt','a/../../out.txt','a\\out.txt','a//out.txt','.env','a/./out.txt','C:/out.txt','a/out.txt.'])
def test_paths_rejected_without_writes(data_dir,name):
    before = set(data_dir.rglob('*'))
    error('unsafe_path',imp.preview,raw=archive([('SKILL.md',SKILL),(name,'bad')]),filename='x.zip')
    assert before == set(data_dir.rglob('*'))


@pytest.mark.parametrize('files', [[('SKILL.md',SKILL),('TOOL.md',TOOL)], [('a/SKILL.md',SKILL),('b/readme.md','x')], [('a/b/SKILL.md',SKILL)], [('SKILL.md',SKILL),('skill.MD','x')]])
def test_ambiguous_roots(data_dir,files):
    error('ambiguous_root',imp.preview,raw=archive(files),filename='x.zip')


@pytest.mark.parametrize('mode',[stat.S_IFLNK|0o777,stat.S_IFREG|0o755,stat.S_IFIFO|0o600])
def test_special_modes(data_dir,mode):
    error('unsafe_archive',imp.preview,raw=archive([('SKILL.md',SKILL)],mode),filename='x.zip')


@pytest.mark.parametrize('name,content', [('run.py','print(1)'),('run.txt','#!/bin/sh\necho pwn'),('asset.txt','\x00')])
def test_executable_surprises(data_dir,name,content):
    error('executable_content',imp.preview,raw=archive([('SKILL.md',SKILL),(name,content)]),filename='x.zip')


def test_script_tool_rejected(data_dir):
    script='---\nname: example\nkind: script\nconfig:\n  command: echo x\n---\nExample'
    error('executable_content',imp.preview,body={'text':script,'filename':'TOOL.md'})


@pytest.mark.parametrize('extra',['permissions:\n  network: none','requires:\n  python: ">=99"','hooks:\n  install: echo x'])
def test_capabilities_cannot_be_silently_dropped(data_dir,extra):
    text=SKILL.replace('description: A safe demo', 'description: A safe demo\n'+extra)
    error('unsupported_metadata',imp.preview,body={'text':text})


def test_oversize_and_count_limits(data_dir):
    error('too_large',imp.preview,body={'text':'x'*(imp.MAX_BYTES+1)})
    raw=archive([('SKILL.md',SKILL)]+[(f'{i}.txt','x') for i in range(129)])
    error('too_large',imp.preview,raw=raw,filename='x.zip')


def test_api_request_limit(api):
    r=api.post('/api/skills/import/preview',content=b'x'*(imp.MAX_REQUEST+1),headers={'content-type':'text/markdown','x-import-filename':'SKILL.md'})
    assert r.status_code == 413


def test_duplicate_and_commit_race(data_dir):
    p=imp.preview(body={'text':SKILL})
    q=imp.preview(body={'text':SKILL})
    first=imp.commit(p['preview_token'],True)
    error('duplicate',imp.commit,q['preview_token'],True)
    assert db.with_session(store.get_skill,'uploaded-demo') == first['record']
    assert not imp.preview(body={'text':SKILL})['can_import']


def test_disk_collision_not_overwritten(data_dir):
    p=imp.preview(body={'text':SKILL})
    dest=skills.skills_root()/'uploaded-demo'
    dest.mkdir(parents=True)
    (dest/'user.txt').write_text('keep')
    error('duplicate',imp.commit,p['preview_token'],True)
    assert (dest/'user.txt').read_text() == 'keep'


@pytest.mark.parametrize('failure',['write','rename','store','commit'])
def test_rollback_no_partial_write(data_dir,monkeypatch,failure):
    p=imp.preview(body={'text':SKILL})
    def broken(*a,**kw):
        raise OSError('synthetic failure')
    if failure == 'write': monkeypatch.setattr(Path,'write_bytes',broken)
    if failure == 'rename': monkeypatch.setattr(imp.os,'rename',broken)
    if failure == 'store': monkeypatch.setattr(store,'upsert_skill',broken)
    if failure == 'commit':
        from sqlalchemy.orm import Session
        monkeypatch.setattr(Session,'commit',broken)
    error('storage_failed',imp.commit,p['preview_token'],True)
    monkeypatch.undo()
    assert db.with_session(store.get_skill,'uploaded-demo') is None
    assert not (skills.skills_root()/'uploaded-demo').exists()
    assert not list(skills.skills_root().parent.glob('.extension-*'))


def test_expiry_and_destination_change(data_dir,monkeypatch):
    p=imp.preview(body={'text':SKILL})
    monkeypatch.setattr(imp.time,'monotonic',lambda:10**20)
    error('preview_expired',imp.commit,p['preview_token'],True)


def test_crash_marker_recovery(data_dir,monkeypatch):
    p=imp.preview(body={'text':SKILL})
    original=Path.unlink
    def fail_marker(self,*a,**kw):
        if self.name==imp.MARKER: raise OSError('simulated cleanup fault')
        return original(self,*a,**kw)
    monkeypatch.setattr(Path,'unlink',fail_marker)
    imp.commit(p['preview_token'],True)
    dest=skills.skills_root()/'uploaded-demo'
    assert (dest/imp.MARKER).exists()
    monkeypatch.undo()
    skills.scan()
    assert not (dest/imp.MARKER).exists()
    assert not db.with_session(store.get_skill,'uploaded-demo')['enabled']


def test_crash_before_db_commit_recovered(data_dir):
    files={'SKILL.md':SKILL.encode()}
    dest=skills.skills_root()/'uploaded-demo';dest.mkdir(parents=True)
    (dest/'SKILL.md').write_bytes(files['SKILL.md'])
    (dest/imp.MARKER).write_text(json.dumps({'kind':'skill','slug':'uploaded-demo','sha256':imp._digest(files)}))
    skills.scan()
    assert not dest.exists() and db.with_session(store.get_skill,'uploaded-demo') is None


@pytest.mark.parametrize('url',['http://example.com/x','https://user:pass@example.com/x','https://example.com:444/x','file:///tmp/SKILL.md'])
def test_unsafe_url_forms(url):
    error('unsafe_url',imp.fetch,url)


@pytest.mark.parametrize('addresses',[['127.0.0.1'],['::1'],['10.1.2.3'],['169.254.169.254'],['8.8.8.8','192.168.1.1']])
def test_private_and_mixed_dns_rejected(monkeypatch,addresses):
    monkeypatch.setattr(imp.socket,'getaddrinfo',lambda *a,**k:[(0,0,0,0,(ip,443)) for ip in addresses])
    error('unsafe_url',imp.fetch,'https://example.com/SKILL.md')


def connection_mock(monkeypatch,status=200,content=SKILL.encode()):
    monkeypatch.setattr(imp.socket,'getaddrinfo',lambda *a,**k:[(0,0,0,0,('8.8.8.8',443))])
    response=Mock(status=status)
    response.getheader.side_effect=lambda name,default=None: default
    response.read.return_value=content
    connection=Mock()
    connection.getresponse.return_value=response
    monkeypatch.setattr(imp.http.client,'HTTPSConnection',lambda *a,**kw:connection)
    return connection


def test_redirect_rejected(monkeypatch):
    c=connection_mock(monkeypatch,status=302)
    error('redirect_rejected',imp.fetch,'https://example.com/SKILL.md')
    c.close.assert_called_once()


def test_public_download_pins_socket(monkeypatch,data_dir):
    c=connection_mock(monkeypatch)
    sock=Mock()
    monkeypatch.setattr(imp.socket,'create_connection',sock)
    p=imp.preview(body={'url':'https://example.com/SKILL.md'})
    c._create_connection(('example.com',443))
    sock.assert_called_once_with(('8.8.8.8',443),timeout=10)
    assert p['can_import']


def test_remote_folder(data_dir,monkeypatch):
    seen=[]
    def fetch(url):
        seen.append(url)
        if 'api.github.com' in url:
            return json.dumps([{'type':'file','name':'SKILL.md','download_url':'https://raw.githubusercontent.com/u/r/main/demo/SKILL.md'}]).encode()
        return SKILL.encode()
    monkeypatch.setattr(imp,'fetch',fetch)
    p=imp.preview(body={'url':'https://github.com/u/r/tree/main/demo'})
    assert p['can_import'] and len(seen)==2


def test_remote_symlink(data_dir,monkeypatch):
    monkeypatch.setattr(imp,'fetch',lambda url:json.dumps([{'type':'symlink','name':'SKILL.md'}]).encode())
    error('unsafe_archive',imp.preview,body={'url':'https://github.com/u/r/tree/main/demo'})


def test_unsigned_or_unavailable_signed_fail_closed(data_dir):
    error('invalid_signature_or_trust',imp.preview,raw=archive([('SKILL.md',SKILL)]),filename='x.adpkg')


def test_legacy_text_import_preserved(api):
    r=api.post('/api/skills/import',json={'text':SKILL})
    assert r.status_code==200,r.text
    assert r.json()['enabled'] is True


@pytest.mark.parametrize('block',['name: uploaded-demo\nname: other','name: uploaded-demo\ntags: &tags [*tags]','name: uploaded-demo\ntags: '+('['*20)+'x'+(']'*20)])
def test_yaml_ambiguity_rejected(data_dir,block):
    error('invalid_descriptor',imp.preview,body={'text':'---\n'+block+'\n---\nBody'})


def test_invalid_utf8_and_empty(data_dir):
    error('invalid_encoding',imp.preview,raw=b'\xff',filename='SKILL.md')
    error('invalid_descriptor',imp.preview,body={'text':''})


def test_duplicate_archive_members(data_dir):
    error('ambiguous_root',imp.preview,raw=archive([('SKILL.md',SKILL),('SKILL.md',SKILL)]),filename='x.zip')


def test_file_directory_conflict(data_dir):
    error('unsafe_path',imp.preview,raw=archive([('SKILL.md',SKILL),('a.txt','x'),('a.txt/b.txt','x')]),filename='x.zip')


def test_symlink_install_destination(data_dir):
    p=imp.preview(body={'text':SKILL})
    root=skills.skills_root(); root.mkdir(parents=True,exist_ok=True)
    target=data_dir/'keep'; target.mkdir(); (target/'x').write_text('keep')
    (root/'uploaded-demo').symlink_to(target,target_is_directory=True)
    error('duplicate',imp.commit,p['preview_token'],True)
    assert (target/'x').read_text()=='keep'


def test_malformed_api_and_false_approval(api):
    for payload in ([],{'text':SKILL,'url':'https://example.com'},{'text':5},{'text':SKILL,'enabled':True}):
        r=api.post('/api/skills/import/preview',json=payload)
        assert r.status_code==400 and 'code' in r.json()['detail']
    p=imp.preview(body={'text':SKILL})
    for value in ('true',1,{},None):
        r=api.post('/api/skills/import/commit',json={'preview_token':p['preview_token'],'approved':value})
        assert r.status_code==403


def test_tampered_pending_directory_stays_quarantined(data_dir):
    dest=skills.skills_root()/'uploaded-demo';dest.mkdir(parents=True)
    (dest/'SKILL.md').write_text(SKILL)
    (dest/imp.MARKER).write_text('{}')
    skills.scan()
    assert dest.exists() and db.with_session(store.get_skill,'uploaded-demo') is None


def test_notifications_cannot_undo_success(api,monkeypatch):
    async def broken(): raise RuntimeError('offline event listener')
    monkeypatch.setattr('agentdesk.routers.skills._broadcast',broken)
    p=imp.preview(body={'text':SKILL})
    r=api.post('/api/skills/import/commit',json={'preview_token':p['preview_token'],'approved':True})
    assert r.status_code==200 and r.json()['notification_pending'] is True
    assert db.with_session(store.get_skill,'uploaded-demo') is not None


def test_app_auth_applies_to_new_routes(data_dir,monkeypatch):
    from agentdesk import config
    from agentdesk.app import create_app
    monkeypatch.setattr('agentdesk.app.bind_host',lambda:'0.0.0.0')
    # No lifespan: tests must not start agents/background services.
    c=TestClient(create_app(),base_url='http://127.0.0.1')
    for route in ('preview','commit'):
        r=c.post('/api/skills/import/'+route,json={})
        assert r.status_code in (401,403)
    c.close()


@pytest.mark.parametrize('kind', ['skill', 'tool'])
def test_authenticated_app_preview_commit_and_catalogue(data_dir, monkeypatch, kind):
    from agentdesk import config
    from agentdesk.app import create_app
    monkeypatch.setattr('agentdesk.app.bind_host', lambda: '0.0.0.0')
    config.update_settings({'api_token': 'synthetic-extension-test-token'})
    client = TestClient(create_app(), base_url='http://127.0.0.1')
    payload = {'text': SKILL if kind == 'skill' else TOOL,
               'filename': 'SKILL.md' if kind == 'skill' else 'TOOL.md'}
    try:
        endpoint = '/api/skills/import/'
        assert client.post(endpoint + 'preview', json=payload).status_code == 403
        client.headers['Authorization'] = 'Bearer invalid-fixture-token'
        assert client.post(endpoint + 'preview', json=payload).status_code == 403
        client.headers['Authorization'] = 'Bearer synthetic-extension-test-token'
        response = client.post(endpoint + 'preview', json=payload)
        assert response.status_code == 200, response.text
        preview = response.json()
        assert preview['can_import'] is True and preview['kind'] == kind
        body = {'preview_token': preview['preview_token'], 'approved': True}
        client.headers.pop('Authorization')
        assert client.post(endpoint + 'commit', json=body).status_code == 403
        client.headers['Authorization'] = 'Bearer synthetic-extension-test-token'
        response = client.post(endpoint + 'commit', json=body)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result['enabled'] is False and result['status'] == 'installed'
        endpoint = '/api/skills' if kind == 'skill' else '/api/tools/custom'
        catalogue = client.get(endpoint)
        assert catalogue.status_code == 200, catalogue.text
        records = catalogue.json()
        record = next(x for x in records if x['slug'] == result['record']['slug'])
        assert record['enabled'] is False and record['scope'] == 'assigned'
        if kind == 'tool':
            assert record['requires_approval'] is True
    finally:
        client.close()


@pytest.fixture()
def signed(data_dir):
    from agentdesk.runtime.extension_packages import _validator
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    validator=_validator()
    key=Ed25519PrivateKey.generate()
    trust=data_dir/'package-trust';trust.mkdir()
    (trust/'publisher.pem').write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo))
    meta={'id':'example.demo','version':'1.0.0','kind':'skill','slug':'uploaded-demo','publisher':'Fixture',
          'requires':{'python':'','node':'','os':[],'bins':[],'tools':[],'mcp':[]},
          'permissions':{'network':'none','fs':[],'env':[],'secrets':[],'approval':'always'}}
    def make(*,tamper=False,unsigned=False,requires=None,permissions=None):
        if permissions is not None: meta['permissions'].update(permissions)
        if requires is not None: meta['requires'].update(requires)
        manifest=validator._manifest_for(meta,{'SKILL.md':SKILL.encode()})
        raw=validator.canonical_json(manifest)
        entries=[('MANIFEST.json',raw),('SKILL.md',SKILL.encode()+(b'changed' if tamper else b''))]
        if not unsigned:entries.append(('MANIFEST.sig',validator.canonical_json(validator._signature_document(key,raw))))
        return archive(entries)
    return make


def test_real_signed_preview_verified_but_never_activated(data_dir,signed,monkeypatch):
    def no_execution(*a,**kw):raise AssertionError('import must not execute a process')
    monkeypatch.setattr('subprocess.run',no_execution)
    monkeypatch.setattr('subprocess.Popen',no_execution)
    before=set(data_dir.rglob('*'))
    p=imp.preview(raw=signed(),filename='demo.adpkg')
    assert p['signature_verified'] and not p['can_import']
    assert p['errors'][0]['code']=='unsupported_permissions'
    assert p.get('preview_token') is None
    assert not imp._PENDING
    assert db.with_session(store.get_skill,'uploaded-demo') is None
    assert before==set(data_dir.rglob('*'))


@pytest.mark.parametrize('missing', [None, 'scripts/adpkg.py', 'scripts/package_contract.py',
    'scripts/tool_lint.py', 'schemas/skill-package.schema.json',
    'schemas/tool-manifest.schema.json', 'schemas/package-preview.schema.json'])
def test_packaged_verifier_assets_and_missing_asset_denial(data_dir, signed, tmp_path, missing):
    """Exercise the actual desktop resource layout, independent of source assets."""
    import importlib.util
    import shutil
    from agentdesk.runtime import extension_packages

    raw = signed()
    root = Path(__file__).resolve().parents[2]
    resources = tmp_path / 'GrokPot.app/Contents/Resources'
    for entry in json.loads((root / 'package.json').read_text())['build']['extraResources']:
        if entry['to'].startswith(('scripts/', 'schemas/')):
            source = root / entry['from']
            destination = resources / entry['to']
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
    bridge = resources / 'backend/agentdesk/runtime/extension_packages.py'
    bridge.parent.mkdir(parents=True)
    shutil.copyfile(extension_packages.__file__, bridge)
    spec = importlib.util.spec_from_file_location('packaged_extension_verifier', bridge)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module._ASSETS == resources
    if missing:
        (resources / missing).unlink()
        with pytest.raises(ModuleNotFoundError):
            module.verify_bytes(raw, trust_paths=[data_dir / 'package-trust/publisher.pem'])
    else:
        verified = module.verify_bytes(raw, trust_paths=[data_dir / 'package-trust/publisher.pem'])
        preview = module.preview_result(verified)
        assert preview['permissions_enforced'] is False
        assert preview['runtime_activation'] == 'unsupported'


@pytest.mark.parametrize('variant',['tamper','unsigned','missing_trust','wrong_key'])
def test_real_signature_failures(data_dir,signed,variant):
    raw=signed(tamper=variant=='tamper',unsigned=variant=='unsigned')
    key=data_dir/'package-trust/publisher.pem'
    if variant=='missing_trust':key.unlink()
    if variant=='wrong_key':key.write_text('not a public key')
    error('invalid_signature_or_trust',imp.preview,raw=raw,filename='demo.adpkg')
    assert db.with_session(store.get_skill,'uploaded-demo') is None


@pytest.mark.parametrize('requires',[{'python':'>=99'},{'os':['windows']},{'node':'>=20'},{'bins':['node']},{'tools':['missing']},{'mcp':['missing']}])
def test_signed_runtime_requirements_no_probes(data_dir,signed,requires,monkeypatch):
    monkeypatch.setattr('subprocess.run',lambda *a,**k:pytest.fail('No version probes allowed'))
    error('incompatible_runtime',imp.preview,raw=signed(requires=requires),filename='demo.adpkg')


def test_missing_validator_assets_fails_closed(data_dir,monkeypatch):
    from agentdesk.runtime import extension_packages
    monkeypatch.setattr(extension_packages,'_VALIDATOR',None)
    monkeypatch.setattr(extension_packages,'_ASSETS',data_dir/'absent-app-assets')
    error('validator_unavailable',imp.preview,raw=archive([('SKILL.md',SKILL)]),filename='demo.adpkg')


def test_finalized_tools_preview_schema_and_lossless_permissions(data_dir, signed):
    import hashlib
    import jsonschema
    from referencing import Registry, Resource
    from agentdesk.runtime import extension_packages
    raw = signed()
    result = imp.preview(raw=raw, filename='demo.adpkg')
    preview = result['package_preview']
    schemas = extension_packages._ASSETS / 'schemas'
    documents = [json.loads((schemas / name).read_text()) for name in (
        'package-preview.schema.json', 'skill-package.schema.json', 'tool-manifest.schema.json')]
    registry = Registry().with_resources((doc['$id'], Resource.from_contents(doc)) for doc in documents)
    jsonschema.Draft202012Validator(documents[0], registry=registry).validate(preview)
    assert preview['manifest']['package'] == result['package']
    assert set(result['package']['permissions']) == {'network', 'fs', 'env', 'secrets', 'approval'}
    assert preview['package_sha256'] == hashlib.sha256(raw).hexdigest()
    assert preview['signer'] == result['signer']
    assert preview['signature_status'] == 'verified'
    assert preview['permissions_enforced'] is False
    assert preview['runtime_activation'] == 'unsupported'
    assert not imp._PENDING


@pytest.mark.parametrize('kind', ['skill', 'tool'])
@pytest.mark.parametrize('failure', ['write', 'rename', 'store', 'commit'])
def test_both_materializers_rollback_and_retry(data_dir, monkeypatch, kind, failure):
    text, filename, slug = (SKILL, 'SKILL.md', 'uploaded-demo') if kind == 'skill' else (TOOL, 'TOOL.md', 'uploaded-http')
    p = imp.preview(body={'text': text, 'filename': filename})
    def broken(*args, **kwargs):
        raise OSError('injected storage failure')
    with monkeypatch.context() as m:
        if failure == 'write': m.setattr(Path, 'write_bytes', broken)
        if failure == 'rename': m.setattr(imp.os, 'rename', broken)
        if failure == 'store': m.setattr(store, 'upsert_skill' if kind == 'skill' else 'upsert_custom_tool', broken)
        if failure == 'commit':
            from sqlalchemy.orm import Session
            m.setattr(Session, 'commit', broken)
        error('storage_failed', imp.commit, p['preview_token'], True)
    assert db.with_session(imp._getter(kind), slug) is None
    assert not (imp._root(kind) / slug).exists()
    assert not list(imp._root(kind).parent.glob('.extension-*'))
    assert imp.commit(p['preview_token'], True)['enabled'] is False


@pytest.mark.parametrize('kind', ['skill', 'tool'])
@pytest.mark.parametrize('variant', ['file_link', 'dir_link', 'marker_link', 'oversize', 'wrong_hash'])
def test_unsafe_recovery_quarantines_without_following_links(data_dir, kind, variant):
    text, filename, slug = (SKILL, 'SKILL.md', 'uploaded-demo') if kind == 'skill' else (TOOL, 'TOOL.md', 'uploaded-http')
    dest = imp._root(kind) / slug
    dest.mkdir(parents=True)
    (dest / filename).write_text(text)
    sentinel = data_dir / 'sentinel.txt'
    sentinel.write_text('keep')
    marker = dest / imp.MARKER
    marker.write_text(json.dumps({'kind':kind, 'slug':slug, 'sha256':imp._digest({filename:text.encode()})}))
    if variant == 'file_link': (dest / 'other.txt').symlink_to(sentinel)
    if variant == 'dir_link': (dest / 'linked').symlink_to(data_dir, target_is_directory=True)
    if variant == 'marker_link':
        marker.unlink()
        marker.symlink_to(data_dir / 'absent')
    if variant == 'oversize': (dest / 'large.txt').write_bytes(b'x' * (imp.MAX_BYTES + 1))
    if variant == 'wrong_hash': (dest / filename).write_text(text + 'changed')
    (skills.scan if kind == 'skill' else custom_tools.scan)()
    assert dest.exists()
    assert marker.exists() or marker.is_symlink()
    assert db.with_session(imp._getter(kind), slug) is None
    assert sentinel.read_text() == 'keep'


@pytest.mark.parametrize('kind', ['skill', 'tool'])
def test_postcommit_marker_failure_recovers_disabled_record(data_dir, monkeypatch, kind):
    text, filename, slug = (SKILL, 'SKILL.md', 'uploaded-demo') if kind == 'skill' else (TOOL, 'TOOL.md', 'uploaded-http')
    p = imp.preview(body={'text':text, 'filename':filename})
    original = Path.unlink
    def broken(path, *args, **kwargs):
        if path.name == imp.MARKER: raise OSError('cleanup failure')
        return original(path, *args, **kwargs)
    with monkeypatch.context() as m:
        m.setattr(Path, 'unlink', broken)
        result = imp.commit(p['preview_token'], True)
    marker = imp._root(kind) / slug / imp.MARKER
    assert marker.exists()
    imp.recover(kind)
    assert not marker.exists()
    assert db.with_session(imp._getter(kind), slug) == result['record']


def test_commit_cannot_override_preview_bytes_or_authority(api):
    p = imp.preview(body={'text':SKILL})
    for field in ('text', 'root', 'enabled', 'permissions', 'trust_paths'):
        r = api.post('/api/skills/import/commit', json={'preview_token':p['preview_token'], 'approved':True, field:'override'})
        assert r.status_code == 400
    result = imp.commit(p['preview_token'], True)
    assert result['record']['name'] == 'uploaded-demo'
    assert result['enabled'] is False


def test_changed_destination_invalidates_token(data_dir, monkeypatch):
    p = imp.preview(body={'text':SKILL})
    monkeypatch.setattr(imp, '_root', lambda kind: data_dir / 'different')
    error('preview_expired', imp.commit, p['preview_token'], True)
    assert not (data_dir / 'different').exists()


def test_concurrent_commit_consumes_token_once(data_dir):
    from concurrent.futures import ThreadPoolExecutor
    p = imp.preview(body={'text':SKILL})
    def commit():
        try: return imp.commit(p['preview_token'], True)['status']
        except imp.ImportError as exc: return exc.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _:commit(), range(2))) == ['installed', 'preview_expired']


@pytest.mark.parametrize('header,value', [('host','evil.example'), ('origin','https://evil.example')])
def test_app_host_origin_denies_both_import_routes(data_dir, header, value):
    from agentdesk.app import create_app
    with TestClient(create_app(), base_url='http://127.0.0.1') as c:
        for route in ('preview','commit'):
            assert c.post('/api/skills/import/'+route, json={}, headers={header:value}).status_code in (401,403)


@pytest.mark.parametrize('declarations', [
    {'network':['example.com', '*.example.org']}, {'fs':['workspace','ro:/tmp']},
    {'env':['PACKAGE_HOME']}, {'secrets':['example_api_key']},
    {'approval':'first'}, {'approval':'never'},
])
def test_signed_declarations_remain_lossless_and_unavailable(data_dir, signed, declarations):
    result = imp.preview(raw=signed(permissions=declarations), filename='demo.adpkg')
    for key, value in declarations.items():
        assert result['package_preview']['manifest']['package']['permissions'][key] == (sorted(value) if isinstance(value, list) else value)
    assert not result['can_import'] and not imp._PENDING
    assert result['errors'][0]['code'] == 'unsupported_permissions'
