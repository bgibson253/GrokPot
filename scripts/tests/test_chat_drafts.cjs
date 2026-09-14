const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const ts = require('../../frontend/node_modules/typescript')

// Load the real drafts module with a controllable sessionStorage.
function load(storage) {
  const module = { exports: {} }
  const code = ts.transpileModule(fs.readFileSync(require.resolve('../../frontend/src/drafts.ts'), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText
  const context = { exports: module.exports, module, Map }
  if (storage !== undefined) context.sessionStorage = storage
  vm.runInNewContext(code, context)
  return module.exports
}

function memoryStorage() {
  const items = new Map()
  return { getItem: key => (items.has(key) ? items.get(key) : null), setItem: (key, value) => items.set(key, String(value)), removeItem: key => items.delete(key), items }
}

test('a draft typed for one agent is still there after opening another agent and coming back', () => {
  const storage = memoryStorage()
  const { loadDraft, saveDraft } = load(storage)
  assert.equal(loadDraft('agent:3'), '')
  saveDraft('agent:3', 'half-written message')
  saveDraft('agent:4', 'other agent text')
  // Switching agents remounts the console: a fresh mount reads the saved draft.
  assert.equal(loadDraft('agent:3'), 'half-written message')
  assert.equal(loadDraft('agent:4'), 'other agent text')
  assert.equal(storage.getItem('agentdesk.draft.agent:3'), 'half-written message')
})

test('sending clears the draft and a window reload restores an unsent one', () => {
  const storage = memoryStorage()
  const first = load(storage)
  first.saveDraft('concierge', 'ask later')
  first.saveDraft('agent:3', 'sent now')
  first.saveDraft('agent:3', '')
  assert.equal(first.loadDraft('agent:3'), '')
  assert.equal(storage.getItem('agentdesk.draft.agent:3'), null)
  const reloaded = load(storage)
  assert.equal(reloaded.loadDraft('concierge'), 'ask later')
  assert.equal(reloaded.loadDraft('agent:3'), '')
})

test('drafts still work in memory when sessionStorage is missing or throws', () => {
  const none = load(undefined)
  none.saveDraft('agent:1', 'kept')
  assert.equal(none.loadDraft('agent:1'), 'kept')
  const broken = load({ getItem() { throw new Error('denied') }, setItem() { throw new Error('quota') }, removeItem() { throw new Error('denied') } })
  assert.equal(broken.loadDraft('agent:2'), '')
  broken.saveDraft('agent:2', 'still kept')
  assert.equal(broken.loadDraft('agent:2'), 'still kept')
})
