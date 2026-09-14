"""Real React + disposable backend; Cloudflare API and CLI are fakes, no live data."""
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
sys.path[:0] = [str(ROOT / 'backend'), str(ROOT / 'backend/tests')]
from agentdesk import config, db, store
from agentdesk.app import create_app
from agentdesk.runtime import cloudflare
from test_cloudflare import FakeCloudflare, TOKEN, ACCOUNT

EVIDENCE = ROOT / 'evidence/cloudflare/ui'
EVIDENCE.mkdir(parents=True, exist_ok=True)
provider = FakeCloudflare()
cli_calls = []
async def cli(args, cwd, env):
    if args[-1] == '--version':
        assert 'CLOUDFLARE_API_TOKEN' not in env
        return cloudflare.WRANGLER_VERSION
    production = '--branch=main' in args
    cli_calls.append({'production': production, 'snapshot': (cwd/'assets/index.html').read_text()})
    url = f'https://build{len(cli_calls)}.site.pages.dev'
    row = {'id':f'd{len(cli_calls)}','url':url,'environment':'production' if production else 'preview',
           'latest_stage':{'name':'deploy','status':'success'}}
    provider.deployments.insert(0,row)
    return 'Published ' + url

with tempfile.TemporaryDirectory(prefix='cloudflare-ui-') as temp:
    tmp = Path(temp)
    data = tmp/'data';data.mkdir()
    os.environ['AGENTDESK_DATA_DIR'] = str(data)
    os.environ['CLAUDE_CONFIG_DIR'] = str(data/'claude')
    (data/'settings.json').write_text(json.dumps({'default_model':'mock:mock','workspace_root':str(data/'workspaces'),
        'codex_binary':str(data/'no-codex'),'codex_auto_start':False,'claude_binary':str(data/'no-claude')}))
    config.set_data_dir(data);db.reset()
    cloudflare.TRANSPORT = httpx.MockTransport(provider)
    cloudflare._process = cli
    cloudflare._locks.clear()
    errors, blocked, mutations, created = [], [], [], []
    with TestClient(create_app(), base_url='http://127.0.0.1') as client:
        project = db.with_session(store.create_project,'Existing Vercel website','Cloudflare migration')
        project = db.with_session(store.set_project_vercel,project['id'],project_id_v='v-old',name='vercel-site')
        output = Path(project['workspace_path'])/'dist';output.mkdir();(output/'index.html').write_text('<h1>Cloudflare fixture</h1>')
        entry = '\n'.join(['import React from "react";', 'import {createRoot} from "react-dom/client";',
            'import {NewProjectDialog} from '+json.dumps(str(ROOT/'frontend/src/components/NewProjectDialog.tsx'))+';',
            'import {CloudflareBlock} from '+json.dumps(str(ROOT/'frontend/src/components/settings/CloudflareBlock.tsx'))+';',
            'import {HostingTab} from '+json.dumps(str(ROOT/'frontend/src/components/HostingTab.tsx'))+';',
            'const project='+json.dumps(project)+';',
            'const view=location.pathname === "/settings" ? <CloudflareBlock /> : location.pathname === "/deploy" ? <HostingTab project={project} vercel={null} liveDeployments={[]} deploymentLogs={{}} /> : <NewProjectDialog onClose={()=>{}} onOpenSettings={()=>{}} onCreated={p=>{document.getElementById("result").textContent=p.name}} />;',
            'createRoot(document.getElementById("root")).render(view);'])
        build="const esbuild=require('./frontend/node_modules/esbuild');const fs=require('fs');esbuild.buildSync(JSON.parse(fs.readFileSync(0,'utf8')));"
        subprocess.run(['node','-e',build],cwd=ROOT,input=json.dumps({'stdin':{'contents':entry,'resolveDir':str(ROOT/'frontend'),'loader':'tsx'},
            'bundle':True,'jsx':'automatic','outfile':str(tmp/'fixture.js'),'define':{'process.env.NODE_ENV':'"development"'}}),text=True,check=True)
        styles=(tmp/'fixture.css').read_text() + '\n' + '\n'.join((ROOT/'frontend/src'/f).read_text() for f in ['styles.css','styles-f1.css','styles-f2.css','styles-f3.css','styles-f4.css','styles-f5.css','styles-f6.css'])
        with sync_playwright() as pw:
            browser=pw.chromium.launch()
            context=browser.new_context(viewport={'width':1440,'height':1100},service_workers='block')
            def route(intercept):
                request=intercept.request; parsed=urlparse(request.url)
                if parsed.hostname!='fixture.invalid':
                    blocked.append(request.url);intercept.abort()
                elif parsed.path.startswith('/api/'):
                    if request.method != 'GET':
                        mutations.append([request.method,parsed.path])
                    if request.method=='POST' and parsed.path=='/api/projects':
                        created.append(json.loads(request.post_data))
                    response=client.request(request.method,parsed.path+('?' + parsed.query if parsed.query else ''),
                        content=request.post_data,headers={'content-type':'application/json'})
                    intercept.fulfill(status=response.status_code,body=response.content,content_type='application/json')
                elif parsed.path=='/fixture.js':intercept.fulfill(path=str(tmp/'fixture.js'),content_type='text/javascript')
                elif parsed.path=='/fixture.css':intercept.fulfill(body=styles,content_type='text/css')
                else:intercept.fulfill(body='<html><link rel="stylesheet" href="/fixture.css"><div style="padding:24px;max-width:1100px;margin:auto" id="root"></div><output id="result"></output><script src="/fixture.js"></script></html>',content_type='text/html')
            context.route('**/*',route)
            page=context.new_page();page.on('pageerror',lambda e:errors.append(str(e)))
            page.goto('http://fixture.invalid/settings')
            page.get_by_label('Cloudflare account ID',exact=True).fill(ACCOUNT)
            page.get_by_label('Cloudflare API token',exact=True).fill(TOKEN)
            page.get_by_role('button',name='Connect Cloudflare',exact=True).click()
            expect(page.get_by_text('Connected',exact=True)).to_be_visible()
            expect(page.get_by_label('Cloudflare API token',exact=True)).to_have_value('')
            page.screenshot(path=str(EVIDENCE/'settings.png'))
            page.goto('http://fixture.invalid/new')
            page.locator('#np-name').fill('New Cloudflare website')
            page.locator('#np-goal').fill('Build a static website on Cloudflare')
            page.get_by_label('Website hosting',exact=True).select_option('cloudflare')
            expect(page.get_by_text('Create and link a Cloudflare project',exact=True)).to_be_visible()
            expect(page.get_by_text('deploy-to-vercel',exact=True)).to_have_count(0)
            page.get_by_label('Website hosting',exact=True).scroll_into_view_if_needed()
            page.screenshot(path=str(EVIDENCE/'new-project.png'))
            page.get_by_role('button',name='Create project',exact=True).click()
            expect(page.get_by_role('button',name='Open created project',exact=True)).to_be_visible(timeout=30000)
            assert created[0]['cloudflare'] is True and created[0]['vercel'] is False
            page.get_by_role('button',name='Open created project',exact=True).click()
            expect(page.locator('#result')).to_have_text('New Cloudflare website')
            page.goto('http://fixture.invalid/deploy')
            page.get_by_label('Hosting provider',exact=True).select_option('cloudflare')
            page.get_by_role('button',name='Create and link Cloudflare project',exact=True).click()
            expect(page.get_by_role('button',name='Deploy preview',exact=True)).to_be_visible()
            page.get_by_role('button',name='Deploy preview',exact=True).click()
            expect(page.get_by_role('button',name='https://build1.site.pages.dev',exact=True)).to_be_visible()
            assert len(cli_calls)==1 and not cli_calls[0]['production']
            page.get_by_role('button',name='Deploy production…',exact=True).click()
            expect(page.get_by_role('button',name='Publish to production',exact=True)).to_be_visible()
            assert len(cli_calls)==1
            page.get_by_role('button',name='Publish to production',exact=True).click()
            expect(page.get_by_role('button',name='https://build2.site.pages.dev',exact=True)).to_be_visible()
            assert len(cli_calls)==2 and cli_calls[1]['production']
            page.get_by_label('Cloudflare custom domain',exact=True).fill('www.example.com')
            page.get_by_role('button',name='Add domain',exact=True).click()
            expect(page.get_by_text('www.example.com — pending',exact=True)).to_be_visible()
            page.screenshot(path=str(EVIDENCE/'deploy.png'))
            page.set_viewport_size({'width':700,'height':1000})
            assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth + 2')
            page.screenshot(path=str(EVIDENCE/'deploy-narrow.png'))
            saved=db.with_session(store.get_project,project['id'])
            assert saved['vercel_project_id']=='v-old' and saved['cloudflare_project_name']
            assert not errors and not blocked,(errors,blocked)
            browser.close()
    (EVIDENCE/'results.json').write_text(json.dumps({'created':created,'mutations':mutations,'cli_calls':cli_calls,'errors':errors,'external_requests':blocked},indent=2))
    cloudflare.TRANSPORT=None;db.reset();config.set_data_dir(None)
print('PASS: Cloudflare settings, website creation, existing Vercel site linking, preview/production confirmation, domains and narrow layout.')
