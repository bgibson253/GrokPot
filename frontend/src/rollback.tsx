import { useCallback, useRef, useState, type ReactNode } from 'react'
import { ApiError, api, errMsg, optional } from './api'
import { useConfirm } from './components/ConfirmDialog'
import type {
  CheckpointDiff,
  CheckpointFile,
  ExternalAction,
  RollbackResult,
  TaskCheckpoints,
} from './types'

/**
 * v3.7 (SPEC-v3 §29) — one rollback flow, four entry points.
 *
 * The History tab, the agent console's `task_start` rows, the Tasks tab and the
 * Concierge chat all undo the same thing, so they all call `useRollback()`:
 * it fetches the diff, asks the question with the real numbers in it, handles
 * the 409 "something is still running" answer by re-offering with the cancel
 * switch on, and reports the outcome. A caller renders `dialog` + `banner` and
 * otherwise only says *which* checkpoint (or task) it means.
 */

const NEEDS_BACKEND =
  'Rollback needs a newer backend — this one has no checkpoints yet.'

export interface RollbackTarget {
  checkpointId: number
  /** The task this checkpoint sits in front of — the question names it. */
  taskTitle?: string | null
  /** A manual checkpoint's label, used when there is no task. */
  label?: string | null
  projectName?: string | null
  /** An agent in that project is working → offer "Cancel running tasks first". */
  running?: boolean
  /** Target is a `pre-rollback` row: rolling back to it undoes a rollback. */
  undo?: boolean
}

export type TaskRollbackMeta = Omit<RollbackTarget, 'checkpointId'>

export interface UseRollback {
  /** The confirm dialog — render it somewhere inside the calling surface. */
  dialog: ReactNode
  /** The "that worked" / "that failed" line, with a dismiss button. */
  banner: ReactNode
  busy: boolean
  notice: string | null
  flash: string | null
  dismiss: () => void
  /** Ask about, then perform, a rollback to one checkpoint. */
  rollbackTo: (target: RollbackTarget) => Promise<boolean>
  /** Same, for "before this task ran" — resolves the checkpoint first. */
  rollbackTask: (taskId: number, meta?: TaskRollbackMeta) => Promise<boolean>
}

function plural(n: number, word: string): string {
  return `${n} ${word}${n === 1 ? '' : 's'}`
}

function shortSha(sha?: string | null): string {
  return sha ? sha.slice(0, 8) : '—'
}

/**
 * What a rollback does to the files the diff lists: anything created since the
 * checkpoint is removed again, everything else existed then and is put back.
 */
export function fileCounts(files: CheckpointFile[] | null | undefined): {
  restored: number
  removed: number
} {
  let restored = 0
  let removed = 0
  for (const f of files ?? []) {
    if (f.status === 'A') removed += 1
    else restored += 1
  }
  return { restored, removed }
}

/** The red box: things that already left the machine and stay done. */
export function ExternalBox({ actions }: { actions?: ExternalAction[] | null }) {
  const list = actions ?? []
  if (list.length === 0) return null
  return (
    <div className="rb-external">
      <div className="rb-external-head">
        <span aria-hidden="true">⚠</span>
        <span className="strong">
          {plural(list.length, 'action')} cannot be undone
        </span>
      </div>
      <ul className="rb-external-list">
        {list.map((a, i) => (
          <li key={a.trace_id ?? `${a.tool}-${i}`}>
            <code className="mono">
              {a.tool}
              {a.action ? `.${a.action}` : ''}
            </code>{' '}
            <span className="wrap">{a.summary}</span>
          </li>
        ))}
      </ul>
      <div className="small wrap">
        Pushes, pull requests, issues and sent messages have already left this
        machine — rolling the files back does not take them back.
      </div>
    </div>
  )
}

/** The repo clone's state relative to the checkpoint, when it has one. */
export function RepoLine({ repo }: { repo: CheckpointDiff['repo'] }) {
  if (!repo) return null
  const ahead = typeof repo.ahead_of_checkpoint === 'number' ? repo.ahead_of_checkpoint : 0
  return (
    <div className="muted small wrap">
      Repo clone at <code className="mono">{shortSha(repo.head)}</code>
      {ahead > 0 ? ` · ${plural(ahead, 'commit')} after this point` : ''}
      {repo.dirty ? ' · uncommitted changes are replaced' : ''}
    </div>
  )
}

function titleFor(target: RollbackTarget): string {
  const where = target.projectName ? `“${target.projectName}”` : 'this project'
  if (target.undo) return `Undo the rollback of ${where}?`
  if (target.taskTitle) return `Roll back ${where} to before “${target.taskTitle}”?`
  if (target.label) return `Roll back ${where} to “${target.label}”?`
  return `Roll back ${where} to this checkpoint?`
}

function successLine(res: RollbackResult, target: RollbackTarget): string {
  const restored = res.restored?.files_restored ?? 0
  const removed = res.restored?.files_removed ?? 0
  const where = target.projectName ? `“${target.projectName}”` : 'the project'
  const head = target.undo ? `Undid the rollback of ${where}` : `Rolled back ${where}`
  const ext = res.external_not_undone?.length ?? 0
  const tail = ext > 0 ? ` ${plural(ext, 'external action')} could not be undone.` : ''
  return `${head} — ${plural(restored, 'file')} restored, ${removed} removed.${tail}`
}

type Attempt =
  | { kind: 'ok'; result: RollbackResult }
  | { kind: 'conflict'; message: string }
  | { kind: 'error'; message: string }

export function useRollback(opts?: { onDone?: (res: RollbackResult) => void }): UseRollback {
  const { dialog, confirm } = useConfirm()
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [flash, setFlash] = useState<string | null>(null)
  // Read through a ref so a caller may pass an inline callback without making
  // `rollbackTo` a new function on every render.
  const doneRef = useRef(opts?.onDone)
  doneRef.current = opts?.onDone

  const dismiss = useCallback(() => {
    setNotice(null)
    setFlash(null)
  }, [])

  const rollbackTo = useCallback(
    async (target: RollbackTarget): Promise<boolean> => {
      setNotice(null)
      setFlash(null)

      // The preview is what makes this question answerable: how many files move,
      // and what already escaped. No diff, no question.
      let fetched: CheckpointDiff | null = null
      setBusy(true)
      try {
        fetched = await optional(api.checkpointDiff(target.checkpointId))
      } catch (e) {
        setNotice(errMsg(e))
        return false
      } finally {
        setBusy(false)
      }
      if (fetched === null) {
        setNotice(NEEDS_BACKEND)
        return false
      }
      const diff = fetched
      const { restored, removed } = fileCounts(diff.files)

      const ask = (cancelDefault: boolean, conflict?: string | null) =>
        confirm({
          title: titleFor(target),
          confirmLabel: target.undo ? 'Undo rollback' : 'Roll back',
          body: (
            <div className="rb-preview">
              {conflict ? <div className="rb-conflict wrap">{conflict}</div> : null}
              <div className="wrap">
                {plural(restored, 'file')} restored · {removed} removed. The
                project workspace goes back to how it was
                {target.taskTitle ? ` before “${target.taskTitle}” ran` : ''}.
              </div>
              <RepoLine repo={diff.repo} />
              <ExternalBox actions={diff.external} />
            </div>
          ),
          // Cancelling work is the caller's hint, or the backend's 409.
          checkbox:
            target.running === true || cancelDefault
              ? {
                  label: 'Cancel running tasks first',
                  default: cancelDefault,
                  hint: 'A rollback under a running agent is refused — this stops its tasks, then rolls back.',
                }
              : undefined,
        })

      const attempt = async (cancelRunning: boolean): Promise<Attempt> => {
        setBusy(true)
        try {
          const res = await optional(api.rollback(target.checkpointId, cancelRunning))
          if (res === null) return { kind: 'error', message: NEEDS_BACKEND }
          if (res.ok === false) {
            return { kind: 'error', message: res.error ?? 'The rollback did not complete.' }
          }
          return { kind: 'ok', result: res }
        } catch (e) {
          // 409 = a project agent is still working (SPEC-v3 §29).
          if (e instanceof ApiError && e.status === 409) {
            return { kind: 'conflict', message: errMsg(e) }
          }
          return { kind: 'error', message: errMsg(e) }
        } finally {
          setBusy(false)
        }
      }

      const first = await ask(false)
      if (!first.ok) return false
      let cancelRunning = first.checked
      // One retry: the 409 is re-offered with the switch on, and a second refusal
      // is reported rather than asked about again.
      for (let tries = 0; tries < 2; tries += 1) {
        const outcome = await attempt(cancelRunning)
        if (outcome.kind === 'ok') {
          setFlash(successLine(outcome.result, target))
          doneRef.current?.(outcome.result)
          return true
        }
        if (outcome.kind === 'conflict' && tries === 0) {
          const again = await ask(true, outcome.message)
          if (!again.ok) return false
          cancelRunning = again.checked
          continue
        }
        setNotice(outcome.message)
        return false
      }
      return false
    },
    [confirm],
  )

  const rollbackTask = useCallback(
    async (taskId: number, meta: TaskRollbackMeta = {}): Promise<boolean> => {
      setNotice(null)
      setFlash(null)
      let cps: TaskCheckpoints | null = null
      setBusy(true)
      try {
        cps = await optional(api.taskCheckpoints(taskId))
      } catch (e) {
        setNotice(errMsg(e))
        return false
      } finally {
        setBusy(false)
      }
      if (cps === null) {
        setNotice(NEEDS_BACKEND)
        return false
      }
      const before = cps.before
      if (!before) {
        setNotice(
          meta.taskTitle
            ? `No checkpoint was taken before “${meta.taskTitle}” — there is nothing to roll back to.`
            : 'No checkpoint was taken before that task — there is nothing to roll back to.',
        )
        return false
      }
      return rollbackTo({
        ...meta,
        checkpointId: before.id,
        taskTitle: meta.taskTitle ?? before.task_title ?? null,
      })
    },
    [rollbackTo],
  )

  const banner =
    notice != null || flash != null ? (
      <div className={`rb-note${notice != null ? ' rb-note-err' : ' rb-note-ok'}`} role="status">
        <span className="wrap">{notice ?? flash}</span>
        <span className="spacer" />
        <button className="btn btn-xs" onClick={dismiss}>
          Dismiss
        </button>
      </div>
    ) : null

  return { dialog, banner, busy, notice, flash, dismiss, rollbackTo, rollbackTask }
}
