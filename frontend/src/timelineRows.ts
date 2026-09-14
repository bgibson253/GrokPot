import type { Message, Trace } from './types'
export type ChatRow = { key: string; at: number; seq: number; trace?: Trace; dm?: Message }
const compare = (a: ChatRow, b: ChatRow) => a.at - b.at || (a.dm ? -1 : 0) - (b.dm ? -1 : 0) || a.seq - b.seq
const time = (iso?: string | null) => Date.parse(iso ?? '') || 0
/** Reuse unchanged rows; sort only new/changed entries before a linear merge. */
export function mergeTimeline(previous: ChatRow[], traces: Trace[], messages: Message[]): ChatRow[] {
  const incoming = new Map<string, Trace | Message>([...traces.map((trace) => [`t${trace.id}`, trace] as const), ...messages.map((message) => [`m${message.id}`, message] as const)])
  const kept = previous.filter((row) => {
    if (incoming.get(row.key) !== (row.trace ?? row.dm)) return false
    incoming.delete(row.key); return true
  })
  if (!incoming.size && kept.length === previous.length) return previous
  const added: ChatRow[] = [...incoming].map(([key, value]) => ({ key, at: time(value.created_at), seq: value.id, ...(key[0] === 't' ? { trace: value as Trace } : { dm: value as Message }) })).sort(compare)
  const result: ChatRow[] = []
  let a = 0, b = 0
  while (a < kept.length && b < added.length) result.push(compare(kept[a], added[b]) <= 0 ? kept[a++] : added[b++])
  return result.concat(kept.slice(a), added.slice(b))
}
