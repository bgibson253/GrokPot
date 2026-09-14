const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const ts = require('../../frontend/node_modules/typescript')

function load(file, imports = {}) {
  const module = { exports: {} }
  const jsx = (type, props) => ({ type, props })
  const code = ts.transpileModule(fs.readFileSync(require.resolve(file), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText
  vm.runInNewContext(code, { module, exports: module.exports, require(name) {
    if (name === 'react/jsx-runtime') return { jsx, jsxs: jsx }
    return imports[name] ?? {}
  } })
  return module.exports
}
function nodes(tree) {
  if (!tree || typeof tree !== 'object') return []
  if (Array.isArray(tree)) return tree.flatMap(nodes)
  return [tree, ...nodes(tree.props?.children)]
}
function text(tree) {
  if (Array.isArray(tree)) return tree.map(text).join(' ')
  if (tree && typeof tree === 'object') return text(tree.props?.children)
  return typeof tree === 'string' || typeof tree === 'number' ? String(tree) : ''
}

test('tool tiles show zero, singular, plural, custom counts and unavailable separately', () => {
  const { ToolTile } = load('../../frontend/src/components/ToolTile.tsx', { react: { useState: v => [v, () => {}] } })
  for (const [count, expected] of [[0, '0 uses'], [1, '1 use'], [22, '22 uses'], [undefined, 'Usage unavailable']]) {
    for (const source of ['entry', 'tool']) {
      const item = { name: 'example', title: 'Example', icon: {}, [source]: { use_count: count } }
      const tree = ToolTile({ item, showUsage: true })
      assert.ok(text(tree).includes(expected))
      assert.match(tree.props.className, /f1-tile-with-usage/)
      assert.ok(!text(ToolTile({ item })).includes(expected))
    }
  }
})

test('skills show counts distinct from assignments and refresh after more usage', async () => {
  const states = []
  let index = 0
  let rows = [{ slug: 'example', name: 'Example', scope: 'assigned', used_by: ['Engineer'], use_count: 0 }]
  const react = {
    useState(initial) { const i = index++; if (!(i in states)) states[i] = i === 0 ? rows : initial; return [states[i], v => { states[i] = typeof v === 'function' ? v(states[i]) : v }] },
    useEffect() {}, useCallback: fn => fn, useMemo: fn => fn(),
  }
  const { SkillsTab } = load('../../frontend/src/components/settings/SkillsTab.tsx', {
    react, '../../skills': load('../../frontend/src/skills.ts'),
    '../../api': { api: { skills: async () => rows }, optional: promise => promise },
  })
  const render = () => { index = 0; return SkillsTab({}) }
  assert.match(text(render()), /0 uses/)
  assert.match(text(render()), /assigned to 1 agent/)
  rows = [{ ...rows[0], use_count: 2 }]
  nodes(render()).find(n => n.type === 'button' && text(n) === 'Refresh counts').props.onClick()
  await new Promise(resolve => setImmediate(resolve))
  assert.match(text(render()), /2 uses/)
  rows = [{ ...rows[0], scope: 'all', used_by: ['all agents'] }]
  nodes(render()).find(n => n.type === 'button' && text(n) === 'Refresh counts').props.onClick()
  await new Promise(resolve => setImmediate(resolve))
  assert.match(text(render()), /available to every agent/)
  assert.doesNotMatch(text(render()), /assigned to 1 agent/)
})
