"""Built UI + real API, using disposable data and blocked browser networking."""
import json
import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'backend'))
from agentdesk import config, db, store
from agentdesk.app import create_app

DIST = ROOT / 'frontend/dist'
EVIDENCE = Path(sys.argv[1]).resolve()
EVIDENCE.mkdir(parents=True, exist_ok=True)

with tempfile.TemporaryDirectory(prefix='agentdesk-leads-') as temp:
    data = Path(temp)
    os.environ['AGENTDESK_DATA_DIR'] = temp
    os.environ['CLAUDE_CONFIG_DIR'] = str(data / 'claude')
    (data / 'settings.json').write_text(json.dumps({
        'default_model': 'mock:mock', 'workspace_root': str(data / 'workspaces'),
        'codex_binary': str(data / 'no-codex'), 'codex_auto_start': False,
        'claude_binary': str(data / 'no-claude')}))
    config.set_data_dir(data)
    db.reset()
    with TestClient(create_app(), base_url='http://127.0.0.1') as client:
        project = db.with_session(store.create_project, 'Lean project', 'Build it', 'active')
        pid = project['id']
        coder = client.post(f'/api/projects/{pid}/agents', json={'name': 'Builder', 'role': 'Implement and verify'}).json()
        writer = client.post(f'/api/projects/{pid}/agents', json={'name': 'Writer', 'role': 'Write docs'}).json()
        assert coder['kind'] == 'lead' and writer['kind'] == 'worker'
        errors, blocked, mutations, checks = [], [], [], []
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context(viewport={'width': 1440, 'height': 940}, service_workers='block')
            ctx.add_init_script('localStorage.setItem("agentdesk.tree.collapsed", ' + json.dumps(json.dumps({f"project:{pid}": False})) + ');')
            def route(req):
                parsed = urlparse(req.request.url)
                if parsed.hostname != 'fixture.invalid':
                    blocked.append(req.request.url); req.abort(); return
                if parsed.path.startswith('/api/'):
                    if req.request.method not in ('GET', 'HEAD'):
                        mutations.append([req.request.method, parsed.path])
                    response = client.request(req.request.method, parsed.path + ('?' + parsed.query if parsed.query else ''), content=req.request.post_data)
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
            first = page.locator(f'.tree [data-agent-id="{coder["id"]}"]')
            second = page.locator(f'.tree [data-agent-id="{writer["id"]}"]')
            expect(first).to_contain_text('lead')
            second.get_by_role('button').first.click(button='right')
            option = page.get_by_role('menuitem', name='Make project lead', exact=False)
            expect(option).to_be_visible()
            page.screenshot(path=str(EVIDENCE / 'choose-lead.png'))
            option.click()
            expect(second).to_contain_text('lead')
            expect(first).not_to_contain_text('lead')
            assert mutations == [['PUT', f'/api/projects/{pid}/lead/{writer["id"]}']], mutations
            assert len(db.with_session(store.list_agents, pid)) == 2
            assert db.with_session(store.get_agent, writer['id'])['role'] == 'Write docs'
            checks.append('Right-click transfers lead with one API call, preserving roles and roster')
            page.reload()
            expect(second).to_contain_text('lead')
            checks.append('Lead choice survives reload')
            first.get_by_role('button').first.focus()
            page.keyboard.press('Shift+F10')
            expect(page.get_by_role('menuitem', name='Make project lead', exact=False)).to_be_visible()
            page.keyboard.press('Escape')
            checks.append('Keyboard context menu offers lead selection')
            page.screenshot(path=str(EVIDENCE / 'writer-leads.png'))
            assert not errors, errors
            assert not blocked, blocked
            checks.append('No page errors or external browser requests')
            browser.close()
        (EVIDENCE / 'browser-results.json').write_text(json.dumps({'checks': checks, 'mutations': mutations, 'errors': errors, 'blocked': blocked}, indent=2))
        print(json.dumps({'passed': len(checks), 'checks': checks}))
    db.reset()
    config.set_data_dir(None)
