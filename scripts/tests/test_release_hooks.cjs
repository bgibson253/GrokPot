'use strict'
const {test} = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const os = require('node:os')
const crypto = require('node:crypto')
const {execFileSync, spawnSync} = require('node:child_process')
const {pathToFileURL} = require('node:url')
const root = path.resolve(__dirname, '../..')
const main = fs.readFileSync(path.join(root, 'electron/main.js'), 'utf8')

test('Electron file check refuses missing or stale binaries without importing the package', () => {
  const {check} = require('../electron-check.cjs')
  const fixture = fs.mkdtempSync(path.join(os.tmpdir(), 'agentdesk-electron-check-'))
  try {
    const directory = path.join(fixture, 'node_modules/electron')
    fs.mkdirSync(path.join(directory, 'dist'), {recursive:true})
    fs.writeFileSync(path.join(fixture, 'package.json'), JSON.stringify({devDependencies:{electron:'44.3.0'}}))
    fs.writeFileSync(path.join(directory, 'package.json'), JSON.stringify({version:'44.3.0',main:'index.js'}))
    fs.writeFileSync(path.join(directory, 'index.js'), 'throw new Error("unexpected import/download")')
    assert.throws(()=>check(fixture, 'linux'), /ENOENT/)
    fs.writeFileSync(path.join(directory, 'path.txt'), 'electron')
    fs.writeFileSync(path.join(directory, 'dist/version'), '33.4.11')
    fs.writeFileSync(path.join(directory, 'dist/electron'), 'fixture executable', {mode:0o755})
    assert.throws(()=>check(fixture, 'linux'), /binary version/)
    fs.writeFileSync(path.join(directory, 'dist/version'), '44.3.0')
    assert.equal(check(fixture, 'linux'), '44.3.0')
    fs.writeFileSync(path.join(directory, 'path.txt'), '../../outside')
    assert.throws(()=>check(fixture, 'linux'), /path does not match/)
    fs.writeFileSync(path.join(directory, 'path.txt'), 'electron')
    fs.unlinkSync(path.join(directory, 'dist/electron'))
    assert.throws(()=>check(fixture, 'linux'), /ENOENT/)
  } finally { fs.rmSync(fixture, {recursive:true, force:true}) }
})

test('vendored skill hash uses sorted path records, tolerates JSON key order, and detects drift', async () => {
  const {inventory} = await import(pathToFileURL(path.join(root, 'scripts/skills-verify.mjs')))
  const fixture = fs.mkdtempSync(path.join(os.tmpdir(), 'agentdesk-skills-test-'))
  try {
    const bundle = path.join(fixture, '.agents/skills/example')
    fs.mkdirSync(path.join(bundle, 'references'), {recursive:true})
    fs.mkdirSync(path.join(fixture, 'scripts'))
    fs.writeFileSync(path.join(bundle, 'SKILL.md'), 'example')
    fs.writeFileSync(path.join(bundle, 'references/a.txt'), 'reference')
    const actual = inventory(bundle)
    const records = Object.keys(actual.files).sort().map(p=>p+'\0'+actual.files[p]+'\n').join('')
    assert.equal(actual.computedHash, crypto.createHash('sha256').update(records).digest('hex'))
    fs.writeFileSync(path.join(fixture,'skills-lock.json'),JSON.stringify({version:2,algorithm:'sha256-path-nul-filehash-lf-v1',skills:{example:{packageVersion:'1.0.0',computedHash:actual.computedHash,files:Object.fromEntries(Object.entries(actual.files).reverse())}}}))
    const cli = path.join(fixture,'scripts/skills-verify.mjs')
    fs.copyFileSync(path.join(root,'scripts/skills-verify.mjs'),cli)
    execFileSync(process.execPath,[cli])
    fs.appendFileSync(path.join(bundle,'SKILL.md'),'tamper')
    assert.equal(spawnSync(process.execPath,[cli]).status,1)
    const alias = path.join(fixture,'alias')
    fs.symlinkSync(bundle,alias,process.platform === 'win32' ? 'junction' : 'dir')
    assert.throws(()=>inventory(alias),/real directory/)
  } finally { fs.rmSync(fixture,{recursive:true,force:true}) }
})

function launcher(env, exists, health = null, electron = {}, platform = 'darwin') {
  const exits = [], requests = [], spawns = []
  const app = {isPackaged:true, getPath:()=>'/profile', setPath:()=>{}, setName:()=>{}, getVersion:()=> '0.5.0', whenReady:()=> ({then:()=>{}}), on:()=>{}, exit:c=>exits.push(c)}
  const modules = {
    electron:{app, ipcMain:{handle:()=>{}}, ...electron},
    'node:child_process':{spawn:(...args)=>spawns.push(args), spawnSync:(...args)=>{spawns.push(args);return {status:0}}},
    'node:fs':{existsSync:exists},
    'node:http':{},
    'node:path':path.posix,
    './speech':{installSpeech:()=>{}}
  }
  const context = vm.createContext({
    require: n=>modules[n], __dirname:'/fixture/electron',
    process:{env, resourcesPath:'/fixture/resources', platform, on:()=>{}},
    console:{log:()=>{}}, setTimeout, clearTimeout
  })
  vm.runInContext(main, context)
  vm.runInContext('fetchHealth = async () => fixtureHealth; postJson = async (...args) => fixtureRequests.push(args)', Object.assign(context, {fixtureHealth:health, fixtureRequests:requests}))
  return {context, exits, requests, spawns}
}

test('GrokPot keeps the existing Electron profile before startup', () => {
  const calls = []
  const app = {
    getPath:key=>{assert.equal(key, 'appData'); return '/profile'},
    setPath:(...args)=>calls.push(args), setName:name=>calls.push(['name', name]),
    getVersion:()=> '0.5.0', on:()=>{},
    whenReady:()=>{calls.push(['ready']); return {then:()=>{}}},
  }
  launcher({}, ()=>false, null, {app})
  assert.deepEqual(calls, [['userData', '/profile/AgentDesk'], ['name', 'GrokPot'], ['ready']])
  const pkg = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'))
  assert.equal(pkg.productName, 'GrokPot')
  assert.equal(pkg.build.productName, 'GrokPot')
  assert.equal(pkg.build.appId, 'com.agentdesk.app')
})

test('Copy link handles asynchronous Electron 44 clipboard rejection', async () => {
  let handler, items
  const writes = []
  const state = launcher({}, ()=>false, null, {
    clipboard:{writeText:async text=>{writes.push(text); throw new Error('clipboard unavailable')}},
    Menu:{buildFromTemplate:template=>{items=template; return {popup:()=>{}}}}
  })
  state.context.target = {webContents:{on:(_event, callback)=>{handler=callback}}}
  vm.runInContext('installContextMenu(target)', state.context)
  handler({}, {linkURL:'https://example.com',isEditable:false})
  await assert.doesNotReject(items.find(item=>item.label==='Copy link').click())
  assert.deepEqual(writes, ['https://example.com'])
})

test('read-only Select All selects only the right-clicked chat body', async () => {
  let handler, items, script
  const state = launcher({}, ()=>false, null, {
    Menu:{buildFromTemplate:template=>{items=template; return {popup:()=>{}}}}
  })
  state.context.target = {webContents:{
    on:(_event, callback)=>{handler=callback},
    executeJavaScript:source=>{script=source; return Promise.resolve(true)},
  }}
  vm.runInContext('installContextMenu(target)', state.context)
  handler({}, {linkURL:'', selectionText:'', isEditable:false, x:37, y:91})
  const selectAll = items.find(item=>item.label==='Select All')
  assert.ok(selectAll)
  await selectAll.click()
  assert.match(script, /elementFromPoint\(x, y\)/)
  assert.match(script, /\.msg, \.tr, \.act, \.tr-wrap, \.run-trace/)
  assert.match(script, /:scope > \.msg-body, :scope > \.tr-body/)
  assert.match(script, /\[role="log"\]/)
  assert.match(script, /main, aside, nav/)
  assert.doesNotMatch(script, /document\.body/)
  assert.match(script, /\[x, y\] = \[37,91\]/)

  const body = {name:'body'}
  const entry = {name:'entry', querySelector:selector=>{
    assert.equal(selector, ':scope > .msg-body, :scope > .tr-body')
    return body
  }}
  const chat = {name:'chat'}
  const selected = []
  const selection = {removeAllRanges:()=>selected.splice(0), addRange:range=>selected.push(range.node)}
  const result = vm.runInNewContext(script, {
    document:{
      elementFromPoint:(x, y)=>({closest:selector=>{
        assert.deepEqual([x, y], [37, 91])
        assert.match(selector, /\.msg/)
        // The message entry is found first; the containing chat log must not
        // become the selection target.
        return entry
      }}),
      createRange:()=>({selectNodeContents(node){this.node=node}}),
    },
    window:{getSelection:()=>selection},
  })
  assert.equal(result, true)
  assert.deepEqual(selected, [body])
})

test('read-only Select All keeps bodyless transcript entries selectable', () => {
  let script
  const state = launcher({}, ()=>false)
  state.context.selectTarget = {webContents:{
    executeJavaScript:source=>{script=source; return Promise.resolve(true)},
  }}
  vm.runInContext('selectContextSection(selectTarget, 4, 8)', state.context)
  const entry = {name:'entry', querySelector:()=>null}
  const selected = []
  const result = vm.runInNewContext(script, {
    document:{
      elementFromPoint:()=>({closest:selector=>selector.includes('.msg') ? entry : null}),
      createRange:()=>({selectNodeContents(node){this.node=node}}),
    },
    window:{getSelection:()=>({removeAllRanges:()=>{}, addRange:range=>selected.push(range.node)})},
  })
  assert.equal(result, true)
  assert.deepEqual(selected, [entry])
})

test('editable Select All keeps Electron field-scoped behavior', () => {
  let handler, items
  const state = launcher({}, ()=>false, null, {
    Menu:{buildFromTemplate:template=>{items=template; return {popup:()=>{}}}}
  })
  state.context.target = {webContents:{on:(_event, callback)=>{handler=callback}}}
  vm.runInContext('installContextMenu(target)', state.context)
  handler({}, {linkURL:'', selectionText:'draft', isEditable:true, x:1, y:2})
  assert.ok(items.some(item=>item.role==='selectAll'))
  assert.equal(items.some(item=>item.label==='Select All'), false)
})

test('launcher prioritizes explicit Python, then relocated runtime, then development fallback', () => {
  for (const [env, available, expected] of [
    [{AGENTDESK_PYTHON:'/explicit/python'}, [], '/explicit/python'],
    [{}, ['/fixture/resources/python/bin/python3'], '/fixture/resources/python/bin/python3'],
    [{}, ['/fixture/resources/backend/.venv/bin/python'], '/fixture/resources/backend/.venv/bin/python'],
    [{}, [], 'python3']
  ]) {
    const state = launcher(env, p=>available.includes(p))
    assert.equal(vm.runInContext('findPython()', state.context), expected)
  }
})

test('release smoke refuses an occupied port without requesting shutdown or starting another backend', async () => {
  for (const version of ['0.5.0', 'old']) {
    const state = launcher({AGENTDESK_RELEASE_SMOKE:'1'}, ()=>false, {ok:true,version})
    await vm.runInContext('bootOnce()', state.context)
    assert.deepEqual(state.exits, [2])
    assert.deepEqual(state.requests, [])
    assert.deepEqual(state.spawns, [])
  }
})

function hook(filename, env, entries = [], platform = 'darwin', host = platform) {
  const calls=[], writes=[]
  const modules = {
    'node:fs':{existsSync:()=>true, writeFileSync:(...a)=>writes.push(a)},
    'node:path':path.posix,
    'node:child_process':{execFileSync:(...a)=>calls.push(a)},
    '@electron/asar':{listPackage:()=>entries},
    './python.cjs':{findPython:()=>'/python'},
    'builder-util':{Arch:{1:'x64',3:'arm64'}}
  }
  const context = vm.createContext({module:{exports:{}}, require:n=>modules[n], process:{env,execPath:'/node',platform:host,arch:'arm64'}})
  vm.runInContext(fs.readFileSync(path.join(root,'scripts',filename),'utf8'),context)
  return {run:()=>context.module.exports({electronPlatformName:platform,arch:3,packager:{projectDir:'/project',appInfo:{productFilename:'GrokPot'},getResourcesDir:out=>platform==='darwin'?path.posix.join(out,'GrokPot.app/Contents/Resources'):path.posix.join(out,'resources')},appOutDir:'/out'}), calls,writes}
}

test('beforePack requires seed verification and explicit runtime choice', async () => {
  const absent=hook('before-pack.cjs', {})
  await assert.rejects(absent.run(), /Release needs/)
  assert.ok(absent.calls.some(c=>c[1].includes('/project/scripts/release_seed.py')))
  const dev=hook('before-pack.cjs', {AGENTDESK_EXTERNAL_PYTHON:'1'})
  await dev.run()
  assert.equal(dev.calls.length,3)
})

test('afterPack relocates and verifies runtime, labels artifact, and refuses duplicate app resources', async () => {
  const runtime=hook('after-pack.cjs', {AGENTDESK_PYTHON_BUNDLE:'/runtime'})
  await runtime.run()
  assert.ok(runtime.calls[0][1].includes('--execute'))
  assert.ok(runtime.calls[0][1].includes('/out/GrokPot.app/Contents/Resources/python'))
  assert.equal(JSON.parse(runtime.writes[0][1]).mode,'bundled')
  const dev=hook('after-pack.cjs', {})
  await dev.run()
  assert.equal(JSON.parse(dev.writes[0][1]).mode,'external-python-required')
  await assert.rejects(hook('after-pack.cjs',{},['/backend/agentdesk/app.py']).run(),/Duplicate/)
  await assert.rejects(hook('after-pack.cjs',{},['\\backend\\agentdesk\\app.py'],'win32').run(),/Duplicate/)
  await assert.rejects(hook('after-pack.cjs',{},['\\frontend\\dist\\index.html'],'win32').run(),/Duplicate/)
})


test('Windows launcher selects python.exe and Scripts venv; Linux uses bin/python3', () => {
  for (const [platform, available, expected] of [
    ['win32', ['/fixture/resources/python/python.exe'], '/fixture/resources/python/python.exe'],
    ['win32', ['/fixture/resources/backend/.venv/Scripts/python.exe'], '/fixture/resources/backend/.venv/Scripts/python.exe'],
    ['win32', ['/fixture/resources/python/bin/python3'], 'python'],
    ['linux', ['/fixture/resources/python/bin/python3'], '/fixture/resources/python/bin/python3'],
  ]) {
    const state = launcher({}, p=>available.includes(p), null, {}, platform)
    assert.equal(vm.runInContext('findPython()', state.context), expected)
  }
})

test('native Windows/Linux packaging uses resources and passes target validation without bash', async () => {
  for (const platform of ['win32', 'linux']) {
    const before = hook('before-pack.cjs', {AGENTDESK_EXTERNAL_PYTHON:'1'}, [], platform)
    await before.run()
    assert.equal(before.calls[2][0], '/python')
    const after = hook('after-pack.cjs', {AGENTDESK_PYTHON_BUNDLE:'/runtime'}, [], platform)
    await after.run()
    assert.equal(after.calls[0][0], '/python')
    assert.ok(after.calls[0][1].includes('/out/resources/python'))
    assert.ok(after.calls[0][1].includes(platform))
    assert.ok(after.calls[0][1].includes('--arch'))
  }
  await assert.rejects(hook('before-pack.cjs', {}, [], 'win32', 'darwin').run(), /native runner/)
})

test('Windows shutdown terminates the owned backend process tree', () => {
  const state = launcher({}, ()=>false, null, {}, 'win32')
  state.context.fixtureChild = {pid:1738, kill:()=>{throw new Error('tree termination should succeed')}, once:()=>{}}
  vm.runInContext('backend = fixtureChild; stopBackend(); stopBackend()', state.context)
  assert.equal(state.spawns.length, 1)
  assert.equal(state.spawns[0][0], 'taskkill')
  assert.deepEqual(Array.from(state.spawns[0][1]), ['/PID', '1738', '/T', '/F'])
  assert.equal(state.spawns[0][2].windowsHide, true)
})

test('packaged smoke isolates the Electron profile from the installed application', () => {
  const paths = []
  const app = {getPath:()=>'/profile',setName:()=>{},setPath:(...args)=>paths.push(args),getVersion:()=> '0.5.0',
    whenReady:()=>({then:()=>{}}),on:()=>{}}
  launcher({AGENTDESK_RELEASE_SMOKE:'1',AGENTDESK_DATA_DIR:'/smoke-data'}, ()=>false, null, {app})
  assert.deepEqual(paths, [['userData', '/smoke-data/electron-profile']])
})
