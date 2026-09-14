import type { Agent, AppStateSnapshot, Task } from './types'

export interface Failure { message: string; task_id?: number | null; at?: string | null }
export type FailureLedger = Record<number, { message: string | null; task_id?: number | null; at?: string | null }>

export function failureMessage(text?: string | null): string {
  return text?.replace(/^\[failed\]\s*/i, '').trim() || 'The task failed without an error message. Open the run for details.'
}

export function detailFailure(agent: Agent): Failure | null {
  const detail = agent.status_detail?.trim()
  return agent.status === 'red' && detail && !/^(idle|paused|ready|done|completed|cancelled|stopped|disabled)(\b|$)/i.test(detail)
    ? { message: failureMessage(detail) } : null
}

export function recordTask(ledger: FailureLedger, task: Task): FailureLedger {
  if (task.agent_id == null || !['failed', 'done'].includes(task.status)) return ledger
  const previous = ledger[task.agent_id]
  if ((previous?.task_id ?? -1) > task.id) return ledger
  return { ...ledger, [task.agent_id]: { task_id: task.id, at: task.finished_at,
    message: task.status === 'failed' ? failureMessage(task.result) : null } }
}

export function snapshotFailures(previous: FailureLedger, snapshot: AppStateSnapshot): FailureLedger {
  let next = previous
  for (const project of snapshot.projects ?? []) for (const task of project.tasks ?? []) next = recordTask(next, task)
  const agents = [snapshot.concierge, snapshot.administrator, ...(snapshot.agents ?? []),
    ...snapshot.projects.flatMap((p) => p.agents ?? [])]
  for (const agent of agents) {
    if (!agent) continue
    if ('last_error' in agent) {
      next = { ...next, [agent.id]: agent.last_error ?? { message: null } }
    } else if (!next[agent.id]) {
      const failure = detailFailure(agent)
      if (failure) next = { ...next, [agent.id]: failure }
    }
  }
  return next
}

export function agentFailure(agent: Agent, ledger: FailureLedger): Failure | null {
  if (agent.status === 'green' || agent.status === 'yellow') return null
  if ('last_error' in agent) return agent.last_error ?? null
  const known = ledger[agent.id]
  if (known) return known.message ? { ...known, message: known.message } : null
  return detailFailure(agent)
}
