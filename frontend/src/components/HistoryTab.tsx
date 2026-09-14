import { PatchView } from './PatchView'
import { useCallback, useEffect, useRef, useState } from 'react'
import { api, errMsg, optional } from '../api'
import { useConfirm } from './ConfirmDialog'
import { ExternalBox, RepoLine, useRollback } from '../rollback'
import { clockTime, stamp } from '../format'
import type { Checkpoint, CheckpointDiff, Project } from '../types'

/**
 * v3.7 (SPEC-v3 §29) — the project's History tab: every checkpoint, newest
 * first, with the diff behind each row and "Roll back to here" in front of it.
 * Tasks take one before and after they run; the user can take one by hand.
 */

const NEEDS_BACKEND = 'This backend has no checkpoints yet — rollback needs a newer one.'

/** How many files one diff panel lists before it stops and says how many are left. */
const FILE_CAP = 200

function sortRows(list: Checkpoint[]): Checkpoint[] {
  return [...list].sort((a, b) => {
    const ta = a.created_at ? Date.parse(a.created_at) : 0
    const tb = b.created_at ? Date.parse(b.created_at) : 0
    if (ta && tb && ta !== tb) return tb - ta
    return b.id - a.id
  })
}

/** `before` / `after` / `manual` / `pre-rollback`, and anything newer. */
function phaseClass(phase: string): string {
  return `chip-phase-${phase.replace(/[^a-z0-9-]+/gi, '-').toLowerCase()}`
}

function rowLabel(cp: Checkpoint): string {
  return cp.task_title ?? cp.label ?? (cp.phase === 'manual' ? 'Manual checkpoint' : '—')
}

export function HistoryTab({
  project,
  checkpointTick = 0,
  lastCheckpoint = null,
  onChanged,
}: {
  project: Project
  /** Bumped on every `checkpoint` websocket event (SPEC-v3 §29). */
  checkpointTick?: number
  /** The checkpoint that event carried, appended live. */
  lastCheckpoint?: Checkpoint | null
  onChanged?: () => void
}) {
  const [rows, setRows] = useState<Checkpoint[] | null>(null)
  const [gone, setGone] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [open, setOpen] = useState<number | null>(null)
  const [diff, setDiff] = useState<CheckpointDiff | null>(null)
  const [diffErr, setDiffErr] = useState<string | null>(null)
  const [diffBusy, setDiffBusy] = useState(false)
  const { dialog: confirmDialog, confirm } = useConfirm()
  /** Which diff was asked for last, so a slow answer never lands under a new row. */
  const wanted = useRef<number | null>(null)

  const running = (project.agents ?? []).some((a) => a.status === 'green')

  const load = useCallback(async () => {
    try {
      const res = await optional(api.checkpoints(project.id))
      if (res === null) {
        setGone(true)
        setRows([])
        return
      }
      setGone(false)
      setErr(null)
      setRows(sortRows(Array.isArray(res) ? res : []))
    } catch (e) {
      setErr(errMsg(e))
      setRows([])
    }
  }, [project.id])

  const rb = useRollback({
    onDone: () => {
      // A rollback files its own `pre-rollback` row: re-read so it is there to undo.
      void load()
      onChanged?.()
    },
  })

  useEffect(() => {
    setRows(null)
    setOpen(null)
    setDiff(null)
    setDiffErr(null)
    void load()
  }, [load])

  // Live rows: `checkpoint` events arrive while a task runs (before → after).
  useEffect(() => {
    if (checkpointTick <= 0) return
    const cp = lastCheckpoint
    if (!cp || cp.project_id !== project.id) return
    setRows((cur) => (cur === null ? cur : sortRows([cp, ...cur.filter((x) => x.id !== cp.id)])))
  }, [checkpointTick, lastCheckpoint, project.id])

  const toggleRow = (cp: Checkpoint) => {
    if (open === cp.id) {
      setOpen(null)
      wanted.current = null
      return
    }
    setOpen(cp.id)
    setDiff(null)
    setDiffErr(null)
    setDiffBusy(true)
    wanted.current = cp.id
    void optional(api.checkpointDiff(cp.id, true))
      .then((res) => {
        if (wanted.current !== cp.id) return
        if (res === null) setDiffErr(NEEDS_BACKEND)
        // A backend still filling this in may omit either list.
        else setDiff({ ...res, files: res.files ?? [], external: res.external ?? [] })
      })
      .catch((e: unknown) => {
        if (wanted.current === cp.id) setDiffErr(errMsg(e))
      })
      .finally(() => {
        if (wanted.current === cp.id) setDiffBusy(false)
      })
  }

  const takeNow = async () => {
    const res = await confirm({
      title: `Take a checkpoint of “${project.name}”`,
      danger: false,
      confirmLabel: 'Take checkpoint',
      body: 'This records the project workspace exactly as it is now, so you can come back to this point later.',
      input: { label: 'Label', placeholder: 'before the big rewrite', default: '' },
    })
    if (!res.ok) return
    setBusy(true)
    setErr(null)
    try {
      const cp = await optional(api.createCheckpoint(project.id, res.text || 'Manual checkpoint'))
      if (cp === null) {
        setErr(NEEDS_BACKEND)
        return
      }
      setRows((cur) => sortRows([cp, ...(cur ?? []).filter((x) => x.id !== cp.id)]))
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const rollTo = (cp: Checkpoint) =>
    void rb.rollbackTo({
      checkpointId: cp.id,
      taskTitle: cp.task_title ?? null,
      label: cp.label ?? null,
      projectName: project.name,
      running,
      undo: cp.phase === 'pre-rollback',
    })

  const list = rows ?? []

  return (
    <div className="hist-tab">
      <div className="tab-head">
        <span className="muted small">
          {rows === null
            ? 'Loading history…'
            : `${list.length} checkpoint${list.length === 1 ? '' : 's'}`}
        </span>
        <span className="spacer" />
        <button
          className="btn btn-xs"
          disabled={busy || gone}
          onClick={() => void takeNow()}
          title="Record the workspace as it is right now"
        >
          + Checkpoint now
        </button>
      </div>

      {rb.banner}
      {err ? <div className="error small wrap">{err}</div> : null}

      {gone ? (
        <div className="empty">
          {NEEDS_BACKEND} Once it is, every task records the workspace before and after it runs and
          you can come back to any point.
        </div>
      ) : rows === null ? (
        <div className="empty small">Loading history…</div>
      ) : list.length === 0 ? (
        <div className="empty">
          No checkpoints yet. Tasks take one before and after they run — or take one now with “+
          Checkpoint now”.
        </div>
      ) : (
        <ol className="hist-list">
          {list.map((cp) => {
            const isOpen = open === cp.id
            return (
              <li key={cp.id} className={`hist-row${isOpen ? ' hist-row-on' : ''}`}>
                <div className="hist-line">
                  <button
                    className="hist-main"
                    aria-expanded={isOpen}
                    onClick={() => toggleRow(cp)}
                    title={stamp(cp.created_at) || undefined}
                  >
                    <span className="hist-twisty" aria-hidden="true">
                      {isOpen ? '▾' : '▸'}
                    </span>
                    <span className="hist-time mono">{clockTime(cp.created_at) || '—'}</span>
                    <span className={`chip chip-phase ${phaseClass(String(cp.phase))}`}>
                      {cp.phase}
                    </span>
                    <span className="hist-agent muted small ellipsis">{cp.agent_name ?? '—'}</span>
                    <span className="hist-task ellipsis">{rowLabel(cp)}</span>
                    <span className="hist-sum muted small ellipsis">{cp.summary ?? ''}</span>
                  </button>
                  {cp.phase === 'pre-rollback' ? (
                    <button
                      className="btn btn-xs"
                      disabled={rb.busy}
                      onClick={() => rollTo(cp)}
                      title="Put the project back the way it was before that rollback"
                    >
                      ↶ Undo rollback
                    </button>
                  ) : null}
                </div>

                {isOpen ? (
                  <div className="hist-diff">
                    {diffBusy && !diff ? <div className="muted small">Loading diff…</div> : null}
                    {diffErr ? <div className="error small wrap">{diffErr}</div> : null}
                    {diff ? (
                      <>
                        <div className="hist-diff-head">
                          <span className="muted small">
                            {diff.files.length === 0
                              ? 'Nothing has changed since this checkpoint.'
                              : `${diff.files.length} file${diff.files.length === 1 ? '' : 's'} changed since`}
                          </span>
                          <span className="spacer" />
                          <button
                            className="btn btn-xs btn-danger"
                            disabled={rb.busy}
                            onClick={() => rollTo(cp)}
                            title={`Restore the workspace to this point${
                              cp.task_title ? ` — before “${cp.task_title}”` : ''
                            }`}
                          >
                            {cp.phase === 'pre-rollback' ? '↶ Undo rollback' : '↶ Roll back to here'}
                          </button>
                        </div>
                        {diff.files.length > 0 ? (
                          <ul className="hist-files">
                            {diff.files.slice(0, FILE_CAP).map((f) => (
                              <li key={f.path}>
                                <span
                                  className={`chip chip-file chip-file-${String(f.status).toLowerCase()}`}
                                >
                                  {f.status}
                                </span>
                                <code className="mono ellipsis" title={f.path}>
                                  {f.path}
                                </code>
                                {typeof f.additions === 'number' ? (
                                  <span className="hist-add">+{f.additions}</span>
                                ) : null}
                                {typeof f.deletions === 'number' ? (
                                  <span className="hist-del">−{f.deletions}</span>
                                ) : null}
                              </li>
                            ))}
                          </ul>
                        ) : null}
                        {diff.files.length > FILE_CAP ? (
                          <div className="muted small">
                            …and {diff.files.length - FILE_CAP} more.
                          </div>
                        ) : null}
                        <PatchView patch={diff.patch} truncated={diff.patch_truncated} />
                        <p className="muted small">Compared with the current workspace; later work may be included.</p>
                        <RepoLine repo={diff.repo} />
                        <ExternalBox actions={diff.external} />
                        {cp.commit_sha ? (
                          <div className="muted small mono ellipsis" title={cp.commit_sha}>
                            {cp.commit_sha.slice(0, 12)}
                          </div>
                        ) : null}
                      </>
                    ) : null}
                  </div>
                ) : null}
              </li>
            )
          })}
        </ol>
      )}

      {rb.dialog}
      {confirmDialog}
    </div>
  )
}
