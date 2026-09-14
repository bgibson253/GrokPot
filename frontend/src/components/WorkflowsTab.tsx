import { useCallback, useEffect, useMemo, useState } from 'react'
import { api, errMsg, optional } from '../api'
import { useConfirm } from './ConfirmDialog'
import { humanFreq } from './CronEditor'
import { RunStatusChip, TriggerBadge, WorkflowEditor, isActiveRun, triggerFreq } from './WorkflowEditor'
import { ago, clockTime } from '../format'
import { WORKFLOW_TEMPLATES, projectWorkflowAgents, workflowTemplateGraph } from '../workflowTemplates'
import type {
  Agent,
  WorkflowGraph,
  Project,
  Workflow,
  WorkflowRun,
  WorkflowTemplate,
  WorkflowTrigger,
  WorkflowTriggerType,
} from '../types'

/**
 * SPEC-v3 §27.6 — the project's **Workflows** tab: the list with its actions, the
 * "+ New workflow" dialog, and the visual editor it hands off to.
 */

const SCHEDULE_PRESETS: { label: string; expr: string }[] = [
  { label: 'every 15 min', expr: '*/15 * * * *' },
  { label: 'hourly', expr: '0 * * * *' },
  { label: 'daily 09:00', expr: '0 9 * * *' },
  { label: 'weekly Mon 09:00', expr: '0 9 * * 1' },
]

/** The newest run we know of: what the list fetched, or a fresher live event. */
function latestRun(wf: Workflow, liveRuns: Record<number, WorkflowRun>): WorkflowRun | null {
  let best: WorkflowRun | null = wf.last_run ?? null
  for (const r of Object.values(liveRuns)) {
    if (r.workflow_id !== wf.id) continue
    if (!best || r.id >= best.id) best = r
  }
  return best
}

// ---------------------------------------------------------------------------
// + New workflow
// ---------------------------------------------------------------------------

function NewWorkflowDialog({
  projectName,
  agents,
  templates,
  onClose,
  onCreate,
}: {
  projectName: string
  agents: Agent[]
  templates: WorkflowTemplate[]
  onClose: () => void
  onCreate: (body: {
    name: string
    description: string
    graph: WorkflowGraph
    trigger: WorkflowTrigger
  }) => Promise<string | null>
}) {
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [template, setTemplate] = useState(templates[0]?.id ?? 'blank')
  const [kind, setKind] = useState<WorkflowTriggerType>('manual')
  const [expr, setExpr] = useState('0 9 * * *')
  const [source, setSource] = useState('github_issue')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  const trigger: WorkflowTrigger =
    kind === 'schedule'
      ? { type: 'schedule', cron_expr: expr.trim(), human_freq: humanFreq(expr.trim()) }
      : kind === 'event'
        ? { type: 'event', source, filter: null }
        : { type: 'manual' }

  const preview = useMemo(() => template === 'blank' || agents.length ? workflowTemplateGraph(template, agents) : null, [template, agents])

  const create = () => {
    if (!name.trim() || !preview) return
    setBusy(true)
    setErr(null)
    void onCreate({ name: name.trim(), description: description.trim(), graph: preview, trigger })
      .then((message) => {
        if (message) setErr(message)
      })
      .catch((e: unknown) => setErr(errMsg(e)))
      .finally(() => setBusy(false))
  }

  return (
    <div
      className="modal-backdrop"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div
        className="modal"
        role="dialog"
        aria-modal="true"
        aria-label="New workflow"
        onKeyDown={(e) => {
          if (e.key === 'Escape') {
            e.stopPropagation()
            onClose()
          }
        }}
      >
        <div className="modal-head">
          <h2>New workflow in {projectName}</h2>
          <button className="btn btn-xs" onClick={onClose}>
            Close
          </button>
        </div>

        <div className="modal-body">
          <div className="field-block">
            <label className="lbl" htmlFor="wf-new-name">
              Name
            </label>
            <div className="field-ctl">
              <input
                id="wf-new-name"
                className="input"
                autoFocus
                placeholder="Weekly competitor digest"
                value={name}
                onChange={(e) => setName(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && name.trim() && !busy) create()
                }}
              />
            </div>
          </div>

          <div className="field-block">
            <label className="lbl" htmlFor="wf-new-desc">
              What it does
            </label>
            <div className="field-ctl">
              <input
                id="wf-new-desc"
                className="input"
                placeholder="optional — one line"
                value={description}
                onChange={(e) => setDescription(e.target.value)}
              />
            </div>
          </div>

          <div className="tab-head">
            <h3 className="section-title">Start from</h3>
          </div>
          <div className="wf-tpl-list">
            {templates.map((t) => (
              <label
                key={t.id}
                className={`wf-tpl${template === t.id ? ' wf-tpl-on' : ''}`}
              >
                <input
                  type="radio"
                  name="wf-template"
                  value={t.id}
                  checked={template === t.id}
                  onChange={() => setTemplate(t.id)}
                />
                <span className="wf-tpl-text">
                  <span className="strong small">{t.name}</span>
                  {t.description ? <span className="muted small wrap">{t.description}</span> : null}
                </span>
              </label>
            ))}
          </div>

          <div className="field-block">
            <h3 className="section-title">Agent assignments · {projectName}</h3>
            {!agents.length ? <p className="muted small">This project has no agents. Add one first, or choose Blank canvas.</p> : null}
            {preview?.nodes.filter(n => n.type === 'step').map(node => (
              <div key={node.id} className="muted small">{node.title} → {node.agent_name}</div>
            ))}
            {agents.length === 1 && template !== 'blank' ? <p className="muted small">The project’s agent handles each step. You can change assignments in the editor.</p> : null}
          </div>
          <div className="tab-head">
            <h3 className="section-title">Trigger</h3>
          </div>
          <div className="wf-trigger">
            <div className="wf-trigger-kinds" role="group" aria-label="Trigger type">
              {(['manual', 'schedule', 'event'] as WorkflowTriggerType[]).map((t) => (
                <button
                  key={t}
                  className={`btn btn-xs${kind === t ? ' btn-active' : ''}`}
                  aria-pressed={kind === t}
                  onClick={() => setKind(t)}
                >
                  {t === 'manual' ? '▷ manual' : t === 'schedule' ? '⏰ schedule' : '⚡ event'}
                </button>
              ))}
            </div>
            {kind === 'schedule' ? (
              <>
                {SCHEDULE_PRESETS.map((p) => (
                  <button
                    key={p.expr}
                    className={`btn btn-xs${expr === p.expr ? ' btn-active' : ''}`}
                    onClick={() => setExpr(p.expr)}
                  >
                    {p.label}
                  </button>
                ))}
                <input
                  className="input mono wf-cron"
                  value={expr}
                  aria-label="Cron expression"
                  placeholder="min hour dom mon dow"
                  onChange={(e) => setExpr(e.target.value)}
                />
                <span className="muted small">shows as “{humanFreq(expr.trim())}”</span>
              </>
            ) : null}
            {kind === 'event' ? (
              <>
                <select
                  className="select wf-event-src"
                  value={source}
                  aria-label="Event source"
                  onChange={(e) => setSource(e.target.value)}
                >
                  {['github_issue', 'github_pr', 'message', 'memory', 'task_done'].map((s) => (
                    <option key={s} value={s}>
                      {s.replace(/_/g, ' ')}
                    </option>
                  ))}
                </select>
                <span className="chip wf-chip-event">coming soon — stored, never fired yet</span>
              </>
            ) : null}
          </div>
          {kind === 'schedule' ? (
            <div className="hint">
              Schedules you create here start straight away — only the ones the Administrator
              proposes wait for your approval.
            </div>
          ) : null}

          {err ? <div className="error small wrap">{err}</div> : null}
        </div>

        <div className="modal-foot">
          <span className="spacer" />
          <button className="btn btn-xs" onClick={onClose}>
            Cancel
          </button>
          <button
            className="btn btn-xs btn-primary"
            disabled={busy || !name.trim() || !preview}
            onClick={create}
          >
            {busy ? 'Creating…' : 'Create workflow'}
          </button>
        </div>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// one row
// ---------------------------------------------------------------------------

function WorkflowRow({
  wf,
  run,
  busy,
  onEdit,
  onRun,
  onTogglePause,
  onDelete,
  onDecideSchedule,
}: {
  wf: Workflow
  run: WorkflowRun | null
  busy: boolean
  onEdit: () => void
  onRun: () => void
  onTogglePause: () => void
  onDelete: () => void
  onDecideSchedule: (approve: boolean) => void
}) {
  const paused = wf.status === 'paused'
  const schedule = wf.trigger?.type === 'schedule'
  const awaiting = schedule && wf.schedule_approved === false
  const runs = wf.runs_count ?? 0

  return (
    <div className={`wf-row${paused ? ' wf-row-paused' : ''}`}>
      <div className="wf-row-head">
        <button className="link strong" onClick={onEdit} title="Open the visual editor">
          {wf.name}
        </button>
        <span className={`chip chip-status chip-${wf.status}`}>{wf.status}</span>
        <TriggerBadge trigger={wf.trigger} approved={!awaiting} />
        {awaiting ? (
          <>
            <span className="chip chip-warn" title="This schedule needs your approval before it runs">
              awaiting approval
            </span>
            <button
              className="btn btn-xs btn-primary"
              disabled={busy}
              onClick={() => onDecideSchedule(true)}
            >
              Approve
            </button>
            <button
              className="btn btn-xs btn-danger"
              disabled={busy}
              onClick={() => onDecideSchedule(false)}
            >
              Reject
            </button>
          </>
        ) : null}
        <span className="spacer" />
        {wf.created_by === 'administrator' ? (
          <span className="chip" title="Planned by the Administrator">
            ✦ administrator
          </span>
        ) : null}
      </div>

      {wf.description ? <div className="muted small wrap">{wf.description}</div> : null}

      <div className="wf-row-meta">
        <span className="muted small">
          {wf.graph?.nodes?.length ?? 0} step{(wf.graph?.nodes?.length ?? 0) === 1 ? '' : 's'} · v
          {wf.version}
        </span>
        {run ? (
          <>
            <span className="muted small">last run</span>
            <RunStatusChip status={run.status} />
            <span className="muted small" title={run.started_at ?? ''}>
              {ago(run.started_at) || clockTime(run.started_at)}
            </span>
          </>
        ) : (
          <span className="muted small">never run</span>
        )}
        {runs > 0 ? (
          <span className="muted small">
            · {runs} run{runs === 1 ? '' : 's'}
          </span>
        ) : null}
        {schedule && !awaiting ? (
          <span className="muted small">· {triggerFreq(wf.trigger)}</span>
        ) : null}
        <span className="spacer" />
        <button
          className="btn btn-xs"
          disabled={busy || paused}
          title={paused ? 'Resume it first' : 'Run this workflow now'}
          onClick={onRun}
        >
          ▶ Run
        </button>
        <button className="btn btn-xs" disabled={busy} onClick={onTogglePause}>
          {paused ? '▶ Resume' : '⏸ Pause'}
        </button>
        <button className="btn btn-xs" onClick={onEdit}>
          Edit
        </button>
        <button className="btn btn-xs btn-danger" disabled={busy} onClick={onDelete}>
          Delete
        </button>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// the tab
// ---------------------------------------------------------------------------

export function WorkflowsTab({
  project,
  liveRuns,
  workflowsTick = 0,
  openCreate = 0,
  onCreateHandled,
  onOpenAgent,
  onChanged,
}: {
  project: Project
  /** Live `workflow_run` events by run id, from `useAppState`. */
  liveRuns: Record<number, WorkflowRun>
  /** Bumped on every `workflow` websocket event so the list re-reads. */
  workflowsTick?: number
  /** Bumped by the shell (tree → "New workflow…") to open the create dialog. */
  openCreate?: number
  /** Told when that signal has been acted on, so it fires exactly once. */
  onCreateHandled?: () => void
  onOpenAgent?: (agentId: number) => void
  onChanged?: () => void
}) {
  const [list, setList] = useState<Workflow[] | null>(null)
  const [gone, setGone] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const [busyId, setBusyId] = useState<number | null>(null)
  const [creating, setCreating] = useState(false)
  const [editing, setEditing] = useState<number | null>(null)
  const { dialog, confirm } = useConfirm()

  const load = useCallback(async () => {
    const res = await optional(api.workflows(project.id))
    if (res === null) {
      setGone(true)
      setList([])
      return
    }
    setGone(false)
    setList(Array.isArray(res) ? res : [])
  }, [project.id])

  useEffect(() => {
    void load().catch((e: unknown) => setErr(errMsg(e)))
  }, [load, workflowsTick])


  useEffect(() => {
    if (openCreate <= 0) return
    setCreating(true)
    onCreateHandled?.()
  }, [openCreate, onCreateHandled])

  useEffect(() => {
    if (!note) return
    const t = window.setTimeout(() => setNote(null), 5000)
    return () => window.clearTimeout(t)
  }, [note])

  const changed = useCallback(() => {
    void load().catch((e: unknown) => setErr(errMsg(e)))
    onChanged?.()
  }, [load, onChanged])

  const act = useCallback(
    async (wf: Workflow, label: string, call: Promise<unknown>) => {
      setBusyId(wf.id)
      setErr(null)
      try {
        const res = await optional(call)
        if (res === null) setErr(`${label} needs a newer backend.`)
        else setNote(`${label} — ${wf.name}.`)
        changed()
      } catch (e) {
        setErr(errMsg(e))
      } finally {
        setBusyId(null)
      }
    },
    [changed],
  )

  const remove = useCallback(
    (wf: Workflow) => {
      void (async () => {
        const res = await confirm({
          title: `Delete “${wf.name}”?`,
          confirmLabel: 'Delete workflow',
          body: 'Its graph, schedule and run history go with it. This cannot be undone.',
        })
        if (!res.ok) return
        await act(wf, 'Deleted', api.deleteWorkflow(wf.id))
      })()
    },
    [act, confirm],
  )

  const create = useCallback(
    async (body: { name: string; description: string; graph: WorkflowGraph; trigger: WorkflowTrigger }) => {
      const res = await optional(
        api.createWorkflow(project.id, {
          name: body.name,
          description: body.description || undefined,
          graph: body.graph,
          trigger: body.trigger,
        }),
      )
      if (res === null) return 'Creating workflows needs a newer backend.'
      setCreating(false)
      changed()
      setEditing(res.id)
      return null
    },
    [changed, project.id],
  )

  const rows = useMemo(() => list ?? [], [list])

  if (editing != null) {
    return (
      <>
        <WorkflowEditor
          key={editing}
          workflowId={editing}
          project={project}
          liveRuns={liveRuns}
          confirm={confirm}
          onClose={() => setEditing(null)}
          onChanged={changed}
          onOpenAgent={onOpenAgent}
        />
        {dialog}
      </>
    )
  }

  return (
    <>
      <div className="tab-head">
        <span className="muted small">
          {rows.length} workflow{rows.length === 1 ? '' : 's'}
        </span>
        {note ? <span className="muted small wrap">{note}</span> : null}
        <span className="spacer" />
        <button
          className="btn btn-xs btn-primary"
          disabled={gone}
          title={gone ? 'This backend has no workflows yet' : 'Create a workflow'}
          onClick={() => setCreating(true)}
        >
          + New workflow
        </button>
      </div>

      {err ? <div className="error small wrap">{err}</div> : null}

      {gone ? (
        <div className="empty">
          This backend has no <code className="mono">/api/workflows</code> yet — workflows appear
          here once it is updated.
        </div>
      ) : null}

      {!gone && list === null ? <div className="muted small">Loading workflows…</div> : null}

      {!gone && list !== null && rows.length === 0 ? (
        <div className="empty">
          No workflows yet. A workflow is a repeatable pipeline — research → draft → review →
          publish — that runs the project’s agents in order, with gates where you want the last
          word. Use “+ New workflow”, or ask the Administrator for one.
        </div>
      ) : null}

      <div className="wf-list">
        {rows.map((wf) => (
          <WorkflowRow
            key={wf.id}
            wf={wf}
            run={latestRun(wf, liveRuns)}
            busy={busyId === wf.id}
            onEdit={() => setEditing(wf.id)}
            onRun={() => void act(wf, 'Started', api.runWorkflow(wf.id))}
            onTogglePause={() =>
              void act(
                wf,
                wf.status === 'paused' ? 'Resumed' : 'Paused',
                wf.status === 'paused' ? api.resumeWorkflow(wf.id) : api.pauseWorkflow(wf.id),
              )
            }
            onDelete={() => remove(wf)}
            onDecideSchedule={(approve) =>
              void act(
                wf,
                approve ? 'Schedule approved' : 'Schedule rejected',
                approve ? api.approveWorkflowSchedule(wf.id) : api.rejectWorkflowSchedule(wf.id),
              )
            }
          />
        ))}
      </div>

      {rows.some((wf) => isActiveRun(latestRun(wf, liveRuns)?.status)) ? (
        <div className="muted small">A run is in flight — open it to watch the graph light up.</div>
      ) : null}

      {creating ? (
        <NewWorkflowDialog
          projectName={project.name}
          agents={projectWorkflowAgents(project.agents ?? [], project.id)}
          templates={WORKFLOW_TEMPLATES}
          onClose={() => setCreating(false)}
          onCreate={create}
        />
      ) : null}

      {dialog}
    </>
  )
}
