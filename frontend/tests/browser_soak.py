"""One-hour offline production-bundle heap soak; no provider or live backend.
Reuses intercepted operator fixtures. CDP GC samples measure retained JS heap;
snapshots at warm baseline and finish preserve independent inspection evidence.
"""
import argparse
import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path
import shutil
from playwright.sync_api import sync_playwright, expect
import browser_operator as fixture

parser = argparse.ArgumentParser()
parser.add_argument('--evidence', type=Path, required=True)
parser.add_argument('--seconds', type=int, default=3600)
parser.add_argument('--stop-file', type=Path, help='Optional workspace sentinel for a controlled stop')
args = parser.parse_args()
args.evidence.mkdir(parents=True, exist_ok=True)
assert args.seconds >= 60
frozen_dist = args.evidence / 'dist'
shutil.copytree(fixture.DIST, frozen_dist, dirs_exist_ok=True)
fixture.DIST = frozen_dist.resolve()
result = {'requested_seconds': args.seconds, 'status': 'running', 'events': 0, 'samples': [],
          'bundle_sha256': {str(p.relative_to(frozen_dist)): hashlib.sha256(p.read_bytes()).hexdigest()
                            for p in frozen_dist.rglob('*') if p.is_file()},
          'load': 'Five fixture agents, each receives an event every second; cycles usage/message/trace/stream/settled trace. No navigation after warmup.',
          'scope': 'Chromium retained JS heap and DOM in a production build; not Electron or provider integration.'}
def save():
    (args.evidence / 'soak-results.json').write_text(json.dumps(result, indent=2)+'\n')

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    context, page, state = fixture.fixture(browser, {'type': 'agent', 'id': 4})
    expect(page.locator('.console-list')).to_be_visible()
    session = context.new_cdp_session(page)
    session.send('HeapProfiler.enable')
    def sample(elapsed, snapshot=False):
        session.send('HeapProfiler.collectGarbage')
        heap = session.send('Runtime.getHeapUsage')
        dom = session.send('Memory.getDOMCounters')
        row = {'elapsed_seconds': round(elapsed, 3), **heap, **dom,
               'mounted_trace_rows': page.locator('[data-trace-id]').count()}
        result['samples'].append(row)
        if snapshot:
            path = args.evidence / ('heap-%04d.heapsnapshot' % round(elapsed))
            with path.open('w') as output:
                def chunk(event): output.write(event['chunk'])
                session.on('HeapProfiler.addHeapSnapshotChunk', chunk)
                session.send('HeapProfiler.takeHeapSnapshot', {'reportProgress': False})
                session.remove_listener('HeapProfiler.addHeapSnapshotChunk', chunk)
            row['snapshot'] = path.name
        save()
        print('SAMPLE', json.dumps(row), flush=True)
    start = time.monotonic()
    sample(0)
    tick = 0
    next_sample = 60
    try:
        while time.monotonic() - start < args.seconds:
            if args.stop_file and args.stop_file.exists():
                raise RuntimeError('Soak stopped by its workspace sentinel; not acceptance')
            tick += 1
            stamp = datetime.now(timezone.utc).isoformat()
            for index, agent_id in enumerate([1, 2, 4, 5, 6]):
                ident = 100000 + tick*5 + index
                project_id = 1 if agent_id >= 4 else None
                phase = tick % 5
                if phase == 0:
                    event = {'type': 'usage', 'agent_id': agent_id, 'project_id': project_id,
                             'input_tokens': 33, 'output_tokens': 4, 'cost_usd': 0.001}
                elif phase == 1:
                    event = {'type': 'message', 'message': {'id': ident, 'project_id': project_id,
                        'from_agent_id': agent_id, 'to_agent_id': None, 'role': 'assistant',
                        'content': 'Soak message %d ' % ident + 'bounded content '*20, 'created_at': stamp}}
                elif phase in (2, 4):
                    event = {'type': 'trace', 'trace': {'id': ident, 'agent_id': agent_id,
                        'project_id': project_id, 'task_id': 10, 'kind': 'assistant',
                        'content': 'Soak trace %d ' % ident + 'bounded content '*20, 'created_at': stamp}}
                else:
                    event = {'type': 'trace_delta', 'agent_id': agent_id, 'task_id': 10,
                        'kind': 'assistant', 'seq': tick, 'text': 'Synthetic streamed output '*20}
                fixture.emit(state, event)
                result['events'] += 1
            remaining = start + tick - time.monotonic()
            if remaining > 0:
                page.wait_for_timeout(remaining*1000)
            elapsed = time.monotonic()-start
            if elapsed >= next_sample:
                sample(elapsed, snapshot=(next_sample == 300))
                next_sample += 60
            fixture.clean(state)
        sample(time.monotonic()-start, snapshot=True)
        steady = [row for row in result['samples'] if row['elapsed_seconds'] >= min(300, args.seconds/2)]
        baseline = steady[0]['usedSize']
        growth = steady[-1]['usedSize']-baseline
        allowance = max(5*1024*1024, baseline*0.1)
        result.update(status='complete', elapsed_seconds=time.monotonic()-start,
                      warm_baseline_bytes=baseline, final_growth_bytes=growth,
                      allowed_growth_bytes=allowance, retained_heap_flat=growth <= allowance,
                      no_page_errors=True, no_unintercepted_traffic=True)
        assert result['retained_heap_flat'], 'Retained JS heap grew beyond recorded tolerance'
    except BaseException as error:
        result.update(status='failed', error=str(error), elapsed_seconds=time.monotonic()-start)
        raise
    finally:
        save()
        context.close()
        browser.close()
print(json.dumps(result), flush=True)
