const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const ts = require('../../frontend/node_modules/typescript')
const source = fs.readFileSync('frontend/src/components/ProjectDocument.tsx', 'utf8')
const compiled = ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText

test('load, edit, failed save, navigation draft recovery, and successful save', async () => {
  let states = [], cursor = 0, effects = [], fail = true
  const saves = []
  const mod = { exports: {} }
  const api = {
    projectDocument: async () => ({ content: '# Original', version: 'v1', exists: true }),
    saveProjectDocument: async (...args) => { saves.push(args); if (fail) throw Error('Changed on disk'); return { content: args[1], version: 'v2', exists: true } },
  }
  vm.runInNewContext(compiled, { exports: mod.exports, window: { addEventListener() {}, removeEventListener() {} }, require: name => {
    if (name === 'react') return { useState: initial => { const i = cursor++; if (!(i in states)) states[i] = initial; return [states[i], value => { states[i] = typeof value === 'function' ? value(states[i]) : value }] }, useEffect: fn => effects.push(fn) }
    if (name === '../api') return { api, errMsg: e => e.message }
    if (name === 'react/jsx-runtime') return require('../../frontend/node_modules/react/jsx-runtime')
    throw Error(name)
  } })
  const render = () => { cursor = 0; effects = []; const nodes = []; const walk = v => { if (Array.isArray(v)) return v.forEach(walk); if (!v || typeof v !== 'object') return; nodes.push(v); walk(v.props?.children) }; walk(mod.exports.ProjectDocument({ projectId: 7 })); return nodes }
  const click = (nodes, label) => nodes.find(n => n.type === 'button' && n.props.children === label).props.onClick()
  const tick = () => new Promise(resolve => setImmediate(resolve))
  render(); effects[0](); await tick()
  let nodes = render()
  assert(nodes.some(n => n.type === 'pre' && n.props.children === '# Original'))
  click(nodes, 'Edit'); nodes = render()
  nodes.find(n => n.type === 'textarea').props.onChange({ target: { value: '# Draft' } })
  click(render(), 'Save'); await tick()
  nodes = render()
  assert(nodes.some(n => n.props.role === 'alert' && n.props.children === 'Changed on disk'))
  assert.equal(nodes.find(n => n.type === 'textarea').props.value, '# Draft')
  states = []; nodes = render() // remount after switching projects
  assert.equal(nodes.find(n => n.type === 'textarea').props.value, '# Draft')
  fail = false; click(nodes, 'Save'); await tick(); nodes = render()
  assert(nodes.some(n => n.type === 'pre' && n.props.children === '# Draft'))
  assert.deepEqual(saves[1], [7, '# Draft', 'v1'])
  assert(!nodes.some(n => n.type === 'textarea'))
})
