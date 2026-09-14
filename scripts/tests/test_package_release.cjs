'use strict'
const {test} = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const source = fs.readFileSync(path.join(__dirname, '../package-release.cjs'), 'utf8')
function run(platform, args, env = {}, bundleExists = true) {
  const calls = [], errors = [], module = {exports:{}}
  const requireMock = name => ({
    'node:fs': {existsSync:()=>bundleExists}, 'node:path':path,
    'node:child_process': {spawnSync:(...args)=>{calls.push(args);return {status:0}}},
    './python.cjs':{findPython:()=>'/python'},
  })[name]
  requireMock.resolve = ()=>'/builder'
  requireMock.main = module
  const processMock = {platform, env, execPath:'/node', argv:['node','release',...args]}
  vm.runInNewContext(source, {require:requireMock,module,__dirname:'/source/scripts',process:processMock,console:{error:value=>errors.push(value)}})
  return {calls,errors,process:processMock}
}

test('missing signing credentials and a foreign target fail before changing release inputs', () => {
  for (const [platform,args,error] of [['darwin',['--signed'],/Developer ID/],['win32',['--signed'],/WIN_CSC_LINK/],['linux',['--mac'],/native OS/]]) {
    const result = run(platform,args)
    assert.equal(result.process.exitCode,1)
    assert.match(result.errors[0],error)
    assert.equal(result.calls.length,0)
  }
})

test('missing runtime and unexpected publishing arguments fail before build', () => {
  const missing = run('linux',[],{},false)
  assert.equal(missing.calls.length,0)
  assert.match(missing.errors[0],/release:runtime/)
  const unexpected = run('linux',['--publish=always'])
  assert.equal(unexpected.calls.length,0)
  assert.equal(unexpected.process.exitCode,1)
})

test('candidate packaging strips signing secrets and always disables publication', () => {
  for (const platform of ['darwin','win32','linux']) {
    const result = run(platform,[],{CSC_LINK:'fixture',WIN_CSC_LINK:'fixture',CSC_KEY_PASSWORD:'fixture',APPLE_ID:'fixture',AGENTDESK_EXTERNAL_PYTHON:'1'})
    assert.deepEqual(result.errors,[])
    const [,argv,{env}] = result.calls.at(-1)
    assert.equal(argv[argv.indexOf('--publish')+1],'never')
    for (const key of ['CSC_LINK','WIN_CSC_LINK','CSC_KEY_PASSWORD','APPLE_ID','AGENTDESK_EXTERNAL_PYTHON']) assert.equal(env[key],undefined)
    assert.equal(env.AGENTDESK_PUBLIC_RELEASE,'0')
    if (platform==='win32') assert.ok(argv.includes('-c.win.signExecutable=false'))
  }
})

test('signed builds require code signing but still never publish', () => {
  const result=run('darwin',['--signed'],{CSC_LINK:'fixture',APPLE_ID:'fixture',APPLE_APP_SPECIFIC_PASSWORD:'fixture',APPLE_TEAM_ID:'fixture'})
  assert.deepEqual(result.errors,[])
  const [,argv,{env}]=result.calls.at(-1)
  assert.ok(argv.includes('-c.forceCodeSigning=true'))
  assert.equal(argv[argv.indexOf('--publish')+1],'never')
  assert.equal(env.AGENTDESK_PUBLIC_RELEASE,'1')
})

test("Windows candidate overrides exist in the installed builder schema", () => {
  const schema = require("app-builder-lib/scheme.json").definitions.WindowsConfiguration.properties
  const result = run("win32", [])
  const options = result.calls.at(-1)[1].filter(x => x.startsWith("-c.win."))
  for (const option of options) {
    const name = option.slice("-c.win.".length).split("=")[0]
    assert.ok(schema[name], "Unsupported Windows option: " + name)
  }
})
