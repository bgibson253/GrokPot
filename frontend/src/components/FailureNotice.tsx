import type { Agent } from '../types'
import { useAgentFailure, useDailyUX } from '../dailyUX'

export function FailureNotice({ agent }: { agent: Agent }) {
  const failure = useAgentFailure(agent)
  const { openTask, openProvider } = useDailyUX()
  if (!failure) return null
  return <span className="failure-notice" onClick={(e) => e.stopPropagation()} onKeyDown={(e) => e.stopPropagation()}>
    <span className="failure-cause">Failed — {failure.message}</span>
    <span className="failure-actions">
      <button className="btn btn-xs" onClick={() => openProvider(agent)}>Provider settings</button>
      {failure.task_id != null ? <button className="btn btn-xs" onClick={() => openTask(failure.task_id!)}>Inspect run</button> : null}
    </span>
  </span>
}
