import { useDailyUX } from '../dailyUX'
import { RequestError } from './RequestState'
import { useEffect, useMemo, useState } from 'react'
import { api, errMsg } from '../api'
import { channelIcon } from './ChatPanel'
import { clockTime } from '../format'
import type { Agent, Message, Project } from '../types'

export function ActivityView({
  project,
  agentsById,
  liveMessages,
}: {
  project: Project
  agentsById: Map<number, Agent>
  liveMessages: Message[]
}) {
  const { resyncEpoch } = useDailyUX()
  const [retry, setRetry] = useState(0)
  const [error, setError] = useState<string | null>(null)
  const [fetched, setFetched] = useState<Message[]>([])
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    let live = true
    setLoading(true)
    setError(null)
    // The component is keyed by project; retain this project's history on retry.
    api
      .messages({ project_id: project.id, limit: 200 })
      .then((res) => {
        if (!live) return
        setFetched(Array.isArray(res) ? res : (res?.messages ?? []))
      })
      .catch((e) => { if (live) setError(`Could not load activity: ${errMsg(e)}`) })
      .finally(() => {
        if (live) setLoading(false)
      })
    return () => {
      live = false
    }
  }, [project.id, resyncEpoch, retry])

  const messages = useMemo(() => {
    const byId = new Map<number, Message>()
    for (const m of fetched) byId.set(m.id, m)
    for (const m of liveMessages) if (m.project_id === project.id) byId.set(m.id, m)
    return Array.from(byId.values()).sort((a, b) => a.id - b.id)
  }, [fetched, liveMessages, project.id])

  const who = (id?: number | null) => (id == null ? 'you' : agentsById.get(id)?.name ?? `#${id}`)

  if (loading && messages.length === 0) return <div className="empty">Loading activity…</div>
  if (messages.length === 0 && error) return <RequestError error={error} retry={() => setRetry((n) => n + 1)} busy={loading} />
  if (messages.length === 0) return <div className="empty">No activity recorded for this project.</div>

  return (
    <div className="activity">
      {error ? <RequestError error={error} retry={() => setRetry((n) => n + 1)} busy={loading} /> : null}
      {loading ? <div role="status">Refreshing activity…</div> : null}
      {messages.map((m) => (
        <div key={m.id} className={`act act-${m.role}`}>
          <div className="act-head">
            <span className="chan" title={m.channel}>
              {channelIcon(m.channel)}
            </span>
            <span className="strong">{who(m.from_agent_id)}</span>
            <span className="muted">→ {who(m.to_agent_id)}</span>
            <span className={`chip chip-role chip-${m.role}`}>{m.role}</span>
            <span className="spacer" />
            <span className="muted small">{clockTime(m.created_at)}</span>
          </div>
          <div className="act-body wrap">{m.content}</div>
        </div>
      ))}
    </div>
  )
}
