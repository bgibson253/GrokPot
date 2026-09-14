import { memo, useEffect, useState } from 'react'
import { useStream } from '../liveStream'
import type { PendingText } from '../streamState'
import { toolTimeline } from '../runDetails'
import type { Trace } from '../types'

export function Elapsed({ start }: { start?: string | number | null }) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => { const id = window.setInterval(() => setNow(Date.now()), 1000); return () => window.clearInterval(id) }, [])
  const time = typeof start === 'number' ? start : Date.parse(start ?? '')
  if (!Number.isFinite(time)) return <span>Timing unavailable</span>
  const seconds = Math.max(0, Math.floor((now - time) / 1000))
  return <span className="elapsed" aria-label={`Elapsed ${seconds} seconds`}>{Math.floor(seconds / 60)}m {seconds % 60}s</span>
}
export const StreamingRow = memo(function StreamingRow({ agentId, name, taskId }: { agentId: number; name: string; taskId?: number }) {
  const stream = useStream(agentId)
  if (!stream || (taskId != null && stream.taskId !== taskId)) return null
  return <StreamPreview stream={stream} name={name} />
})
export function StreamPreview({ stream, name }: { stream: PendingText; name: string }) {
  const writing = stream.status === 'streaming'
  const status = writing ? 'Response in progress' : stream.status === 'incomplete' ? 'Response interrupted' : 'Response received'
  return <div className="tr tr-agent streaming-row" aria-label={`${name}: ${status}`}>
    <div className="tr-who">{name} · {writing ? <>Writing <Elapsed start={stream.startedAt} /></> : status}</div>
    {stream.truncated ? <p>Earlier live text hidden; the completed entry will contain the full response.</p> : null}
    <div className="tr-body" aria-live="off">{stream.text}{writing ? <span className="stream-caret" aria-hidden="true">▍</span> : null}</div>
    <span className="sr-only" role="status">{status}</span>
  </div>
}
export function PendingTools({ traces, running }: { traces: Trace[]; running: boolean }) {
  if (!running) return null
  const pending = toolTimeline(traces).filter((step) => !step.result).slice(-8)
  return pending.length ? <div className="pending-tools" aria-label="Running tools">{pending.map(({ call }) => <div key={call.id}>{call.meta?.tool ?? 'Tool'} · <Elapsed start={call.created_at} /></div>)}</div> : null
}
