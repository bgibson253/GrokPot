import { stamp } from '../format'
import { duration } from '../runDetails'
import { useDailyUX } from '../dailyUX'
import { failureMessage } from '../agentState'
import { RequestError } from './RequestState'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, errMsg, optional } from '../api'
import { useRollback } from '../rollback'
import type { Agent, Project, Task, TaskStatus } from '../types'

const CANCELLABLE: TaskStatus[] = ['queued', 'running', 'blocked']
const RETRYABLE: TaskStatus[] = ['failed', 'cancelled', 'done']
/** v3.7 (§29): a queued task has not taken its `before` checkpoint yet. */
const ROLLBACKABLE: TaskStatus[] = ['running', 'failed', 'cancelled', 'done', 'blocked']

export function TasksView({ project }: { project: Project }) {
  const { openTask, openProvider, resyncEpoch } = useDailyUX()
  const [status, setStatus] = useState('all')
  const [sort, setSort] = useState('newest')
  const [page, setPage] = useState(0)
  const [loadErr, setLoadErr] = useState<string | null>(null)
  const seq = useRef(0)
  const [fetched, setFetched] = useState<Task[]>([])
  const [loading, setLoading] = useState(false)
  const [busyId, setBusyId] = useState<number | null>(null)
  const [rowErr, setRowErr] = useState<{ id: number; msg: string } | null>(null)
  const agents: Agent[] = project.agents ?? []

  // Re-fetch when the agent roster changes — not on every websocket snapshot,
  // which hands down an equal-but-new `agents` array.
  const roster = agents.map((a) => a.id).join(',')
  const idsRef = useRef<number[]>([])
  idsRef.current = agents.map((a) => a.id)
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  const reload = useCallback(async () => {
    const request = ++seq.current
    setLoading(true)
    setLoadErr(null)
    const results = await Promise.allSettled(idsRef.current.map((id) => api.agentTasks(id)))
    if (!alive.current || request !== seq.current) return
    const rows = results.flatMap((r) => r.status === 'fulfilled' ? r.value : [])
    const errors = results.filter((r): r is PromiseRejectedResult => r.status === 'rejected')
    setFetched((prev) => errors.length ? [...new Map([...prev, ...rows].map((t) => [t.id, t])).values()] : rows)
    setLoadErr(errors.length ? `Could not load tasks for ${errors.length} agent(s): ${errors.map((r) => errMsg(r.reason)).join('; ')}` : null)
    setLoading(false)
  }, [])

  useEffect(() => {
    setFetched([])
    setRowErr(null)
    void reload()
    return () => { seq.current += 1 }
  }, [project.id, roster, reload, resyncEpoch])

  const tasks = useMemo(() => {
    const byId = new Map<number, Task>()
    for (const t of fetched) byId.set(t.id, t)
    for (const t of project.tasks ?? []) byId.set(t.id, { ...byId.get(t.id), ...t })
    return Array.from(byId.values()).sort((a, b) => b.id - a.id)
  }, [fetched, project.tasks])

  const filtered = useMemo(() => tasks.filter((task) => status === 'all' || task.status === status).sort((a, b) => sort === 'running' ? Number(b.status === 'running') - Number(a.status === 'running') || b.id - a.id : b.id - a.id), [tasks, status, sort])
  const shownPage = Math.min(page, Math.max(0, Math.ceil(filtered.length / 100) - 1))
  const nameFor = (id?: number | null) =>
    (id != null ? agents.find((a) => a.id === id)?.name : null) ?? '—'

  // v3.7 (§29): the same "undo this task" flow the console and the chat use.
  const rb = useRollback({ onDone: () => void reload() })
  const projectBusy = agents.some((a) => a.status === 'green')

  /** SPEC-v3 §4 — cancel / retry, degrading to a note on an older backend. */
  const act = async (t: Task, what: 'cancel' | 'retry') => {
    setBusyId(t.id)
    setRowErr(null)
    try {
      const res = await optional(what === 'cancel' ? api.cancelTask(t.id) : api.retryTask(t.id))
      if (res === null) {
        setRowErr({
          id: t.id,
          msg: `${what === 'cancel' ? 'Cancelling' : 'Retrying'} tasks needs a newer backend.`,
        })
        return
      }
      if (what === 'retry' && 'id' in res) openTask(Number(res.id))
      await reload()
    } catch (e) {
      setRowErr({ id: t.id, msg: errMsg(e) })
    } finally {
      setBusyId(null)
    }
  }

  if (loading && tasks.length === 0 && !loadErr) return <div className="empty" role="status">Loading tasks…</div>
  if (tasks.length === 0 && loadErr) return <RequestError error={loadErr} retry={() => void reload()} busy={loading} />
  if (tasks.length === 0) return <div className="empty">No tasks for this project yet.</div>

  return (
    <>
      {loadErr ? <RequestError error={loadErr} retry={() => void reload()} busy={loading} /> : null}
      {loading ? <div role="status">Refreshing tasks…</div> : null}
      {rb.banner}
      <div className="task-controls"><label>Status <select aria-label="Task status" value={status} onChange={(e) => { setStatus(e.target.value); setPage(0) }}>{['all', 'running', 'queued', 'blocked', 'failed', 'done', 'cancelled'].map((value) => <option key={value}>{value}</option>)}</select></label><label>Sort <select aria-label="Task sort" value={sort} onChange={(e) => { setSort(e.target.value); setPage(0) }}><option value="newest">Newest first</option><option value="running">Running first</option></select></label><span>{filtered.length} tasks</span></div>
      {!filtered.length ? <p>No tasks match this status.</p> : null}
      <div className="table-wrap">
        <table className="table">
        <thead>
          <tr>
            <th>#</th>
            <th>Task</th>
            <th>Agent</th>
            <th>Status</th>
            <th>Created / elapsed</th>
            <th>Result</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {filtered.slice(shownPage * 100, (shownPage + 1) * 100).map((t) => {
            const canCancel = CANCELLABLE.includes(t.status)
            const canRetry = RETRYABLE.includes(t.status)
            const canRollback = ROLLBACKABLE.includes(t.status)
            return (
              <tr key={t.id}>
                <td className="mono small">{t.id}</td>
                <td>
                  <button className="link task-link" data-task-open={t.id} onClick={() => openTask(t.id)}>{t.title}</button>
                  {t.instructions ? (
                    <details className="task-detail"><summary>Instructions</summary><pre>{t.instructions}</pre></details>
                  ) : null}
                </td>
                <td>{nameFor(t.agent_id)}</td>
                <td>
                  <span className={`chip chip-task chip-${t.status}`}>{t.status === 'failed' ? `Failed — ${failureMessage(t.result)}` : t.status}</span>
                  {t.status === 'failed' ? <button className="btn btn-xs" onClick={() => openProvider(agents.find((a) => a.id === t.agent_id))}>Provider settings</button> : null}
                </td>
                <td>{stamp(t.created_at)}<br /><span className="muted small">{t.finished_at ? `${duration(t.created_at, t.finished_at)} since creation` : t.status}</span></td>
                <td>{t.result ? <details className="task-detail"><summary>Full result</summary><pre>{t.result}</pre></details> : '—'}</td>
                <td className="f1-task-actions">
                  {canCancel ? (
                    <button
                      className="btn btn-xs btn-danger"
                      disabled={busyId === t.id}
                      onClick={() => void act(t, 'cancel')}
                      title={t.status === 'running' ? 'Stop this task now' : 'Take it out of the queue'}
                    >
                      Cancel
                    </button>
                  ) : null}
                  {canRetry ? (
                    <button
                      className="btn btn-xs"
                      disabled={busyId === t.id}
                      onClick={() => void act(t, 'retry')}
                      title="Queue the same instructions again"
                    >
                      Retry
                    </button>
                  ) : null}
                  {/* v3.7 (§29): back to the checkpoint taken before this ran. */}
                  {canRollback ? (
                    <button
                      className="btn btn-xs"
                      disabled={rb.busy}
                      onClick={() =>
                        void rb.rollbackTask(t.id, {
                          taskTitle: t.title,
                          projectName: project.name,
                          running: projectBusy,
                        })
                      }
                      title={`Restore the workspace to how it was before “${t.title}” ran`}
                    >
                      ↶ Roll back
                    </button>
                  ) : null}
                  {rowErr?.id === t.id ? (
                    <div className="error small wrap" role="alert">{rowErr.msg}</div>
                  ) : null}
                </td>
              </tr>
            )
          })}
        </tbody>
        </table>
      </div>
      {filtered.length > 100 ? <nav className="task-controls" aria-label="Task pages"><button className="btn btn-xs" disabled={shownPage === 0} onClick={() => setPage(shownPage - 1)}>Previous page</button><span>Page {shownPage + 1} of {Math.ceil(filtered.length / 100)}</span><button className="btn btn-xs" disabled={(shownPage + 1) * 100 >= filtered.length} onClick={() => setPage(shownPage + 1)}>Next page</button></nav> : null}
      {rb.dialog}
    </>
  )
}
