"""Document overflow regression; synthetic HTTP/WS fixtures, no live data."""
import argparse
import json
from pathlib import Path
from browser_operator import fixture, emit, sync_playwright, expect

parser = argparse.ArgumentParser()
parser.add_argument('--evidence', type=Path, required=True)
parser.add_argument('--reproduce', action='store_true', help='Restore the old positioning rule to prove the regression')
args = parser.parse_args()
args.evidence.mkdir(parents=True, exist_ok=True)
metrics = []

def dimensions(page):
    return page.evaluate('''() => ({viewport: innerHeight, document: document.documentElement.scrollHeight,
      appBottom: document.querySelector('.app').getBoundingClientRect().bottom + scrollY, scrollY})''')

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    cases = [('overview', 'overview', 0), ('agent', {'type': 'agent', 'id': 4}, 100),
             ('project', {'type': 'project', 'id': 1}, 100), ('task', {'type': 'task', 'id': 10}, 100)]
    for width, height in ([(1440, 900), (1280, 800)] if args.reproduce else [(1440, 900), (1280, 800), (1024, 768), (390, 844)]):
        for name, selection, count in cases:
            context, page, state = fixture(browser, selection=selection, count=count)
            page.set_viewport_size({'width': width, 'height': height})
            if args.reproduce:
                page.add_style_tag(content='.streaming-row { position: static; }')
            if name != 'overview':
                emit(state, {'type': 'trace_delta', 'agent_id': 4, 'task_id': 10, 'kind': 'assistant',
                             'seq': 100, 'text': 'Long streaming response. ' * 1500})
                expect(page.locator('.streaming-row').first).to_contain_text('Long streaming response.')
                expect(page.locator('.streaming-row [role=status]').first).to_have_text('Response in progress')
            page.wait_for_timeout(200)
            before = dimensions(page)
            if args.reproduce and name != 'overview':
                assert before['document'] > before['appBottom'] + 100, before
                page.evaluate('window.scrollTo(0, document.documentElement.scrollHeight)')
            else:
                assert before['document'] <= max(height, before['appBottom']) + 1, before
                if width > 1050:
                    assert before['document'] == height, before
                    page.evaluate('window.scrollTo(0, 100000)')
                    assert page.evaluate('scrollY') == 0
                if name != 'overview' and width > 1050:
                    selector = '.col-focus' if name == 'task' else '.col-chat .console-list'
                    panel = page.locator(selector)
                    panel.evaluate('(e) => { e.scrollTop = e.scrollHeight; }')
                    assert panel.evaluate('(e) => e.scrollTop > 0'), (width, name)
                    panel.press('Home')
                if width <= 1050:
                    page.evaluate('window.scrollTo(0, document.documentElement.scrollHeight)')
                    assert page.evaluate('scrollY') > 0
                    assert abs(page.locator('.app').evaluate('(e) => e.getBoundingClientRect().bottom') - height) <= 1
            if width == 1440 or (width == 390 and name == 'project'):
                page.screenshot(path=str(args.evidence / f'{width}-{name}.png'))
            assert not state['errors'], state['errors']
            assert not state['blocked'], state['blocked']
            metrics.append({'width': width, 'view': name, **before})
            print('PASS', width, name, before, flush=True)
            context.close()
    browser.close()
(args.evidence / 'metrics.json').write_text(json.dumps(metrics, indent=2) + '\n')
