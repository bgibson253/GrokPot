import { useMemo, useRef } from 'react'
import { mergeTimeline, type ChatRow } from '../timelineRows'
import type { Message, Trace } from '../types'
export function useTimeline(traces: Trace[], messages: Message[]) {
  const previous = useRef<ChatRow[]>([])
  return useMemo(() => {
    const rows = mergeTimeline(previous.current, traces, messages)
    previous.current = rows
    return rows
  }, [traces, messages])
}
