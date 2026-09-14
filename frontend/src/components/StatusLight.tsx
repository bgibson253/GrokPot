import { useAgentFailure } from '../dailyUX'
import type { Agent } from '../types'
import type { AgentStatus } from '../types'

const LABEL: Record<AgentStatus, string> = {
  green: 'performing a task',
  yellow: 'waiting on another agent',
  red: 'idle',
}

export function StatusLight({
  status,
  detail,
  failed = false,
  size = 'sm',
}: {
  status: AgentStatus
  failed?: boolean
  detail?: string | null
  size?: 'sm' | 'md'
}) {
  const s: AgentStatus = status === 'green' || status === 'yellow' ? status : 'red'
  return (
    <span
      role="img"
      className={`light light-${failed ? 'failed' : s} light-${size}`}
      title={failed ? `Failed — ${detail ?? 'Open run for details'}` : detail ? `${LABEL[s]} — ${detail}` : LABEL[s]}
      aria-label={failed ? `Failed — ${detail ?? 'Open run for details'}` : LABEL[s]}
    >{failed ? '×' : s === 'green' ? '▶' : s === 'yellow' ? '…' : '–'}</span>
  )
}

/**
 * Purple cron badge — text is the human frequency (spec §3).
 *
 * v3.6 (§27.3): a job the Administrator scheduled arrives `approved: false` and
 * does not run yet, so the badge is dimmed and says so in its title.
 */
export function CronBadge({
  freq,
  count,
  approved,
}: {
  freq?: string | null
  count?: number
  approved?: boolean
}) {
  const awaiting = approved === false
  if (!freq && !count && !awaiting) return null
  const text = freq && freq.trim() ? freq : `${count ?? 1} cron job${(count ?? 1) === 1 ? '' : 's'}`
  return (
    <span
      className={`badge-cron${awaiting ? ' badge-cron-wait' : ''}`}
      title={awaiting ? `${text} — awaiting approval` : `Scheduled: ${text}`}
    >
      <span className="badge-cron-dot" />
      {text}
    </span>
  )
}

export function TierChip({ tier }: { tier?: string | null }) {
  if (!tier) return null
  return <span className={`chip chip-${tier}`}>{tier}</span>
}

export function AgentLight({ agent }: { agent: Agent }) {
  const failure = useAgentFailure(agent)
  return <StatusLight status={agent.status} failed={Boolean(failure)} detail={failure?.message ?? agent.status_detail} />
}
