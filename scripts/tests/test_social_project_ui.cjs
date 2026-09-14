// Exercise real component handlers without launching Chromium (sandbox blocks Mach IPC).
const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const ts = require('../../frontend/node_modules/typescript')

const nodes = t => !t || typeof t !== 'object' ? [] : Array.isArray(t) ? t.flatMap(nodes) : [t, ...nodes(t.props?.children)]
const text = t => Array.isArray(t) ? t.map(text).join(' ') : t && typeof t === 'object' ? text(t.props?.children) : t == null || typeof t === 'boolean' ? '' : String(t)
const same = (a, b) => assert.equal(JSON.stringify(a), JSON.stringify(b))
const role = (key, name, template = key) => ({ key, name, template, role: `${name} role`, responsibilities: ['Work'], first_task: 'Start work', skills: [], tools: [] })
const engineer = role('engineer', 'Engineer')
const writer = role('writer', 'Writer')
const starters = [
  { id: 'website', title: 'Website', integrations: ['github', 'vercel'], lead: role('agent-0', 'Web Engineer'), agents: [role('agent-1', 'QA')], deliverables: [], risks: [] },
  { id: 'content', title: 'Content campaign', integrations: ['social'], lead: role('agent-0', 'Strategist'), agents: [role('agent-1', 'Writer')], deliverables: [], risks: [] },
  { id: 'custom', title: 'Custom project', integrations: ['social'], lead: engineer, agents: [], agent_options: [engineer, writer], deliverables: [], risks: [] },
]
function harness({ response = { id: 12, name: 'Draft project' } } = {}) {
  const slots = []; let cursor = 0, effects = [], dirty = true, tree
  const react = {
    useState(initial) { const index = cursor++; if (!(index in slots)) slots[index] = typeof initial === 'function' ? initial() : initial; return [slots[index], value => { const next = typeof value === 'function' ? value(slots[index]) : value; if (!Object.is(next, slots[index])) { slots[index] = next; dirty = true } }] },
    useRef(initial) { return react.useState({ current: initial })[0] },
    useMemo(fn, deps) { const index = cursor++; if (!slots[index] || deps.some((d, i) => !Object.is(d, slots[index].deps[i]))) slots[index] = { deps, value: fn() }; return slots[index].value },
    useCallback(fn, deps) { return react.useMemo(() => fn, deps) },
    useEffect(fn, deps) { const index = cursor++; if (!slots[index] || deps.some((d, i) => !Object.is(d, slots[index][i]))) { slots[index] = deps; effects.push(fn) } },
  }
  let social = { exists: true, locked: false, accounts: [{ id: 'one', provider: 'youtube', handle: 'UC1', display_name: 'My channel' }], providers: [{ id: 'youtube', label: 'YouTube', limitations: 'Channel comments only' }] }
  const requests = [], opened = [], settings = []
  const api = { projectStarters: async () => starters, githubStatus: async () => ({ configured: false }), vercelStatus: async () => ({ configured: false }), socialState: async () => social,
    skills: async () => [], tools: async () => ({ builtin: [], custom: [], disabled: [] }),
    createGuidedProject: async req => { requests.push(req); return response } }
  const AccountsTab = () => null
  const module = { exports: {} }
  const code = ts.transpileModule(fs.readFileSync(require.resolve('../../frontend/src/components/NewProjectDialog.tsx'), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022 },
  }).outputText
  const jsx = (type, props) => ({ type, props })
  vm.runInNewContext(code, { URL, module, exports: module.exports, require(name) {
    if (name === 'react') return react
    if (name === 'react/jsx-runtime') return { jsx, jsxs: jsx }
    if (name === '../api') return { api, optional: promise => promise, errMsg: e => e.message }
    if (name === './settings/AccountsTab') return { AccountsTab }
    if (name === '../skills') return { normalizeSkills: rows => ({ list: rows }) }
    if (name === './ProjectAgentCapabilities') return { ProjectAgentCapabilities: () => null }
    throw Error(`unexpected import: ${name}`)
  } })
  const render = () => { cursor = 0; effects = []; dirty = false; tree = module.exports.NewProjectDialog({ onCreated: p => opened.push(p), onClose() {}, onOpenSettings: s => settings.push(s) }); effects.forEach(fn => fn()); return tree }
  const settle = async () => { for (let i = 0; i < 10; i++) { if (dirty) render(); await new Promise(resolve => setImmediate(resolve)); if (!dirty) return } throw Error('render did not settle') }
  const find = predicate => { const result = nodes(tree).find(predicate); assert.ok(result, 'Expected component node'); return result }
  const button = label => find(n => n.type === 'button' && text(n).trim() === label)
  const click = async label => { button(label).props.onClick(); await settle() }
  const change = async (id, value) => { find(n => n.props?.id === id).props.onChange({ target: { value } }); await settle() }
  const checkbox = async (label, checked) => { find(n => n.type === 'input' && n.props['aria-label'] === label).props.onChange({ target: { checked } }); await settle() }
  const starter = async id => { find(n => n.type === 'button' && n.props.className?.startsWith('np-starter') && text(n).includes(starters.find(s => s.id === id).title)).props.onClick(); await settle() }
  return { settle, find, click, change, checkbox, starter, requests, opened, settings, AccountsTab, button, text: () => text(tree), lock() { social = { ...social, locked: true, accounts: [] } } }
}

test('Custom template selection, renaming and grant choices produce exactly the reviewed payload', async () => {
  const h = harness(); await h.settle(); await h.starter('custom')
  const label = h.find(n => n.type === 'label' && text(n).trim() === 'Writer')
  nodes(label).find(n => n.type === 'input').props.onChange({ target: { checked: true } }); await h.settle()
  h.find(n => n.type === 'input' && n.props['aria-label'] === 'Name for writer').props.onChange({ target: { value: 'Channel Writer' } }); await h.settle()
  await h.change('np-name', 'Draft project'); await h.change('np-goal', 'Make a campaign')
  await h.checkbox('Channel Writer may use UC1', true)
  await h.click('Connect or unlock accounts')
  same(h.find(n => n.type === h.AccountsTab).props.agents, [])
  await h.click('Done connecting — refresh accounts')
  assert.equal(h.find(n => n.props?.id === 'np-name').props.value, 'Draft project')
  await h.click('Create project')
  same(h.requests[0].custom_agents, [
    { key: 'engineer', name: 'Engineer', template: 'engineer', skills: [], disabled_tools: [], custom_tools: [] },
    { key: 'writer', name: 'Channel Writer', template: 'writer', skills: [], disabled_tools: [], custom_tools: [] },
  ])
  same(h.requests[0].social_accounts, [{ account_id: 'one', agent_keys: ['writer'] }])
  assert.equal(h.opened.length, 1)
})

test('switching starter clears grants so similarly keyed roles never inherit permission', async () => {
  const h = harness(); await h.settle(); await h.starter('content')
  await h.checkbox('Writer may use UC1', true)
  await h.starter('website')
  assert.ok(h.text().includes('Set up GitHub')); assert.ok(h.text().includes('Set up Vercel'))
  await h.change('np-name', 'Draft project'); await h.change('np-goal', 'Build a website')
  await h.click('Create project')
  same(h.requests[0].social_accounts, [])
  assert.equal(h.requests[0].vercel, true)
})

test('a vault lock with selections blocks submission until the user clears or restores them', async () => {
  const h = harness(); await h.settle(); await h.starter('content')
  await h.checkbox('Writer may use UC1', true)
  await h.change('np-name', 'Draft project'); await h.change('np-goal', 'Campaign')
  h.lock(); await h.click('Refresh accounts'); await h.click('Create project')
  assert.equal(h.requests.length, 0)
  assert.match(h.text(), /Unlock the social vault/)
  await h.click('Clear unavailable account selections'); await h.click('Create project')
  same(h.requests[0].social_accounts, [])
})

test('late attachment warning opens the already-created project without a duplicate POST', async () => {
  const h = harness({ response: { id: 12, name: 'Draft project', social_note: 'Accounts were not attached.' } })
  await h.settle(); await h.change('np-name', 'Draft project'); await h.change('np-goal', 'Website')
  await h.click('Create project')
  assert.match(h.text(), /Accounts were not attached/)
  assert.equal(h.opened.length, 0)
  await h.click('Open created project')
  assert.equal(h.requests.length, 1); assert.equal(h.opened[0].id, 12)
})


test('reference links validate before POST, preserve the draft and submit distinct URLs', async () => {
  const h = harness(); await h.settle()
  await h.change('np-name', 'Video references'); await h.change('np-goal', 'Produce a tutorial')
  const setLinks = async value => {
    h.find(n => n.type === 'textarea' && n.props['aria-label'] === 'Website and video reference links').props.onChange({ target: { value } })
    await h.settle()
  }
  await setLinks('javascript:alert(1)'); await h.click('Create project')
  assert.equal(h.requests.length, 0); assert.match(h.text(), /valid HTTP or HTTPS/)
  await setLinks(' https://youtube.com/watch?v=example\nhttps://vimeo.com/123\nhttps://youtube.com/watch?v=example ')
  await h.starter('content'); await h.click('Create project')
  same(h.requests[0].reference_urls, ['https://youtube.com/watch?v=example', 'https://vimeo.com/123'])
  same(h.requests[0].social_accounts, [])
  assert.equal(h.requests[0].goal, 'Produce a tutorial')
})
