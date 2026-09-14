const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const ts = require('../../frontend/node_modules/typescript')
const source = fs.readFileSync(require('node:path').resolve(__dirname, '../../frontend/src/components/settings/KeyExpiry.tsx'), 'utf8')
const data = new Map()
let stored = null
const mod = { exports: {} }
const runtime = { jsx: (type, props) => ({ type, props }), jsxs: (type, props) => ({ type, props }) }
vm.runInNewContext(ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText, {
  module: mod, exports: mod.exports, Date, Number, Event: class {},
  window: { localStorage: { setItem: (k,v) => data.set(k,v), removeItem: k => data.delete(k) }, dispatchEvent() {} },
  require: name => name === 'react/jsx-runtime' ? runtime : name === 'react' ? {
    useEffect() {}, useState: initial => [typeof initial === 'function' ? initial() : initial, () => {}],
  } : { loadJson: (k, fallback) => stored ?? (data.has(k) ? JSON.parse(data.get(k)) : fallback) },
})
const { expiryLabel, expiryStorageKey, clearKeyExpiry, KeyExpiry } = mod.exports
const now = Date.now(), day = 86400000
assert.equal(expiryLabel(now + day, now), '1 day left')
assert.equal(expiryLabel(now + day + 1, now), '2 days left')
assert.equal(expiryLabel(now, now), 'Expired · 0 days left')
assert.equal(expiryLabel(now - day, now), 'Expired · 0 days left')
const flatten = node => !node || typeof node !== 'object' ? [] : [node, ...[node.props?.children].flat(Infinity).flatMap(flatten)]
const render = (extra={}) => flatten(KeyExpiry({provider:'test',label:'Test', ...extra}))
let select = render().find(n => n.type === 'select')
assert.ok(select)
select.props.onChange({ target:{value:'30'} })
let record = JSON.parse(data.get(expiryStorageKey('test')))
assert.equal(record.days, '30')
assert.ok(Math.abs(record.expiresAt - now - 30 * day) < 5000)
assert.equal(render().find(n => n.type === 'select').props.value, '30')
assert.equal(render({expiresAt: new Date(now + day).toISOString()}).some(n => n.type === 'select'), false)
assert.equal(render({expiresAt:'bad date'}).some(n => n.type === 'select'), true)
select.props.onChange({ target:{value:'never'} })
assert.equal(JSON.parse(data.get(expiryStorageKey('test'))).expiresAt, null)
assert.notEqual(expiryStorageKey('test','other'), expiryStorageKey('test'))
clearKeyExpiry('test')
assert.equal(data.size, 0)
stored = { days:'bad', expiresAt:'wrong' }
assert.equal(render().find(n => n.type === 'select').props.value, '')
console.log('Passed expiry boundaries, provider metadata, invalid metadata/storage, dropdown persistence, no expiry, account isolation, replacement reset.')
stored = null
const { keyExpiryWarning } = mod.exports
const setExpiry = (provider, account, end) => data.set(expiryStorageKey(provider, account), JSON.stringify({days:'30', expiresAt:end}))
setExpiry('test', 'default', now + 30 * day)
assert.equal(keyExpiryWarning('test', 'default', null, now), null)
assert.equal(keyExpiryWarning('test', 'default', null, now + 23 * day - 1), null)
assert.equal(keyExpiryWarning('test', 'default', null, now + 23 * day).label, '7 days left')
assert.equal(keyExpiryWarning('test', 'default', null, now + 29 * day).label, '1 day left')
assert.equal(keyExpiryWarning('test', 'default', null, now + 30 * day).label, 'Expired · 0 days left')
assert.equal(keyExpiryWarning('test', 'other', null, now + 30 * day), null)
assert.equal(keyExpiryWarning('test', 'default', new Date(now + 40 * day).toISOString(), now + 30 * day), null)
assert.equal(keyExpiryWarning('test', 'default', 'invalid', now + 23 * day).estimated, true)
clearKeyExpiry('test')
assert.equal(keyExpiryWarning('test', 'default', null, now + 30 * day), null)
console.log('Passed 30-day countdown, 7-day warning threshold, expiry, account isolation, reported-date precedence and reset.')
