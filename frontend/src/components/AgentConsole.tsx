import { useContextMenu } from './ContextMenu'
import { JumpToBottom } from './JumpToBottom'
import { JumpToLatestPrompt } from './JumpToLatestPrompt'
import { useTimeline } from '../hooks/useTimeline'
import { VirtualRows } from './VirtualRows'
import { StreamingRow, PendingTools } from './StreamingRow'
import { mergeTraces } from '../runDetails'
import { useDailyUX } from '../dailyUX'
import { RequestError } from './RequestState'
import { useAgentFailure } from '../dailyUX'
import { FailureNotice } from './FailureNotice'
import { useCallback, useEffect, useMemo, useRef, useState, memo } from 'react'
import { api, errMsg, quiet } from '../api'
import { StatusLight } from './StatusLight'
import { useRollback } from '../rollback'
import { clockTime, fmtTokens } from '../format'
import { KEYS, loadJson, saveJson } from '../storage'
import { loadDraft, saveDraft } from '../drafts'
import type { Agent, Message, Task, Trace } from '../types'

/** The rows that make up the conversation: what the agent was asked, what it
 *  says it is doing, and what it finished. Tool calls and results are the
 *  step-by-step stream behind that, shown only when "every step" is on. */
const NO_MESSAGES: Message[] = []
const NO_TASKS: Task[] = []

export const CHAT_KINDS: readonly string[] = ['task_start', 'user', 'assistant', 'final', 'error', 'compaction']

export function isChatTrace(t: Trace): boolean {
  return t.kind !== 'tool_call' && t.kind !== 'tool_result'
}

/** One line for what a tool call is doing, e.g. `read_file · path="src/App.tsx"`. */
export function describeToolCall(t: Trace): string {
  const tool = t.meta?.tool ?? t.content ?? 'tool'
  const args = t.meta?.arguments ?? {}
  const first = Object.entries(args).find(([, v]) => typeof v === 'string' && v.trim())
  if (!first) return tool
  const v = first[1] as string
  return `${tool} · ${first[0]}=${JSON.stringify(v.length > 50 ? v.slice(0, 50) + '…' : v)}`
}

/** An agent → agent message (`channel: 'internal'` with both ends set). */
export function isDirected(m: Message): boolean {
  return m.channel === 'internal' && m.from_agent_id != null && m.to_agent_id != null
}

/** "Lead → Researcher" row: what one agent said to another. */
export function DirectedRow({
  message,
  nameOf,
  onOpenAgent,
}: {
  message: Message
  nameOf: (id?: number | null) => string
  onOpenAgent?: (agentId: number) => void
}) {
  const time = clockTime(message.created_at, { hour: '2-digit', minute: '2-digit' })
  const from = message.from_agent_id
  const to = message.to_agent_id
  const reply = message.role === 'assistant'
  const link = (id: number | null | undefined, label: string) =>
    onOpenAgent && id != null ? (
      <button className="link-btn tr-dm-name" onClick={() => onOpenAgent(id)}>
        {label}
      </button>
    ) : (
      <span className="tr-dm-name">{label}</span>
    )
  return (
    <div className={`tr tr-agent tr-dm${reply ? ' tr-dm-reply' : ''}`}>
      <div className="tr-who">
        {link(from, nameOf(from))}
        <span className="tr-dm-arrow" aria-label="to">
          →
        </span>
        {link(to, nameOf(to))}
        <span className="muted"> · {reply ? 'replied' : 'asked'}</span>
        <span className="tr-time">{time}</span>
      </div>
      <div className="tr-body">{message.content}</div>
    </div>
  )
}

/** v3.7 (§29): which task a `task_start` row belongs to, however it was sent. */
function taskIdOf(trace: Trace): number | null {
  return trace.task_id ?? trace.meta?.task?.id ?? null
}

/**
 * The right-hand panel for a selected agent: everything it has been told and
 * everything it said or did (tool calls included), live, plus a direct line to it.
 */
export function AgentConsole({
  agent,
  liveTraces,
  onGoToConcierge,
  focusTraceId = null,
  runningTask = null,
  onChanged,
  projectName = null,
  projectBusy = false,
  projectPaused = false,
  tasks = NO_TASKS,
  liveMessages = NO_MESSAGES,
  nameOf,
  onOpenAgent,
}: {
  agent: Agent
  liveTraces: Trace[]
  /** Live `message` rows — the agent ↔ agent ones involving this agent are shown inline. */
  liveMessages?: Message[]
  /** Names for the other end of a directed message. */
  nameOf?: (id?: number | null) => string
  onOpenAgent?: (agentId: number) => void
  onGoToConcierge: () => void
  /** Search hit to scroll to and highlight (SPEC-v3 §6). */
  focusTraceId?: number | null
  /** What the Cancel button targets, when the app already knows it. */
  runningTask?: Task | null
  /** Called after a cancel so the caller can re-read the state. */
  onChanged?: () => void
  /** v3.7 (§29): the project a rollback from here would restore. */
  projectName?: string | null
  /** v3.7 (§29): an agent in that project is working — offer to cancel first. */
  projectBusy?: boolean
  projectPaused?: boolean
  tasks?: Task[]
}) {
  const failure = useAgentFailure(agent)
  const { resyncEpoch } = useDailyUX()
  const [retry, setRetry] = useState(0)
  const [jump, setJump] = useState<{ key: string; token: number } | null>(null)
  useEffect(() => setJump(null), [focusTraceId])
  const [dmError, setDmError] = useState<string | null>(null)
  const [dmLoading, setDmLoading] = useState(true)
  const [fetched, setFetched] = useState<Trace[]>([])
  const [fetchedDms, setFetchedDms] = useState<Message[]>([])
  const [loading, setLoading] = useState(true)
  const [loadErr, setLoadErr] = useState<string | null>(null)
  // The draft survives switching to another agent and back (this component remounts).
  const [text, setText] = useState(() => loadDraft(`agent:${agent.id}`))
  useEffect(() => saveDraft(`agent:${agent.id}`, text), [agent.id, text])
  const [sending, setSending] = useState(false)
  const [submitted, setSubmitted] = useState<{ text: string; createdAt: string; taskIds: Set<number>; traceIds: Set<number> } | null>(null)
  const promptMenu = useContextMenu()
  const pendingAcceptance = useRef<Promise<number | null> | null>(null)
  const deletingPrompts = useRef(new Set<number>())
  const [deletedPrompts, setDeletedPrompts] = useState<Set<number>>(() => new Set())
  const [chatTasks, setChatTasks] = useState<Task[]>([])
  const [sendErr, setSendErr] = useState<string | null>(null)
  // Off by default: the agent reports what it is doing and what it completed.
  const [resultsOnly, setResultsOnly] = useState(false)
  const [showTools, setShowTools] = useState<boolean>(() => loadJson<boolean>(KEYS.consoleSteps, false))
  const [fallbackTask, setFallbackTask] = useState<Task | null>(null)
  const [cancelling, setCancelling] = useState(false)
  const listRef = useRef<HTMLDivElement | null>(null)
  const stickToBottom = useRef(true)
  const [hasOlder, setHasOlder] = useState(false)
  const [olderBusy, setOlderBusy] = useState(false)
  const [olderError, setOlderError] = useState<string | null>(null)
  const olderLock = useRef(false)
  const autoPages = useRef(0)
  const olderGeneration = useRef(0)
  const working = agent.status === 'green'
  // v3.7 (§29): "undo what this task did", from the row that announced it.
  const rb = useRollback({ onDone: () => onChanged?.() })
  const { rollbackTask } = rb
  const rollbackTrace = useCallback(
    (trace: Trace) => {
      const taskId = taskIdOf(trace)
      if (taskId == null) return
      void rollbackTask(taskId, {
        taskTitle: trace.meta?.task?.title ?? trace.content ?? null,
        projectName,
        running: projectBusy,
      })
    },
    [rollbackTask, projectName, projectBusy],
  )

  useEffect(() => {
    let live = true
    setLoading(true)
    setLoadErr(null)
    setDmError(null)
    setDmLoading(true)
    void api.messages({ agent_id: agent.id, limit: 200 }).then((res) => {
      if (!live) return
      const list = Array.isArray(res) ? res : (res?.messages ?? [])
      setFetchedDms(list.filter(isDirected))
    }).catch((e) => { if (live) setDmError(`Could not load agent messages: ${errMsg(e)}`) })
      .finally(() => { if (live) setDmLoading(false) })
    api
      .agentTranscript(agent.id, { limit: 400 })
      .then((res) => {
        if (live) { const rows = res?.traces ?? []; setFetched((prev) => mergeTraces(prev, rows)); setHasOlder(rows.length >= 400) }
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
  }, [agent.id, resyncEpoch, retry])

  const traces = useMemo(() => {
    const byId = new Map<number, Trace>()
    for (const t of fetched) byId.set(t.id, t)
    for (const t of liveTraces) if (t.agent_id === agent.id) byId.set(t.id, t)
    return [...byId.values()].sort((a, b) => a.id - b.id)
  }, [fetched, liveTraces, agent.id])

  const loadOlder = useCallback(async () => {
    if (olderLock.current || !fetched.length) return
    const generation = olderGeneration.current
    olderLock.current = true; setOlderBusy(true); setOlderError(null)
    const el = listRef.current, height = el?.scrollHeight ?? 0, top = el?.scrollTop ?? 0
    try {
      const cursor = Math.min(...fetched.map((t) => t.id))
      const res = await api.agentTranscript(agent.id, { limit: 400, before_id: cursor })
      if (generation !== olderGeneration.current) return
      const rows = res.traces ?? []
      setHasOlder(rows.length >= 400 && rows.some((t) => t.id < cursor))
      stickToBottom.current = false
      setFetched((prev) => mergeTraces(prev, rows))
      requestAnimationFrame(() => { if (el && focusTraceId == null) el.scrollTop = top + el.scrollHeight - height })
    } catch (e) { if (generation === olderGeneration.current) setOlderError(errMsg(e)) }
    finally { if (generation === olderGeneration.current) { olderLock.current = false; setOlderBusy(false) } }
  }, [agent.id, fetched, focusTraceId])
  useEffect(() => () => { olderGeneration.current += 1; olderLock.current = false }, [])
  useEffect(() => { autoPages.current = 0; if (focusTraceId != null) { setShowTools(true); setResultsOnly(false) } }, [focusTraceId])
  useEffect(() => {
    if (focusTraceId != null && !traces.some((t) => t.id === focusTraceId) && hasOlder && !loading && !olderBusy && !olderError && autoPages.current < 5) { autoPages.current += 1; void loadOlder() }
  }, [focusTraceId, traces, hasOlder, loading, olderBusy, olderError, loadOlder])

  const dms = useMemo(() => {
    const byId = new Map<number, Message>()
    for (const m of fetchedDms) byId.set(m.id, m)
    for (const m of liveMessages) {
      if (isDirected(m) && (m.from_agent_id === agent.id || m.to_agent_id === agent.id)) byId.set(m.id, m)
    }
    return [...byId.values()]
  }, [fetchedDms, liveMessages, agent.id])

  const who = useCallback(
    (id?: number | null) => (id === agent.id ? agent.name : nameOf ? nameOf(id) : id == null ? 'you' : `#${id}`),
    [agent.id, agent.name, nameOf],
  )

  const visibleTraces = useMemo(() => resultsOnly ? traces.filter((trace) => trace.kind === 'final') : showTools ? traces : traces.filter(isChatTrace), [resultsOnly, showTools, traces])
  const visible = useTimeline(visibleTraces, resultsOnly ? NO_MESSAGES : dms)
  const knownTasks = [...new Map([...chatTasks, ...tasks].map((task) => [task.id, task])).values()]
  const waitingTasks = knownTasks.filter((task) => task.agent_id === agent.id
    && !deletedPrompts.has(task.id)
    && (task.status === 'queued' || task.status === 'blocked' || task.status === 'running')
    && !traces.some((trace) => trace.task_id === task.id && trace.kind === 'user'))
  const receivedTaskIds = new Set(traces.filter((trace) => trace.kind === 'task_start' || trace.kind === 'user').map(taskIdOf))
  const showSubmitted = submitted && !knownTasks.some((task) =>
    !submitted.taskIds.has(task.id) && task.agent_id === agent.id && task.instructions === submitted.text)
    && !traces.some((trace) => !submitted.traceIds.has(trace.id) && trace.kind === 'user' && trace.content === submitted.text)

  const latestPrompt = [...traces].reverse().find((trace) => trace.kind === 'user' && (trace.meta?.route?.origin === 'user' || `t${trace.id}` === jump?.key))
  const latestWaiting = [...waitingTasks].sort((a, b) => b.id - a.id)[0]
  const latestPromptSelector = showSubmitted ? '[data-submitted-prompt]'
    : latestWaiting ? `[data-task-id="${latestWaiting.id}"]`
    : latestPrompt ? `[data-trace-id="${latestPrompt.id}"]` : undefined
  // Windowed rows unmount off-screen; the arrow needs the prompt's list position then.
  const latestPromptIndex = !showSubmitted && !latestWaiting && latestPrompt ? visible.findIndex((row) => row.key === `t${latestPrompt.id}`) : -1
  const latestPromptPosition = latestPromptIndex >= 0 ? latestPromptIndex + 1 : undefined

  // Core agents have no project task list. Recover missed live events as well.
  const watchQueue = working || sending || waitingTasks.length > 0
  useEffect(() => {
    let live = true
    let syncing = false
    const sync = async () => {
      if (syncing) return
      syncing = true
      try {
        const [queue, transcript] = await Promise.all([
          api.agentTasks(agent.id), api.agentTranscript(agent.id, { limit: 400 }),
        ])
        if (live) {
          setChatTasks((previous) => [...new Map([...previous, ...queue].map((task) => [task.id, task])).values()])
          setFetched((previous) => mergeTraces(previous, transcript.traces ?? []))
        }
      } catch { /* The live feed and history retry remain available. */ }
      finally { syncing = false }
    }
    void sync()
    const timer = watchQueue ? window.setInterval(() => void sync(), 2000) : undefined
    return () => { live = false; window.clearInterval(timer) }
  }, [agent.id, resyncEpoch, watchQueue])

  // Follow the bottom unless the user scrolled up.
  useEffect(() => {
    const el = listRef.current
    if (!el || !stickToBottom.current) return
    el.scrollTop = el.scrollHeight
  }, [visible.length, waitingTasks.length, showSubmitted])

  // A search hit lands here: jump to the row once the transcript holds it.
  useEffect(() => {
    if (focusTraceId == null) return
    stickToBottom.current = false
    const frame = requestAnimationFrame(() => {
      const row = listRef.current?.querySelector<HTMLElement>(`[data-trace-id="${focusTraceId}"]`)
      row?.scrollIntoView({ block: 'center' }); row?.focus({ preventScroll: true })
    })
    return () => cancelAnimationFrame(frame)
  }, [focusTraceId, traces.length])

  // SPEC-v3 §4 — the task Cancel acts on. The app usually knows it from the
  // `task` events; ask the backend when it does not.
  useEffect(() => {
    if (!working || runningTask) {
      setFallbackTask(null)
      return
    }
    let live = true
    void quiet(api.agentTasks(agent.id)).then((list) => {
      if (!live) return
      setFallbackTask(Array.isArray(list) ? (list.find((t) => t.status === 'running') ?? null) : null)
    })
    return () => {
      live = false
    }
  }, [agent.id, working, runningTask])

  const cancelTarget = runningTask ?? fallbackTask

  const cancel = async () => {
    if (!cancelTarget || cancelling) return
    setCancelling(true)
    setSendErr(null)
    try {
      await api.cancelTask(cancelTarget.id)
      setFallbackTask(null)
      onChanged?.()
    } catch (e) {
      setSendErr(errMsg(e))
    } finally {
      setCancelling(false)
    }
  }

  const deletePrompt = async (taskId: number | null, acceptance = pendingAcceptance.current) => {
    const key = taskId ?? -1
    if (deletingPrompts.current.has(key)) return
    deletingPrompts.current.add(key)
    setSendErr(null)
    try {
      const id = taskId ?? await acceptance
      if (id == null) throw new Error('The prompt has not been acknowledged. Check the queue and try deleting it again.')
      const cancelled = await api.cancelTask(id)
      if (cancelled.status !== 'cancelled') throw new Error('This prompt has already finished and could not be cancelled.')
      setDeletedPrompts((previous) => new Set([...previous, id]))
      setChatTasks((previous) => [...previous.filter((task) => task.id !== id), cancelled])
      onChanged?.()
    } catch (e) {
      setSendErr(`Could not delete prompt: ${errMsg(e)}`)
    } finally {
      deletingPrompts.current.delete(key)
    }
  }

  const onScroll = () => {
    const el = listRef.current
    if (!el) return
    stickToBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40
  }

  const send = async () => {
    const draft = text
    const value = draft.trim()
    if (!value || sending || agent.paused || projectPaused) return
    setSending(true)
    setSendErr(null)
    // Render immediately, including when an older backend waits for completion.
    setText('')
    setSubmitted({ text: value, createdAt: new Date().toISOString(),
      taskIds: new Set(knownTasks.map((task) => task.id)), traceIds: new Set(traces.map((trace) => trace.id)) })
    stickToBottom.current = true
    try {
      const response = api.agentChat(agent.id, value)
      pendingAcceptance.current = response.then((res) => res.task_id ?? res.task?.id ?? null, () => null)
      const res = await response
      if (res.task) {
        const accepted = res.task
        setChatTasks((previous) => [...previous.filter((task) => task.id !== accepted.id), accepted])
      } else {
        // Older backends still wait for completion before responding.
        const [queue, transcript] = await Promise.all([api.agentTasks(agent.id), api.agentTranscript(agent.id, { limit: 400 })])
        setChatTasks(queue)
        setFetched((previous) => mergeTraces(previous, transcript.traces ?? []))
      }
      setSubmitted(null)
      onChanged?.()
    } catch (e) {
      setSubmitted(null)
      setText(draft)
      setSendErr(`${errMsg(e)} Your text is still below. Check the chat and task list before sending again if delivery is uncertain.`)
    } finally {
      setSending(false)
    }
  }

  // While it works, one line says what it is on right now (the latest tool call
  // since the last thing it said) — instead of the whole stream.
  const nowDoing = useMemo(() => {
    if (!working) return null
    for (let i = traces.length - 1; i >= 0; i--) {
      const t = traces[i]
      if (t.kind === 'tool_call') return describeToolCall(t)
      if (t.kind === 'assistant' || t.kind === 'final' || t.kind === 'error') return null
    }
    return null
  }, [traces, working])

  return (
    <div className="console">
      <div className="panel-head">
        <StatusLight failed={Boolean(failure)} status={agent.status} detail={failure?.message ?? agent.status_detail} />
        <span className="panel-title">{agent.name}</span>
        <span className="muted small ellipsis">{agent.role}</span>
        <span className="spacer" />
        <button className={`chip chip-btn${resultsOnly ? ' chip-on' : ''}`} aria-pressed={resultsOnly} onClick={() => setResultsOnly((value) => !value)} title="Show only final results">Results</button>
        <label className="small muted console-toggle" title="Show every tool call and result, not just what the agent reports">
          <input
            type="checkbox"
            checked={showTools && !resultsOnly}
            onChange={(e) => {
              setResultsOnly(false)
              setShowTools(e.target.checked)
              saveJson(KEYS.consoleSteps, e.target.checked)
            }}
          />{' '}
          every step
        </label>
      </div>
      <FailureNotice agent={agent} />
      {projectPaused ? <div className="console-note small" role="status">
        {projectName ?? 'This project'} is paused. Resume the project to send instructions and run queued work.
      </div> : agent.paused ? <div className="console-note small" role="status">
        {agent.name} is paused. Resume the agent to send instructions.
      </div> : null}
      <div className="console-note small">
        Direct line to {agent.name}. Everyday requests should still go through the{' '}
        <button className="link-btn" onClick={onGoToConcierge}>
          Concierge
        </button>
        .
      </div>

      {!resultsOnly && <JumpToLatestPrompt scrollRef={listRef} targetSelector={latestPromptSelector} targetPosition={latestPromptPosition} onJump={async () => {
        if (showSubmitted || latestWaiting) {
          stickToBottom.current = false
          const el = listRef.current
          const row = latestPromptSelector ? el?.querySelector<HTMLElement>(latestPromptSelector) : null
          if (el && row) el.scrollTop += row.getBoundingClientRect().top - el.getBoundingClientRect().top
          return
        }
        const trace = (await api.latestUserPrompt(agent.id))?.trace
        if (!trace) throw new Error('No user prompt in this chat yet.')
        stickToBottom.current = false
        setFetched((rows) => mergeTraces(rows, [trace]))
        setJump((previous) => ({ key: `t${trace.id}`, token: (previous?.token ?? 0) + 1 }))
      }} />}
      <div className="console-list" ref={listRef} onScroll={onScroll} role="log" aria-label="Agent transcript" aria-live="polite" aria-relevant="additions" tabIndex={0}>
        {hasOlder ? <button className="btn btn-xs" disabled={olderBusy} onClick={() => void loadOlder()}>{olderBusy ? 'Loading older…' : 'Load older'}</button> : null}
        {olderError ? <RequestError error={`Could not load older history: ${olderError}`} retry={() => void loadOlder()} busy={olderBusy} /> : null}
        {loading && traces.length === 0 ? <div className="empty small">Loading transcript…</div> : null}
        {/* A search hit older than the loaded window would otherwise do nothing. */}
        {focusTraceId != null && !loading && !traces.some((t) => t.id === focusTraceId) ? (
          <div className="muted small">
            That result (#{focusTraceId}) is older than the transcript shown here.
          </div>
        ) : null}
        {loadErr ? <RequestError error={`Could not load transcript: ${loadErr}`} retry={() => setRetry((n) => n + 1)} busy={loading} /> : null}
        {dmError ? <RequestError error={dmError} retry={() => setRetry((n) => n + 1)} busy={dmLoading} /> : null}
        {dmLoading ? <div className="muted small" role="status">Loading agent messages…</div> : null}
        {!loading && !dmLoading && visible.length === 0 && (resultsOnly || (waitingTasks.length === 0 && !showSubmitted)) && !loadErr && !dmError ? (
          <div className="empty small">
            {resultsOnly ? 'No results yet.' : `Nothing yet. ${agent.name} will report here what it is working on and what it has completed — or send it a message below.`}
          </div>
        ) : null}
        {/* Windowing retains one shared scroll container and search target. */}
        <VirtualRows rows={visible} rowKey={(row) => row.key} scrollRef={listRef} focusKey={jump?.key ?? (focusTraceId != null ? `t${focusTraceId}` : undefined)} focusToken={jump?.token} focusAlign={jump ? 'start' : 'center'} render={(row) =>
          row.trace ? (
            <div
              key={row.key}
              data-trace-id={row.trace.id}
              tabIndex={-1}
              className={`tr-wrap${row.trace.id === focusTraceId ? ' tr-hit' : ''}`}
            >
              <TraceRow
                trace={row.trace}
                agentName={agent.name}
                onRollback={taskIdOf(row.trace) != null ? rollbackTrace : undefined}
                rollbackBusy={rb.busy}
              />
            </div>
          ) : row.dm ? (
            <div key={row.key} className="tr-wrap">
              <DirectedRow message={row.dm} nameOf={who} onOpenAgent={onOpenAgent} />
            </div>
          ) : null
        } />
        {!resultsOnly && <StreamingRow agentId={agent.id} name={agent.name} />}
        {!resultsOnly && showSubmitted ? <div data-submitted-prompt tabIndex={0} onContextMenu={(event) => {
          const acceptance = pendingAcceptance.current
          promptMenu.open(event, [{ label: 'Delete prompt', danger: true, onSelect: () => void deletePrompt(null, acceptance) }])
        }} className={`tr tr-user${working ? ' tr-pending' : ''}`}>
          <div className="tr-who" role="status">You · {working ? 'Sending — waiting for the agent to finish its current task' : 'Sending…'}
            <span className="tr-time">{clockTime(submitted.createdAt, { hour: '2-digit', minute: '2-digit' })}</span>
          </div>
          <div className="tr-body">{submitted.text}</div>
        </div> : null}
        {!resultsOnly && waitingTasks.map((task) => {
          const received = task.status === 'running' || receivedTaskIds.has(task.id)
          return <div key={`waiting-${task.id}`} className={`tr tr-user ${received ? 'tr-received' : 'tr-pending'}`} data-task-id={task.id}
            tabIndex={received ? undefined : 0}
            onContextMenu={received ? undefined : (event) => promptMenu.open(event, [
              { label: 'Delete prompt', danger: true, onSelect: () => void deletePrompt(task.id) },
            ])}>
          <div className="tr-who">{task.title} · {received ? 'Received' : task.status === 'blocked' ? 'Waiting for dependencies' : 'Waiting for the agent to finish its current task'}
            <span className="tr-time">{clockTime(task.created_at, { hour: '2-digit', minute: '2-digit' })}</span>
          </div>
          <div className="tr-body">{task.instructions || task.title}</div>
        </div>})}
      </div>
      <JumpToBottom scrollRef={listRef} onJump={() => { stickToBottom.current = true }} />
      {!resultsOnly && <PendingTools traces={traces} running={working} />}

      {rb.banner}
      {sendErr ? <div className="error small console-err" role="alert">{sendErr}</div> : null}
      <div className="chat-input">
        <textarea
          // v3.5 (§27): the tree's "Message…" menu item focuses this by id.
          id="agent-console-input"
          className="input"
          rows={2}
          aria-label={`Message ${agent.name}`}
          placeholder={`Message ${agent.name}…`}
          value={text}
          readOnly={sending}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey) {
              e.preventDefault()
              void send()
            }
          }}
        />
        <div className="chat-actions">
          <span className="muted small ellipsis">
            {projectPaused
              ? 'Project paused — queued work waits'
              : agent.paused
              ? 'Paused — queued work waits'
              : working || sending
                ? nowDoing
                  ? `${agent.name} · ${nowDoing}`
                  : `${agent.name} is working…`
                : agent.status_detail || ''}
          </span>
          {working ? (
            <button
              className="btn btn-xs btn-danger"
              onClick={() => void cancel()}
              disabled={cancelling || !cancelTarget}
              title={
                cancelTarget
                  ? `Cancel “${cancelTarget.title}”`
                  : 'No running task reported for this agent'
              }
            >
              {cancelling ? 'Cancelling…' : 'Cancel'}
            </button>
          ) : null}
          <span className="spacer" />
          <button className="btn btn-primary btn-xs" disabled={sending || agent.paused || projectPaused || !text.trim()} onClick={() => void send()}>
            {sending ? 'Waiting…' : 'Send'}
          </button>
        </div>
      </div>

      {promptMenu.menu}
      {rb.dialog}
    </div>
  )
}

export const TraceRow = memo(function TraceRow({
  trace,
  agentName,
  onRollback,
  rollbackBusy = false,
}: {
  trace: Trace
  agentName: string
  /** v3.7 (§29): given on `task_start` rows whose task is known. */
  onRollback?: (trace: Trace) => void
  rollbackBusy?: boolean
}) {
  const [open, setOpen] = useState(false)
  const time = clockTime(trace.created_at, { hour: '2-digit', minute: '2-digit' })
  const route = trace.meta?.route
  const sender = route?.sender_name || 'Task instructions'
  const recipient = route?.recipient_name || agentName
  const incomingLabel = `${sender} → ${recipient}`
  const outgoingLabel = route?.sender_name ? `${recipient} → ${sender}` : agentName

  switch (trace.kind) {
    case 'task_start':
      return (
        <div className="tr tr-task">
          <span className="tr-task-label">Task</span> <span className="ellipsis">{trace.content}</span>
          {/* Hover (or tab to) the row to undo everything this task changed. */}
          {onRollback ? (
            <button
              className="tr-rb"
              disabled={rollbackBusy}
              title="Restore the project workspace to how it was before this task ran"
              onClick={() => onRollback(trace)}
            >
              ↶ Roll back to before this
            </button>
          ) : null}
          <span className="muted small tr-time">{time}</span>
        </div>
      )
    case 'user':
      return (
        <div className="tr tr-user tr-received">
          <div className="tr-who">{incomingLabel} · Received <span className="tr-time">{time}</span></div>
          <div className="tr-body">{trace.content}</div>
        </div>
      )
    case 'assistant':
      return (
        <div className="tr tr-agent">
          <div className="tr-who">
            {outgoingLabel}
            {trace.meta?.model ? <span className="muted"> · {trace.meta.model}</span> : null}
            <span className="tr-time">{time}</span>
          </div>
          <div className="tr-body">{trace.content}</div>
        </div>
      )
    case 'final':
      return (
        <div className="tr tr-agent tr-final">
          <div className="tr-who">
            {outgoingLabel} · result <span className="tr-time">{time}</span>
          </div>
          <div className="tr-body">{trace.content}</div>
        </div>
      )
    case 'error':
      return (
        <div className="tr tr-error">
          <div className="tr-who">error <span className="tr-time">{time}</span></div>
          <div className="tr-body">{trace.content}</div>
        </div>
      )
    // SPEC-v3 §3 — the runner folded old turns into a summary to stay in budget.
    case 'compaction': {
      const m = trace.meta as unknown as
        | { before_tokens?: number; after_tokens?: number }
        | undefined
      const before = typeof m?.before_tokens === 'number' ? m.before_tokens : null
      const after = typeof m?.after_tokens === 'number' ? m.after_tokens : null
      return (
        <div className="tr tr-compaction">
          <span className="tr-compaction-label">compacted</span>
          <span className="ellipsis">
            {before != null && after != null
              ? `context compacted: ${fmtTokens(before)} → ${fmtTokens(after)} tokens`
              : trace.content || 'context compacted'}
          </span>
          <span className="muted small tr-time">{time}</span>
        </div>
      )
    }
    case 'tool_call': {
      const args = trace.meta?.arguments ?? {}
      const summary = Object.entries(args)
        .map(([k, v]) => `${k}=${typeof v === 'string' ? JSON.stringify(v.length > 60 ? v.slice(0, 60) + '…' : v) : JSON.stringify(v)}`)
        .join(', ')
      return (
        <div className={`tr tr-tool${open ? ' open' : ''}`}>
          <button className="tr-tool-head" onClick={() => setOpen((o) => !o)}>
            <span className="tr-tool-icon">🔧</span>
            <code className="mono">{trace.meta?.tool ?? trace.content}</code>
            <span className="muted small ellipsis tr-tool-sum">{summary}</span>
            <span className="tr-time">{time}</span>
          </button>
          {open ? <pre className="tr-pre">{JSON.stringify(args, null, 2)}</pre> : null}
        </div>
      )
    }
    case 'tool_result': {
      const body = trace.content || '(empty)'
      const short = body.length > 160 ? body.slice(0, 160) + '…' : body
      return (
        <div className={`tr tr-tool tr-tool-res${open ? ' open' : ''}`}>
          <button className="tr-tool-head" onClick={() => setOpen((o) => !o)}>
            <span className="tr-tool-icon">↳</span>
            <span className="muted small">{trace.meta?.tool ?? 'result'}</span>
            <span className="small ellipsis tr-tool-sum">{open ? '' : short}</span>
          </button>
          {open ? <pre className="tr-pre">{body}</pre> : null}
        </div>
      )
    }
    default:
      return (
        <div className="tr">
          <div className="tr-body">{trace.content}</div>
        </div>
      )
  }
})
