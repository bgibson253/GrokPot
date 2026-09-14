import test from 'node:test'
import assert from 'node:assert/strict'
import { agentFailure, recordTask, snapshotFailures } from '../src/agentState.ts'
import { duration, toolTimeline, mergeTraces } from '../src/runDetails.ts'
import { api, ApiError, optional, WsClient } from '../src/api.ts'

const agent = { id: 4, name: 'Test', kind: 'worker', model: 'mock:model', status: 'red', status_detail: 'Idle' }
const task = (id, status, result = '') => ({ id, agent_id: 4, title: 'Fixture', status, result })
test('failure survives Idle, queued retry, stale completion and snapshot reload; newer success clears it', () => {
  let ledger = recordTask({}, task(10, 'failed', '[failed] provider quota exhausted'))
  assert.equal(agentFailure(agent, ledger).message, 'provider quota exhausted')
  ledger = recordTask(ledger, task(11, 'queued'))
  ledger = recordTask(ledger, task(9, 'done'))
  assert.equal(agentFailure(agent, ledger).task_id, 10)
  assert.equal(agentFailure({ ...agent, status: 'green' }, ledger), null)
  const snapshot = { concierge: null, administrator: null, cron: [], projects: [{ id: 1, agents: [agent], tasks: [task(10, 'failed', 'quota')] }] }
  assert.equal(agentFailure(agent, snapshotFailures({}, snapshot)).message, 'quota')
  ledger = recordTask(ledger, task(11, 'done'))
  assert.equal(agentFailure(agent, ledger), null)
})
test('authoritative last_error and null take precedence; legacy red cause remains visible', () => {
  assert.equal(agentFailure({ ...agent, last_error: { message: 'capacity', task_id: 2 } }, {}).message, 'capacity')
  assert.equal(agentFailure({ ...agent, last_error: null }, recordTask({}, task(9, 'failed'))), null)
  assert.equal(agentFailure({ ...agent, status_detail: 'API 401 invalid key' }, {}).message, 'API 401 invalid key')
  for (const detail of ['Idle', 'Paused', 'Completed', 'Ready']) assert.equal(agentFailure({ ...agent, status_detail: detail }, {}), null)
})
test('parallel tools pair by call id even when results arrive out of order', () => {
  const rows = [
    { id: 1, kind: 'tool_call', meta: { call_id: 'a', tool: 'read' } },
    { id: 2, kind: 'tool_call', meta: { call_id: 'b', tool: 'read' } },
    { id: 3, kind: 'tool_result', meta: { call_id: 'b' } },
    { id: 4, kind: 'tool_result', meta: { call_id: 'a' } },
  ]
  assert.deepEqual(toolTimeline(rows).map((s) => s.result.id), [4, 3])
  assert.equal(toolTimeline(rows.slice(0, 3))[0].result, undefined)
  assert.equal(toolTimeline([{ id: 1, kind: 'tool_call' }, { id: 2, kind: 'tool_result' }])[0].estimated, true)
  const legacy = toolTimeline([{ id: 1, kind: 'tool_call', meta: { call_id: 'legacy', tool: 'read' } }, { id: 2, kind: 'tool_result', meta: { tool: 'read' } }])
  assert.equal(legacy[0].result.id, 2)
  assert.equal(legacy[0].estimated, true)
})
test('invalid timing stays unknown and trace merges deduplicate in chronological order', () => {
  assert.equal(duration(null, null), 'Unavailable')
  assert.equal(duration('invalid', '2026-09-12T00:00:00Z'), 'Unavailable')
  assert.equal(duration('2026-09-12T00:00:00Z', '2026-09-12T00:01:20Z'), '1m 20s')
  assert.equal(duration('2026-09-12T00:00:00Z', '2026-09-12T00:01:59.900Z'), '2m 0s')
  assert.deepEqual(mergeTraces([{ id: 2, content: 'old' }], [{ id: 1 }, { id: 2, content: 'new' }]), [{ id: 1 }, { id: 2, content: 'new' }])
})
test('optional contracts degrade only for unsupported routes, never request/server errors', async () => {
  assert.equal(await optional(Promise.reject(new ApiError(404, 'missing'))), null)
  await assert.rejects(optional(Promise.reject(new ApiError(500, 'server failed'))), /server failed/)
})
test('manual websocket retry closes previous socket, suppresses stale events, and opens a new one', () => {
  const sockets = []
  globalThis.localStorage = { getItem: () => '' }
  globalThis.window = { location: { protocol: 'http:', host: 'fixture.invalid' }, setTimeout, clearTimeout }
  globalThis.WebSocket = class { constructor() { sockets.push(this) } close() { this.closed = true } }
  const states = []
  const client = new WsClient({ onEvent() {}, onStatus: (s) => states.push(s) })
  client.connect(); sockets[0].onopen()
  client.reconnect()
  assert.equal(sockets[0].closed, true)
  assert.equal(sockets[0].onmessage, null)
  assert.equal(sockets.length, 2)
  sockets[1].onopen()
  assert.deepEqual(states, ['connecting', 'open', 'connecting', 'open'])
  client.close()
})

test('read timeouts do not abort slow task mutations', async () => {
  const savedFetch = globalThis.fetch
  const requests = []
  globalThis.fetch = async (path, init) => {
    requests.push({ path, init })
    return { ok: true, text: async () => JSON.stringify({ id: 12 }) }
  }
  try {
    await api.task(12)
    await api.retryTask(12)
    assert.ok(requests[0].init.signal instanceof AbortSignal)
    assert.equal(requests[1].init.signal, undefined)
    assert.equal(requests[1].init.method, 'POST')
  } finally { globalThis.fetch = savedFetch }
})
