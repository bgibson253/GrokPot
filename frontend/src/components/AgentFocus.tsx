import { useEffect, useMemo, useState } from 'react'
import { api, quiet } from '../api'
import { AgentCard } from './AgentCard'
import { isLead } from '../leads'
import { fmtCost, fmtTokens, tokensIn, tokensOut } from '../format'
import { USAGE_WINDOWS, type UsageWindow } from '../types'
import type { SettingsTarget } from './settings/SettingsModal'
import type {
  Agent,
  Approval,
  AppStateSnapshot,
  ChannelInfo,
  CronJob,
  ModelsResponse,
  Selection,
  UsageSummary,
} from '../types'

function AgentUsage({ agentId }: { agentId: number }) {
  const [window_, setWindow] = useState<UsageWindow>('24h')
  const [u, setU] = useState<UsageSummary | null>(null)
  const [gone, setGone] = useState(false)
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    let live = true
    setLoading(true)
    // Drop the previous agent's numbers rather than showing them under a new name.
    setU(null)
    setGone(false)
    void quiet(api.agentUsage(agentId, window_)).then((res) => {
      if (!live) return
      if (res) setU(res)
      else setGone(true)
      setLoading(false)
    })
    return () => {
      live = false
    }
  }, [agentId, window_])

  if (gone) return null
  const t = u?.total ?? {}
  return (
    <section className="focus-section">
      <div className="focus-section-head">
        <h3 className="section-title">Usage</h3>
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
      {loading && !u ? (
        <div className="muted small">Loading…</div>
      ) : (
        <div className="usage-totals">
          <div className="usage-stat">
            <span className="muted small">Cost</span>
            <span className="strong">{fmtCost(t.cost_usd)}</span>
          </div>
          <div className="usage-stat">
            <span className="muted small">Input</span>
            <span className="strong mono">{fmtTokens(tokensIn(t))}</span>
          </div>
          <div className="usage-stat">
            <span className="muted small">Output</span>
            <span className="strong mono">{fmtTokens(tokensOut(t))}</span>
          </div>
          <div className="usage-stat">
            <span className="muted small">Calls</span>
            <span className="strong mono">{t.calls ?? 0}</span>
          </div>
        </div>
      )}
    </section>
  )
}

export function AgentFocus({
  agent,
  state,
  models,
  agentsById,
  cronForAgent,
  approvals,
  channels,
  refresh,
  onSelect,
  onSetupProvider,
  onModelsChanged,
  onOpenSettings,
  memoryTick = 0,
}: {
  agent: Agent
  state: AppStateSnapshot
  models: ModelsResponse | null
  agentsById: Map<number, Agent>
  cronForAgent: (agentId: number) => CronJob[]
  approvals: Approval[]
  channels: ChannelInfo[] | null
  refresh: () => void
  onSelect: (sel: Selection) => void
  onSetupProvider?: (providerId: string) => void
  onModelsChanged?: () => void
  onOpenSettings?: (target: SettingsTarget) => void
  /** Bumped by every `memory_changed` event (SPEC-v3 §1). */
  memoryTick?: number
}) {
  const project = useMemo(
    () =>
      agent.project_id != null
        ? state.projects.find((p) => p.id === agent.project_id) ?? null
        : null,
    [agent.project_id, state.projects],
  )

  return (
    <div className="focus">
      <div className="focus-head">
        <button className="btn btn-xs" onClick={() => onSelect('overview')}>
          ← Back to overview
        </button>
        <nav className="crumbs" aria-label="Breadcrumb">
          {project ? (
            <>
              <button className="link" onClick={() => onSelect({ type: 'project', id: project.id })}>
                {project.name}
              </button>
              <span className="muted"> / </span>
            </>
          ) : (
            <span className="muted small">{agent.kind} / </span>
          )}
          <span className="strong">{agent.name}</span>
          {/* v3.7 §28 — the project's lead, not one of its workers. */}
          {isLead(agent, project) ? (
            <span className="chip chip-lead" title="Project Lead — coordinates this project">
              <span aria-hidden="true">⭐</span> lead
            </span>
          ) : null}
          {agent.paused ? (
            <span className="chip chip-paused" title="Queued work is held until you resume">
              ⏸ paused
            </span>
          ) : null}
        </nav>
      </div>

      <div className="focus-body">
        <AgentCard
          agent={agent}
          lead={isLead(agent, project)}
          cron={cronForAgent(agent.id)}
          models={models}
          agentsById={agentsById}
          approvals={approvals}
          channels={channels}
          onChanged={refresh}
          onSetupProvider={onSetupProvider}
          onModelsChanged={onModelsChanged}
          onOpenSettings={onOpenSettings}
          variant="full"
          memoryTick={memoryTick}
        />

        <AgentUsage agentId={agent.id} />
      </div>
    </div>
  )
}
