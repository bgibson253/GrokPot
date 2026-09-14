import type { Trace } from './types'

export function duration(start?: string | null, finish?: string | null): string {
  if (!start || !finish) return 'Unavailable'
  const ms = Date.parse(finish) - Date.parse(start)
  if (!Number.isFinite(ms) || ms < 0) return 'Unavailable'
  const seconds = ms / 1000
  const rounded = Math.round(seconds)
  return seconds < 60 ? `${Number(seconds.toFixed(1))}s` : `${Math.floor(rounded / 60)}m ${rounded % 60}s`
}

export interface ToolStep { call: Trace; result?: Trace; estimated: boolean }
/** Match explicit call IDs first. Older traces can only be paired by tool/order. */
export function toolTimeline(traces: Trace[]): ToolStep[] {
  const steps: ToolStep[] = []
  for (const trace of [...traces].sort((a, b) => a.id - b.id)) {
    if (trace.kind === 'tool_call') steps.push({ call: trace, estimated: false })
    if (trace.kind !== 'tool_result') continue
    const id = trace.meta?.call_id
    const step = steps.find((s) => !s.result && s.call.agent_id === trace.agent_id && s.call.task_id === trace.task_id && (id ? s.call.meta?.call_id === id
      : (!trace.meta?.tool || s.call.meta?.tool === trace.meta.tool)))
    if (step) { step.result = trace; step.estimated = !id }
  }
  return steps
}

export function mergeTraces(old: Trace[], incoming: Trace[]): Trace[] {
  const added = [...new Map(incoming.map((trace) => [trace.id, trace])).values()].sort((a, b) => a.id - b.id)
  const rows: Trace[] = []
  let a = 0, b = 0
  while (a < old.length && b < added.length) {
    if (old[a].id < added[b].id) rows.push(old[a++])
    else { if (old[a].id === added[b].id) a += 1; rows.push(added[b++]) }
  }
  return rows.concat(old.slice(a), added.slice(b))
}
