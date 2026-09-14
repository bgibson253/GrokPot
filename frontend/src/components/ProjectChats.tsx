import { JumpToBottom } from './JumpToBottom'
import { JumpToLatestPrompt } from './JumpToLatestPrompt'
import { useTimeline } from '../hooks/useTimeline'
import { VirtualRows } from './VirtualRows'
import { StreamingRow, PendingTools } from './StreamingRow'
import { useDailyUX } from '../dailyUX'
import { RequestError } from './RequestState'
import { FailureNotice } from './FailureNotice'
import { useEffect, useMemo, useRef, useState } from 'react'
import { api, errMsg } from '../api'
import { CHAT_KINDS, DirectedRow, TraceRow, describeToolCall, isChatTrace, isDirected } from './AgentConsole'
import { AgentLight } from './StatusLight'
import { isLead } from '../leads'
import type { Agent, Message, Project, Trace } from '../types'

/**
 * The project's default view: every agent's chat, merged into one timeline.
 *
 * Each agent reports what it was asked, what it says it is working on, and what
 * it completed — the tool-by-tool stream stays in the agent's own console
 * behind "every step". A strip at the top shows who is busy and on what.
 */
export function ProjectChats({
  project,
  agents,
  liveTraces,
  liveMessages,
  agentsById,
  onOpenAgent,
}: {
  project: Project
  agents: Agent[]
  liveTraces: Trace[]
  /** Live `message` rows; the agent → agent ones are shown in the timeline. */
  liveMessages: Message[]
  agentsById: Map<number, Agent>
  onOpenAgent: (agentId: number) => void
}) {
  const { resyncEpoch } = useDailyUX()
  const [retry, setRetry] = useState(0)
  const [jump, setJump] = useState<{ key: string; token: number } | null>(null)
  const [dmError, setDmError] = useState<string | null>(null)
  const [dmLoading, setDmLoading] = useState(true)
  const [fetched, setFetched] = useState<Trace[]>([])
  const [fetchedDms, setFetchedDms] = useState<Message[]>([])
  const [loading, setLoading] = useState(true)
  const [loadErr, setLoadErr] = useState<string | null>(null)
  const [resultsOnly, setResultsOnly] = useState(false)
  const [only, setOnly] = useState<number | null>(null)
  const listRef = useRef<HTMLDivElement | null>(null)
  const stickToBottom = useRef(true)

  useEffect(() => {
    let live = true
    setLoading(true)
    setLoadErr(null)
    setDmError(null)
    setDmLoading(true)
    void api.messages({ project_id: project.id, limit: 300 }).then((res) => {
      if (!live) return
      const list = Array.isArray(res) ? res : (res?.messages ?? [])
      setFetchedDms(list.filter(isDirected))
    }).catch((e) => { if (live) setDmError(`Could not load agent messages: ${errMsg(e)}`) })
      .finally(() => { if (live) setDmLoading(false) })
    api
      .projectTranscript(project.id, { limit: 500, kinds: [...CHAT_KINDS] })
      .then((res) => {
        if (live) setFetched(res?.traces ?? [])
      })
      .catch((e) => {
        if (live) setLoadErr(errMsg(e))
      })
      .finally(() => {
        if (live) setLoading(false)
      })
    return () => {
      live = false
    }
  }, [project.id, resyncEpoch, retry])

  const agentIds = useMemo(() => new Set(agents.map((a) => a.id)), [agents])
  const byAgent = useMemo(() => new Map(agents.map((a) => [a.id, a])), [agents])

  // Everything the server had plus what the websocket streamed since; the live
  // rows carry tool calls too, which feed the "now" strip but not the timeline.
  const all = useMemo(() => {
    const byId = new Map<number, Trace>()
    for (const t of fetched) byId.set(t.id, t)
    for (const t of liveTraces) {
      if (t.project_id === project.id || (t.agent_id != null && agentIds.has(t.agent_id))) byId.set(t.id, t)
    }
    return [...byId.values()].sort((a, b) => a.id - b.id)
  }, [fetched, liveTraces, project.id, agentIds])

  const dms = useMemo(() => {
    const byId = new Map<number, Message>()
    for (const m of fetchedDms) byId.set(m.id, m)
    for (const m of liveMessages) if (isDirected(m) && m.project_id === project.id) byId.set(m.id, m)
    return [...byId.values()]
  }, [fetchedDms, liveMessages, project.id])

  const nameOf = (id?: number | null) =>
    id == null ? 'you' : (byAgent.get(id) ?? agentsById.get(id))?.name ?? `#${id}`

  const chatTraces = useMemo(() => all.filter((trace) => (resultsOnly ? trace.kind === 'final' : isChatTrace(trace)) && (only == null || trace.agent_id === only)), [all, only, resultsOnly])
  const chatMessages = useMemo(() => dms.filter((message) => !resultsOnly && (only == null || message.from_agent_id === only || message.to_agent_id === only)), [dms, only, resultsOnly])
  const chat = useTimeline(chatTraces, chatMessages)

  // What each working agent is on right now: its latest tool call since the
  // last thing it said.
  const nowDoing = useMemo(() => {
    const out = new Map<number, string | null>()
    for (const a of agents) if (a.status === 'green') out.set(a.id, null)
    if (out.size === 0) return out
    const settled = new Set<number>()
    for (let i = all.length - 1; i >= 0 && settled.size < out.size; i--) {
      const t = all[i]
      if (!out.has(t.agent_id) || settled.has(t.agent_id)) continue
      if (t.kind === 'tool_call') {
        out.set(t.agent_id, describeToolCall(t))
        settled.add(t.agent_id)
      } else if (t.kind === 'assistant' || t.kind === 'final' || t.kind === 'error') {
        settled.add(t.agent_id)
      }
    }
    return out
  }, [all, agents])

  useEffect(() => {
    const el = listRef.current
    if (!el || !stickToBottom.current) return
    el.scrollTop = el.scrollHeight
  }, [chat.length])

  const onScroll = () => {
    const el = listRef.current
    if (!el) return
    stickToBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40
  }

  const latestPrompt = [...chatTraces].reverse().find((trace) => trace.kind === 'user' && (trace.meta?.route?.origin === 'user' || `t${trace.id}` === jump?.key))

  const working = agents.filter((a) => a.status === 'green')

  return (
    <div className="pchats">
      <div className="tab-head pchats-filter">
        <button className={`chip chip-btn${only == null ? ' chip-on' : ''}`} onClick={() => setOnly(null)}>
          All agents
        </button>
        {agents.map((a) => (
          <button
            key={a.id}
            className={`chip chip-btn${only === a.id ? ' chip-on' : ''}`}
            onClick={() => setOnly((cur) => (cur === a.id ? null : a.id))}
            title={a.role ?? ''}
          >
            <AgentLight agent={a} />
            {a.name}
            {isLead(a, project) ? <span className="muted"> · lead</span> : null}
          </button>
        ))}
        <span className="spacer" />
        <button className={`chip chip-btn${resultsOnly ? ' chip-on' : ''}`} aria-pressed={resultsOnly} onClick={() => setResultsOnly((value) => !value)} title="Show only final results">Results</button>
        {only != null ? (
          <button className="btn btn-xs" onClick={() => onOpenAgent(only)}>
            Open console
          </button>
        ) : null}
      </div>

      {agents.map((a) => <FailureNotice key={a.id} agent={a} />)}
      {!resultsOnly && working.length > 0 ? (
        <div className="pchats-now">
          {working.map((a) => (
            <div key={a.id} className="pchats-now-row small">
              <AgentLight agent={a} />
              <span className="strong">{a.name}</span>
              <span className="muted ellipsis">
                {nowDoing.get(a.id) ? `· ${nowDoing.get(a.id)}` : '· working…'}
              </span>
            </div>
          ))}
        </div>
      ) : null}

      {!resultsOnly && <JumpToLatestPrompt scrollRef={listRef} targetSelector={latestPrompt ? `[data-trace-id="${latestPrompt.id}"]` : undefined}
        targetPosition={latestPrompt ? (chat.findIndex((row) => row.key === `t${latestPrompt.id}`) + 1 || undefined) : undefined} onJump={async () => {
        const trace = (await api.latestUserPrompt(only ?? undefined, project.id))?.trace
        if (!trace) throw new Error('No user prompt in this chat yet.')
        stickToBottom.current = false
        setFetched((rows) => [...rows.filter((row) => row.id !== trace.id), trace])
        setJump((previous) => ({ key: `t${trace.id}`, token: (previous?.token ?? 0) + 1 }))
      }} />}
      <div className="console-list pchats-list" ref={listRef} onScroll={onScroll} role="log" aria-label="Agent transcript" aria-live="polite" aria-relevant="additions" tabIndex={0}>
        {loading && chat.length === 0 ? <div className="empty small">Loading chats…</div> : null}
        {loadErr ? <RequestError error={`Could not load transcript: ${loadErr}`} retry={() => setRetry((n) => n + 1)} busy={loading} /> : null}
        {dmError ? <RequestError error={dmError} retry={() => setRetry((n) => n + 1)} busy={dmLoading} /> : null}
        {dmLoading ? <div className="muted small" role="status">Loading agent messages…</div> : null}
        {!loading && !dmLoading && chat.length === 0 && !loadErr && !dmError ? (
          <div className="empty small">
            {resultsOnly ? 'No results yet.' : agents.length === 0
              ? project.status === 'planning'
                ? 'Administrator is planning… agents appear as they are created.'
                : 'This project has no agents yet.'
              : 'Nothing yet. Agents report here what they are working on and what they have completed.'}
          </div>
        ) : null}
        <VirtualRows rows={chat} rowKey={(row) => row.key} scrollRef={listRef} focusKey={jump?.key} focusToken={jump?.token} focusAlign="start" render={(row, i) => {
          if (row.dm) {
            return (
              <div key={row.key} className="tr-wrap">
                <DirectedRow message={row.dm} nameOf={nameOf} onOpenAgent={onOpenAgent} />
              </div>
            )
          }
          const t = row.trace!
          const agent = byAgent.get(t.agent_id)
          const name = agent?.name ?? `Agent #${t.agent_id}`
          const prev = chat[i - 1]
          // A speaker header when the voice changes (a directed message in
          // between names both ends itself, so the next reply re-announces).
          const newSpeaker = only == null && (!prev || !prev.trace || prev.trace.agent_id !== t.agent_id)
          return (
            <div key={row.key} data-trace-id={t.id} className="tr-wrap">
              {newSpeaker ? (
                <button className="pchats-speaker" onClick={() => onOpenAgent(t.agent_id)} title="Open this agent's console">
                  {agent ? <AgentLight agent={agent} /> : null}
                  {name}
                  {agent?.role ? <span className="muted"> · {agent.role}</span> : null}
                </button>
              ) : null}
              <TraceRow trace={t} agentName={name} />
            </div>
          )
        }} />
        {!resultsOnly && agents.filter((a) => only == null || a.id === only).map((a) => <StreamingRow key={a.id} agentId={a.id} name={a.name} />)}
      </div>
      <JumpToBottom scrollRef={listRef} onJump={() => { stickToBottom.current = true }} />
      {!resultsOnly && <PendingTools traces={all.filter((trace) => working.some((agent) => agent.id === trace.agent_id) && (only == null || trace.agent_id === only))} running={working.length > 0} />}
    </div>
  )
}
