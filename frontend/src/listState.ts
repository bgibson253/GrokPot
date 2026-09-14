import type { Message } from './types'
/** Keep a bounded global tail plus a bounded tail for the open project. */
export function boundedMessages(rows: Message[], projectId: number | null, cap = 500): Message[] {
  const sorted = [...new Map(rows.map((row) => [row.id, row])).values()].sort((a, b) => a.id - b.id)
  const tail = sorted.slice(-cap)
  if (projectId == null) return tail
  return [...new Map([...sorted.filter((row) => row.project_id === projectId).slice(-cap), ...tail].map((row) => [row.id, row])).values()].sort((a, b) => a.id - b.id)
}
