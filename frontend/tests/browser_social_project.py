"""Exercise the real NewProjectDialog in Chromium with a disposable TestClient API.

Builds only a temporary component fixture, never frontend/dist. All browser and
provider requests are intercepted; no live accounts or application state touched.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'backend'))
from agentdesk import config, db, social_vault  # noqa: E402
from agentdesk.app import create_app  # noqa: E402
from agentdesk.runtime import social_providers  # noqa: E402

EVIDENCE = ROOT / 'evidence/2026-09-14-social-project/ui'
EVIDENCE.mkdir(parents=True, exist_ok=True)
provider_calls = []


def provider(request):
    provider_calls.append([request.method, request.url.path])
    if request.url.path == '/v2/userinfo':
        return httpx.Response(200, json={'sub': 'member1', 'name': 'Fixture Member'})
    if request.url.path == '/youtube/v3/channels':
        return httpx.Response(200, json={'items': [{'id': 'UC1', 'snippet': {'title': 'Fixture Channel'}}]})
    raise AssertionError(f'Unexpected provider call: {request.method} {request.url.path}')


with tempfile.TemporaryDirectory(prefix='social-project-ui-') as temp:
    tmp = Path(temp)
    data = tmp / 'data'
    data.mkdir()
    os.environ['AGENTDESK_DATA_DIR'] = str(data)
    os.environ['CLAUDE_CONFIG_DIR'] = str(data / 'claude')
    (data / 'settings.json').write_text(json.dumps({'default_model': 'mock:mock', 'workspace_root': str(data / 'workspaces'),
        'codex_binary': str(data / 'no-codex'), 'codex_auto_start': False, 'claude_binary': str(data / 'no-claude')}))
    config.set_data_dir(data)
    db.reset()
    social_providers.transport = httpx.MockTransport(provider)
    # Resolve React from the application, with source paths passed as JSON data.
    entry = '\n'.join([
        'import React from "react";', 'import {createRoot} from "react-dom/client";',
        'import {NewProjectDialog} from ' + json.dumps(str(ROOT / 'frontend/src/components/NewProjectDialog.tsx')) + ';',
        'createRoot(document.getElementById("root")).render(<NewProjectDialog onClose={()=>{}} onOpenSettings={()=>{}} onCreated={p=>{window.createdProject=p; document.getElementById("result").textContent=p.name;}} />);',
    ])
    build = "const esbuild=require('./frontend/node_modules/esbuild');const fs=require('fs');const opts=JSON.parse(fs.readFileSync(0,'utf8'));esbuild.buildSync(opts);"
    subprocess.run(['node', '-e', build], cwd=ROOT, input=json.dumps({'stdin': {'contents': entry, 'resolveDir': str(ROOT / 'frontend'), 'loader': 'tsx'},
        'bundle': True, 'jsx': 'automatic', 'outfile': str(tmp / 'fixture.js'), 'define': {'process.env.NODE_ENV': '"development"'}}), text=True, check=True)
    styles = '\n'.join((ROOT / 'frontend/src' / f).read_text() for f in ['styles.css', 'styles-f1.css', 'styles-f2.css', 'styles-f3.css', 'styles-f4.css', 'styles-f5.css', 'styles-f6.css'])
    errors, blocked, created_requests = [], [], []
    with TestClient(create_app(), base_url='http://127.0.0.1') as client:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            context = browser.new_context(viewport={'width': 1440, 'height': 1080}, service_workers='block')
            def route(intercept):
                request = intercept.request
                parsed = urlparse(request.url)
                if parsed.hostname != 'fixture.invalid':
                    blocked.append(request.url)
                    intercept.abort()
                elif parsed.path.startswith('/api/'):
                    if request.method == 'POST' and parsed.path == '/api/projects':
                        created_requests.append(json.loads(request.post_data))
                    response = client.request(request.method, parsed.path + ('?' + parsed.query if parsed.query else ''),
                        content=request.post_data, headers={'content-type': 'application/json'})
                    intercept.fulfill(status=response.status_code, body=response.content, content_type='application/json')
                elif parsed.path == '/fixture.js':
                    intercept.fulfill(path=str(tmp / 'fixture.js'), content_type='text/javascript')
                elif parsed.path == '/fixture.css':
                    intercept.fulfill(body=styles, content_type='text/css')
                else:
                    intercept.fulfill(body='<html><link rel="stylesheet" href="/fixture.css"><div id="root"></div><output id="result"></output><script src="/fixture.js"></script></html>', content_type='text/html')
            context.route('**/*', route)
            page = context.new_page()
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto('http://fixture.invalid')
            expect(page.get_by_role('button', name='Create project', exact=True)).to_be_enabled()
            expect(page.get_by_text('Set up GitHub', exact=True)).to_be_visible()
            page.get_by_role('button', name='Custom project', exact=False).click()
            page.locator('#np-name').fill('Custom social launch')
            page.locator('#np-goal').fill('Prepare an approved channel campaign')
            # Default engineer remains first/lead; user adds Writer by template.
            page.locator('.np-chips label').filter(has_text='Writer').first.locator('input').check()
            page.get_by_label('Name for writer').fill('Channel Writer')
            page.get_by_role('button', name='Connect or unlock accounts').click()
            page.locator('#social-password').fill('fixture-social-vault-password')
            page.get_by_role('button', name='Create vault', exact=True).click()
            for provider_id in ['linkedin', 'youtube']:
                page.locator('#social-provider').select_option(provider_id)
                page.locator('#social-access_token').fill('fixture-token')
                page.get_by_role('button', name='Connect account', exact=True).click()
                expect(page.get_by_text('Fixture Member' if provider_id == 'linkedin' else 'Fixture Channel', exact=False).first).to_be_visible()
            page.get_by_role('button', name='Done connecting — refresh accounts').click()
            expect(page.locator('#np-name')).to_have_value('Custom social launch')
            expect(page.locator('#np-goal')).to_have_value('Prepare an approved channel campaign')
            page.get_by_label('Channel Writer may use UC1', exact=True).check()
            page.get_by_label('Channel Writer may use member1', exact=True).check()
            page.screenshot(path=str(EVIDENCE / 'custom-selected.png'))
            # Narrow layout remains scrollable without horizontal overflow.
            page.set_viewport_size({'width': 700, 'height': 900})
            assert page.locator('.np-modal').evaluate('(el) => el.scrollWidth <= el.clientWidth + 2')
            page.screenshot(path=str(EVIDENCE / 'custom-narrow.png'))
            page.get_by_role('button', name='Create project', exact=True).click()
            expect(page.locator('#result')).to_have_text('Custom social launch', timeout=30000)
            created = page.evaluate('window.createdProject')
            assert len(created['agents']) == 2
            writer = next(a for a in created['agents'] if a['name'] == 'Channel Writer')
            assert all(a['agent_ids'] == [writer['id']] for a in social_vault.status()['accounts'])
            assert created_requests[0]['social_accounts'][0]['agent_keys'] == ['writer']
            assert provider_calls == [['GET', '/v2/userinfo'], ['GET', '/youtube/v3/channels']]
            assert not errors and not blocked, (errors, blocked)
            browser.close()
    (EVIDENCE / 'results.json').write_text(json.dumps({'checks': ['website controls preserved', 'Custom template selection and renaming',
        'connect/unlock in dialog preserves draft', 'LinkedIn and YouTube connections via mocked providers', '700px no horizontal overflow',
        'only selected new agent receives both accounts'], 'created_request': created_requests[0], 'provider_calls': provider_calls,
        'browser_errors': errors, 'external_requests': blocked}, indent=2))
    social_vault.lock()
    social_providers.transport = None
    db.reset()
    config.set_data_dir(None)
print('Social/project browser checks passed')
