import { useCallback, useEffect, useRef, useState } from 'react'
import { api, errMsg, optional, quiet } from '../api'
import { clockTime, fmtCost, fmtTokens, tokensIn, tokensOut } from '../format'
import { providerTitle } from './ModelPicker'
import { KEYS, loadJson, saveJson } from '../storage'
import {
  USAGE_WINDOWS,
  type Project,
  type SubscriptionUsage,
  type SubscriptionWindow,
  type UsageByAccount,
  type UsageRow,
  type UsageSummary,
  type UsageWindow,
} from '../types'

// ---------------------------------------------------------------------------
// Budgets (SPEC-v3 §5)
// ---------------------------------------------------------------------------

function pctOf(spend: number, budget: number): number {
  if (!(budget > 0)) return 0
  return Math.max(0, (spend / budget) * 100)
}

/** amber at 80 %, red at 100 % — the thresholds the backend notifies on. */
export function budgetLevel(spend: number, budget: number): 'ok' | 'warn' | 'over' {
  const pct = pctOf(spend, budget)
  if (!(budget > 0)) return 'ok'
  if (pct >= 100) return 'over'
  if (pct >= 80) return 'warn'
  return 'ok'
}

/** `$spend / $budget` plus a thin bar; renders the "no budget" state too. */
export function BudgetBar({
  spend,
  budget,
  title = 'Month to date',
}: {
  spend?: number | null
  budget?: number | null
  title?: string
}) {
  const s = Number(spend ?? 0) || 0
  const b = Number(budget ?? 0) || 0
  if (!(b > 0)) {
    return (
      <span className="f1-budget f1-budget-none" title={`${title} — no budget set`}>
        <span className="mono small">{fmtCost(s)}</span>
        <span className="muted small">no budget</span>
      </span>
    )
  }
  const level = budgetLevel(s, b)
  const pct = Math.min(100, pctOf(s, b))
  return (
    <span className={`f1-budget f1-budget-${level}`} title={`${title}: ${fmtCost(s)} of ${fmtCost(b)}`}>
      <span className="mono small">
        {fmtCost(s)} / {fmtCost(b)}
      </span>
      <span className="f1-budget-track" aria-hidden="true">
        <span className="f1-budget-fill" style={{ width: `${pct}%` }} />
      </span>
    </span>
  )
}

/** The bar plus a pencil that edits `Project.budget_usd`. */
export function ProjectBudget({
  project,
  onChanged,
}: {
  project: Project
  onChanged?: () => void
}) {
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState<string | null>(null)

  const open = () => {
    setDraft(project.budget_usd == null ? '' : String(project.budget_usd))
    setNote(null)
    setEditing(true)
  }

  const save = async () => {
    setBusy(true)
    setNote(null)
    try {
      const raw = draft.trim()
      const value = raw === '' ? null : Number(raw)
      if (value != null && (!Number.isFinite(value) || value < 0)) {
        setNote('Enter a dollar amount, or leave it empty for no budget.')
        return
      }
      const res = await optional(api.setProjectBudget(project.id, value))
      if (res === null) {
        setNote('Project budgets need a newer backend.')
        return
      }
      setEditing(false)
      onChanged?.()
    } catch (e) {
      setNote(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <span className="f1-budget-wrap">
      <BudgetBar spend={project.spend_month_usd} budget={project.budget_usd} />
      {editing ? (
        <>
          <input
            className="input mono f1-budget-input"
            type="number"
            min={0}
            step="1"
            autoFocus
            placeholder="none"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') void save()
              if (e.key === 'Escape') setEditing(false)
            }}
            aria-label="Monthly budget for this project (USD)"
          />
          <button className="btn btn-xs btn-primary" disabled={busy} onClick={() => void save()}>
            Save
          </button>
          <button className="btn btn-xs" disabled={busy} onClick={() => setEditing(false)}>
            Cancel
          </button>
        </>
      ) : (
        <button
          className="f1-pencil"
          onClick={open}
          title="Edit this project's monthly budget"
          aria-label="Edit budget"
        >
          ✎
        </button>
      )}
      {note ? <span className="muted small wrap">{note}</span> : null}
    </span>
  )
}

function Rows({ title, rows }: { title: string; rows: UsageRow[] }) {
  if (!rows.length) return null
  const sorted = rows
    .slice()
    .sort((a, b) => (Number(b.cost_usd ?? 0) || 0) - (Number(a.cost_usd ?? 0) || 0))
    .slice(0, 12)
  return (
    <div className="usage-block">
      <div className="section-title">{title}</div>
      <div className="table-wrap">
        <table className="table">
          <thead>
            <tr>
              <th>Name</th>
              <th>In</th>
              <th>Out</th>
              <th>Cost</th>
            </tr>
          </thead>
          <tbody>
            {sorted.map((r, i) => (
              <tr key={`${r.agent_id ?? r.project_id ?? r.model ?? i}`}>
                <td className="ellipsis" title={r.name ?? r.model ?? ''}>
                  {r.name ?? r.model ?? '—'}
                </td>
                <td className="mono">{fmtTokens(tokensIn(r))}</td>
                <td className="mono">{fmtTokens(tokensOut(r))}</td>
                <td className="mono">{fmtCost(r.cost_usd)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}

/**
 * Spend per subscription (SPEC-v3 §24). Only worth a table once more than one
 * account has actually been billed — older backends send no `by_account` at all.
 */
function ByAccount({ rows }: { rows: UsageByAccount[] }) {
  if (rows.length < 2) return null
  const sorted = rows
    .slice()
    .sort((a, b) => (Number(b.cost_usd ?? 0) || 0) - (Number(a.cost_usd ?? 0) || 0))
    .slice(0, 12)
  return (
    <div className="usage-block">
      <div className="section-title">By account</div>
      <div className="table-wrap">
        <table className="table">
          <thead>
            <tr>
              <th>Provider</th>
              <th>Account</th>
              <th>Calls</th>
              <th>Tokens</th>
              <th>Cost</th>
            </tr>
          </thead>
          <tbody>
            {sorted.map((r, i) => (
              <tr key={`${r.provider}@${r.account}|${i}`}>
                <td className="ellipsis">{providerTitle(r.provider)}</td>
                <td className="ellipsis" title={r.account}>
                  {r.label || r.account}
                </td>
                <td className="mono">{r.calls}</td>
                <td className="mono">
                  {fmtTokens(tokensIn(r))}/{fmtTokens(tokensOut(r))}
                </td>
                <td className="mono">{fmtCost(r.cost_usd)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}

/** "5h" / "1w" for a plan window, from its length. */
function windowName(w: SubscriptionWindow | null | undefined, fallback: string): string {
  const mins = w?.window_minutes ?? null
  if (mins == null) return fallback
  if (mins >= 60 * 24 * 6) return `${Math.round(mins / (60 * 24 * 7))}w`
  if (mins >= 60 * 24) return `${Math.round(mins / (60 * 24))}d`
  if (mins >= 60) return `${Math.round(mins / 60)}h`
  return `${mins}m`
}

function resetsIn(iso?: string | null): string {
  if (!iso) return ''
  const t = Date.parse(iso)
  if (!Number.isFinite(t)) return ''
  const s = Math.max(0, Math.round((t - Date.now()) / 1000))
  if (s < 60) return 'resets now'
  if (s < 3600) return `resets in ${Math.round(s / 60)}m`
  if (s < 86400) return `resets in ${Math.round(s / 3600)}h`
  const day = new Date(t).toLocaleDateString([], { weekday: 'short' })
  return `resets ${day} ${clockTime(iso, { hour: '2-digit', minute: '2-digit' })}`
}

function WindowBar({ w, name }: { w: SubscriptionWindow; name: string }) {
  const pct = Math.max(0, Math.min(100, Number(w.used_percent) || 0))
  const level = pct >= 90 ? 'over' : pct >= 70 ? 'warn' : 'ok'
  return (
    <div className="sub-window" title={`${pct}% of the ${name} window used`}>
      <span className="muted small sub-window-name">{name}</span>
      <span className={`sub-bar sub-bar-${level}`}>
        <span className="sub-bar-fill" style={{ width: `${pct}%` }} />
      </span>
      <span className="mono small">{Math.round(pct)}%</span>
      <span className="muted small ellipsis">{resetsIn(w.resets_at)}</span>
    </div>
  )
}

/**
 * Usage on a subscription (ChatGPT via Codex): it is not metered in dollars,
 * so the plan's own windows are the number that matters — plus the tokens and
 * calls GrokPot sent through it in this window.
 */
function Subscriptions({ subs }: { subs: SubscriptionUsage[] }) {
  if (subs.length === 0) return null
  return (
    <div className="usage-block">
      <div className="section-title">Subscriptions</div>
      {subs.map((sub) => (
        <div key={sub.provider} className="sub-card">
          <div className="sub-head">
            <span className="strong">{sub.label ?? sub.provider}</span>
            {sub.plan ? <span className="chip">{sub.plan}</span> : null}
            {sub.email ? <span className="muted small ellipsis">{sub.email}</span> : null}
            <span className="spacer" />
            <span className="muted small mono">
              {fmtTokens(sub.input)}/{fmtTokens(sub.output)} tok · {sub.calls} call{sub.calls === 1 ? '' : 's'}
            </span>
          </div>
          {sub.limits?.primary ? (
            <WindowBar w={sub.limits.primary} name={windowName(sub.limits.primary, '5h')} />
          ) : null}
          {sub.limits?.secondary ? (
            <WindowBar w={sub.limits.secondary} name={windowName(sub.limits.secondary, '1w')} />
          ) : null}
          {!sub.limits?.primary && !sub.limits?.secondary ? (
            <div className="muted small">
              Plan limits not reported yet — they appear after the first call through Codex.
            </div>
          ) : null}
        </div>
      ))}
    </div>
  )
}

/** The chip's text: dollars when something is metered, else the plan window. */
export function usageChipLabel(summary: UsageSummary | null): string {
  const cost = Number(summary?.total?.cost_usd ?? 0) || 0
  const sub = summary?.subscriptions?.find((s) => s.limits?.primary || s.limits?.secondary)
  if (sub && cost === 0) {
    const w = sub.limits?.primary ?? sub.limits?.secondary
    return `Usage ${Math.round(w?.used_percent ?? 0)}% of ${windowName(w, '5h')}`
  }
  if (cost === 0 && summary?.subscriptions?.length) {
    const t = summary.total ?? {}
    return `Usage ${fmtTokens(tokensIn(t) + tokensOut(t))} tok`
  }
  return `Usage ${fmtCost(cost)}`
}

/** Header chip showing 24h cost; opens the full usage panel (SPEC-v2 C5). */
export function UsageChip({ tick = 0 }: { tick?: number }) {
  const [open, setOpen] = useState(false)
  const [window_, setWindow] = useState<UsageWindow>(() =>
    loadJson<UsageWindow>(KEYS.usageWindow, '24h'),
  )
  const [chip, setChip] = useState<UsageSummary | null>(null)
  const [detail, setDetail] = useState<UsageSummary | null>(null)
  const [loading, setLoading] = useState(false)
  const [unavailable, setUnavailable] = useState(false)
  const ref = useRef<HTMLDivElement | null>(null)

  useEffect(() => saveJson(KEYS.usageWindow, window_), [window_])

  const loadChip = useCallback(async () => {
    const res = await quiet(api.usageSummary('24h'))
    // Clear the flag on success: one failed poll while the backend restarts used
    // to pin the chip to "Usage —" for the rest of the session.
    if (res) {
      setChip(res)
      setUnavailable(false)
    } else setUnavailable(true)
  }, [])

  // Reloads on mount and whenever a `usage` WS event bumps `tick`.
  useEffect(() => {
    void loadChip()
  }, [loadChip, tick])

  useEffect(() => {
    if (!open) return
    let live = true
    setLoading(true)
    void quiet(api.usageSummary(window_)).then((res) => {
      if (!live) return
      if (res) {
        setDetail(res)
        setUnavailable(false)
      } else setUnavailable(true)
      setLoading(false)
    })
    return () => {
      live = false
    }
  }, [open, window_, tick])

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

  const label = unavailable ? 'Usage —' : usageChipLabel(chip)

  return (
    <div className="hdr-pop" ref={ref}>
      <button
        className="btn btn-xs"
        onClick={() => setOpen((v) => !v)}
        title="Token usage and cost"
        aria-haspopup="dialog"
        aria-expanded={open}
      >
        {label}
        <span className="muted small"> 24h</span>
      </button>
      {open ? (
        <div className="hdr-panel hdr-panel-wide" role="dialog" aria-label="Usage">
          <div className="hdr-panel-head">
            <span className="strong">Usage</span>
            <span className="spacer" />
            {USAGE_WINDOWS.map((w) => (
              <button
                key={w}
                className={`btn btn-xs${window_ === w ? ' btn-active' : ''}`}
                onClick={() => setWindow(w)}
              >
                {w}
              </button>
            ))}
          </div>
          <div className="hdr-panel-body">
            {unavailable ? (
              <div className="empty small">
                Usage tracking is not available on this backend yet.
              </div>
            ) : loading && !detail ? (
              <div className="empty small">Loading…</div>
            ) : !detail ? (
              <div className="empty small">No usage recorded.</div>
            ) : (
              <>
                <Subscriptions subs={detail.subscriptions ?? []} />
                <div className="usage-totals">
                  <div className="usage-stat">
                    <span className="muted small">{detail.subscriptions?.length ? 'Metered cost' : 'Cost'}</span>
                    <span className="strong">{fmtCost(detail.total?.cost_usd)}</span>
                  </div>
                  <div className="usage-stat">
                    <span className="muted small">Input</span>
                    <span className="strong mono">{fmtTokens(tokensIn(detail.total))}</span>
                  </div>
                  <div className="usage-stat">
                    <span className="muted small">Output</span>
                    <span className="strong mono">{fmtTokens(tokensOut(detail.total))}</span>
                  </div>
                  <div className="usage-stat">
                    <span className="muted small">Calls</span>
                    <span className="strong mono">{detail.total?.calls ?? 0}</span>
                  </div>
                </div>
                <Rows title="By project" rows={detail.by_project ?? []} />
                <Rows title="By agent" rows={detail.by_agent ?? []} />
                <Rows title="By model" rows={detail.by_model ?? []} />
                <ByAccount rows={detail.by_account ?? []} />
                {!detail.by_project?.length &&
                !detail.by_agent?.length &&
                !detail.by_model?.length ? (
                  <div className="empty small">No calls in this window.</div>
                ) : null}
              </>
            )}
          </div>
        </div>
      ) : null}
    </div>
  )
}

/**
 * Small inline usage readout for project headers. Given the project record it also
 * shows month-to-date spend against the project budget (SPEC-v3 §5).
 */
export function ProjectUsage({
  projectId,
  project = null,
  onChanged,
}: {
  projectId: number
  project?: Project | null
  onChanged?: () => void
}) {
  const [u, setU] = useState<UsageSummary | null>(null)
  const [gone, setGone] = useState(false)

  useEffect(() => {
    let live = true
    // Never show one project's cost in another project's header.
    setU(null)
    setGone(false)
    void quiet(api.projectUsage(projectId, '24h')).then((res) => {
      if (!live) return
      if (res) setU(res)
      else setGone(true)
    })
    return () => {
      live = false
    }
  }, [projectId])

  const t = u?.total ?? {}
  const budget = project ? <ProjectBudget project={project} onChanged={onChanged} /> : null

  if (gone || !u) return budget
  return (
    <>
      {budget}
      <span className="muted small" title="Last 24 hours">
        24h {u.subscriptions?.length && !(Number(t.cost_usd) || 0) ? 'subscription' : fmtCost(t.cost_usd)} ·{' '}
        {fmtTokens(tokensIn(t))}/{fmtTokens(tokensOut(t))} tok
      </span>
    </>
  )
}
