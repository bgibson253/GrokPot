"""Offline operator UI acceptance. All network traffic is intercepted; no live API."""
import argparse
import copy
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from playwright.sync_api import sync_playwright, expect

parser = argparse.ArgumentParser()
parser.add_argument('--evidence', type=Path, required=True)
DIST = Path(__file__).resolve().parents[1] / 'dist'
checks, metrics = [], {}
now = datetime.now(timezone.utc)
stamp = now.isoformat()


def passed(name):
    checks.append(name)
    print('PASS', name, flush=True)


def fixture(browser, selection='overview', count=8, init_script=None):
    context = browser.new_context(viewport={'width': 1600, 'height': 1000}, reduced_motion='reduce', service_workers='block')
    context.add_init_script('localStorage.setItem("agentdesk.selection", ' + json.dumps(json.dumps(selection)) + ');localStorage.setItem("agentdesk.collapsed", "{}");')
    if init_script:
        context.add_init_script(init_script)
    base = {'kind': 'worker', 'model': 'openai:fixture', 'status': 'green', 'status_detail': 'Working', 'skills': [], 'effective_tools': [], 'effective_skills': [], 'last_error': None}
    agents = [{**base, 'id': i, 'project_id': 1, 'name': name, 'role': 'Fixture agent', 'waiting_on_agent_id': i + 1 if i < 6 else None, 'status': 'yellow' if i < 6 else 'green'} for i, name in [(4, 'Alpha'), (5, 'Bravo'), (6, 'Charlie')]]
    builtins = [{**base, 'id': i, 'kind': kind, 'name': name, 'project_id': None, 'status': 'red', 'status_detail': 'Idle'} for i, kind, name in [(1, 'concierge', 'Concierge'), (2, 'administrator', 'Administrator')]]
    task = {'id': 10, 'agent_id': 4, 'project_id': 1, 'title': 'Operator run', 'instructions': 'Full run instructions', 'result': None, 'status': 'running', 'created_at': stamp}
    project = {'id': 1, 'name': 'Operator Project', 'status': 'active', 'goal': 'Fixture only', 'agents': agents, 'tasks': [task]}
    approvals = [{'id': i, 'agent_id': 6, 'project_id': 1, 'task_id': 10, 'status': 'pending', 'tool': 'write_file', 'reason': f'Review change {i}', 'arguments': {'path': f'file-{i}.txt'}, 'created_at': (now - timedelta(minutes=20-i)).isoformat()} for i in [12, 13, 14]]
    snap = {'concierge': builtins[0], 'administrator': builtins[1], 'projects': [project], 'agents': agents + builtins, 'cron': [], 'pending_approvals': approvals}
    traces = [{'id': i, 'kind': 'assistant', 'agent_id': 4, 'project_id': 1, 'task_id': 10, 'content': f'History row {i}', 'created_at': (now - timedelta(seconds=count-i)).isoformat()} for i in range(1, count+1)]
    state = {'snap': snap, 'task': task, 'traces': traces, 'approvals': approvals, 'sockets': [], 'calls': [], 'blocked': [], 'errors': [], 'failed': False}

    def route(req):
        path, query = urlparse(req.request.url).path, parse_qs(urlparse(req.request.url).query)
        state['calls'].append({'path': path, 'query': query, 'method': req.request.method})
        status, data = 200, None
        if path == '/api/state': data = snap
        elif path == '/api/models': data = {'providers': [], 'models': [], 'defaults': {}}
        elif path == '/api/messages': data = []
        elif path == '/api/channels': data = []
        elif path == '/api/approvals': data = state['approvals']
        elif path.startswith('/api/approvals/'):
            ident = int(path.split('/')[3]); state['approvals'] = [a for a in state['approvals'] if a['id'] != ident]
            snap['pending_approvals'] = state['approvals']
            data = {'ok': True}
            for ws in state['sockets']: ws.send(json.dumps({'type': 'approval', 'approval': {**approvals[0], 'id': ident, 'status': 'denied' if path.endswith('deny') else 'approved'}}))
        elif path.startswith('/api/agents/') and path.endswith('/tasks'): data = project['tasks']
        elif path.startswith('/api/tasks/') and path.endswith('/checkpoints'): data = {'before': {'id': 7}, 'after': {'id': 8}}
        elif path.startswith('/api/tasks/') and path.endswith('/retry'): data = {**task, 'id': 11, 'status': 'queued'}
        elif path.startswith('/api/tasks/') and path.endswith('/transcript'): status, data = 404, {'detail': 'Use published agent transcript'}
        elif path.endswith('/transcript'):
            rows = state['traces']
            if path.startswith('/api/agents/'):
                agent_id = int(path.split('/')[3]); rows = [t for t in rows if t['agent_id'] == agent_id]
            if 'task_id' in query: rows = [t for t in rows if t['task_id'] == int(query['task_id'][0])]
            if 'before_id' in query: rows = [t for t in rows if t['id'] < int(query['before_id'][0])]
            limit = int(query.get('limit', [500])[0])
            data = {'traces': rows[-limit:], 'has_more': len(rows) > limit}
        elif path.startswith('/api/tasks/'): data = {**task, 'id': int(path.split('/')[3])}
        elif path.startswith('/api/checkpoints/'):
            data = {'files': [{'path': 'example.tsx', 'status': 'M', 'additions': 1, 'deletions': 1}], 'patch': '--- a/example.tsx\n+++ b/example.tsx\n@@ -1 +1 @@\n-old\n+new', 'patch_truncated': False}
        elif path.startswith('/api/usage/tasks/'): data = {'task_id': 10, 'rows': [], 'totals': {'input': 100, 'output': 20, 'calls': 1, 'cached_tokens': 0, 'cost_usd': 0.01}}
        elif path == '/api/search': data = {'results': [{'id': 100, 'type': 'trace', 'task_id': 10, 'agent_id': 4, 'project_id': 1, 'title': 'Old exact match', 'snippet': 'older needle', 'created_at': stamp}]}
        else: status, data = 404, {'detail': 'Optional endpoint unavailable in fixture'}
        req.fulfill(status=status, content_type='application/json', body=json.dumps(data))

    def socket(ws):
        state['sockets'].append(ws)
        ws.send(json.dumps({'type': 'state_snapshot', 'state': snap}))

    def block(req): state['blocked'].append(req.request.url); req.abort()
    def static(req):
        target = (DIST / (urlparse(req.request.url).path.lstrip('/') or 'index.html')).resolve()
        if target.is_relative_to(DIST) and target.is_file(): req.fulfill(path=str(target))
        else: req.fulfill(status=404, body='Not found')
    context.route('**/*', block)
    context.route_web_socket('**/*', lambda ws: ws.close(code=1008, reason='Not fixture'))
    context.route('http://fixture.invalid/**', static)
    context.route('**/api/**', route)
    context.route_web_socket('**/ws*', socket)
    page = context.new_page()
    page.on('pageerror', lambda error: state['errors'].append(str(error)))
    page.goto('http://fixture.invalid')
    expect(page.get_by_role('button', name='Needs you', exact=False)).to_be_visible()
    return context, page, state


def emit(state, event):
    state['sockets'][-1].send(json.dumps(event))


def clean(state):
    assert not state['errors'], state['errors']
    assert not state['blocked'], state['blocked']


if __name__ == '__main__':
    args = parser.parse_args()
    args.evidence.mkdir(parents=True, exist_ok=True)
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context, page, state = fixture(browser)
            page.get_by_role('button', name='Map', exact=True).click()
            expect(page.locator('.map-node')).to_have_count(7)
            expect(page.locator('.map-edge-wait')).to_have_count(2)
            rail = page.get_by_role('region', name='What is blocked and why')
            expect(rail.get_by_text('Alpha blocked by Charlie (via Bravo)', exact=True)).to_be_visible()
            assert all(count == 1 for count in rail.locator('li').evaluate_all('(rows) => rows.map(row => row.querySelectorAll("button").length)'))
            positions = page.locator('.map-node').evaluate_all('(rows) => rows.map(row => row.getAttribute("transform"))')
            emit(state, {'type': 'usage', 'agent_id': 4, 'project_id': 1, 'input_tokens': 33, 'output_tokens': 4, 'cost_usd': 0.01})
            expect(page.locator('.map-node').filter(has_text='Alpha')).to_contain_text('37 tokens')
            assert positions == page.locator('.map-node').evaluate_all('(rows) => rows.map(row => row.getAttribute("transform"))')
            passed('Live Map renders hierarchy and wait chain; usage updates preserve layout; every rail row has one action')
            page.screenshot(path=str(args.evidence/'map-wide.png'), full_page=True)
            page.locator('.map-scroll').evaluate('(el) => { el.scrollLeft = el.scrollWidth; el.scrollTop = el.scrollHeight; }')
            page.set_viewport_size({'width': 390, 'height': 844})
            # ResizeObserver must finish the compact layout before capturing it.
            # Document overflow alone cannot prove SVG nodes remain visible.
            page.wait_for_function('''() => {
                const graph = document.querySelector('.map-scroll');
                const node = document.querySelector('.map-node rect');
                if (!graph || !node) return false;
                const view = graph.getBoundingClientRect(), box = node.getBoundingClientRect();
                return box.width >= 231 && box.left >= view.left && box.right <= view.right
                    && graph.scrollTop === 0 && graph.scrollLeft === 0;
            }''')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), 'Map overflows narrow viewport'
            page.screenshot(path=str(args.evidence/'map-narrow.png'), full_page=True)
            metrics['map_viewports'] = []
            for width in [390, 320, 768, 1600]:
                page.set_viewport_size({'width': width, 'height': 844 if width < 768 else 1000})
                # Wait for compact/wide positioning, not an arbitrary screenshot delay.
                page.wait_for_function('''() => {
                    const el = document.querySelector('.map-scroll');
                    const paths = [...el.querySelectorAll('.map-edge')];
                    return paths.every(path => path.getAttribute('d').includes(el.clientWidth < 520 ? ' H' : ' C'))
                        && [...el.querySelectorAll('.map-node rect')].every(rect => Math.abs(rect.getBoundingClientRect().width - 232) < 1);
                }''')
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), f'Map overflows {width}px viewport'
                for index in range(page.locator('.map-node').count()):
                    node = page.locator('.map-node').nth(index)
                    node.evaluate('(el) => el.scrollIntoView({block: "nearest", inline: "nearest"})')
                    assert node.evaluate('''el => {
                        const graph = el.closest('.map-scroll'), view = graph.getBoundingClientRect();
                        const box = el.querySelector('rect').getBoundingClientRect();
                        return Math.abs(box.width - 232) < 1 && Math.abs(box.height - 96) < 1
                            && box.left >= view.left && box.right <= view.left + graph.clientWidth + 1
                            && box.top >= view.top && box.bottom <= view.top + graph.clientHeight + 1
                            && [...el.querySelectorAll('text')].every(text => {
                                const label = text.getBoundingClientRect();
                                return label.left >= box.left && label.right <= box.right && label.bottom <= box.bottom;
                            });
                    }'''), f'Node {index} is clipped or unreadable at {width}px: ' + node.evaluate('''el => JSON.stringify({
                        view: el.closest('.map-scroll').getBoundingClientRect(),
                        client: [el.closest('.map-scroll').clientWidth, el.closest('.map-scroll').clientHeight],
                        box: el.querySelector('rect').getBoundingClientRect(),
                        svg: [el.ownerSVGElement.getAttribute('width'), el.ownerSVGElement.getAttribute('height'), el.ownerSVGElement.getAttribute('viewBox'), el.ownerSVGElement.getBoundingClientRect()],
                        text: [...el.querySelectorAll('text')].map(text => text.getBoundingClientRect())
                    })''')
                metrics['map_viewports'].append({'width': width, 'reachable_nodes': 7, 'node_width_px': 232})
                page.locator('.map-scroll').evaluate('(el) => { el.scrollLeft = 0; el.scrollTop = 0; }')
                page.screenshot(path=str(args.evidence/f'map-{width}.png'), full_page=True)
            page.get_by_role('combobox', name='Map zoom').select_option('1.25')
            page.wait_for_function('Math.abs(document.querySelector(".map-node rect").getBoundingClientRect().width - 290) < 1')
            page.get_by_role('combobox', name='Map zoom').select_option('1')
            passed('Live Map preserves readable node size, reaches all seven nodes at 320/390/768/1600px, resets stale resize offsets and applies 125% zoom')
            page.set_viewport_size({'width': 1600, 'height': 1000})
            page.keyboard.press('i')
            inbox = page.get_by_role('region', name='Needs you items')
            expect(inbox).to_be_focused()
            page.keyboard.press('j'); page.keyboard.press('j'); page.keyboard.press('a')
            expect(inbox.locator('.appr')).to_have_count(2)
            assert sum(c['path'] == '/api/approvals/14/approve' for c in state['calls']) == 1
            page.keyboard.press('k'); page.keyboard.press('d')
            expect(inbox.locator('.appr')).to_have_count(1)
            passed('Needs you i/j/j/a approves third item once and d denies through existing approval controls')
            page.screenshot(path=str(args.evidence/'needs-you.png'), full_page=True)
            page.keyboard.press('Escape')
            expect(page.locator('#needs-you-toggle')).to_be_focused()
            page.keyboard.press('?')
            expect(page.get_by_role('dialog', name='Keyboard shortcuts')).to_be_visible()
            expect(page.get_by_role('dialog', name='Keyboard shortcuts').locator('dt')).to_have_count(20)
            page.keyboard.press('Escape')
            page.keyboard.press('g'); page.keyboard.press('t')
            expect(page.get_by_role('tab', name='Tasks', exact=True)).to_have_attribute('aria-selected', 'true')
            page.get_by_role('combobox', name='Task status').select_option('failed')
            expect(page.get_by_text('No tasks match this status.', exact=True)).to_be_visible()
            page.get_by_role('combobox', name='Task status').select_option('all')
            page.get_by_text('Instructions', exact=True).click()
            expect(page.get_by_text('Full run instructions', exact=True)).to_be_visible()
            passed('Discoverable keymap, go-to-tasks chord and readable filtered task history work')
            clean(state); context.close()
    
            context, page, state = fixture(browser, {'type': 'agent', 'id': 4})
            expect(page.locator('.console-list')).to_be_visible()
            emit(state, {'type': 'trace_delta', 'agent_id': 4, 'task_id': 10, 'kind': 'assistant', 'seq': 100, 'text': 'Progressive '})
            expect(page.locator('.streaming-row')).to_contain_text('Progressive ')
            emit(state, {'type': 'trace_delta', 'agent_id': 4, 'task_id': 10, 'kind': 'assistant', 'seq': 101, 'text': 'answer'})
            emit(state, {'type': 'trace_delta', 'agent_id': 4, 'task_id': 10, 'kind': 'assistant', 'seq': 101, 'text': ' duplicate'})
            expect(page.locator('.streaming-row .tr-body')).to_contain_text('Progressive answer')
            expect(page.locator('.streaming-row .tr-body')).not_to_contain_text('duplicate')
            emit(state, {'type': 'trace', 'trace': {'id': 50, 'agent_id': 4, 'task_id': 10, 'kind': 'assistant', 'content': 'Progressive answer', 'created_at': stamp}})
            expect(page.locator('.streaming-row')).to_have_count(0)
            expect(page.get_by_text('Progressive answer', exact=True)).to_have_count(1)
            emit(state, {'type': 'trace_delta', 'agent_id': 4, 'task_id': 10, 'kind': 'assistant', 'seq': 103, 'text': 'Cancelled text'})
            expect(page.locator('.streaming-row')).to_be_visible()
            emit(state, {'type': 'task', 'task': {**state['task'], 'status': 'cancelled'}})
            expect(page.locator('.streaming-row')).to_have_count(0)
            editor = page.locator('.chat-input textarea').first
            editor.focus(); editor.fill('i g t ? /')
            expect(page.locator('#needs-you-pane')).to_have_count(0)
            expect(page.get_by_role('dialog')).to_have_count(0)
            passed('Deltas deduplicate, persisted trace replaces live row, terminal task clears text, editing ignores hotkeys')
            clean(state); context.close()
    
            context, page, state = fixture(browser, {'type': 'agent', 'id': 4}, count=5000)
            expect(page.locator('[data-trace-id="5000"]')).to_be_visible()
            assert page.locator('.virtual-content [data-row-key]').count() < 100
            page.keyboard.press('Meta+k')
            search = page.get_by_role('combobox', name='Search or run a command')
            search.fill('older needle')
            expect(page.get_by_role('option').filter(has_text='Old exact match')).to_be_visible()
            search.press('Enter')
            expect(page.get_by_role('heading', name='Run #10', exact=True)).to_be_visible()
            # The auto-pagination budget is bounded; the user can explicitly continue.
            while page.locator('#run-trace-100').count() == 0:
                older = page.get_by_role('button', name='Load older history', exact=True)
                expect(older).to_be_enabled()
                older.click()
                page.wait_for_timeout(60)
            expect(page.locator('#run-trace-100')).to_be_focused()
            assert page.locator('.virtual-content [data-row-key]').count() < 100
            page.get_by_text('View patch', exact=True).click()
            page.get_by_role('button', name='Side-by-side view', exact=True).click()
            expect(page.get_by_role('region', name='Side-by-side patch')).to_contain_text('Before')
            expect(page.get_by_role('region', name='Side-by-side patch')).to_contain_text('After')
            page.get_by_role('button', name='Unified view', exact=True).click()
            expect(page.locator('.run-patch')).to_contain_text('+new')
            passed('Old search opens exact run row beyond first 400; 5,000-row history stays windowed; patch toggles both views')
            # Scroll the complete loaded history; record mounted rows and long frames without claiming a hardware-independent FPS SLA.
            metrics['loaded_history_rows'] = 5000
            metrics['mounted_rows_at_sampled_focus'] = page.locator('.virtual-content [data-row-key]').count()
            samples = page.locator('.virtual-viewport').evaluate('''async el => {
              const samples = []; let previous = performance.now();
              for (let i=0; i<30; i++) { el.scrollTop = (el.scrollHeight-el.clientHeight)*i/29; await new Promise(requestAnimationFrame); const now=performance.now(); samples.push({ms:now-previous, rows:el.querySelectorAll('[data-row-key]').length}); previous=now; }
              return samples;
            }''')
            metrics['scroll_frames_ms'] = [sample['ms'] for sample in samples]
            metrics['max_mounted_rows'] = max(sample['rows'] for sample in samples)
            assert metrics['max_mounted_rows'] < 100
            page.screenshot(path=str(args.evidence/'long-run.png'), full_page=True)
            page.keyboard.press('Meta+k'); search = page.get_by_role('combobox', name='Search or run a command')
            expect(page.get_by_role('option').filter(has_text='older needle')).to_be_visible()
            search.fill('kind:error since:24h')
            expect(page.get_by_text('No matches.', exact=True)).to_be_visible()
            search.fill('task:invalid')
            expect(page.get_by_role('alert')).to_contain_text('positive run number')
            search.fill('> blocked')
            expect(page.get_by_role('option').filter(has_text='Blocked work')).to_be_visible()
            search.press('Enter')
            expect(page.locator('.live-map')).to_be_visible()
            passed('Recent queries, filter-only empty results, invalid query feedback and blocked-work command work')
            clean(state); context.close()
    
            context, page, state = fixture(browser)
            state['traces'] = [
                {'id': ident, 'kind': 'error', 'agent_id': 4, 'project_id': 1, 'task_id': task_id,
                 'content': f'Failure in run {task_id}', 'created_at': stamp}
                for ident, task_id in [(1, 10), (2, 20)]
            ]
            page.keyboard.press('Meta+k')
            search = page.get_by_role('combobox', name='Search or run a command')
            search.fill('kind:error')
            expect(page.get_by_role('option')).to_have_count(2)
            search.press('Tab')
            expect(search).to_have_attribute('aria-activedescendant', 'palette-option-1')
            expect(search).to_be_focused()
            search.press('Tab')
            more = page.get_by_role('button', name='Search more history', exact=True)
            expect(more).to_be_focused()
            more.press('Enter')
            expect(page.get_by_text('Latest 600 transcript rows per matching agent.', exact=False)).to_be_visible()
            more.press('Shift+Tab')
            expect(search).to_be_focused()
            search.press('Shift+Tab')
            expect(search).to_have_attribute('aria-activedescendant', 'palette-option-0')
            search.press('Shift+Tab')
            expect(more).to_be_focused()
            passed('Grouped search preserves Tab navigation and keyboard access to more-history controls in both directions')
            clean(state); context.close()
            browser.close()
    finally:
        (args.evidence/'operator-results.json').write_text(json.dumps({'passed': len(checks), 'checks': checks, 'metrics': metrics}, indent=2)+'\n')
