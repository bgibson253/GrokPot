const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const ts = require('../../frontend/node_modules/typescript')
const flush = () => new Promise(resolve => setImmediate(resolve))
const rows = [{ id: 'acme/skills', full_name: 'acme/skills', name: 'Skills', repo_url: 'https://github.com/acme/skills', stars: 4200, sources: ['github'], topics: [] }]
const collection = { name: 'Skills', kind: 'collection', install: 'collection', actions: [], warnings: [], candidates: [
  { name: 'writing', path: 'skills/writing', kind: 'skill' },
  { name: 'research', path: 'skills/research', kind: 'skill' },
] }
const item = { name: 'Writing', kind: 'skill', install: 'skill', actions: ['create'], warnings: [], token: 'reviewed', descriptor: 'Fixture instructions' }

function fixture({ kind = 'skill', searchImpl, previewImpl } = {}) {
  let cursor = 0
  const slots = [], effects = [], cleanup = [], calls = []
  const equal = (a, b) => a && b && a.length === b.length && a.every((v, i) => v === b[i])
  const react = {
    useState(initial) { const i = cursor++; if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial; return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value }] },
    useRef(initial) { return react.useState({ current: initial })[0] },
    useId() { return react.useState('fixture')[0] },
    useCallback(fn, deps) { const i = cursor++; if (!equal(slots[i]?.deps, deps)) slots[i] = { fn, deps }; return slots[i].fn },
    useEffect(fn, deps) { const i = cursor++; if (!equal(slots[i], deps)) { slots[i] = deps; effects.push(fn) } },
  }
  const jsx = (type, props) => ({ type, props })
  const importer = {
    capabilities: async () => ({ sources: ['registry', 'file'], formats: ['skill.md'], maxBytes: 2097152 }),
    registrySearch: async (...args) => { calls.push(['search', ...args]); return searchImpl ? searchImpl(...args) : { query: args[0], results: rows, warnings: [], github_connected: true } },
    registryPreview: async (...args) => { calls.push(['preview', ...args]); return previewImpl ? previewImpl(...args) : args[3] ? item : collection },
    installMcp: async (...args) => { calls.push(['installMcp', ...args]); return { message: 'Added server disabled.', server: { id: 'fixture' } } },
    commit: async (...args) => { calls.push(['commit', ...args]); return 'Imported Writing as a disabled skill.' },
  }
  const module = { exports: {} }
  const code = ts.transpileModule(fs.readFileSync(require.resolve('../../frontend/src/components/settings/ExtensionImportPanel.tsx'), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022 },
  }).outputText
  vm.runInNewContext(code, { module, exports: module.exports, AbortController, TextEncoder, HTMLElement: class {}, document: { activeElement: null },
    require(name) {
      if (name === 'react') return react
      if (name === 'react/jsx-runtime') return { jsx, jsxs: jsx }
      if (name === '../../api') return { api: { skills: async () => [], tools: async () => [] }, errMsg: e => e.message }
      if (name === '../../extensionImporter') return { extensionImporter: importer, ImportError: class extends Error {} }
      if (name === '../../extensionImport') return { sourceLabel: source => source.url }
      return {}
    },
  })
  const props = { registry: true, registryKind: kind, onCancel() {}, onDone() {} }
  const render = () => { cursor = 0; const tree = module.exports.ExtensionImportPanel(props); while (effects.length) cleanup.push(effects.shift()()); return tree }
  function nodes(tree) { if (!tree || typeof tree !== 'object') return []; if (Array.isArray(tree)) return tree.flatMap(nodes); return [tree, ...nodes(tree.props?.children)] }
  function text(tree) { if (tree == null) return ''; if (typeof tree !== 'object') return String(tree); if (Array.isArray(tree)) return tree.map(text).join(''); return text(tree.props?.children) }
  const find = predicate => nodes(render()).find(predicate)
  const button = label => find(n => n.type === 'button' && text(n) === label)
  return { render, calls, find, button, text, unmount: () => cleanup.forEach(fn => fn?.()) }
}

test('opening either tab loads popular repositories, with no preview or install', async () => {
  for (const kind of ['tool', 'skill']) {
    const f = fixture({ kind }); f.render(); await flush()
    assert.equal(f.calls.length, 1)
    assert.equal(f.calls[0][0], 'search'); assert.equal(f.calls[0][1], '')
    assert.equal(f.calls[0][2], kind === 'skill' ? 'github' : 'all')
    assert.equal(f.calls[0][4], kind)
    assert.match(f.text(f.render()), /Popular repositories/)
    assert.ok(f.button('Review'))
  }
})

test('review, filter, choose exact folder, return, and confirm an import', async () => {
  const f = fixture(); f.render(); await flush()
  f.button('Review').props.onClick(); await flush()
  assert.ok(f.button('Review writing')); assert.ok(f.button('Review research'))
  assert.equal(f.button('Download and import'), undefined)
  f.find(n => n.type === 'input' && n.props.placeholder === 'Filter by name or folder…').props.onChange({ target: { value: 'WRIT' } })
  assert.ok(f.button('Review writing')); assert.equal(f.button('Review research'), undefined)
  f.button('Review writing').props.onClick(); await flush()
  assert.equal(f.calls.at(-1)[4], 'skills/writing')
  assert.equal(f.button('Download and import').props.disabled, true)
  f.button('Back to repository items').props.onClick()
  assert.ok(f.button('Review writing')); assert.equal(f.button('Review research'), undefined)
  f.button('Review writing').props.onClick(); await flush()
  f.find(n => n.type === 'input' && n.props.type === 'checkbox').props.onChange({ target: { checked: true } })
  assert.equal(f.button('Download and import').props.disabled, false)
  f.button('Download and import').props.onClick(); await flush()
  assert.equal(f.calls.filter(c => c[0] === 'commit').length, 1)
  assert.match(f.text(f.render()), /Import complete/)
})

test('a cancelled popular load cannot replace a later search', async () => {
  let resolve
  const first = new Promise(yes => { resolve = yes })
  const f = fixture({ searchImpl: q => q ? Promise.resolve({ query: q, results: [], warnings: [], github_connected: true }) : first })
  f.render(); await flush()
  f.button('Cancel search').props.onClick()
  f.find(n => n.props?.['aria-label'] === 'Search query').props.onChange({ target: { value: 'research' } })
  f.find(n => n.type === 'form').props.onSubmit({ preventDefault() {} }); await flush()
  resolve({ query: '', results: rows, warnings: [], github_connected: true }); await flush()
  assert.match(f.text(f.render()), /No results for “research”/)
  assert.doesNotMatch(f.text(f.render()), /acme\/skills/)
  assert.equal(f.calls.length, 2)
})

test('rate limit failures retain a retryable browser and close aborts the request', async () => {
  const f = fixture({ searchImpl: async () => { throw new Error('GitHub rate limit reached') } })
  f.render(); await flush()
  assert.match(f.text(f.render()), /GitHub rate limit reached/)
  assert.equal(f.button('Show popular').props.disabled, false)
  f.find(n => n.type === 'form').props.onSubmit({ preventDefault() {} }); await flush()
  assert.equal(f.calls.length, 2)
  f.unmount()
  assert.equal(f.calls.at(-1)[3].aborted, true)
  assert.equal(f.calls.filter(c => c[0] === 'commit').length, 0)
})


test('selecting a repository opens its review and exposes installation for skills and MCP tools', async () => {
  for (const kind of ['skill', 'tool']) {
    const preview = kind === 'skill' ? item : { ...item, kind: 'mcp', install: 'mcp', server: { id: 'fixture' } }
    const f = fixture({ kind, previewImpl: async () => preview }); f.render(); await flush()
    f.find(n => n.type === 'input' && n.props['aria-label'] === 'acme/skills').props.onChange()
    await flush()
    assert.equal(f.calls.filter(c => c[0] === 'preview').length, 1)
    assert.equal(f.find(n => n.type === 'fieldset').props.hidden, true)
    const label = kind === 'skill' ? 'Download and import' : 'Add server (disabled)'
    assert.equal(f.button(label).props.disabled, true)
    f.find(n => n.type === 'input' && n.props.type === 'checkbox').props.onChange({ target: { checked: true } })
    assert.equal(f.button(label).props.disabled, false)
    f.button(label).props.onClick(); await flush()
    assert.equal(f.calls.filter(c => c[0] === (kind === 'skill' ? 'commit' : 'installMcp')).length, 1)
    assert.match(f.text(f.render()), /Import complete/)
  }
})

test('failed selection stays retryable and back navigation restores search results', async () => {
  let attempts = 0
  const f = fixture({ previewImpl: async () => { if (!attempts++) throw new Error('Source unavailable'); return item } })
  f.render(); await flush()
  f.find(n => n.type === 'input' && n.props['aria-label'] === 'acme/skills').props.onChange(); await flush()
  assert.match(f.text(f.render()), /Source unavailable/)
  assert.equal(f.find(n => n.type === 'fieldset').props.hidden, false)
  f.button('Review').props.onClick(); await flush()
  f.button('Back to source').props.onClick()
  assert.equal(f.find(n => n.type === 'fieldset').props.hidden, false)
  assert.ok(f.button('Review'))
  assert.equal(f.calls.filter(c => c[0] === 'commit').length, 0)
})
