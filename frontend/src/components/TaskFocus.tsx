import { VirtualRows } from './VirtualRows'
import { PatchView } from './PatchView'
import { StreamingRow, Elapsed } from './StreamingRow'
import { useRollback } from '../rollback'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, errMsg, optional } from '../api'
import { failureMessage } from '../agentState'
import { useDailyUX } from '../dailyUX'
import { stamp, usageLine } from '../format'
import { useResource } from '../hooks/useResource'
import { duration, mergeTraces, toolTimeline } from '../runDetails'
import type { Agent, AppStateSnapshot, Task, Trace } from '../types'
import { RequestError } from './RequestState'
import { TraceRow } from './AgentConsole'

function RunHistory({ task, agent, liveTraces, focusTraceId }: { task: Task; agent?: Agent; liveTraces: Trace[]; focusTraceId?: number }) {
  const { resyncEpoch } = useDailyUX()
  const [rows, setRows] = useState<Trace[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [before, setBefore] = useState<number>()
  const [hasMore, setHasMore] = useState(false)
  const [legacy, setLegacy] = useState(false)
  const [retry, setRetry] = useState(0)
  const sequence = useRef(0)
  const oldestLoaded = useRef<number>()
  const failedCursor = useRef<number>()
  const legacyRef = useRef(false)
  const autoPages = useRef(0)
  const [jumpId, setJumpId] = useState<number | undefined>(focusTraceId)
  const traces = useMemo(() => mergeTraces(rows, liveTraces.filter((t) => t.task_id === task.id)), [rows, liveTraces, task.id])
  const steps = useMemo(() => toolTimeline(traces), [traces])
  const page = useCallback(async (cursor?: number) => {
    const seq = ++sequence.current
    failedCursor.current = cursor
    setLoading(true)
    setError(null)
    try {
      const scoped = legacyRef.current ? null : await optional(api.taskTranscript(task.id, cursor))
      let incoming: Trace[]
      let more: boolean
      if (scoped) {
        incoming = scoped.traces ?? []
        more = scoped.has_more ?? incoming.length >= 200
      } else {
        legacyRef.current = true
        setLegacy(true)
        if (task.agent_id == null) throw new Error('The agent for this run is unavailable; its transcript cannot be loaded.')
        const res = await api.agentTranscript(task.agent_id, { limit: 200, before_id: cursor, task_id: task.id })
        incoming = res.traces ?? []
        more = incoming.length >= 200
      }
      if (seq !== sequence.current) return
      const nextCursor = incoming.length ? Math.min(...incoming.map((t) => t.id)) : undefined
      // A reconnect refreshes the newest page without losing older pagination.
      if (oldestLoaded.current == null || (nextCursor != null && nextCursor <= oldestLoaded.current)) {
        oldestLoaded.current = nextCursor
        setBefore(nextCursor)
        setHasMore(more && nextCursor != null && (cursor == null || nextCursor < cursor))
      } else if (cursor != null && incoming.length === 0) setHasMore(false)
      setRows((prev) => mergeTraces(prev, incoming.filter((t) => t.task_id === task.id || t.meta?.task?.id === task.id)))
    } catch (e) {
      if (seq === sequence.current) setError(errMsg(e))
    } finally {
      if (seq === sequence.current) setLoading(false)
    }
  }, [task.id, task.agent_id])

  useEffect(() => {
    void page()
    return () => { sequence.current += 1 }
  }, [page, resyncEpoch, retry, task.status])

  const jump = useCallback((id: number) => {
    setJumpId(id)
    requestAnimationFrame(() => {
    const element = document.getElementById(`run-trace-${id}`)
    element?.scrollIntoView({ block: 'center' })
    element?.focus({ preventScroll: true })
    })
  }, [])
  useEffect(() => { if (focusTraceId != null) jump(focusTraceId) }, [focusTraceId, traces.length, jump])
  useEffect(() => { autoPages.current = 0 }, [focusTraceId])
  useEffect(() => {
    if (focusTraceId != null && !traces.some((trace) => trace.id === focusTraceId) && hasMore && !loading && !error && autoPages.current < 5) { autoPages.current += 1; void page(before) }
  }, [focusTraceId, traces, hasMore, loading, error, page, before])
  const start = traces.find((t) => t.kind === 'task_start')?.created_at
  const finish = task.finished_at ?? [...traces].reverse().find((t) => t.kind === 'final')?.created_at

  const firstToolTime = Math.min(...steps.map((step) => Date.parse(step.call.created_at ?? '')).filter(Number.isFinite))
  const lastToolTime = Math.max(firstToolTime + 1, ...steps.map((step) => Date.parse(step.result?.created_at ?? step.call.created_at ?? '')).filter(Number.isFinite))
  const toolSpan = lastToolTime - firstToolTime
  const totals = new Map<string, number>()
  for (const step of steps) if (step.result) { const ms = Date.parse(step.result.created_at ?? '') - Date.parse(step.call.created_at ?? ''); if (Number.isFinite(ms) && ms >= 0) totals.set(step.call.meta?.tool ?? 'Tool', (totals.get(step.call.meta?.tool ?? 'Tool') ?? 0) + ms) }
  return <>
    <section className="run-section" aria-labelledby="run-time">
      <h2 id="run-time">Timing</h2>
      <dl className="run-facts">
        <div><dt>Created</dt><dd>{stamp(task.created_at) || 'Not recorded'}</dd></div>
        <div><dt>Started</dt><dd>{stamp(start) || (hasMore ? 'Load older history to find start' : 'Not recorded')}</dd></div>
        <div><dt>Finished</dt><dd>{stamp(finish) || (task.status === 'running' ? 'Still running' : 'Not recorded')}</dd></div>
        <div><dt>Run duration</dt><dd>{duration(start, finish)}</dd></div>
      </dl>
    </section>
    <section className="run-section" aria-labelledby="run-transcript">
      <h2 id="run-transcript">Transcript</h2>
      {legacy ? <p className="muted small">Showing this run’s rows from the agent’s history.</p> : null}
      {hasMore ? <button className="btn btn-xs" disabled={loading} onClick={() => void page(before)}>Load older history</button> : null}
      {loading ? <p role="status">Loading run history…</p> : null}
      {error ? <RequestError error={`Could not load run history: ${error}`} retry={() => { if (failedCursor.current != null) void page(failedCursor.current); else setRetry((n) => n + 1) }} busy={loading} /> : null}
      {focusTraceId != null && !loading && !traces.some((t) => t.id === focusTraceId) ? <p>The selected entry is not in the loaded history.{hasMore ? ' Load older history to find it.' : ''}</p> : null}
      {!loading && !error && traces.length === 0 ? <p className="empty">{hasMore ? 'No rows for this run in the loaded history. Load older history to continue.' : 'No transcript recorded for this run.'}</p> : null}
      <div className="run-transcript" role="log" aria-label="Run transcript" aria-live="polite" aria-relevant="additions">
        <VirtualRows rows={traces} rowKey={(trace) => String(trace.id)} focusKey={jumpId != null ? String(jumpId) : undefined} render={(t) => <div id={`run-trace-${t.id}`} tabIndex={-1} className={`run-trace${t.id === jumpId ? ' tr-hit' : ''}`}><TraceRow trace={t} agentName={agent?.name ?? 'Agent'} /></div>} />
        {agent ? <StreamingRow agentId={agent.id} name={agent.name} taskId={task.id} /> : null}
      </div>
    </section>
    <section className="run-section" aria-labelledby="run-tools">
      <h2 id="run-tools">Tool timeline</h2>
      <p className="muted small">Durations use recorded call and result times. Parallel calls may overlap. {hasMore ? 'Load older history to include earlier calls.' : ''}</p>
      {!steps.length ? <p>{loading ? 'Loading tool calls…' : error ? 'Tool calls could not be fully loaded.' : 'No tool calls in the loaded history.'}</p> :
        <ol className="run-timeline">{steps.map(({ call, result, estimated }) => <li key={call.id} className={result && /^(error|\[failed\]|\[error\])/i.test(result.content) ? 'tool-failed' : ''}>
          <button className="link" onClick={() => jump(call.id)}>{call.meta?.tool ?? 'Tool call'}</button>
          <span>{stamp(call.created_at)}</span>
          <span>{result ? duration(call.created_at, result.created_at) : task.status === 'running' ? <Elapsed start={call.created_at} /> : 'No result recorded'}{estimated ? ' · paired by order' : ''}</span>
          <div className="tool-track" aria-hidden="true"><span style={{ marginLeft: `${Number.isFinite(Date.parse(call.created_at ?? '')) ? Math.max(0, (Date.parse(call.created_at!) - firstToolTime) / toolSpan * 100) : 0}%`, width: `${Math.max(1, result ? Math.max(0, Date.parse(result.created_at ?? '') - Date.parse(call.created_at ?? '')) / toolSpan * 100 || 1 : 1)}%` }} /></div>
        </li>)}</ol>}
        {totals.size ? <dl className="tool-totals">{[...totals].map(([tool, ms]) => <div key={tool}><dt>{tool}</dt><dd>{(ms / 1000).toFixed(1)}s recorded tool time</dd></div>)}</dl> : null}
    </section>
  </>
}

function RunCheckpoints({ taskId, status }: { taskId: number; status: string }) {
  const { resyncEpoch } = useDailyUX()
  const checkpoints = useResource(useCallback(() => optional(api.taskCheckpoints(taskId)), [taskId]), `${resyncEpoch}:${status}`)
  const checkpointId = checkpoints.data?.before?.id ?? checkpoints.data?.after?.id
  const diff = useResource(useCallback(() => checkpointId != null ? optional(api.checkpointDiff(checkpointId, true)) : Promise.resolve(null), [checkpointId]), `${resyncEpoch}:${status}`)
  return <section className="run-section" aria-labelledby="run-diff">
    <h2 id="run-diff">Checkpoint changes</h2>
    {checkpoints.loading ? <p role="status">Loading checkpoints…</p> : null}
    {checkpoints.error ? <RequestError error={`Could not load checkpoints: ${checkpoints.error}`} retry={checkpoints.retry} busy={checkpoints.loading} /> : null}
    {!checkpoints.loading && !checkpoints.error && checkpointId == null ? <p>No checkpoints available for this run.</p> : null}
    {checkpointId != null ? <>
      <p>Workspace changes since the {checkpoints.data?.before ? 'before-run' : 'after-run'} checkpoint (#{checkpointId}). This compares with the current workspace and can include later work.</p>
      {diff.loading ? <p role="status">Loading changes…</p> : null}
      {diff.error ? <RequestError error={`Could not load changes: ${diff.error}`} retry={diff.retry} busy={diff.loading} /> : null}
      {!diff.loading && !diff.error && !diff.data ? <p>Checkpoint changes are unavailable.</p> : null}
      {diff.data ? <>
        {diff.data.files.length ? <ul className="run-files">{diff.data.files.map((f) => <li key={f.path}>
          <strong>{f.path}</strong> <span>{f.status} · +{f.additions ?? '?'} / −{f.deletions ?? '?'}</span>
        </li>)}</ul> : !diff.data.patch ? <p>No workspace changes since this checkpoint.</p> : null}
        <PatchView patch={diff.data.patch} truncated={diff.data.patch_truncated} />
        {!diff.data.patch && diff.data.files.length ? <p className="muted small">Patch text is not available; file summary shown.</p> : null}
      </> : null}
    </> : null}
  </section>
}

export function TaskFocus({ taskId, state, liveTraces, focusTraceId, onBack, onAgent, usageTick }: { usageTick: number; taskId: number; state: AppStateSnapshot; liveTraces: Trace[]; focusTraceId?: number; onBack: () => void; onAgent: (id: number) => void }) {
  const { resyncEpoch, openTask, openProvider } = useDailyUX()
  const liveTask = state.projects.flatMap((p) => p.tasks ?? []).find((t) => t.id === taskId)
  const taskRequest = useResource(useCallback(() => api.task(taskId), [taskId]), `${resyncEpoch}:${liveTask?.status ?? ''}:${liveTask?.result ?? ''}`)
  const task = taskRequest.data
  const [usageRefresh, setUsageRefresh] = useState(0)
  useEffect(() => { const timer = window.setTimeout(() => setUsageRefresh(usageTick), 400); return () => window.clearTimeout(timer) }, [usageTick])
  const usage = useResource(useCallback(() => optional(api.taskUsage(taskId)), [taskId]), `${resyncEpoch}:${task?.status ?? ''}:${usageRefresh}`)
  const rb = useRollback({ onDone: taskRequest.retry })
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState<string | null>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  useEffect(() => { heading.current?.focus() }, [taskId])
  const agent = [state.concierge, state.administrator, ...(state.agents ?? []), ...state.projects.flatMap((p) => p.agents ?? [])].find((a) => a?.id === task?.agent_id) ?? undefined
  const act = async (what: 'retry' | 'cancel') => {
    setBusy(true)
    setActionError(null)
    try {
      const result = await optional(what === 'retry' ? api.retryTask(taskId) : api.cancelTask(taskId))
      if (!result) throw new Error(`${what === 'retry' ? 'Retry' : 'Cancel'} is unavailable for this run.`)
      if (what === 'retry' && 'id' in result) openTask(Number(result.id))
      else taskRequest.retry()
    } catch (e) { setActionError(errMsg(e)) }
    finally { setBusy(false) }
  }
  return <div className="focus run-inspector">
    <div className="focus-head"><button className="btn btn-xs" onClick={onBack}>← Back</button>
      <h1 ref={heading} tabIndex={-1}>Run #{taskId}</h1></div>
    <div className="focus-body">
      {taskRequest.loading ? <p role="status">Loading run…</p> : null}
      {taskRequest.error ? <RequestError error={`Could not load run: ${taskRequest.error}`} retry={taskRequest.retry} busy={taskRequest.loading} /> : null}
      {task ? <>
        <h2 className="run-title">{task.title}</h2>
        <div className="run-actions"><span className={`chip chip-task chip-${task.status}`}>{task.status === 'failed' ? `Failed — ${failureMessage(task.result)}` : task.status}</span>
          {agent ? <button className="link" onClick={() => onAgent(agent.id)}>{agent.name}</button> : null}
          {task.status === 'failed' ? <button className="btn btn-xs" onClick={() => openProvider(agent)}>Provider settings</button> : null}
          {['failed', 'cancelled', 'done'].includes(task.status) ? <button className="btn btn-primary btn-xs" disabled={busy} onClick={() => void act('retry')}>{busy ? 'Working…' : 'Retry task'}</button> : null}
          {['running', 'queued', 'blocked'].includes(task.status) ? <button className="btn btn-xs" disabled={busy} onClick={() => void act('cancel')}>Cancel task</button> : null}
        </div>
        {['running', 'done', 'failed', 'cancelled', 'blocked'].includes(task.status) ? <button className="btn btn-xs" disabled={rb.busy} onClick={() => void rb.rollbackTask(task.id, { taskTitle: task.title, projectName: state.projects.find((project) => project.id === task.project_id)?.name, running: state.projects.find((project) => project.id === task.project_id)?.agents?.some((a) => a.status === 'green') })}>Roll back to before this run</button> : null}
        {rb.banner}{rb.dialog}
        {actionError ? <div role="alert" className="request-error">{actionError}</div> : null}
        <section className="run-section"><h2>Instructions</h2><pre className="run-text">{task.instructions || 'No instructions recorded.'}</pre></section>
        <section className="run-section"><h2>Result</h2><pre className="run-text">{task.result || (['queued', 'running', 'blocked'].includes(task.status) ? 'No result yet.' : 'No result recorded.')}</pre></section>
        <RunHistory task={task} agent={agent} liveTraces={liveTraces} focusTraceId={focusTraceId} />
        <RunCheckpoints taskId={taskId} status={task.status} />
        <section className="run-section"><h2>Usage</h2>
          {usage.loading ? <p role="status">Loading run usage…</p> : usage.error ? <RequestError error={`Could not load run usage: ${usage.error}`} retry={usage.retry} /> : <p>{usage.data?.totals ? usageLine(usage.data.totals) ?? '0 in · 0 out' : `Per-run usage is unavailable.${agent?.usage_24h ? ` Agent’s last 24h: ${usageLine(agent.usage_24h) ?? 'not recorded'}.` : ''}`}</p>}
        </section>
      </> : null}
    </div>
  </div>
}
