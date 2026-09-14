import { useSyncExternalStore } from 'react'
import { settleStream, streamDelta, type PendingStreams } from './streamState'
let streams: PendingStreams = {}
const listeners = new Map<number, Set<() => void>>()
const sequences = new Map<number, number>()
function advance(agentId: number, seq: number) {
  sequences.delete(agentId); sequences.set(agentId, seq)
  if (sequences.size > 100) sequences.delete(sequences.keys().next().value!)
}
function publish(next: PendingStreams) {
  const previous = streams; streams = next
  for (const [id, callbacks] of listeners) if (previous[id] !== next[id]) callbacks.forEach((fn) => fn())
}
export const liveStream = {
  delta: (event: Record<string, unknown>) => {
    const agentId = Number(event.agent_id), seq = Number(event.seq)
    if (seq <= (sequences.get(agentId) ?? -1)) return
    const next = streamDelta(streams, event)
    if (next !== streams) { advance(agentId, seq); publish(next) }
  },
  settle: (agentId: number, taskId?: number | null, seq?: number) => {
    if (seq != null && Number.isSafeInteger(seq) && seq >= 0) {
      if (seq <= (sequences.get(agentId) ?? -1)) return
      advance(agentId, seq)
    }
    publish(settleStream(streams, agentId, taskId))
  },
  snapshot: (agentId: number) => streams[agentId] ?? null,
  reset: () => { sequences.clear(); publish({}) },
}
export function useStream(agentId: number) {
  return useSyncExternalStore((fn) => {
    const callbacks = listeners.get(agentId) ?? new Set(); callbacks.add(fn); listeners.set(agentId, callbacks)
    return () => { callbacks.delete(fn); if (!callbacks.size) listeners.delete(agentId) }
  }, () => liveStream.snapshot(agentId))
}
