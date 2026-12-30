import { useCallback, useEffect, useRef, useState } from 'react'
import { api, errMsg } from '../api'
import { humanFreq } from './CronEditor'
import { ago, prettyArgs } from '../format'
import type { Agent, Approval, Project } from '../types'

function agentName(a: Approval, agentsById: Map<number, Agent>): string {
  if (a.agent_name) return a.agent_name
  if (a.agent_id != null) return agentsById.get(a.agent_id)?.name ?? `Agent ${a.agent_id}`
  return 'An agent'
}

/** The project a gate is about — the approval's, or the one named in the call. */
function projectName(
  a: Approval,
  args: Record<string, unknown>,
  projectsById?: Map<number, Project>,
): string {
  const named = text(args.project_name) || text(args.project)
  if (named) return named
  const id = a.project_id ?? (typeof args.project_id === 'number' ? args.project_id : null)
  if (id != null) return projectsById?.get(id)?.name ?? `project #${id}`
  return 'this project'
}

/** Arguments as an object, whether the backend sent a dict or JSON text. */
function argsOf(a: Approval): Record<string, unknown> {
  if (a.arguments && typeof a.arguments === 'object') return a.arguments
  if (!a.arguments_json) return {}
  try {
    const parsed = JSON.parse(a.arguments_json) as unknown
    return parsed && typeof parsed === 'object' ? (parsed as Record<string, unknown>) : {}
  } catch {
    return {}
  }
}

function recordOf(value: unknown): Record<string, unknown> {
  if (value && typeof value === 'object' && !Array.isArray(value)) return value as Record<string, unknown>
  if (typeof value === 'string') {
    try {
      const parsed = JSON.parse(value) as unknown
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) return parsed as Record<string, unknown>
    } catch {
      /* a plain string is not a config object */
    }
  }
  return {}
}

function commandText(command: unknown): string {
  if (Array.isArray(command)) return command.map((part) => text(part)).filter(Boolean).join(' ')
  return text(command)
}

/** The command, or the URL and body, for an Administrator custom-tool approval. */
function friendlyCustomTool(args: Record<string, unknown>): Friendly | null {
  if (text(args.action) !== 'create_custom_tool' && text(args.action) !== 'test_custom_tool') return null
  const params = recordOf(args.params)
  const cfg = recordOf(params.config)
  const kind = text(params.kind) || (cfg.url || cfg.method ? 'http' : cfg.command ? 'script' : '')
  const name = text(params.name) || text(params.slug) || 'a tool'
  if (text(args.action) === 'test_custom_tool') {
    const callArgs = params.arguments
    const rendered =
      callArgs && typeof callArgs === 'object' ? JSON.stringify(callArgs) : text(callArgs)
    return {
      title: `Run custom tool “${name}”?`,
      rows: [{ label: 'Arguments', value: rendered }].filter((r) => r.value !== ''),
    }
  }
  if (kind === 'script') {
    return {
      title: `Add script tool “${name}”?`,
      rows: [
        { label: 'Command', value: commandText(cfg.command), mono: true },
        { label: 'Asks before each use', value: 'Yes' },
      ].filter((r) => r.value !== ''),
    }
  }
  const body = cfg.body
  const bodyText = typeof body === 'string' ? body : body && typeof body === 'object' ? JSON.stringify(body) : ''
  return {
    title: `Add HTTP tool “${name}”?`,
    rows: [
      { label: 'Request', value: `${text(cfg.method) || 'GET'} ${text(cfg.url)}`.trim(), mono: true },
      { label: 'Body', value: bodyText },
      { label: 'Asks before each use', value: 'Yes' },
    ].filter((r) => r.value !== ''),
  }
}

function text(v: unknown): string {
  if (v == null) return ''
  if (typeof v === 'string') return v.trim()
  if (typeof v === 'number' || typeof v === 'boolean') return String(v)
  return ''
}

interface Friendly {
  title: string
  rows: { label: string; value: string; mono?: boolean }[]
}

/**
 * v3.6 (§27.3/§27.6) — the scheduling and gate approvals read as sentences
 * instead of raw JSON: "Schedule for Researcher — every day at 09:00",
 * "Gate: Publish newsletter?".
 */
/**
 * v4.0 (§32): the `vercel` tool's gated actions (and the Administrator's
 * `operate_agentdesk` twins) as one question each. The env value is never
 * shown — the backend redacts it, and the row would be the one place it leaks.
 */
function friendlyVercel(
  a: Approval,
  args: Record<string, unknown>,
  projectsById?: Map<number, Project>,
): Friendly | null {
  const action = text(args.action)
  const project = projectName(a, args, projectsById)
  const target = text(args.target) || (args.production === true || text(args.production) === 'true' ? 'production' : '')
  const depId = text(args.deployment_id)
  const rows: Friendly['rows'] = []
  const source = text(args.source)
  const ref = text(args.ref)

  if (a.tool === 'vercel') {
    switch (action) {
      case 'deploy':
        if (source && source !== 'auto') rows.push({ label: 'Source', value: source })
        if (ref) rows.push({ label: 'Ref', value: ref, mono: true })
        return {
          title: target === 'production' ? `Deploy ${project} to production?` : `Deploy a preview of ${project}?`,
          rows,
        }
      case 'promote':
        return {
          title: `Promote deployment${depId ? ` #${depId}` : ''} of ${project} to production?`,
          rows: depId ? [{ label: 'Deployment', value: `#${depId}`, mono: true }] : [],
        }
      case 'rollback':
        return {
          title: `Roll back ${project} to deployment${depId ? ` #${depId}` : ''}?`,
          rows: depId ? [{ label: 'Deployment', value: `#${depId}`, mono: true }] : [],
        }
      case 'env_set': {
        const key = text(args.key)
        const targets = Array.isArray(args.targets)
          ? args.targets.map((t) => text(t)).filter(Boolean).join(', ')
          : ''
        return {
          title: `Set ${key || 'an environment variable'} on ${project}?`,
          rows: [
            { label: 'Key', value: key, mono: true },
            { label: 'Targets', value: targets || 'production, preview, development' },
            { label: 'Value', value: 'hidden — stored encrypted on Vercel' },
          ].filter((r) => r.value !== ''),
        }
      }
      default:
        return {
          title: `Vercel: ${action || 'an action'} on ${project}`,
          rows,
        }
    }
  }

  if (a.tool === 'operate_agentdesk') {
    if (action === 'deploy') {
      return {
        title: target === 'production' ? `Deploy ${project} to production?` : `Deploy a preview of ${project}?`,
        rows,
      }
    }
    if (action === 'promote') {
      return {
        title: `Promote deployment${depId ? ` #${depId}` : ''} of ${project} to production?`,
        rows: depId ? [{ label: 'Deployment', value: `#${depId}`, mono: true }] : [],
      }
    }
    if (action === 'rollback_deployment') {
      return {
        title: `Roll back ${project} to deployment${depId ? ` #${depId}` : ''}?`,
        rows: depId ? [{ label: 'Deployment', value: `#${depId}`, mono: true }] : [],
      }
    }
  }

  return null
}

function friendly(
  a: Approval,
  agentsById: Map<number, Agent>,
  projectsById?: Map<number, Project>,
): Friendly | null {
  const args = argsOf(a)
  const expr = text(args.cron_expr)
  const freq = text(args.human_freq) || (expr ? humanFreq(expr) : '')

  if (a.tool === 'vercel' || a.tool === 'operate_agentdesk') {
    const nice = friendlyVercel(a, args, projectsById)
    if (nice) return nice
  }

  if (a.tool === 'write_file') {
    const path = text(args.path) || 'a file'
    const content = text(args.content)
    return {
      title: `Change ${path}?`,
      rows: [
        { label: 'Path', value: path, mono: true },
        { label: 'Content', value: content.length > 2000 ? `${content.slice(0, 2000)}…` : content },
      ].filter((r) => r.value !== ''),
    }
  }

  const custom = friendlyCustomTool(args)
  if (custom) return custom

  if (a.tool === 'schedule_cron') {
    const who = text(args.agent) || agentName(a, agentsById)
    return {
      title: `Schedule for ${who}${freq ? ` — ${freq}` : ''}`,
      rows: [
        { label: 'Runs', value: freq || 'on a schedule' },
        { label: 'Cron', value: expr, mono: true },
        { label: 'Each run', value: text(args.instructions) },
      ].filter((r) => r.value !== ''),
    }
  }

  if (a.tool === 'workflow_schedule') {
    const name = text(args.name) || `workflow #${text(args.workflow_id)}`
    return {
      title: `Schedule for workflow “${name}”${freq ? ` — ${freq}` : ''}`,
      rows: [
        { label: 'Runs', value: freq || 'on a schedule' },
        { label: 'Cron', value: expr, mono: true },
      ].filter((r) => r.value !== ''),
    }
  }

  if (a.tool === 'workflow_gate') {
    const title = text(args.title) || 'a workflow step'
    return {
      title: `Gate: ${title}`,
      rows: [
        { label: 'So far', value: text(args.summary) },
        { label: 'Run', value: text(args.run_id) ? `#${text(args.run_id)}` : '' },
      ].filter((r) => r.value !== ''),
    }
  }

  return null
}

/** Approve / Deny pair. Used by the inbox and inline on 🟡 agent cards. */
export function ApprovalActions({
  approval,
  onDecided,
  size = 'xs',
}: {
  approval: Approval
  onDecided?: () => void
  size?: 'xs' | 'sm'
}) {
  const [busy, setBusy] = useState<'approve' | 'deny' | null>(null)
  const [err, setErr] = useState<string | null>(null)

  const decide = async (kind: 'approve' | 'deny') => {
    setBusy(kind)
    setErr(null)
    try {
      if (kind === 'approve') await api.approve(approval.id)
      else await api.deny(approval.id)
      onDecided?.()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(null)
    }
  }

  return (
    <span className="appr-actions">
      <button
        className={`btn btn-${size} btn-primary`}
        disabled={busy !== null}
        onClick={() => void decide('approve')}
      >
        {busy === 'approve' ? '…' : 'Approve'}
      </button>
      <button
        className={`btn btn-${size} btn-danger`}
        disabled={busy !== null}
        onClick={() => void decide('deny')}
      >
        {busy === 'deny' ? '…' : 'Deny'}
      </button>
      {err ? <span className="error small">{err}</span> : null}
    </span>
  )
}

export function ApprovalItem({
  approval,
  agentsById,
  onDecided,
  projectsById,
}: {
  approval: Approval
  agentsById: Map<number, Agent>
  onDecided?: () => void
  /** v4.0 (§32): names the project in "Deploy <project> to production?". */
  projectsById?: Map<number, Project>
}) {
  const nice = friendly(approval, agentsById, projectsById)
  const args = nice ? '' : prettyArgs(approval.arguments, approval.arguments_json)
  return (
    <div className="appr">
      {nice ? (
        <>
          <div className="appr-head">
            <span className="strong wrap">{nice.title}</span>
            <span className="spacer" />
            <span className="muted small">{ago(approval.created_at)}</span>
          </div>
          <div className="muted small wrap">
            {agentName(approval, agentsById)} · <code className="mono">{approval.tool}</code>
            {approval.reason ? ` — ${approval.reason}` : ''}
          </div>
          {nice.rows.length > 0 ? (
            <dl className="appr-facts">
              {nice.rows.map((r) => (
                <div className="appr-fact" key={r.label}>
                  <dt className="muted small">{r.label}</dt>
                  <dd className={`small wrap${r.mono ? ' mono' : ''}`}>{r.value}</dd>
                </div>
              ))}
            </dl>
          ) : null}
        </>
      ) : (
        <>
          <div className="appr-head">
            <span className="strong">{agentName(approval, agentsById)}</span>
            <span className="muted small">wants to run</span>
            <code className="mono appr-tool">{approval.tool}</code>
            <span className="spacer" />
            <span className="muted small">{ago(approval.created_at)}</span>
          </div>
          {approval.reason ? <div className="muted small wrap">{approval.reason}</div> : null}
          {args ? <pre className="appr-args mono">{args}</pre> : null}
        </>
      )}
      <div className="row-right">
        <ApprovalActions approval={approval} onDecided={onDecided} />
      </div>
    </div>
  )
}

/** Header bell with a pending count and a dropdown panel (SPEC-v2 C4). */
export function ApprovalsInbox({
  approvals,
  agentsById,
  onDecided,
  error,
}: {
  approvals: Approval[]
  agentsById: Map<number, Agent>
  onDecided?: () => void
  error?: string | null
}) {
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLDivElement | null>(null)
  const pending = approvals.filter((a) => (a.status ?? 'pending') === 'pending')

  const close = useCallback(() => setOpen(false), [])

  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) close()
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') close()
    }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKey)
    }
  }, [open, close])

  return (
    <div className="hdr-pop" ref={ref}>
      <button
        className={`btn btn-xs${pending.length ? ' btn-alert' : ''}`}
        onClick={() => setOpen((v) => !v)}
        title={pending.length ? `${pending.length} pending approval(s)` : 'No pending approvals'}
        aria-label={
          pending.length ? `Approvals — ${pending.length} pending` : 'Approvals — none pending'
        }
        aria-haspopup="dialog"
        aria-expanded={open}
      >
        <span aria-hidden="true">🔔</span>
        {pending.length ? <span className="hdr-count">{pending.length}</span> : null}
      </button>
      {open ? (
        <div className="hdr-panel" role="dialog" aria-label="Approvals">
          <div className="hdr-panel-head">
            <span className="strong">Approvals</span>
            <span className="spacer" />
            <span className="muted small">{pending.length} pending</span>
          </div>
          <div className="hdr-panel-body">
            {error ? <div className="error small">{error}</div> : null}
            {!error && pending.length === 0 ? (
              <div className="empty small">
                Nothing waiting. Risky tool calls appear here when approvals are on.
              </div>
            ) : null}
            {pending.map((a) => (
              <ApprovalItem key={a.id} approval={a} agentsById={agentsById} onDecided={onDecided} />
            ))}
          </div>
        </div>
      ) : null}
    </div>
  )
}
