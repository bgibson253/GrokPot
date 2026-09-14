"""Built Settings UI; every request is mocked, no live backend."""
import argparse,json
from pathlib import Path
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright, expect
parser=argparse.ArgumentParser();parser.add_argument('--evidence',type=Path,required=True);args=parser.parse_args();args.evidence.mkdir(parents=True,exist_ok=True)
dist=Path(__file__).resolve().parents[1]/'dist';checks=[]
with sync_playwright() as p:
 browser=p.chromium.launch(headless=True);context=browser.new_context(viewport={'width':1200,'height':950},service_workers='block')
 errors=[];writes=[];state={'fail':False}
 def api(route):
  path=urlparse(route.request.url).path;data=[];status=200
  if route.request.method not in ['GET','HEAD']:writes.append((path,route.request.post_data))
  if path=='/api/state':data={'concierge':None,'administrator':None,'projects':[],'agents':[],'cron':[],'pending_approvals':[]}
  elif path=='/api/settings':data={}
  elif path=='/api/models':data={'providers':[]}
  elif path=='/api/skills':data={'skills':[]}
  elif path=='/api/tools':data={'builtin':[],'custom':[],'mcp':[]}
  elif path=='/api/skills/import/preview':
   data={'contract_version':1,'kind':state.get('kind','skill'),'name':'Fixture','description':'Review fixture','can_import':True,'preview_token':'opaque','descriptor':'normalized <script>text</script>','files':[{'path':'SKILL.md','bytes':12,'sha256':'abc123'}]}
   if state.get('blocked'):data.update(can_import=False,preview_token=None,errors=[{'code':state['blocked'],'message':'Cannot import','retryable':False}],signature_verified=state['blocked']=='unsupported_permissions')
   if state.get('reject'):status=400;data={'detail':{'code':state['reject'],'message':'Rejected executable or signature','retryable':False}}
  elif path=='/api/skills/import/commit':
   assert json.loads(route.request.post_data)=={'preview_token':'opaque','approved':True}
   if state['fail']:status=409;data={'detail':{'code':'preview_expired','message':'Expired','retryable':False}}
   else:data={'contract_version':1,'status':'installed','enabled':False,'kind':state.get('kind','skill'),'record':{'name':'Fixture'}}
  elif path=='/api/skills/import':raise AssertionError('Legacy endpoint forbidden')
  route.fulfill(status=status,content_type='application/json',body=json.dumps(data))
 def static(route):
  target=(dist/(urlparse(route.request.url).path.lstrip('/') or 'index.html')).resolve()
  if target.is_relative_to(dist) and target.is_file():route.fulfill(path=str(target))
  else:route.fulfill(status=404)
 context.route('**/*',lambda r:r.abort());context.route('http://fixture.invalid/**',static);context.route('**/api/**',api);context.route_web_socket('**/*',lambda ws:ws.close())
 page=context.new_page();page.on('pageerror',lambda e:errors.append(str(e)));page.goto('http://fixture.invalid')
 page.get_by_role('button',name='Settings',exact=True).click();page.get_by_role('tab',name='Skills',exact=True).click()
 def panel(name='Add skills or tools'):return page.get_by_role('region',name=name,exact=True)
 def upload(name,content=b'test'):panel().get_by_role('radio',name='File',exact=True).check();panel().get_by_label('Choose a file or drop it here').set_input_files({'name':name,'mimeType':'application/octet-stream','buffer':content})
 def review():panel().get_by_role('button',name='Review import',exact=True).click()
 def confirm():panel('Review import').get_by_role('checkbox').check();panel('Review import').get_by_role('button',name='Confirm import').click()
 page.get_by_role('button',name='Browse repositories',exact=True).click();expect(panel().get_by_role('heading')).to_be_focused()
 upload('bad.exe');expect(panel().get_by_role('alert')).to_contain_text('Unsupported file');assert not writes
 upload('SKILL.md');assert not writes;review()
 expect(panel('Review import').get_by_role('button',name='Confirm import')).to_be_disabled()
 expect(panel('Review import').locator('pre')).to_have_text('normalized <script>text</script>')
 expect(panel('Review import')).to_contain_text('abc123');assert len(writes)==1
 confirm();expect(panel('Import complete').get_by_role('status')).to_contain_text('disabled skill')
 panel('Import complete').get_by_role('button',name='Done',exact=True).click()
 checks.append('raw skill preview, plain descriptor/hash review, explicit approval, disabled install')
 for blocked in ['duplicate','unsupported_permissions']:
  page.get_by_role('button',name='Browse repositories',exact=True).click();state['blocked']=blocked;upload('signed.adpkg');review()
  expect(panel('Review import').get_by_role('button',name='Confirm import')).to_have_count(0)
  panel('Review import').get_by_role('button',name='Close',exact=True).click()
  checks.append(blocked+' has no install CTA')
 state.pop('blocked')
 for reject in ['executable_content','invalid_signature_or_trust']:
  page.get_by_role('button',name='Browse repositories',exact=True).click();state['reject']=reject;upload('package.zip');review()
  expect(panel().get_by_role('alert')).to_contain_text('Rejected')
  panel().get_by_role('button',name='Close',exact=True).click();checks.append(reject+' rejected without fallback')
 state.pop('reject')
 page.get_by_role('button',name='Browse repositories',exact=True).click();upload('package.zip');review();state['fail']=True;confirm()
 expect(panel('Review import').get_by_role('alert')).to_contain_text('preview expired')
 expect(panel('Review import').get_by_role('button',name='Confirm import')).to_be_disabled()
 panel('Review import').get_by_role('button',name='Back to source').click();state['fail']=False;review();confirm()
 expect(panel('Import complete').get_by_role('status')).to_contain_text('disabled skill')
 panel('Import complete').get_by_role('button',name='Done',exact=True).click()
 checks.append('ZIP expired token requires fresh preview and approval')
 page.get_by_role('button',name='Browse repositories',exact=True).click()
 panel().get_by_role('radio',name='URL',exact=True).check();panel().get_by_label('Source URL').fill('http://example.com/x');review()
 expect(panel().get_by_role('alert')).to_contain_text('HTTPS')
 panel().get_by_label('Source URL').fill('https://example.com/SKILL.md');review()
 panel('Review import').get_by_role('button',name='Close',exact=True).click();checks.append('HTTPS URL preview can close without commit')
 page.get_by_role('tab',name='Tools',exact=True).click();page.get_by_role('button',name='Browse repositories',exact=True).click()
 state['kind']='tool';upload('TOOL.md');review();confirm()
 expect(panel('Import complete').get_by_role('status')).to_contain_text('disabled tool')
 panel('Import complete').get_by_role('button',name='Done',exact=True).click();checks.append('Tools shared importer installs disabled tool')
 page.get_by_role('button',name='Browse repositories',exact=True).click()
 panel().get_by_role('radio',name='Folder',exact=True).check()
 folder=args.evidence/'fixture-folder';folder.mkdir(exist_ok=True);(folder/'SKILL.md').write_text('fixture')
 panel().get_by_label('Choose a folder').set_input_files(str(folder.resolve()));review()
 expect(panel('Review import')).to_contain_text('SKILL.md');assert 'files' in json.loads(writes[-1][1])
 page.set_viewport_size({'width':390,'height':844});page.screenshot(path=str(args.evidence/'mobile.png'),full_page=True)
 assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
 checks.append('folder serializes selected files; 390px review fits')
 assert not errors,errors;browser.close()
(args.evidence/'results.json').write_text(json.dumps({'passed':checks,'errors':errors},indent=2));print(json.dumps(checks,indent=2))
