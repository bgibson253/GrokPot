"""Isolated UI checks. Existing Playwright required; serves dist and mocks every API/WS."""
import argparse
import json
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from playwright.sync_api import sync_playwright, expect

parser = argparse.ArgumentParser()
parser.add_argument('--evidence', type=Path, required=True)
parser.add_argument('--published-contracts', action='store_true', help='Verify Backend-published interfaces and their empty/truncated responses')
args = parser.parse_args()
args.evidence.mkdir(parents=True, exist_ok=True)
DIST = Path(__file__).resolve().parents[1] / 'dist'

origin = 'http://fixture.invalid'
checks = []
blockers = []

def check(name):
    checks.append(name)
    print('PASS', name, flush=True)

def fixture(browser, legacy=False, selection=None, published=False, contract_case='normal'):
    context = browser.new_context(viewport={'width': 1440, 'height': 1000}, reduced_motion='reduce', service_workers='block')
    context.add_init_script('localStorage.setItem("agentdesk.selection", ' + json.dumps(json.dumps(selection or 'overview')) + ')')
    task = {'id': 10, 'agent_id': 4, 'project_id': 1, 'title': 'Recover provider', 'instructions': 'Complete instruction text for the run.', 'result': '[failed] provider quota exhausted', 'status': 'failed', 'created_at': '2026-09-12T00:00:00Z', 'finished_at': '2026-09-12T00:01:20Z'}
    agent = {'id': 4, 'project_id': 1, 'kind': 'worker', 'name': 'Fixture Frontend', 'role': 'Frontend coder', 'model': 'openai:fixture', 'status': 'red', 'status_detail': 'Idle', 'skills': [], 'effective_tools': [], 'effective_skills': []}
    if not legacy:
        agent['last_error'] = {'message': 'provider quota exhausted', 'task_id': 10, 'at': task['finished_at']}
    project = {'id': 1, 'name': 'Fixture Project', 'status': 'active', 'goal': 'Verify daily flows', 'agents': [agent], 'tasks': [task]}
    snap = {'concierge': None, 'administrator': None, 'projects': [project], 'agents': [agent], 'cron': [], 'pending_approvals': []}
    traces = [
        {'id': 1, 'kind': 'task_start', 'agent_id': 4, 'task_id': 10, 'content': 'Recover provider', 'created_at': '2026-09-12T00:00:00Z'},
        {'id': 2, 'kind': 'tool_call', 'agent_id': 4, 'task_id': 10, 'content': '{}', 'meta': {'tool': 'fixture_read', 'call_id': 'a'}, 'created_at': '2026-09-12T00:00:01Z'},
        {'id': 3, 'kind': 'tool_result', 'agent_id': 4, 'task_id': 10, 'content': 'Fixture result', 'meta': {'tool': 'fixture_read'}, 'created_at': '2026-09-12T00:00:03Z'},
        {'id': 4, 'kind': 'error', 'agent_id': 4, 'task_id': 10, 'content': 'provider quota exhausted', 'created_at': task['finished_at']},
    ]
    state = {'offline': False, 'search_error': False, 'messages_error': False, 'tasks_error': False, 'page_error': False, 'traces': traces, 'sockets': [], 'calls': [], 'blocked': [], 'task': task, 'snap': snap}
    def route(req):
        path = urlparse(req.request.url).path
        query = parse_qs(urlparse(req.request.url).query)
        state['calls'].append(path + ('?' + urlparse(req.request.url).query if query else ''))
        status, data = 200, None
        if state['offline']:
            status, data = 503, {'detail': 'Fixture offline'}
        elif path == '/api/state':
            data = snap
        elif path == '/api/models':
            data = {'providers': [], 'models': [], 'defaults': {}}
        elif path == '/api/messages':
            status, data = (500, {'detail': 'Fixture history failure'}) if state['messages_error'] else (200, [])
        elif path in ['/api/channels', '/api/approvals']:
            data = []
        elif path == '/api/agents/4/tasks':
            status, data = (500, {'detail': 'Fixture task failure'}) if state['tasks_error'] else (200, [task])
        elif path == '/api/tasks/10':
            data = task
        elif path == '/api/tasks/11':
            data = {**task, 'id': 11, 'status': 'queued', 'result': None, 'finished_at': None}
        elif path == '/api/tasks/10/retry':
            data = {**task, 'id': 11, 'status': 'queued', 'result': None, 'finished_at': None}
        elif path.endswith('/transcript'):
            if path.startswith('/api/tasks/') and (legacy or published):
                status, data = 404, {'detail': 'Unsupported'}
            elif query.get('before_id') and state['page_error']:
                status, data = 500, {'detail': 'Fixture older history failed'}
            elif path.startswith('/api/tasks/'):
                data = {'traces': state['traces'][:1] if query.get('before_id') else state['traces'][1:], 'has_more': not bool(query.get('before_id'))}
            elif legacy and path.startswith('/api/agents/') and query.get('limit') == ['200']:
                data = {'traces': state['traces'] if query.get('before_id') else [{**traces[0], 'id': i, 'task_id': 99} for i in range(100, 300)]}
            else:
                data = {'traces': state['traces']}
        elif path == '/api/tasks/10/checkpoints':
            data = {'before': {'id': 7}, 'after': {'id': 8}}
        elif path.startswith('/api/checkpoints/'):
            data = {'files': [{'path': 'frontend.tsx', 'status': 'M', 'additions': 1, 'deletions': 1}]}
            if not legacy:
                data.update({'patch': '-old\n+new', 'patch_truncated': False})
            if published:
                data['files'].append({'path': 'second.tsx', 'status': 'M', 'additions': 2, 'deletions': 0})
                if contract_case == 'truncated':
                    data['patch_truncated'] = True
                elif contract_case == 'empty':
                    data['patch'] = ''
                elif contract_case == 'unchanged':
                    data.update({'files': [], 'patch': ''})
        elif path.startswith('/api/usage/tasks/'):
            status, data = (404, {'detail': 'Unsupported'}) if legacy else (200, {'task_id': 10, 'rows': [], 'totals': {'input': 100, 'output': 20, 'cached_tokens': 0, 'cost_usd': 0.001, 'calls': 1}})
            if published and contract_case == 'empty':
                data['totals'] = {'input': 0, 'output': 0, 'cached_tokens': 0, 'cost_usd': None, 'calls': 0}
        elif path == '/api/search':
            status, data = (500, {'detail': 'Fixture search failure'}) if state['search_error'] else (200, {'results': [{'id': 4, 'type': 'trace', 'task_id': 10, 'agent_id': 4, 'title': 'Quota trace', 'content': 'provider quota exhausted'}]})
        else:
            status, data = 404, {'detail': 'Unsupported fixture endpoint'}
        req.fulfill(status=status, content_type='application/json', body=json.dumps(data))
    def socket(ws):
        state['sockets'].append(ws)
        if state['offline']:
            ws.close(code=1013, reason='Fixture outage')
        else:
            ws.send(json.dumps({'type': 'state_snapshot', 'state': snap}))
    # Catch all traffic before registering specific fixture routes. Nothing falls
    # through to a real server, including HTTP, HTTPS, WS, and WSS destinations.
    def block_request(req):
        state['blocked'].append(req.request.url)
        req.abort()
    context.route('**/*', block_request)
    context.route_web_socket('**/*', lambda ws: ws.close(code=1008, reason='Not a fixture socket'))
    def static(req):
        path = urlparse(req.request.url).path
        target = (DIST / (path.lstrip('/') or 'index.html')).resolve()
        if not target.is_relative_to(DIST) or not target.is_file():
            req.fulfill(status=404, body='Not found')
        else:
            req.fulfill(path=str(target))
    context.route(origin + '/**', static)
    context.route('**/api/**', route)
    context.route_web_socket('**/ws*', socket)
    page = context.new_page()
    state['errors'] = []
    page.on('pageerror', lambda e: state['errors'].append(str(e)))
    page.goto(origin)
    expect(page.get_by_text('Failed — provider quota exhausted', exact=True).first).to_be_visible()
    return context, page, state

try:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        if args.published_contracts:
            context, page, state = fixture(browser, published=True)
            page.get_by_role('button', name='Inspect run', exact=True).first.click()
            expect(page.locator('#run-trace-1')).to_be_visible()
            check('published last_error opens run and existing agent-transcript fallback loads history')
            expect(page.get_by_text('Loading run usage…', exact=True)).to_have_count(0)
            expect(page.get_by_text('Loading changes…', exact=True)).to_have_count(0)
            if page.get_by_text('Per-run usage is unavailable.', exact=True).count():
                blockers.append('Backend usage.totals (including cost_usd) is ignored; frontend expects usage.total and displays unavailable.')
            else:
                expect(page.locator('.run-section').last).to_contain_text('100 in · 20 out · $0.0010')
                check('published task usage totals and cost_usd are visible even with no returned rows')
            if page.get_by_text('View patch', exact=True).count() == 0:
                blockers.append('Backend response-level checkpoint patch is ignored; frontend expects files[].patch and displays unavailable.')
            else:
                expect(page.get_by_text('View patch', exact=True)).to_have_count(1)
                page.get_by_text('View patch', exact=True).click()
                expect(page.locator('.run-patch')).to_have_text('-old\n+new')
                expect(page.locator('.run-files li')).to_have_count(2)
                expect(page.get_by_text('Patch text is not available; file summary shown.', exact=True)).to_have_count(0)
                expect(page.get_by_text('Workspace changes since', exact=False)).to_contain_text('can include later work')
                check('published response-level patch is shown once alongside multiple file summaries and comparison label')
            page.locator('.run-section').last.scroll_into_view_if_needed()
            page.screenshot(path=str(args.evidence / 'published-contracts.png'), full_page=True)
            assert not state['errors'], state['errors']
            assert not state['blocked'], state['blocked']
            check('published contract fixture has no uncaught errors or unhandled HTTP requests')
            for blocker in blockers:
                print('BLOCKER', blocker, flush=True)
            context.close()
            for contract_case in ['truncated', 'empty', 'unchanged']:
                context, page, state = fixture(browser, published=True, contract_case=contract_case)
                page.get_by_role('button', name='Inspect run', exact=True).first.click()
                expect(page.locator('#run-trace-1')).to_be_visible()
                if contract_case == 'truncated':
                    expect(page.get_by_text('Patch truncated. Only part of the workspace changes is shown.', exact=True)).to_be_visible()
                    page.get_by_text('View patch', exact=True).click()
                    expect(page.locator('.run-patch')).to_have_text('-old\n+new')
                    check('truncated response-level patch remains viewable with a visible warning')
                    page.locator('.run-section').last.scroll_into_view_if_needed()
                    page.screenshot(path=str(args.evidence / 'published-truncated.png'), full_page=True)
                elif contract_case == 'empty':
                    expect(page.get_by_text('Patch text is not available; file summary shown.', exact=True)).to_be_visible()
                    expect(page.get_by_text('View patch', exact=True)).to_have_count(0)
                    expect(page.locator('.run-section').last).to_contain_text('0 in · 0 out')
                    expect(page.get_by_text('Per-run usage is unavailable.', exact=True)).to_have_count(0)
                    check('empty patch retains file summaries and zero usage with unknown cost is shown as recorded')
                else:
                    expect(page.get_by_text('No workspace changes since this checkpoint.', exact=True)).to_be_visible()
                    expect(page.get_by_text('View patch', exact=True)).to_have_count(0)
                    check('empty patch without changed files shows no workspace changes')
                assert not state['errors'], state['errors']
                assert not state['blocked'], state['blocked']
                context.close()
            browser.close()
            raise SystemExit(1 if blockers else 0)
        context, page, state = fixture(browser, selection={'type': 'project', 'id': 1})
        expect(page.locator('.connection-banner')).to_have_count(0)
        check('persistent failure cause survives Idle snapshot')
        page.reload()
        expect(page.get_by_text('Failed — provider quota exhausted', exact=True).first).to_be_visible()
        check('failure survives reload')
        tab = page.get_by_role('tab', name='Chats', exact=True)
        tab.focus(); page.keyboard.press('ArrowRight')
        expect(page.get_by_role('tab', name='Agents', exact=True)).to_be_focused()
        expect(page.get_by_role('tab', name='Agents', exact=True)).to_have_attribute('aria-selected', 'true')
        check('arrow keys move focus and activate project tabs')
        page.get_by_role('tab', name='Tasks', exact=True).click()
        page.get_by_role('button', name='Recover provider', exact=True).click()
        expect(page.get_by_role('heading', name='Run #10', exact=True)).to_be_focused()
        expect(page.get_by_text('Complete instruction text for the run.', exact=True)).to_be_visible()
        expect(page.get_by_text('[failed] provider quota exhausted', exact=True)).to_be_visible()
        check('task link opens full instructions/result and focuses run heading')
        expect(page.locator('.run-timeline')).to_contain_text('2s · paired by order')
        check('legacy result without call ID pairs with identified call')
        state['page_error'] = True
        page.get_by_role('button', name='Load older history', exact=True).click()
        expect(page.get_by_role('alert').filter(has_text='Fixture older history failed')).to_be_visible()
        state['page_error'] = False
        page.get_by_role('alert').filter(has_text='Fixture older history failed').get_by_role('button', name='Retry', exact=True).click()
        expect(page.locator('.run-facts')).to_contain_text('1m 20s')
        expect(page.get_by_role('button', name='Load older history', exact=True)).to_have_count(0)
        check('older-page errors retry the same cursor and recover run timing')
        page.get_by_text('View patch', exact=True).click()
        expect(page.locator('.run-patch')).to_have_text('-old\n+new')
        expect(page.get_by_text('Workspace changes since', exact=False)).to_contain_text('can include later work')
        check('checkpoint patch is rendered with honest current-workspace comparison label')
        page.get_by_role('heading', name='Recover provider', exact=True).scroll_into_view_if_needed()
        page.screenshot(path=str(args.evidence / 'run-wide.png'), full_page=True)
        page.locator('.run-section').last.scroll_into_view_if_needed()
        page.screenshot(path=str(args.evidence / 'run-wide-bottom.png'), full_page=True)
        page.set_viewport_size({'width': 390, 'height': 844})
        page.screenshot(path=str(args.evidence / 'run-narrow.png'), full_page=True)
        assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), 'Narrow viewport overflows'
        check('390px Run Inspector fits viewport')
        page.set_viewport_size({'width': 1440, 'height': 1000})
        page.get_by_role('button', name='Retry task', exact=True).click()
        expect(page.get_by_role('heading', name='Run #11', exact=True)).to_be_visible()
        check('Retry creates and navigates to returned task')
        page.get_by_role('button', name='← Back', exact=True).click()
        expect(page.get_by_role('button', name='Recover provider', exact=True)).to_be_focused()
        check('Back restores Tasks selection and trigger focus')
        state['tasks_error'] = True
        page.get_by_role('tab', name='Agents', exact=True).click()
        page.get_by_role('tab', name='Tasks', exact=True).click()
        expect(page.get_by_role('alert').filter(has_text='Fixture task failure')).to_be_visible()
        assert page.get_by_text('No tasks for this project yet.', exact=True).count() == 0
        state['tasks_error'] = False
        page.get_by_role('alert').filter(has_text='Fixture task failure').get_by_role('button', name='Retry', exact=True).click()
        expect(page.get_by_role('alert').filter(has_text='Fixture task failure')).to_have_count(0)
        check('failed task requests show Retry and keep snapshot tasks')
        state['messages_error'] = True
        page.get_by_role('tab', name='Activity', exact=True).click()
        expect(page.get_by_role('alert').filter(has_text='Could not load activity')).to_be_visible()
        assert page.get_by_text('No activity recorded for this project.', exact=True).count() == 0
        state['messages_error'] = False
        page.get_by_role('alert').filter(has_text='Could not load activity').get_by_role('button', name='Retry', exact=True).click()
        expect(page.get_by_text('No activity recorded for this project.', exact=True)).to_be_visible()
        check('Activity distinguishes failed request from successful empty response')
        page.get_by_role('tab', name='Chats', exact=True).click()
        state['offline'] = True
        state['sockets'][-1].close(code=1013, reason='Fixture outage')
        expect(page.locator('.connection-banner')).to_contain_text('disconnected')
        state['traces'].append({'id': 5, 'kind': 'assistant', 'agent_id': 4, 'task_id': 10, 'content': 'Recovered missed transcript', 'created_at': '2026-09-12T00:02:00Z'})
        state['offline'] = False
        page.get_by_role('button', name='Retry connection / refresh', exact=True).click()
        expect(page.locator('.connection-banner')).to_have_count(0)
        expect(page.get_by_text('Recovered missed transcript', exact=True).first).to_be_visible()
        check('disconnected shell banner and closed/connecting/open transcript resync')
        state['search_error'] = True
        page.keyboard.press('Meta+k')
        search = page.get_by_role('combobox', name='Search or run a command')
        search.fill('quota')
        expect(page.get_by_role('alert').filter(has_text='Fixture search failure')).to_be_visible()
        search.press('Tab')
        expect(page.get_by_role('dialog', name='Command palette').get_by_role('button', name='Retry', exact=True)).to_be_focused()
        state['search_error'] = False
        page.keyboard.press('Enter')
        expect(page.get_by_role('option').filter(has_text='Quota trace')).to_be_visible()
        search.focus(); search.press('Enter')
        expect(page.get_by_role('heading', name='Run #10', exact=True)).to_be_visible()
        expect(page.locator('#run-trace-4')).to_be_focused()
        check('search Retry is keyboard reachable and result focuses matching run trace')
        assert not state['errors'], state['errors']
        assert not state['blocked'], state['blocked']
        check('candidate-interface fixture has no uncaught browser errors or unhandled HTTP requests')
        context.close()
        context, page, state = fixture(browser, legacy=True)
        page.get_by_role('button', name='Inspect run', exact=True).first.click()
        expect(page.get_by_text('No rows for this run in the loaded history. Load older history to continue.', exact=True)).to_be_visible()
        page.get_by_role('button', name='Load older history', exact=True).click()
        expect(page.locator('#run-trace-1')).to_be_visible()
        expect(page.get_by_text('Per-run usage is unavailable.', exact=True)).to_be_visible()
        expect(page.get_by_text('Patch text is not available; file summary shown.', exact=True)).to_be_visible()
        check('legacy backend filters agent transcript pages and degrades missing usage/patch')
        assert not state['errors'], state['errors']
        assert not state['blocked'], state['blocked']
        check('legacy fixture has no uncaught browser errors or unhandled HTTP requests')
        page.get_by_role('heading', name='Recover provider', exact=True).scroll_into_view_if_needed()
        page.screenshot(path=str(args.evidence / 'run-legacy.png'), full_page=True)
        page.locator('.run-section').last.scroll_into_view_if_needed()
        page.screenshot(path=str(args.evidence / 'run-legacy-bottom.png'), full_page=True)
        context.close()
        browser.close()
finally:
    (args.evidence / 'browser-results.json').write_text(json.dumps({'passed': len(checks), 'checks': checks, 'blockers': blockers}, indent=2) + '\n')
