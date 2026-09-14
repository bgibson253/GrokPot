import test from 'node:test'
import assert from 'node:assert/strict'
import { streamDelta, settleStream, STREAM_TEXT_CAP } from '../src/streamState.ts'
import { boundedMessages } from '../src/listState.ts'
import { parseRunQuery, filterRunResults } from '../src/searchQuery.ts'
import { matchHotkey, nextPaletteGroup } from '../src/hotkeys.ts'
import { waitChain, attentionItems } from '../src/attention.ts'
import { toolTimeline, mergeTraces } from '../src/runDetails.ts'

test('stream deltas deduplicate sequence, isolate task/agent, and settle only matching task', () => {
  const delta = (seq, text, task_id = 10, agent_id = 4) => ({ seq, text, task_id, agent_id, kind: 'assistant' })
  let state = streamDelta({}, delta(1, 'Hello'), 100)
  state = streamDelta(state, delta(2, ' world'), 200)
  assert.equal(state[4].text, 'Hello world'); assert.equal(state[4].startedAt, 100)
  assert.equal(streamDelta(state, delta(2, ' duplicate')), state)
  assert.equal(streamDelta(state, delta(1, ' old')), state)
  state = streamDelta(state, delta(3, 'Other', 20, 5))
  assert.equal(settleStream(state, 4, 99), state)
  state = settleStream(state, 4, 10)
  assert.equal(state[4], undefined); assert.equal(state[5].text, 'Other')
  state = streamDelta(state, delta(4, 'Next turn'))
  assert.equal(state[4].text, 'Next turn')
})
test('stream input and memory remain bounded', () => {
  assert.deepEqual(streamDelta({}, { seq: 1, agent_id: -1, text: 'bad', kind: 'assistant' }), {})
  const state = streamDelta({}, { seq: 1, agent_id: 1, kind: 'assistant', text: 'x'.repeat(STREAM_TEXT_CAP + 1) })
  assert.equal(state[1].text.length, STREAM_TEXT_CAP); assert.equal(state[1].truncated, true)
})
test('frozen streaming contract resets previews and closes attempts without completing the task', () => {
  const delta = (seq, text, extra = {}) => ({ seq, text, task_id: 10, agent_id: 4, kind: 'assistant', stream_id: 'attempt-a', ...extra })
  let state = streamDelta({}, delta(100, 'First', { reset: true }), 100)
  state = streamDelta(state, delta(101, ' replacement', { reset: true }), 200)
  assert.equal(state[4].text, ' replacement'); assert.equal(state[4].startedAt, 200)
  state = streamDelta(state, delta(102, ' final', { status: 'complete' }))
  assert.equal(state[4].text, ' replacement final'); assert.equal(state[4].status, 'complete')
  assert.equal(streamDelta(state, delta(103, 'late text')), state)
  state = streamDelta(state, delta(104, 'Retry', { stream_id: 'attempt-b', reset: true }))
  assert.equal(streamDelta(state, delta(103, 'stale attempt', { status: 'incomplete' })), state)
  state = streamDelta(state, delta(105, '', { stream_id: 'attempt-b', status: 'incomplete' }))
  assert.equal(state[4].text, 'Retry'); assert.equal(state[4].status, 'incomplete')
  assert.equal(settleStream(state, 4, 99), state)
  assert.deepEqual(settleStream(state, 4, 10), {})
})
test('message history retains at most 500 global plus 500 selected-project rows', () => {
  const rows = Array.from({ length: 10000 }, (_, id) => ({ id, project_id: id < 3000 ? 1 : 2 }))
  const kept = boundedMessages(rows, 1)
  assert.equal(kept.length, 1000); assert.equal(kept[0].id, 2500); assert.equal(kept.at(-1).id, 9999)
  assert.equal(boundedMessages([...kept, kept.at(-1)], null).length, 500)
})
test('query grammar handles quoted names, apostrophes, durations and rejects invalid filters', () => {
  assert.deepEqual(parseRunQuery('agent:"Front End" project:App kind:error task:12 since:24h "quota exhausted"'), { text: 'quota exhausted', phrases: ['quota exhausted'], agent: 'front end', project: 'app', kind: 'error', task: 12, sinceMs: 86400000 })
  assert.equal(parseRunQuery("can't connect").text, "can't connect")
  for (const value of ['"unclosed', 'task:no', 'since:yesterday', 'task:99999999999999999999', 'unknown:value']) assert.ok(parseRunQuery(value).error, value)
  const rows = [{ id: 1, title: 'assistant', snippet: 'mentions error', agent_id: 4, project_id: 1, kind: 'assistant', task_id: 12, created_at: '2026-09-12T00:00:00Z' }, { id: 2, title: 'error', agent_id: 4, project_id: 1, kind: 'error', task_id: 12, created_at: '2026-09-12T00:00:00Z' }]
  assert.deepEqual(filterRunResults(rows, parseRunQuery('kind:error since:24h agent:Front task:12'), [{ id: 4, name: 'Frontend' }], [], Date.parse('2026-09-12T01:00:00Z')).map((r) => r.id), [2])
})
test('key registry resolves chords, numeric tabs, modifiers and incomplete chords', () => {
  assert.deepEqual(matchHotkey('g'), { chord: 'g' })
  assert.equal(matchHotkey('p', 'g').id, 'project')
  assert.equal(matchHotkey('9').id, 'tabs')
  assert.equal(matchHotkey('mod+k').id, 'search')
  assert.equal(matchHotkey('x', 'g').id, undefined)
})
test('palette Tab moves between run groups, then yields to history controls instead of trapping focus', () => {
  assert.equal(nextPaletteGroup([2, 3], 0, false), 2)
  assert.equal(nextPaletteGroup([2, 3], 1, false), 2)
  assert.equal(nextPaletteGroup([2, 3], 2, false), null)
  assert.equal(nextPaletteGroup([2, 3], 4, true), 0)
  assert.equal(nextPaletteGroup([2, 3], 0, true), null)
  assert.equal(nextPaletteGroup([2], 1, false), null)
  assert.equal(nextPaletteGroup([], 0, false), null)
})
test('attention resolves root approval and handles cycles and missing agents', () => {
  const agents = [ { id: 4, name: 'A', status: 'yellow', waiting_on_agent_id: 5 }, { id: 5, name: 'B', status: 'yellow', waiting_on_agent_id: 6 }, { id: 6, name: 'C', status: 'yellow', status_detail: 'Approval pending' } ]
  const map = new Map(agents.map((a) => [a.id, a]))
  assert.equal(waitChain(agents[0], map).root.id, 6)
  const rows = attentionItems({ state: { projects: [], cron: [] }, agents, approvals: [{ id: 12, agent_id: 6, tool: 'write', reason: 'Check change' }], failures: {}, channels: [], mcp: [], noProvider: false, proposals: 0, runs: [] })
  const root = rows.find((row) => row.key === 'wait:4')
  assert.equal(root.title, 'A blocked by C (via B)'); assert.deepEqual(root.action, { type: 'approval', id: 12 })
  agents[2].waiting_on_agent_id = 4; assert.equal(waitChain(agents[0], map).cycle, true)
  agents[2].waiting_on_agent_id = 99; assert.equal(waitChain(agents[0], map).missing, true)
})
test('tool pairing cannot cross agents or tasks and paged traces keep newest authoritative bytes', () => {
  const rows = [{ id: 1, agent_id: 1, task_id: 1, kind: 'tool_call', meta: { tool: 'read' } }, { id: 2, agent_id: 2, task_id: 2, kind: 'tool_result', meta: { tool: 'read' } }]
  assert.equal(toolTimeline(rows)[0].result, undefined)
  assert.deepEqual(mergeTraces([{ id: 2, content: 'old' }, { id: 4 }], [{ id: 2, content: 'new' }, { id: 1 }, { id: 3 }]).map((row) => row.id), [1, 2, 3, 4])
})

test('incremental mixed timeline preserves unchanged rows, ordering, updates and filtering', async () => {
  const { mergeTimeline } = await import('../src/timelineRows.ts')
  const first = { id: 1, created_at: '2026-09-12T00:00:01Z' }, second = { id: 2, created_at: '2026-09-12T00:00:02Z' }
  const dm = { id: 1, created_at: second.created_at }
  let rows = mergeTimeline([], [first, second], [dm])
  assert.deepEqual(rows.map((row) => row.key), ['t1', 'm1', 't2'])
  assert.equal(mergeTimeline(rows, [first, second], [dm]), rows)
  const prior = rows[0]
  rows = mergeTimeline(rows, [first, { ...second, content: 'updated' }, { id: 3, created_at: '2026-09-12T00:00:00Z' }], [])
  assert.deepEqual(rows.map((row) => row.key), ['t3', 't1', 't2']); assert.equal(rows[1], prior)
  assert.equal(rows[2].trace.content, 'updated')
})
