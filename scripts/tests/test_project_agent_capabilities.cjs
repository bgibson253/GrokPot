const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const ts = require('../../frontend/node_modules/typescript')
const source = fs.readFileSync(require.resolve('../../frontend/src/components/ProjectAgentCapabilities.tsx'), 'utf8')
const compiled = ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText
const mod = { exports: {} }
vm.runInNewContext(compiled, { exports: mod.exports, require: name => {
  if (name === 'react') return { useState: () => ['', () => {}] }
  if (name === '../tools') return { entryKinds: row => row.kinds ?? [] }
  if (name === 'react/jsx-runtime') return require('../../frontend/node_modules/react/jsx-runtime')
  throw Error(name)
}})
const render = () => {
  const changes = []
  const tree = mod.exports.ProjectAgentCapabilities({
    agent: { name: 'Builder', skills: ['review'], disabled_tools: [], custom_tools: [] }, kind: 'worker',
    skills: [{ slug: 'review', name: 'Review', enabled: true, scope: 'assigned' }, { slug: 'global', name: 'Global', enabled: true, scope: 'all' }],
    tools: { builtin: [{name:'read_file'}, {name:'admin_only', kinds:['administrator']}, {name:'blocked'}], disabled:['blocked'],
      custom:[{slug:'extra',name:'Extra',enabled:true,scope:'assigned'}, {slug:'forced',name:'Forced',enabled:true,scope:'all'}] },
    onChange: patch => changes.push(JSON.parse(JSON.stringify(patch))),
  })
  const nodes = []
  const walk = value => { if (Array.isArray(value)) return value.forEach(walk); if (!value || typeof value !== 'object') return; nodes.push(value); walk(value.props?.children) }
  walk(tree)
  return { changes, inputs: nodes.filter(n => n.type === 'input' && n.props.type === 'checkbox') }
}
test('selectors update independent lists and respect global and agent-kind restrictions', () => {
  const { changes, inputs } = render()
  assert.equal(inputs.length, 6) // administrator-only tool is excluded
  assert.equal(inputs[1].props.disabled, true)
  assert.equal(inputs[3].props.disabled, true)
  assert.equal(inputs[3].props.checked, false)
  assert.equal(inputs[5].props.disabled, true)
  assert.equal(inputs[5].props.checked, true)
  inputs[0].props.onChange({target:{checked:false}})
  inputs[2].props.onChange({target:{checked:false}})
  inputs[4].props.onChange({target:{checked:true}})
  assert.deepEqual(changes, [{skills:[]}, {disabled_tools:['read_file']}, {custom_tools:['extra']}])
})
