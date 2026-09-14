const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const path = require('node:path')
const ts = require('../../frontend/node_modules/typescript')
let now = Date.now(), state, effect, interval
const day = 86400000, end = now + 30 * day
const data = new Map(), events = new Map()
const runtime = { jsx:(type,props) => ({type,props}), jsxs:(type,props) => ({type,props}) }
const window = {
  localStorage: {getItem:k => data.get(k), removeItem:k => data.delete(k)},
  addEventListener:(k,f) => events.set(k,f), removeEventListener:k => events.delete(k),
  setInterval:f => { interval=f; return 1 }, clearInterval:() => { interval=null },
  dispatchEvent:e => events.get(e.type)?.(),
}
const document = {addEventListener:window.addEventListener, removeEventListener:window.removeEventListener}
const react = {useState:fn => [state ??= fn(), value => {state=value}], useEffect:fn => {effect=fn}}
function compile(file, dependencies) {
  const mod={exports:{}}
  vm.runInNewContext(ts.transpileModule(fs.readFileSync(path.resolve(__dirname,'../../frontend/src',file),'utf8'), {compilerOptions:{module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.ReactJSX}}).outputText, {
    module:mod, exports:mod.exports, window, document, Number, Event,
    Date:class extends Date {static now(){return now}},
    require:n => n==='react/jsx-runtime'?runtime:n==='react'?react:dependencies[n],
  })
  return mod.exports
}
const expiry=compile('components/settings/KeyExpiry.tsx', {'../../storage':{loadJson:(k,f)=>data.has(k)?JSON.parse(data.get(k)):f}})
const {KeyExpiryWarnings}=compile('components/KeyExpiryWarnings.tsx', {
  './ModelPicker':{normalizeProviders:m=>m?.providers??[]}, './settings/KeyExpiry':expiry,
})
const models={providers:[{id:'test',name:'Test',configured:true,accounts:[]}]}
let managed
const render=()=>KeyExpiryWarnings({models,onManage:id=>{managed=id}})
const flatten=n=>!n||typeof n!=='object'?[]:[n,...[n.props?.children].flat(Infinity).flatMap(flatten)]
data.set(expiry.expiryStorageKey('test'),JSON.stringify({days:'30',expiresAt:end}))
assert.equal(render(),null)
const cleanup=effect()
now+=23*day; interval()
let nodes=flatten(render())
assert.equal(nodes[0].props.role,'status')
assert.match(JSON.stringify(nodes),/7 days left/)
nodes.find(n=>n.type==='button').props.onClick()
assert.equal(managed,'test')
now+=7*day; events.get('focus')()
assert.match(JSON.stringify(render()),/Expired/)
expiry.clearKeyExpiry('test')
assert.equal(render(),null)
models.providers[0].accounts=[{id:'second',label:'Work',configured:true,is_default:false,key_expires_at:new Date(now+day).toISOString()}]
assert.match(JSON.stringify(render()),/Test · Work/)
models.providers[0].accounts[0].configured=false
assert.equal(render(),null)
cleanup(); assert.equal(interval,null); assert.equal(events.size,0)
console.log('Passed app-wide timer/focus warnings, action routing, reset, named-account metadata, disconnected filtering and cleanup.')
