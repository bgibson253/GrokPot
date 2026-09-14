"""Offline browser acceptance: workflow dragging, built-in deletion, collection import."""
import argparse
import json
from pathlib import Path
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright, expect

parser = argparse.ArgumentParser()
parser.add_argument('--dist', type=Path, default=Path(__file__).resolve().parents[1] / 'dist')
parser.add_argument('--evidence', type=Path, required=True)
args = parser.parse_args()
args.evidence.mkdir(parents=True, exist_ok=True)
base = dict(kind='worker', model='mock:mock', status='red', status_detail='Idle', skills=[], effective_tools=[])
agents = [dict(base, id=4, project_id=1, name='Alpha', role='Writer'), dict(base, id=5, project_id=1, name='Bravo', role='Reviewer')]
project = dict(id=1, name='Workflow fixture', goal='Verify editing', status='active', agents=agents, tasks=[])
workflow = dict(id=1, project_id=1, name='Pipeline', status='active', version=1, trigger={'type':'manual'}, graph={'nodes':[{'id':'start','type':'start','title':'Start','position':{'x':40,'y':40}}, {'id':'end','type':'end','title':'End','position':{'x':300,'y':40}}], 'edges':[{'id':'e1','from':'start','to':'end'}]})
state = {'deleted':[], 'saves':[], 'commits':[], 'previews':[], 'errors':[]}
checks=[]
with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    context = browser.new_context(viewport={'width':1600,'height':1100}, service_workers='block')
    context.add_init_script('localStorage.setItem("agentdesk.selection", JSON.stringify({type:"project",id:1}));')
    def api(route):
        request=route.request; path=urlparse(request.url).path; data=[]
        if path=='/api/state': data={'projects':[project], 'agents':agents, 'concierge':dict(base,id=1,kind='concierge',name='Concierge',role='Assistant'),'administrator':dict(base,id=2,kind='administrator',name='Administrator',role='Planner'),'cron':[],'pending_approvals':[]}
        elif path=='/api/settings': data={}
        elif path=='/api/models': data={'providers':[]}
        elif path=='/api/projects/1': data=project
        elif path=='/api/projects/1/workflows': data=[workflow]
        elif path=='/api/workflows/1':
            if request.method=='PUT':
                body=json.loads(request.post_data); state['saves'].append(body); workflow.update(body)
            data=workflow
        elif path=='/api/tools': data={'builtin':[] if state['deleted'] else [{'name':'web_search','title':'Web Search','description':'Search the web','group':'web','source':'builtin','kinds':['worker'],'safe':True}], 'custom':[], 'disabled':[], 'deleted_builtin':state['deleted']}
        elif path=='/api/tools/builtin/web_search' and request.method=='DELETE': state['deleted']=['web_search']; data={'deleted':'web_search'}
        elif path=='/api/tools/builtin/web_search/restore': state['deleted']=[]; data={'restored':'web_search'}
        elif path=='/api/tools/registry/preview':
            body=json.loads(request.post_data); state['previews'].append(body)
            if not body.get('path'): data={'contract_version':1, 'kind':'collection','install':'collection','name':'skills','description':'Choose a skill','repo':{'full_name':'anthropics/skills','repo_url':'https://github.com/anthropics/skills','stars':42},'candidates':[{'path':'skills/writing','name':'writing','kind':'skill'}]}
            else: data={'contract_version':1,'kind':'skill','install':'skill','name':'Writing','description':'Write clearly','can_import':True,'preview_token':'reviewed','descriptor':'# Writing','files':[{'path':'SKILL.md','bytes':9,'sha256':'fixture'}]}
        elif path=='/api/skills/import/commit': state['commits'].append(json.loads(request.post_data)); data={'contract_version':1,'status':'installed','kind':'skill','enabled':False,'record':{'name':'Writing'}}
        route.fulfill(content_type='application/json',body=json.dumps(data))
    def static(route):
        target=(args.dist/urlparse(route.request.url).path.lstrip('/')).resolve()
        if urlparse(route.request.url).path=='/':target=args.dist/'index.html'
        route.fulfill(path=str(target)) if target.is_file() else route.fulfill(status=404)
    context.route('**/*',lambda r:r.abort())
    context.route('http://fixture.invalid/**',static)
    context.route('**/api/**',api)
    context.route_web_socket('**/*',lambda ws:None)
    page=context.new_page(); page.on('pageerror',lambda e:state['errors'].append(str(e)))
    page.set_default_timeout(10000)
    page.goto('http://fixture.invalid', wait_until='domcontentloaded', timeout=10000)
    print('Loaded workflow fixture', flush=True)
    page.get_by_role('tab',name='Workflows',exact=True).click()
    page.get_by_role('button',name='Pipeline',exact=True).click()
    palette=page.get_by_role('region',name='Add agents to workflow')
    palette.get_by_role('button',name='Add Alpha to workflow').click()
    expect(page.locator('.wf-node-step')).to_have_count(1)
    canvas=page.locator('.wf-canvas')
    box=canvas.bounding_box()
    # A real left-button drag from palette, at non-default zoom.
    page.get_by_role('button',name='Zoom out',exact=True).click()
    target={'x':box['width']*.65,'y':box['height']*.65}
    palette.get_by_role('button',name='Add Bravo to workflow').drag_to(canvas,target_position=target)
    expect(page.locator('.wf-node-step')).to_have_count(2)
    bravo=page.locator('.wf-node-step').filter(has_text='Bravo').bounding_box()
    assert abs(bravo['x']+bravo['width']/2-(box['x']+target['x']))<3
    assert abs(bravo['y']+bravo['height']/2-(box['y']+target['y']))<3
    checks.append('Palette click and left-drag create assigned agents at zoom-correct coordinates')
    # Sidebar drag must not navigate away from the open editor.
    page.get_by_role('group',name='Workflow fixture',exact=True).locator('..').get_by_role('button',name='Expand',exact=True).click()
    tree=page.get_by_role('group',name='Alpha',exact=True).locator('.tree-open')
    tree.drag_to(canvas,target_position={'x':box['width']*.3,'y':box['height']*.75})
    expect(page.locator('.wf-node-step')).to_have_count(3)
    expect(page.get_by_label('Workflow name')).to_have_value('Pipeline')
    checks.append('Sidebar left-drag adds an agent without changing selection')
    page.get_by_title('Fit the graph',exact=True).click()
    page.get_by_role('button',name='🔗 Connect',exact=True).click()
    for i in range(3):
        page.locator('.wf-node-start').click()
        page.locator('.wf-node-step').nth(i).click()
        page.locator('.wf-node-step').nth(i).click()
        page.locator('.wf-node-end').click()
    expect(page.locator('.wf-edge-g')).to_have_count(7)
    page.get_by_role('button',name='Save',exact=True).click()
    expect(page.get_by_role('button',name='Save',exact=True)).to_be_disabled()
    saved=state['saves'][-1]['graph']
    assert len([n for n in saved['nodes'] if n.get('agent_id')==4])==2
    assert len([n for n in saved['nodes'] if n.get('agent_id')==5])==1
    assert len(saved['edges'])==7
    page.screenshot(path=str(args.evidence/'workflow.png'),full_page=True)
    checks.append('Added agents connect and serialize identity, coordinates and edges on save')
    page.get_by_role('button',name='Settings',exact=True).click()
    page.get_by_role('tab',name='Tools',exact=True).click()
    tile=page.locator('.f1-tile').filter(has_text='Web Search')
    tile.click()
    page.get_by_label('Settings',exact=True).get_by_role('button',name='Delete',exact=True).click()
    page.get_by_role('button',name='Confirm delete',exact=True).click()
    expect(tile).to_have_count(0)
    page.get_by_text('Deleted built-in tools (1)',exact=True).click()
    page.get_by_role('button',name='Restore web_search',exact=True).click()
    expect(tile).to_be_visible()
    checks.append('Built-in deletion removes tile; restore returns it')
    page.get_by_role('tab',name='Skills',exact=True).click()
    page.get_by_role('button',name='Browse repositories',exact=True).click()
    page.get_by_role('button',name='anthropics/skills',exact=True).click()
    page.get_by_role('button',name='Review writing',exact=True).click()
    expect(page.get_by_role('button',name='Download and import',exact=True)).to_be_disabled()
    assert state['previews'][-1]['path']=='skills/writing'
    assert state['previews'][-1]['kind']=='skill'
    assert not state['commits']
    page.get_by_role('checkbox',name='I reviewed the descriptor and files and approve creating this disabled item.').check()
    page.get_by_role('button',name='Download and import',exact=True).click()
    expect(page.get_by_role('region',name='Import complete').get_by_role('status')).to_contain_text('Imported “Writing”')
    assert state['commits']==[{'preview_token':'reviewed','approved':True}]
    page.screenshot(path=str(args.evidence/'repository-import.png'),full_page=True)
    checks.append('Established repository → individual skill → reviewed disabled import')
    assert not state['errors'],state['errors']
    browser.close()
(args.evidence/'results.json').write_text(json.dumps({'checks':checks,'errors':state['errors']},indent=2))
print(json.dumps(checks,indent=2))
