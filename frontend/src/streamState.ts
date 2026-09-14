/** Ephemeral text only; persisted transcript rows remain authoritative. */
export interface PendingText { agentId: number; taskId: number | null; seq: number; text: string; startedAt: number; truncated: boolean; streamId?: string; status: 'streaming' | 'complete' | 'incomplete' }
export type PendingStreams = Record<number, PendingText>
export const STREAM_TEXT_CAP = 100_000
export function streamDelta(state: PendingStreams, event: Record<string, unknown>, now = Date.now()): PendingStreams {
  const agentId = Number(event.agent_id), seq = Number(event.seq)
  if (!Number.isSafeInteger(agentId) || agentId < 1 || !Number.isSafeInteger(seq) || seq < 0 || event.kind !== 'assistant' || typeof event.text !== 'string') return state
  const taskId = event.task_id == null ? null : Number(event.task_id)
  if (taskId !== null && (!Number.isSafeInteger(taskId) || taskId < 1)) return state
  const streamId = typeof event.stream_id === 'string' ? event.stream_id : undefined
  const previous = state[agentId]
  // Frozen Backend contract uses a global durable sequence, including across attempts.
  if (previous && seq <= previous.seq) return state
  const same = previous?.taskId === taskId && previous?.streamId === streamId
  const append = same && event.reset !== true
  const status = event.status === 'complete' || event.status === 'incomplete' ? event.status : 'streaming'
  // A late chunk must not restart a closed attempt. A reset starts a new preview.
  if (append && previous.status !== 'streaming' && status === 'streaming') return state
  const text = (append ? previous.text : '') + event.text
  const next: PendingStreams = { ...state, [agentId]: { agentId, taskId, streamId, seq, status, text: text.slice(-STREAM_TEXT_CAP), startedAt: append ? previous.startedAt : now, truncated: (append && previous.truncated) || text.length > STREAM_TEXT_CAP } }
  // A malformed/unbounded roster must not grow the ephemeral cache indefinitely.
  const ids = Object.keys(next)
  if (ids.length > 100) delete next[Number(ids[0])]
  return next
}
export function settleStream(state: PendingStreams, agentId: number, taskId?: number | null): PendingStreams {
  if (!state[agentId] || (taskId != null && state[agentId].taskId !== taskId)) return state
  const next = { ...state }; delete next[agentId]; return next
}
