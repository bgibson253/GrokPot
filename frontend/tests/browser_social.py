"""Built UI + real API for Settings → Connected Accounts, using disposable data.

Every browser request is intercepted: built assets come from frontend/dist, /api/*
goes to an in-process TestClient over a temporary data dir, provider HTTP is a scripted
httpx transport, and nothing reaches the network or the running app.
"""
import json
import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'backend'))
from agentdesk import config, db, social_vault, store  # noqa: E402
from agentdesk.app import create_app  # noqa: E402
from agentdesk.runtime import social_providers  # noqa: E402

DIST = ROOT / 'frontend/dist'
EVIDENCE = Path(sys.argv[1]).resolve()
EVIDENCE.mkdir(parents=True, exist_ok=True)
TOKEN = 'fixture-mastodon-token'
provider_calls = []


def fake_provider(request):
    provider_calls.append([request.method, request.url.path, request.headers.get('Authorization', '')])
    if request.url.path == '/api/v1/accounts/verify_credentials':
        return httpx.Response(200, json={'id': '1', 'acct': 'fixture', 'display_name': 'Fixture Person'})
    return httpx.Response(404, json={'error': 'unexpected'})


with tempfile.TemporaryDirectory(prefix='agentdesk-social-') as temp:
    data = Path(temp)
    os.environ['AGENTDESK_DATA_DIR'] = temp
    os.environ['CLAUDE_CONFIG_DIR'] = str(data / 'claude')
    (data / 'settings.json').write_text(json.dumps({
        'default_model': 'mock:mock', 'workspace_root': str(data / 'workspaces'),
        'codex_binary': str(data / 'no-codex'), 'codex_auto_start': False, 'claude_binary': str(data / 'no-claude')}))
    config.set_data_dir(data)
    db.reset()
    social_providers.transport = httpx.MockTransport(fake_provider)
    with TestClient(create_app(), base_url='http://127.0.0.1') as client:
        db.with_session(store.ensure_core_agents)
        project = db.with_session(store.create_project, 'Social project', 'Post things', 'active')
        poster = client.post(f"/api/projects/{project['id']}/agents", json={'name': 'Poster', 'role': 'Publish updates'}).json()
        errors, blocked, mutations, checks = [], [], [], []
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context(viewport={'width': 1440, 'height': 1000}, service_workers='block')
            ctx.add_init_script('localStorage.setItem("agentdesk.settingsTab", JSON.stringify("accounts"));')

            def route(req):
                parsed = urlparse(req.request.url)
                if parsed.hostname != 'fixture.invalid':
                    blocked.append(req.request.url); req.abort(); return
                if parsed.path.startswith('/api/'):
                    if req.request.method not in ('GET', 'HEAD'):
                        mutations.append([req.request.method, parsed.path])
                    response = client.request(req.request.method, parsed.path + ('?' + parsed.query if parsed.query else ''),
                                              content=req.request.post_data, headers={'content-type': req.request.headers.get('content-type', 'application/json')})
                    req.fulfill(status=response.status_code, body=response.content, content_type=response.headers.get('content-type', 'application/json'))
                else:
                    path = (DIST / (parsed.path.lstrip('/') or 'index.html')).resolve()
                    if path.is_relative_to(DIST) and path.is_file(): req.fulfill(path=str(path))
                    else: req.fulfill(status=404, body='Not found')
            ctx.route('**/*', route)
            ctx.route_web_socket('**/*', lambda ws: ws.send(json.dumps({'type': 'state_snapshot', 'state': client.get('/api/state').json()})))
            page = ctx.new_page()
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto('http://fixture.invalid')
            page.get_by_role('button', name='Settings').first.click()
            tab = page.get_by_role('tab', name='Connected Accounts')
            expect(tab).to_be_visible()
            tab.click()
            expect(tab).to_have_attribute('aria-selected', 'true')
            expect(page.get_by_text('Create vault password')).to_be_visible()
            page.screenshot(path=str(EVIDENCE / '1-locked.png'))
            # Create the vault.
            page.locator('#social-password').fill('fixture-vault-password-12')
            page.get_by_role('button', name='Create vault').click()
            expect(page.get_by_text('No accounts connected yet.')).to_be_visible()
            checks.append(['vault created via UI', not social_vault.status()['locked']])
            # Connect a Mastodon account with the Poster agent enabled.
            page.locator('#social-provider').select_option('mastodon')
            page.locator('#social-instance').fill('mastodon.example')
            page.locator('#social-access_token').fill(TOKEN)
            page.get_by_label('Poster', exact=True).check()
            page.screenshot(path=str(EVIDENCE / '2-add-form.png'))
            page.get_by_role('button', name='Connect account').click()
            row = page.locator('.social-account')
            expect(row).to_have_count(1)
            expect(row.get_by_text('@fixture')).to_be_visible()
            expect(page.get_by_role('status')).to_contain_text('Connected @fixture (Mastodon).')
            page.screenshot(path=str(EVIDENCE / '3-connected.png'))
            record = social_vault.status()['accounts'][0]
            checks.append(['account stored with Poster enabled', record['handle'] == 'fixture' and record['agent_ids'] == [poster['id']]])
            checks.append(['token encrypted on disk', TOKEN.encode() not in (data / 'social-accounts.enc').read_bytes()])
            checks.append(['provider verified with the entered token', provider_calls == [['GET', '/api/v1/accounts/verify_credentials', f'Bearer {TOKEN}']]])
            checks.append(['token never appears in the page', TOKEN not in page.content()])
            # Per-agent grant: disable Poster with the checkbox.
            grant = row.get_by_label('Poster may use @fixture')
            expect(grant).to_be_checked()
            grant.click()
            expect(grant).not_to_be_checked()
            expect(page.get_by_role('status')).to_contain_text('Poster: @fixture disabled.')
            checks.append(['grant removed in vault', social_vault.status()['accounts'][0]['agent_ids'] == []])
            grant.click()
            expect(page.get_by_role('status')).to_contain_text('Poster: @fixture enabled.')
            checks.append(['grant restored in vault', social_vault.status()['accounts'][0]['agent_ids'] == [poster['id']]])
            # Reload persists the unlocked vault and the account.
            page.reload()
            page.get_by_role('button', name='Settings').first.click()
            expect(page.locator('.social-account')).to_have_count(1)
            page.screenshot(path=str(EVIDENCE / '4-after-reload.png'))
            # Keyboard access: the Remove button is reachable and the confirm dialog cancels safely.
            page.locator('.social-account').get_by_role('button', name='Remove').focus()
            page.keyboard.press('Enter')
            expect(page.get_by_text('Remove connected account?')).to_be_visible()
            page.keyboard.press('Escape')
            checks.append(['escape cancels removal', social_vault.status()['accounts'] != []])
            page.locator('.social-account').get_by_role('button', name='Remove').click()
            page.get_by_role('button', name='Remove account').click()
            expect(page.get_by_text('No accounts connected yet.')).to_be_visible()
            checks.append(['account removed from vault', social_vault.status()['accounts'] == []])
            page.get_by_role('button', name='Lock vault').click()
            expect(page.locator('#social-password')).to_be_visible()
            checks.append(['vault locked from UI', social_vault.status()['locked']])
            page.screenshot(path=str(EVIDENCE / '5-locked-again.png'))
            browser.close()
        agents_after = client.get('/api/state').json()['agents']
        checks.append(['no agent configuration changed', sorted(a['name'] for a in agents_after) == sorted(['Concierge', 'Administrator', 'Poster'])])
        checks.append(['no page errors', errors == []])
        checks.append(['no external requests', blocked == []])
        (EVIDENCE / 'result.json').write_text(json.dumps({'checks': checks, 'mutations': mutations, 'blocked': blocked, 'errors': errors, 'provider_calls': provider_calls}, indent=2))
        failed = [c for c in checks if not c[1]]
        print(json.dumps({'checks': checks, 'mutations': mutations}, indent=2))
        sys.exit(1 if failed or errors else 0)
