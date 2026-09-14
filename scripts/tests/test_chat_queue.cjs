const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const ts = require('../../frontend/node_modules/typescript')

// Render the real component with controlled hook state and a delayed transport.
// Effects are disabled so these tests never contact a running GrokPot instance.
function fixture() {
  let index = 0, resolve, reject
  const states = []
  const response = new Promise((yes, no) => { resolve = yes; reject = no })
  const react = {
    useState(initial) { const i = index++; if (!(i in states)) states[i] = typeof initial === 'function' ? initial() : initial; return [states[i], value => { states[i] = typeof value === 'function' ? value(states[i]) : value }] },
    useRef(value) { return react.useState({ current: value })[0] },
    useEffect() {}, useMemo: fn => fn(), useCallback: fn => fn, memo: fn => fn,
  }
  const jsx = (type, props) => ({ type, props })
  let menuItems = []
  const cancellations = []
  const api = { agentChat: () => response, cancelTask: async id => {
    cancellations.push(id)
    return { id, agent_id: 3, status: 'cancelled' }
  } }
  const module = { exports: {} }
  const code = ts.transpileModule(fs.readFileSync(require.resolve('../../frontend/src/components/AgentConsole.tsx'), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022 },
  }).outputText
  vm.runInNewContext(code, { exports: module.exports, module, Map, Set, Date,
    require(name) {
      if (name === './ContextMenu') return { useContextMenu: () => ({ menu: null, open: (_event, items) => { menuItems = items } }) }
      if (name === 'react') return react
      if (name === 'react/jsx-runtime') return { jsx, jsxs: jsx }
      if (name === '../api') return { api, errMsg: e => e.message }
      if (name === '../dailyUX') return { useDailyUX: () => ({ resyncEpoch: 0 }), useAgentFailure: () => null }
      if (name === '../storage') return { KEYS: {}, loadJson: (_key, fallback) => fallback }
      if (name === '../drafts') return { loadDraft: () => '', saveDraft() {} }
      if (name === '../rollback') return { useRollback: () => ({}) }
      if (name === '../format') return { clockTime: () => '12:00' }
      if (name === '../hooks/useTimeline') return { useTimeline: traces => traces.map(trace => ({ key: `t${trace.id}`, trace })) }
      return new Proxy({}, { get: (_target, key) => key })
    },
  })
  const props = { agent: { id: 3, name: 'Engineer', status: 'green' }, liveTraces: [], tasks: [], onGoToConcierge() {} }
  const render = () => { index = 0; return module.exports.AgentConsole(props) }
  function nodes(tree) { if (!tree || typeof tree !== 'object') return []; if (Array.isArray(tree)) return tree.flatMap(nodes); return [tree, ...nodes(tree.props?.children)] }
  const find = (tree, predicate) => nodes(tree).find(predicate)
  const pending = tree => nodes(tree).filter(n => n.props?.className?.includes('tr-pending'))
  const enter = text => { find(render(), n => n.type === 'textarea').props.onChange({ target: { value: text } }); find(render(), n => n.type === 'button' && n.props.children === 'Send').props.onClick() }
  return { render, find, pending, enter, resolve, reject, props, api, cancellations, deleteRow: row => { row.props.onContextMenu({}); menuItems[0].onSelect() }, traceRow: trace => module.exports.TraceRow({ trace, agentName: props.agent.name }) }
}
const flush = () => new Promise(resolve => setImmediate(resolve))

test('busy chat shows text and yellow border before acceptance, then reconciles by task ID', async () => {
  const f = fixture()
  f.enter('Please do this next')
  let rows = f.pending(f.render())
  assert.equal(rows.length, 1)
  assert.match(JSON.stringify(rows), /Please do this next/)
  assert.match(JSON.stringify(rows), /waiting for the agent to finish/)
  const task = { id: 50, agent_id: 3, title: 'Message from you', instructions: 'Please do this next', status: 'queued' }
  f.resolve({ queued: true, task_id: 50, task })
  await flush()
  rows = f.pending(f.render())
  assert.equal(rows.length, 1)
  assert.equal(rows[0].props['data-task-id'], 50)
  f.props.tasks = [{ ...task, status: 'running' }]
  f.props.liveTraces = [{ id: 99, agent_id: 3, task_id: 50, kind: 'user', content: task.instructions }]
  assert.equal(f.pending(f.render()).length, 0)
})

test('a queued live event arriving before acceptance never duplicates the optimistic row', () => {
  const f = fixture()
  f.enter('Next')
  f.props.tasks = [{ id: 50, agent_id: 3, title: 'Message from you', instructions: 'Next', status: 'queued' }]
  assert.equal(f.pending(f.render()).length, 1)
})

test('failed submission restores draft and removes the optimistic waiting row', async () => {
  const f = fixture()
  f.enter('Keep this text')
  f.reject(new Error('Network error'))
  await flush()
  assert.equal(f.pending(f.render()).length, 0)
  assert.equal(f.find(f.render(), n => n.type === 'textarea').props.value, 'Keep this text')
})

test('reopening a chat renders its persisted queued tasks in yellow', () => {
  const f = fixture()
  f.props.tasks = [{ id: 12, agent_id: 3, title: 'Message from you', instructions: 'Earlier request', status: 'queued' }]
  assert.equal(f.pending(f.render()).length, 1)
})


test('receipt turns the waiting row green before the transcript arrives', () => {
  const f = fixture()
  const task = { id: 50, agent_id: 3, title: 'Message from you', instructions: 'Next', status: 'running' }
  f.props.tasks = [task]
  let row = f.find(f.render(), n => n.props?.['data-task-id'] === 50)
  assert.match(row.props.className, /tr-received/)
  assert.doesNotMatch(row.props.className, /tr-pending/)
  assert.match(JSON.stringify(row), /Received/)
  // A start event is sufficient even if the task list still has a queued snapshot.
  f.props.tasks = [{ ...task, status: 'queued' }]
  f.props.liveTraces = [{ id: 98, agent_id: 3, task_id: 50, kind: 'task_start' }]
  row = f.find(f.render(), n => n.props?.['data-task-id'] === 50)
  assert.match(row.props.className, /tr-received/)
  assert.equal(f.pending(f.render()).length, 0)
  // The persisted user trace keeps the received appearance after queue replacement.
  const trace = { id: 99, agent_id: 3, task_id: 50, kind: 'user', content: 'Next' }
  f.props.liveTraces.push(trace)
  assert.equal(f.find(f.render(), n => n.props?.['data-task-id'] === 50), undefined)
  row = f.traceRow(trace)
  assert.match(row.props.className, /tr-received/)
  assert.match(JSON.stringify(row), /Received/)
})


test('right-click delete cancels the exact queued prompt and hides stale task snapshots', async () => {
  const f = fixture()
  f.props.tasks = [12, 13].map(id => ({ id, agent_id: 3, title: 'Message from you', instructions: 'Same text', status: 'queued' }))
  f.deleteRow(f.pending(f.render())[0])
  await flush()
  assert.deepEqual(f.cancellations, [12])
  assert.equal(f.pending(f.render()).length, 1)
  assert.equal(f.pending(f.render())[0].props['data-task-id'], 13)
})

test('delete before acknowledgement cancels as soon as the task ID arrives', async () => {
  const f = fixture()
  f.enter('Delete me')
  f.deleteRow(f.pending(f.render())[0])
  assert.equal(f.cancellations.length, 0)
  f.resolve({ task_id: 50, task: { id: 50, agent_id: 3, instructions: 'Delete me', status: 'queued' } })
  await flush()
  assert.deepEqual(f.cancellations, [50])
  assert.equal(f.pending(f.render()).length, 0)
})

test('failed deletion keeps the prompt visible and reports the error', async () => {
  const f = fixture()
  f.props.tasks = [{ id: 12, agent_id: 3, instructions: 'Keep visible', status: 'queued' }]
  f.api.cancelTask = async () => { throw new Error('Offline') }
  f.deleteRow(f.pending(f.render())[0])
  await flush()
  assert.equal(f.pending(f.render()).length, 1)
  assert.match(JSON.stringify(f.render()), /Could not delete prompt: Offline/)
})

test('received prompts do not offer queue deletion', () => {
  const f = fixture()
  f.props.tasks = [{ id: 12, agent_id: 3, status: 'running' }]
  assert.equal(f.find(f.render(), n => n.props?.['data-task-id'] === 12).props.onContextMenu, undefined)
})
