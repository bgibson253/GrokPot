import { useAgentFailure } from '../dailyUX'
import { FailureNotice } from './FailureNotice'
import { memo, useEffect, useMemo, useState } from 'react'
import { api, errMsg } from '../api'
import { CronBadge, StatusLight } from './StatusLight'
import { ModelPicker, describeModelSpec, normalizeProviders } from './ModelPicker'

/** v5.1: the per-agent reasoning-effort dial (backend `providers/effort.py`). */
const EFFORTS: { value: string; label: string }[] = [
  { value: '', label: 'Model default' },
  { value: 'auto', label: 'Auto — starts lowest; agent chooses' },
  { value: 'low', label: 'Low — fast and cheap' },
  { value: 'medium', label: 'Medium' },
  { value: 'high', label: 'High — deeper reasoning' },
  { value: 'xhigh', label: 'Extra high' },
  { value: 'max', label: 'Max — deepest, slowest' },
]
import { CronEditor } from './CronEditor'
import { BindingsEditor, channelLabel } from './BindingsEditor'
import { ApprovalActions } from './Approvals'
import { SkillsRow } from './SkillsRow'
import { ToolsRow } from './ToolsRow'
import { MemoryPanel } from './MemoryPanel'
import { fmtCost, fmtTokens, tokensIn, tokensOut } from '../format'
import { TIERS, type Tier } from '../types'
import type { SettingsTarget } from './settings/SettingsModal'
import type {
  Agent,
  Approval,
  ChannelInfo,
  CronJob,
  ModelMode,
  ModelsResponse,
} from '../types'

export function modelMode(agent: Agent): ModelMode {
  if (agent.model_mode) return agent.model_mode
  if (!agent.model || agent.model === 'default') return 'default'
  if (agent.model === 'auto') return 'auto'
  return 'explicit'
}

export const AgentCard = memo(function AgentCard({
  agent,
  cron,
  models,
  agentsById,
  onChanged,
  approvals = [],
  channels = null,
  onSetupProvider,
  onModelsChanged,
  onOpenSettings,
  variant = 'card',
  memoryTick = 0,
  lead = false,
}: {
  agent: Agent
  cron: CronJob[]
  models: ModelsResponse | null
  agentsById: Map<number, Agent>
  onChanged?: () => void
  /** Pending approvals (already filtered or not — this card filters by agent). */
  approvals?: Approval[]
  channels?: ChannelInfo[] | null
  onSetupProvider?: (providerId: string) => void
  onModelsChanged?: () => void
  /** Opens the Settings modal on a given tab (used by "Manage skills"). */
  onOpenSettings?: (target: SettingsTarget) => void
  variant?: 'card' | 'full'
  /** Bumped by every `memory_changed` event (SPEC-v3 §1). */
  memoryTick?: number
  /** v3.7 (§28): this agent is its project's lead — say so in the header. */
  lead?: boolean
}) {
  const [autoEffortAvailable, setAutoEffortAvailable] = useState(false)
  useEffect(() => {
    let live = true
    void api.effortCapabilities().then(value => { if (live) setAutoEffortAvailable(value.auto) }).catch(() => {})
    return () => { live = false }
  }, [])
  const [openCron, setOpenCron] = useState(false)
  const [openPrompt, setOpenPrompt] = useState(false)
  const [openBindings, setOpenBindings] = useState(variant === 'full')
  const [prompt, setPrompt] = useState(agent.system_prompt ?? '')
  const [assigning, setAssigning] = useState(false)
  const [title, setTitle] = useState('')
  const [instructions, setInstructions] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  const failure = useAgentFailure(agent)
  const readableMemoryScopes = useMemo(() => {
    const scopes = ['global']
    if (agent.project_id) scopes.push(`project:${agent.project_id}`)
    scopes.push(`agent:${agent.id}`)
    return scopes
  }, [agent.id, agent.project_id])
  const enabledCron = cron.filter((c) => c.enabled)
  // v3.6 (§27.3): schedules the Administrator filed wait for the user's approval.
  const awaitingCron = cron.filter((c) => c.approved === false)
  const waitingName =
    agent.status === 'yellow'
      ? agent.waiting_on_agent_name ??
        (agent.waiting_on_agent_id != null ? agentsById.get(agent.waiting_on_agent_id)?.name : null) ??
        (agent.waiting_on_agent_id != null
          ? agent.status_detail?.replace(/^waiting on\s*/i, '')
          : null) ??
        null
      : null

  const mine = approvals.filter(
    (a) => a.agent_id === agent.id && (a.status ?? 'pending') === 'pending',
  )
  const awaitingUser =
    mine.length > 0 ||
    (agent.status === 'yellow' && /approval/i.test(agent.status_detail ?? ''))

  const providers = normalizeProviders(models)
  const mode = modelMode(agent)
  const resolved =
    agent.resolved_model ||
    (mode === 'explicit' ? agent.model : null) ||
    (mode === 'auto' && agent.recommended_tier
      ? models?.tier_models?.[agent.recommended_tier] ?? null
      : null) ||
    models?.resolved_default ||
    models?.default_model ||
    null

  const usage = agent.usage_24h
  const inlineBindings = agent.bindings ?? []
  const paused = agent.paused === true

  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true)
    setErr(null)
    try {
      await fn()
      onChanged?.()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div
      className={`card${variant === 'full' ? ' card-full' : ''}${paused ? ' card-paused' : ''}${
        lead ? ' card-lead' : ''
      }`}
    >
      <div className="card-head">
        <StatusLight failed={Boolean(failure)} status={agent.status} detail={failure?.message ?? agent.status_detail} size="md" />
        <div className="card-title">
          <div className="card-name">{agent.name}</div>
          {/* v3.7 §28: the lead coordinates the project — a distinct header. */}
          {lead ? (
            <div className="card-lead-role" title="Breaks the work down, delegates it and reports up">
              <span aria-hidden="true">⭐</span> Project Lead
              {agent.role ? <span className="muted"> · {agent.role}</span> : null}
            </div>
          ) : (
            <div className="muted small">{agent.role || agent.kind}</div>
          )}
        </div>
        <select
          className={`select chip chip-${agent.recommended_tier ?? 'standard'}`}
          aria-label={`Recommended tier for ${agent.name}`}
          title="Change recommended tier — Auto uses this tier’s model"
          value={agent.recommended_tier ?? ''}
          disabled={busy}
          onChange={(e) => {
            const recommended_tier = e.target.value as Tier
            void run(() => api.patchAgent(agent.id, { recommended_tier }))
          }}
        >
          {!agent.recommended_tier ? <option value="" disabled>Choose tier</option> : null}
          {TIERS.map((tier) => <option key={tier} value={tier}>{tier}</option>)}
        </select>
        {enabledCron.length > 0 || awaitingCron.length > 0 || agent.cron_badge ? (
          <CronBadge
            freq={agent.cron_badge || (enabledCron[0] ?? awaitingCron[0])?.human_freq || undefined}
            count={enabledCron.length || awaitingCron.length}
            approved={enabledCron.length === 0 && awaitingCron.length > 0 ? false : undefined}
          />
        ) : null}
        {/* SPEC-v3 §4: pause keeps the queue but starts nothing new. */}
        <button
          className={`btn btn-xs btn-pause${paused ? ' btn-pause-on' : ''}`}
          disabled={busy}
          title={paused ? `Resume ${agent.name}` : `Pause ${agent.name} — queued work waits`}
          aria-label={paused ? 'Resume agent' : 'Pause agent'}
          aria-pressed={paused}
          onClick={() =>
            void run(() => (paused ? api.resumeAgent(agent.id) : api.pauseAgent(agent.id)))
          }
        >
          {paused ? '▶' : '⏸'}
        </button>
      </div>

      <FailureNotice agent={agent} />
      <div className="card-status" hidden={Boolean(failure)}>
        {paused ? (
          <span className="paused-label">Paused</span>
        ) : agent.status === 'green' ? (
          'Working'
        ) : agent.status === 'yellow' ? (
          'Waiting'
        ) : (
          'Idle'
        )}
        {waitingName ? <span className="waiting"> → waiting on {waitingName}</span> : null}
        {agent.status_detail && !waitingName ? (
          <span className="muted"> — {agent.status_detail}</span>
        ) : null}
      </div>

      {awaitingUser ? (
        <div className="appr-inline">
          <div className="appr-inline-head">
            <span aria-hidden="true">⏳</span>
            <span className="strong">Waiting for your approval</span>
          </div>
          {mine.length === 0 ? (
            <div className="muted small">
              The request is not in the inbox yet — it may have been decided elsewhere.
            </div>
          ) : (
            mine.map((a) => (
              <div className="appr-inline-row" key={a.id}>
                <code className="mono ellipsis" title={a.reason ?? ''}>
                  {a.tool}
                </code>
                <span className="spacer" />
                <ApprovalActions approval={a} onDecided={onChanged} />
              </div>
            ))
          )}
        </div>
      ) : null}

      {agent.current_task ? (
        <div className="card-task">
          <span className="muted small">Current task</span>
          <div className="ellipsis" title={agent.current_task.instructions ?? ''}>
            {agent.current_task.title}
          </div>
        </div>
      ) : null}

      {agent.rationale ? (
        <div className="muted small rationale">Tier rationale: {agent.rationale}</div>
      ) : null}

      <div className="card-row">
        {/* A <label for> cannot address a button, so the caption is wired to the
            trigger with aria-labelledby instead. */}
        <span className="lbl" id={`model-label-${agent.id}`}>
          Model
        </span>
        <ModelPicker
          id={`model-${agent.id}`}
          labelledBy={`model-label-${agent.id}`}
          value={agent.model || 'default'}
          models={models}
          tier={agent.recommended_tier ?? null}
          resolved={agent.resolved_model ?? null}
          disabled={busy}
          onSetupProvider={onSetupProvider}
          onModelsChanged={onModelsChanged}
          onChange={(v) => void run(() => api.patchAgent(agent.id, { model: v }))}
        />
      </div>
      <div className="card-row">
        <label className="lbl" htmlFor={`effort-${agent.id}`}>
          Effort
        </label>
        <select
          id={`effort-${agent.id}`}
          className="input"
          value={agent.effort ?? ''}
          disabled={busy}
          title="How hard the model thinks on each step. Maps to each provider's own dial (Anthropic effort, OpenAI reasoning_effort, Codex effort, Claude Code effort); models without one ignore it."
          onChange={(e) => void run(() => api.patchAgent(agent.id, { effort: e.target.value }))}
        >
          {EFFORTS.map((o) => (
            <option key={o.value} value={o.value} disabled={o.value === 'auto' && !autoEffortAvailable}>
              {o.value === 'auto' && !autoEffortAvailable ? `${o.label} (backend update required)` : o.label}
            </option>
          ))}
        </select>
      </div>
      <div className="card-meta">
        <span className={`chip chip-mode chip-mode-${mode}`}>{mode}</span>
        <span className="muted small ellipsis" title={resolved ?? ''}>
          → {resolved ? describeModelSpec(resolved, providers) : 'unresolved'}
        </span>
        {usage ? (
          <span className="muted small" title="Tokens and cost in the last 24 hours">
            · 24h {fmtTokens(tokensIn(usage))}/{fmtTokens(tokensOut(usage))} tok ·{' '}
            {fmtCost(usage.cost_usd)}
          </span>
        ) : null}
      </div>

      <SkillsRow agent={agent} onChanged={onChanged} onOpenSettings={onOpenSettings} />

      {/* SPEC-v3 §21: which tools this agent actually gets, and the per-agent switches. */}
      <ToolsRow agent={agent} onChanged={onChanged} onOpenSettings={onOpenSettings} />

      {/* Show everything this agent can actually recall; new entries remain agent-specific. */}
      {variant === 'full' ? (
        <MemoryPanel
          scope={`agent:${agent.id}`}
          readScopes={readableMemoryScopes}
          tick={memoryTick}
          label="Available memory"
        />
      ) : null}

      {inlineBindings.length && !openBindings ? (
        <div className="card-bindings">
          {inlineBindings.map((b) => (
            <span className="chip chip-chan" key={b.id} title={`${b.channel_id} ${b.thread_key}`}>
              {channelLabel(b.channel_id, channels)} {b.thread_key} → this agent
            </span>
          ))}
        </div>
      ) : null}

      <div className="card-actions">
        <button className="btn btn-xs" onClick={() => setAssigning((v) => !v)}>
          Assign task
        </button>
        <button className="btn btn-xs" onClick={() => setOpenCron((v) => !v)}>
          Cron{cron.length ? ` (${cron.length})` : ''}
        </button>
        <button
          className="btn btn-xs"
          onClick={() => {
            setPrompt(agent.system_prompt ?? '')
            setOpenPrompt((v) => !v)
          }}
        >
          System prompt
        </button>
        <button className="btn btn-xs" onClick={() => setOpenBindings((v) => !v)}>
          Channels{inlineBindings.length ? ` (${inlineBindings.length})` : ''}
        </button>
      </div>

      {assigning ? (
        <div className="inline-form">
          <input
            className="input"
            aria-label="Task title"
            autoFocus
            placeholder="Task title"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
          />
          <textarea
            className="input"
            rows={3}
            aria-label="Task instructions"
            placeholder="Instructions"
            value={instructions}
            onChange={(e) => setInstructions(e.target.value)}
          />
          <div className="row-right">
            <button className="btn btn-xs" onClick={() => setAssigning(false)}>
              Cancel
            </button>
            <button
              className="btn btn-xs btn-primary"
              disabled={busy || !title.trim() || !instructions.trim()}
              onClick={() =>
                void run(async () => {
                  await api.createTask(agent.id, title.trim(), instructions.trim())
                  setTitle('')
                  setInstructions('')
                  setAssigning(false)
                })
              }
            >
              Create task
            </button>
          </div>
        </div>
      ) : null}

      {openCron ? <CronEditor agentId={agent.id} jobs={cron} onChanged={onChanged} /> : null}

      {openBindings ? (
        <BindingsEditor
          agentId={agent.id}
          initial={agent.bindings ?? null}
          channels={channels}
          onChanged={onChanged}
        />
      ) : null}

      {openPrompt ? (
        <div className="inline-form">
          <textarea
            className="input mono"
            rows={variant === 'full' ? 12 : 7}
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            aria-label="System prompt"
            autoFocus
            placeholder="System prompt"
          />
          <div className="row-right">
            <button className="btn btn-xs" onClick={() => setOpenPrompt(false)}>
              Cancel
            </button>
            <button
              className="btn btn-xs btn-primary"
              disabled={busy}
              onClick={() =>
                void run(async () => {
                  await api.patchAgent(agent.id, { system_prompt: prompt })
                  setOpenPrompt(false)
                })
              }
            >
              Save prompt
            </button>
          </div>
        </div>
      ) : null}

      {err ? <div className="error small" role="alert">{err}</div> : null}
    </div>
  )
})
