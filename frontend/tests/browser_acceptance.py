"""Offline accessibility and render acceptance; reuses production-bundle fixtures.
Optional --axe takes an existing Tools-owned axe resource; never installs anything.
DevTools commit counters are diagnostic and do not replace a profiling build.
"""
import argparse
import json
from pathlib import Path
from playwright.sync_api import sync_playwright, expect
from browser_operator import fixture, emit, clean

parser = argparse.ArgumentParser()
parser.add_argument('--evidence', type=Path, required=True)
parser.add_argument('--axe', type=Path)
args = parser.parse_args()
args.evidence.mkdir(parents=True, exist_ok=True)
results = {'checks': [], 'accessibility': [], 'render_diagnostics': [],
           'axe_resource': str(args.axe) if args.axe else None,
           'scope': 'Offline Chromium fixtures; AX tree/keyboard checks do not certify VoiceOver. Commit flags are diagnostic, not React Profiler timings.'}
# React 18 marks function render work with PerformedWork=1 (the installed renderer
# documents DevTools as its consumer). Skip unchanged child pointers: their flags
# describe an older commit, not this event. Production names may be minified.
HOOK = '''(() => {
  window.__renderCommits = [];
  window.__REACT_DEVTOOLS_GLOBAL_HOOK__ = {
    supportsFiber: true, inject: () => 1, onCommitFiberUnmount: () => {},
    onCommitFiberRoot: (_id, root) => {
      const rendered = [];
      function visit(node) {
        for (; node; node = node.sibling) {
          if ([0,1,11,14,15].includes(node.tag) && (node.flags & 1)) {
            const type = node.type?.render || node.type?.type || node.type;
            rendered.push({name: type?.displayName || type?.name || 'Anonymous', tag: node.tag});
          }
          if (node.child && (!node.alternate || node.child !== node.alternate.child)) visit(node.child);
        }
      }
      visit(root.current);
      window.__renderCommits.push({at: performance.now(), rendered});
    }
  };
})();'''

def passed(name):
    results['checks'].append(name)
    print('PASS', name, flush=True)

def audit(context, page, name):
    session = context.new_cdp_session(page)
    tree = session.send('Accessibility.getFullAXTree')
    (args.evidence / (name+'-ax.json')).write_text(json.dumps(tree, indent=2)+'\n')
    roles = ['button', 'link', 'textbox', 'combobox', 'searchbox', 'slider']
    unnamed = [{'role': node['role']['value'], 'id': node.get('backendDOMNodeId')}
               for node in tree['nodes'] if not node.get('ignored')
               and node.get('role', {}).get('value') in roles and not node.get('name', {}).get('value', '').strip()]
    nested = page.locator('button, [role="button"], a[href], [role="link"]').evaluate_all('''elements => elements
      .filter(el => el.querySelector('button:not([disabled]), a[href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex="0"]'))
      .map(el => ({tag: el.tagName, role: el.getAttribute('role'), className: el.className, text: el.innerText.slice(0, 100)}))''')
    findings = {'screen': name, 'unnamed_controls': unnamed, 'nested_interactive': nested}
    if args.axe:
        page.add_script_tag(path=str(args.axe.resolve()))
        axe = page.evaluate('''async () => { const r = await axe.run(document, {runOnly: {type:'tag', values:['wcag2a','wcag2aa','wcag21aa']}}); return {testEngine:r.testEngine, violations:r.violations, incomplete:r.incomplete, passes:r.passes.map(p => p.id)}; }''')
        (args.evidence/(name+'-axe.json')).write_text(json.dumps(axe, indent=2)+'\n')
        findings['serious_or_critical'] = [v['id'] for v in axe['violations'] if v['impact'] in ['serious','critical']]
    results['accessibility'].append(findings)
    page.screenshot(path=str(args.evidence/(name+'.png')), full_page=True)
    session.detach()
    print('AUDIT', json.dumps(findings), flush=True)

try:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        for name, selection in [('overview', 'overview'), ('project', {'type':'project','id':1}), ('agent', {'type':'agent','id':4})]:
            context, page, state = fixture(browser, selection, init_script=HOOK)
            # Force the failed state so failure actions are in the accessibility tree.
            agent = {**state['snap']['projects'][0]['agents'][0], 'status':'red',
                     'last_error': {'message':'provider quota exhausted','task_id':10,'at':state['task']['created_at']}}
            state['snap']['projects'][0]['agents'][0] = agent
            emit(state, {'type':'agent', 'agent':agent})
            page.wait_for_timeout(300)
            if name == 'overview':
                expect(page.locator('.proj-card .failure-actions')).to_be_visible()
                project_open = page.locator('.project-open')
                project_open.focus()
                project_open.press('Enter')
                expect(page.get_by_role('tab', name='Overview', exact=True)).to_be_visible()
                # Return via the persistent overview control for its full-screen audit.
                page.get_by_role('button', name='Overview', exact=True).click()
                expect(page.locator('.proj-card')).to_be_visible()
                # The menu is a sibling of the native open button; keyboard focus reaches it.
                tree_open = page.locator('.tree-open').first
                tree_open.focus(); tree_open.press('Tab')
                expect(page.get_by_role('button', name='Actions for Concierge', exact=True)).to_be_focused()
                page.keyboard.press('Enter')
                expect(page.get_by_role('menu')).to_be_visible()
                page.keyboard.press('Escape')
                passed('Overview opens by keyboard; tree menu is separately focusable and opens by Enter')
            audit(context, page, name)
            # Capture three isolated usage events after initial asynchronous UI work.
            for index in range(3):
                page.evaluate('window.__renderCommits = []')
                emit(state, {'type':'usage','agent_id':4,'project_id':1,'input_tokens':33,'output_tokens':4,'cost_usd':0.01})
                page.wait_for_timeout(200)
                commits = page.evaluate('window.__renderCommits')
                results['render_diagnostics'].append({'screen':name,'sample':index,'commits':commits,
                    'function_renders':sum(len(c['rendered']) for c in commits)})
            clean(state); context.close()
        # Ordinary 60Hz display cadence is ~16.7ms even while idle. Record it
        # alongside scroll samples so the <=16ms target is reported honestly.
        context, page, state = fixture(browser, {'type':'agent','id':4}, count=5000)
        page.keyboard.press('Meta+k')
        search = page.get_by_role('combobox', name='Search or run a command')
        search.fill('older needle')
        expect(page.get_by_role('option').filter(has_text='Old exact match')).to_be_visible()
        search.press('Enter')
        while page.locator('#run-trace-100').count() == 0:
            older = page.get_by_role('button', name='Load older history', exact=True)
            expect(older).to_be_enabled(); older.click(); page.wait_for_timeout(60)
        expect(page.locator('#run-trace-100')).to_be_focused()
        frame_data = page.locator('.virtual-viewport').evaluate('''async el => {
          const measure = async scroll => {
            const intervals = [], work = [], rows = []; let previous;
            for(let i=0;i<120;i++) {
              const now = await new Promise(requestAnimationFrame);
              if(previous !== undefined) intervals.push(now - previous);
              previous = now;
              const start = performance.now();
              if(scroll) el.scrollTop = (el.scrollHeight-el.clientHeight)*(i%60)/59;
              rows.push(el.querySelectorAll('[data-row-key]').length);
              work.push(performance.now()-start);
            }
            return {intervals, max_interval_ms:Math.max(...intervals), sampled_mounted_max:Math.max(...rows), scroll_assignment_ms:work};
          };
          return {idle:await measure(false), scroll:await measure(true)};
        }''')
        results['frames'] = frame_data
        results['all_scroll_frames_within_16ms'] = frame_data['scroll']['max_interval_ms'] <= 16
        assert frame_data['scroll']['sampled_mounted_max'] < 100
        passed('All 5,000 history rows remain reachable with fewer than 100 mounted across 120 scroll samples')
        clean(state); context.close(); browser.close()
        results['completed'] = True
        results['markup_checks_pass'] = all(not r['unnamed_controls'] and not r['nested_interactive'] for r in results['accessibility'])
        if args.axe:
            results['axe_serious_checks_pass'] = all(not r['serious_or_critical'] for r in results['accessibility'])
        assert results['markup_checks_pass'], 'Accessibility markup findings require correction'
        if args.axe:
            assert results['axe_serious_checks_pass'], 'Serious axe violations require correction'
finally:
    (args.evidence/'acceptance-results.json').write_text(json.dumps(results, indent=2)+'\n')
