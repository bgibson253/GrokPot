import test from 'node:test'
import assert from 'node:assert/strict'
import { build } from 'esbuild'
const built=await build({entryPoints:['src/extensionImporter.ts'],bundle:true,write:false,format:'esm',platform:'node'})
const {extensionImporter:adapter}=await import('data:text/javascript;base64,'+Buffer.from(built.outputFiles[0].text).toString('base64'))
const caps=await adapter.capabilities()
const valid={contract_version:1,kind:'skill',name:'Fixture',can_import:true,preview_token:'opaque',descriptor:'normalized',files:[{path:'SKILL.md',bytes:10,sha256:'abc'}]}
let calls=[]
function mock(body,status=200){calls=[];globalThis.localStorage={getItem:()=> 'fixture-token'};globalThis.fetch=async(path,init)=>{calls.push({path,init});return new Response(JSON.stringify(body),{status})}}
const preview=source=>adapter.preview(source,caps,new AbortController().signal)
test('raw skill and tool use authenticated binary preview only',async()=>{
 for(const name of ['SKILL.md','TOOL.md','package.zip','signed.adpkg']){
 mock(valid);const file=new File(['test'],name);const p=await preview({file})
 assert.equal(calls.length,1);assert.equal(calls[0].path,'/api/skills/import/preview')
 assert.equal(calls[0].init.body,file);assert.equal(calls[0].init.headers['X-Import-Filename'],name)
 assert.equal(calls[0].init.headers.Authorization,'Bearer fixture-token');assert.equal(p.descriptor,'normalized')
 }
})
test('paste URL and folder preserve source bytes in contract forms',async()=>{
 for(const [source,expected] of [[{text:'hello'},{text:'hello',filename:'SKILL.md'}],[{text:'---\nkind: http\n---\nx'},{text:'---\nkind: http\n---\nx',filename:'TOOL.md'}],[{url:'https://example.com/x'},{url:'https://example.com/x'}]]){
 mock(valid);await preview(source);assert.deepEqual(JSON.parse(calls[0].init.body),expected)
 }
 mock(valid);const file=new File(['é'],'SKILL.md');Object.defineProperty(file,'webkitRelativePath',{value:'folder/SKILL.md'})
 await preview({files:[file]});assert.deepEqual(JSON.parse(calls[0].init.body),{files:[{path:'folder/SKILL.md',content_base64:Buffer.from('é').toString('base64')}]})
})
test('duplicates and unsupported signed packages have no commit action',async()=>{
 for(const code of ['duplicate','unsupported_permissions']){
 mock({...valid,can_import:false,preview_token:null,signature_verified:code==='unsupported_permissions',errors:[{code,message:'Blocked',retryable:false}]})
 const p=await preview({text:'x'});assert.deepEqual(p.actions,[]);await assert.rejects(adapter.commit(p,'create'));assert.equal(calls.length,1)
 }
})
test('all validation/missing-route errors preserve code and never fall back',async()=>{
 for(const [code,status] of [['executable_content',400],['invalid_signature_or_trust',400],['preview_expired',409],['missing',404],['missing',405],['validator_unavailable',503]]){
 mock({detail:{code,message:'Rejected',retryable:false}},status)
 await assert.rejects(preview({text:'x'}),e=>e.code===code);assert.equal(calls.length,1)
 }
})
test('commit transmits only approved token and confirms disabled installation',async()=>{
 mock(valid);const p=await preview({text:'x'})
 await assert.rejects(adapter.commit(p,'replace'));assert.equal(calls.length,1)
 mock({contract_version:1,status:'installed',enabled:false,kind:'skill',record:{name:'Fixture'},notification_pending:true})
 assert.match(await adapter.commit(p,'create'),/disabled skill/)
 assert.equal(calls[0].path,'/api/skills/import/commit');assert.deepEqual(JSON.parse(calls[0].init.body),{preview_token:'opaque',approved:true})
})
test('folder count/size and aborted previews make no request',async()=>{
 mock(valid);await assert.rejects(preview({files:[]}));await assert.rejects(preview({files:Array(129).fill(new File(['x'],'x.md'))}))
 const controller=new AbortController();controller.abort();await assert.rejects(adapter.preview({text:'x'},caps,controller.signal));assert.equal(calls.length,0)
})

test('repository collections never offer installation until an exact folder is reviewed',async()=>{
 const repo={name:'Skills',repo_url:'https://github.com/acme/skills'}
 mock({contract_version:1,kind:'collection',install:'collection',name:'Skills',candidates:[{name:'writing',path:'skills/writing',kind:'skill'}]})
 const collection=await adapter.registryPreview(repo,new AbortController().signal,'skill')
 assert.equal(collection.install,'collection');assert.deepEqual(collection.actions,[])
 assert.deepEqual(collection.candidates,[{name:'writing',path:'skills/writing',kind:'skill'}])
 await assert.rejects(adapter.commit(collection,'create'))
 mock({...valid,install:'skill'})
 const preview=await adapter.registryPreview(repo,new AbortController().signal,'skill','skills/writing')
 assert.deepEqual(JSON.parse(calls[0].init.body),{repo_url:repo.repo_url,kind:'skill',path:'skills/writing'})
 assert.deepEqual(preview.actions,['create'])
})

test('popular repository browsing sends an empty query and explicit kind without installing',async()=>{
 for(const kind of ['tool','skill']){
  mock({contract_version:1,query:'',source:'github',results:[],warnings:[],github_connected:false})
  await adapter.registrySearch('', 'github', new AbortController().signal, kind)
  assert.equal(calls.length,1)
  const url=new URL(calls[0].path,'https://agentdesk.test')
  assert.equal(url.searchParams.get('q'),'')
  assert.equal(url.searchParams.get('kind'),kind)
  assert.equal(calls[0].init.method,'GET')
 }
})
