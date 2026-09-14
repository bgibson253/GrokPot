import { HostingTab } from './HostingTab'
import { FailureNotice } from './FailureNotice'
import { useCallback, useEffect, useState } from 'react'
import { AgentCard } from './AgentCard'
import { AddAgentDialog } from './AddAgentDialog'
import { PlanView } from './PlanView'
import { TasksView } from './TasksView'
import { HistoryTab } from './HistoryTab'
import { ActivityView } from './ActivityView'
import { ProjectChats } from './ProjectChats'
import { ProjectDocument } from './ProjectDocument'
import { ProjectMemory } from './ProjectMemory'
import { LinkRepoDialog } from './LinkRepoDialog'
import { RepoTab, isCloning, repoShortName, repoStatusText } from './RepoTab'
import { hostOf, latestFor, stateClass } from './DeployTab'
import { WorkflowsTab } from './WorkflowsTab'
import { CronBadge, AgentLight } from './StatusLight'
import { BudgetBar, ProjectUsage } from './UsagePanel'
import { openExternal } from './settings/ProviderConnect'
import { KEYS, loadJson, saveJson } from '../storage'
import { api, errMsg, optional } from '../api'
import { isLead, leadOf, orderedAgents } from '../leads'
import { fmtCost } from '../format'
import type { RepoProgress } from '../hooks/useAppState'
import type { SettingsTarget } from './settings/SettingsModal'
import type {
  Agent,
  Approval,
  AppStateSnapshot,
  ChannelInfo,
  Checkpoint,
  CronJob,
  DeploymentRow,
  GithubStatus,
  Message,
  ModelsResponse,
  Project,
  Selection,
  VercelStatus,
  WorkflowRun,
  Trace,
} from '../types'

export type FocusTab =
  | 'chats'
  | 'agents'
  | 'plan'
  | 'tasks'
  | 'history'
  | 'workflows'
  | 'activity'
  | 'memory'
  | 'repo'
  | 'deploy'
const TABS: { id: FocusTab; label: string }[] = [
  // Default: what every agent in the project is doing and has finished.
  { id: 'chats', label: 'Chats' },
  { id: 'agents', label: 'Agents' },
  { id: 'plan', label: 'Plan' },
  { id: 'tasks', label: 'Tasks' },
  // v3.7 (§29): the checkpoints those tasks took, and the way back.
  { id: 'history', label: 'History' },
  // v3.6 (§27.6): visual pipelines, next to the tasks they create.
  { id: 'workflows', label: 'Workflows' },
  { id: 'activity', label: 'Activity' },
  { id: 'memory', label: 'Memory' },
  { id: 'repo', label: 'Repo' },
  // v4.0 (§32): ship what the agents build — hidden on a backend without Vercel.
  { id: 'deploy', label: 'Deploy' },
]

/** Stable empty defaults — a fresh `{}` per render would re-run every consumer. */
const NO_DEPLOYMENTS: Record<number, DeploymentRow> = {}
const NO_LOGS: Record<number, string[]> = {}
const NO_TRACES: Trace[] = []

interface Props {
  state: AppStateSnapshot
  selectedProjectId: number | null
  onSelect: (sel: Selection) => void
  models: ModelsResponse | null
  agentsById: Map<number, Agent>
  cronForAgent: (agentId: number) => CronJob[]
  messages: Message[]
  refresh: () => void
  planningName: string | null
  approvals: Approval[]
  channels: ChannelInfo[] | null
  onSetupProvider?: (providerId: string) => void
  onModelsChanged?: () => void
  onOpenSettings?: (target: SettingsTarget) => void
  /** Bumped on every `memory_changed` websocket event (SPEC-v3 §1). */
  memoryTick?: number
  /** v3.3 (§25): live clone progress per project id. */
  repoProgress?: Record<number, RepoProgress>
  /** v3.6 (§27.6): bumped on every `workflow` event so the tab re-reads. */
  workflowsTick?: number
  /** v3.6 (§27.6): live `workflow_run` payloads by run id. */
  workflowRuns?: Record<number, WorkflowRun>
  /**
   * v3.6 (§27.6): bumped by the shell (tree → "New workflow…") to open the
   * Workflows tab with its create dialog already up.
   */
  openWorkflowCreate?: number
  /** v3.7 (§29): bumped on every `checkpoint` event; History appends it. */
  checkpointTick?: number
  lastCheckpoint?: Checkpoint | null
  /** v4.0 (§32): every `deployment` event's row by id — live state for the chip and the tab. */
  deployments?: Record<number, DeploymentRow>
  /** v4.0 (§32): streamed build-log lines by deployment id. */
  deploymentLogs?: Record<number, string[]>
  /**
   * v4.0 (§32): bumped by the shell (tree → "Deploy to Vercel…") to open the
   * Deploy tab for the selected project.
   */
  openDeploy?: number
  /** v4.1 (§33): the empty overview's "Import from another tool" link. */
  onImport?: () => void
  /** Live `trace` websocket rows — the Chats tab merges them with the fetched transcript. */
  liveTraces?: Trace[]
}

/** `/api/...` → an absolute URL the system browser (or Electron) can open. */
function absolute(path: string): string {
  try {
    return new URL(path, window.location.href).href
  } catch {
    return path
  }
}

/**
 * Second header row: month-to-date spend against the budget (SPEC-v3 §5),
 * pause / resume (§4) and the Markdown export (§9).
 */
function ProjectBar({ project, refresh }: { project: Project; refresh: () => void }) {
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState<string | null>(null)
  const paused = project.status === 'paused'

  const toggle = async () => {
    setBusy(true)
    setNote(null)
    try {
      const res = await optional(
        paused ? api.resumeProject(project.id) : api.pauseProject(project.id),
      )
      if (res === null) {
        setNote('Pausing projects needs a newer backend.')
        return
      }
      refresh()
    } catch (e) {
      setNote(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const exportMd = async () => {
    setNote(null)
    const outcome = await openExternal(absolute(api.exportProjectUrl(project.id, 'md')))
    if (outcome === 'failed') setNote('Could not open your browser — the export lives at the link.')
  }

  return (
    <div className="f1-proj-bar">
      <ProjectUsage projectId={project.id} project={project} onChanged={refresh} />
      <span className="spacer" />
      {note ? <span className="muted small wrap">{note}</span> : null}
      <button
        className="btn btn-xs"
        disabled={busy}
        onClick={() => void toggle()}
        title={paused ? 'Start every agent in this project again' : 'Stop starting new work in this project'}
      >
        {paused ? '▶ Resume project' : '⏸ Pause project'}
      </button>
      <button
        className="btn btn-xs"
        onClick={() => void exportMd()}
        title="Download this project as Markdown"
      >
        Export ↗
      </button>
    </div>
  )
}

/**
 * SPEC-v3 §26 (FG) — `owner/name · branch · ✓ clean | ● 3 changes · ↑2 ↓0` in the
 * project header. Clicking opens the Repo tab; with nothing linked it offers the
 * link dialog instead.
 */
function RepoChip({
  project,
  cloning,
  onOpen,
  onLink,
}: {
  project: Project
  cloning: boolean
  onOpen: () => void
  onLink: () => void
}) {
  const url = project.repo_url ?? ''
  if (!url) {
    return (
      <button className="repo-chip repo-chip-empty" onClick={onLink} title="Link a GitHub repository">
        <span aria-hidden="true">🐙</span>
        Link repo…
      </button>
    )
  }
  const status = project.repo_status ?? null
  const branch = project.repo_branch ?? status?.branch ?? ''
  const dirty =
    status?.dirty === true || (typeof status?.dirty === 'number' && status.dirty > 0)
  const state = cloning ? 'cloning…' : repoStatusText(status)
  return (
    <button className="repo-chip" onClick={onOpen} title="Open the Repo tab">
      {cloning ? <span className="spinner" /> : <span aria-hidden="true">🐙</span>}
      <span className="mono ellipsis">{repoShortName(url)}</span>
      {branch ? (
        <>
          <span className="muted">·</span>
          <span className="mono ellipsis">{branch}</span>
        </>
      ) : null}
      {state ? (
        <>
          <span className="muted">·</span>
          <span className={dirty && !cloning ? 'repo-chip-dirty' : 'repo-chip-clean'}>{state}</span>
        </>
      ) : null}
    </button>
  )
}

/**
 * SPEC-v3 §32.5 — `● my-app.vercel.app` in the project header: the production
 * host (or `preview: <host>` before the first production deploy) with the
 * latest deployment's state as the dot. Clicking opens the Deploy tab; an
 * unlinked project gets a dashed "Deploy…" that opens the same tab.
 */
function DeployChip({
  project,
  latest,
  onOpen,
}: {
  project: Project
  /** The newest live deployment for this project, if any event arrived. */
  latest: DeploymentRow | null
  onOpen: () => void
}) {
  if (project.cloudflare_project_name) {
    return <button className="deploy-chip" onClick={onOpen} title="Open Cloudflare hosting">
      <span aria-hidden="true">☁</span><span className="mono ellipsis">{hostOf(project.cloudflare_url) || project.cloudflare_project_name}</span>
    </button>
  }
  if (!project.vercel_project_id) {
    return (
      <button className="deploy-chip deploy-chip-empty" onClick={onOpen} title="Choose hosting and deploy this project">
        <span aria-hidden="true">▲</span>
        Deploy…
      </button>
    )
  }
  const state = project.vercel_state ?? latest?.state ?? null
  const prodHost = hostOf(project.vercel_url)
  const previewHost = !prodHost && latest?.url ? hostOf(latest.url) : ''
  const label = prodHost || (previewHost ? `preview: ${previewHost}` : project.vercel_project_name ?? 'Vercel')
  const cls = stateClass(state)
  return (
    <button className="deploy-chip" onClick={onOpen} title={`Open the Deploy tab${state ? ` · ${state.toLowerCase()}` : ''}`}>
      <span className={`dep-dot dep-dot-${cls}`} aria-hidden="true" />
      <span className="mono ellipsis">{label}</span>
    </button>
  )
}

function summary(p: Project): string {
  const s = p.tasks_summary ?? {}
  const parts: string[] = []
  for (const k of ['running', 'queued', 'blocked', 'done', 'failed'] as const) {
    const v = s[k]
    if (typeof v === 'number' && v > 0) parts.push(`${v} ${k}`)
  }
  return parts.join(' · ') || 'no tasks'
}

/**
 * SPEC-v2 C1: the overview shows ONLY project cards. Concierge and
 * Administrator details live in their own focus view, reached from the tree.
 */
function Overview({
  state,
  onSelect,
  cronForAgent,
  planningName,
  approvals,
  onImport,
}: Pick<Props, 'state' | 'onSelect' | 'cronForAgent' | 'planningName' | 'approvals' | 'onImport'>) {
  const { projects } = state
  const pending = approvals.filter((a) => (a.status ?? 'pending') === 'pending')

  return (
    <div className="focus-body">
      <div className="focus-head focus-head-flat">
        <h2 className="focus-title">Projects</h2>
        <span className="muted small">
          {projects.length} project{projects.length === 1 ? '' : 's'}
        </span>
        <span className="spacer" />
        <span className="muted small">Select Concierge or Administrator in the tree for details.</span>
      </div>

      {pending.length ? (
        <div className="banner banner-warn">
          {pending.length} approval{pending.length === 1 ? '' : 's'} waiting — open the 🔔 inbox.
        </div>
      ) : null}

      {planningName ? (
        <div className="planning-banner">
          <span className="spinner" /> Administrator is planning “{planningName}”…
        </div>
      ) : null}

      {projects.length === 0 && !planningName ? (
        <div className="empty">
          No projects yet. Use “New project”, ask the Concierge to start one
          {onImport ? (
            <>
              , or{' '}
              <button className="link" onClick={onImport}>
                Import from another tool
              </button>
              {' — Claude Code, Codex, OpenClaw, Hermes or Grok Bot.'}
            </>
          ) : (
            '.'
          )}
        </div>
      ) : null}

      <div className="proj-grid">
        {projects.map((p) => {
          // v3.7 (§28): the lead is the project's point of contact, so it leads
          // the roster and gets a line of its own.
          const agents = orderedAgents(p)
          const lead = leadOf(p)
          const cronCount = agents.reduce(
            (n, a) => n + cronForAgent(a.id).filter((c) => c.enabled).length,
            0,
          )
          const projPending = pending.filter((a) => a.project_id === p.id).length
          return (
            <div
              key={p.id}
              className="proj-card"
            >
              <div className="proj-head">
                <button className="project-open strong" onClick={() => onSelect({ type: 'project', id: p.id })}>{p.name}</button>
                <span className={`chip chip-status chip-${p.status}`}>{p.status}</span>
                {cronCount > 0 ? <CronBadge count={cronCount} freq={null} /> : null}
                {/* v3.6 (§27.5): the state snapshot summarises the project's
                    workflows — enough for a count and a "needs you" hint. */}
                {(p.workflows?.length ?? 0) > 0 ? (
                  <span
                    className="chip"
                    title={(p.workflows ?? []).map((w) => `${w.name} · ${w.status}`).join('\n')}
                  >
                    ⑂ {p.workflows?.length} workflow{p.workflows?.length === 1 ? '' : 's'}
                  </span>
                ) : null}
                {(p.workflows ?? []).some(
                  (w) => w.trigger_type === 'schedule' && w.schedule_approved === false,
                ) ? (
                  <span className="chip chip-warn" title="A workflow schedule needs your approval">
                    schedule to approve
                  </span>
                ) : null}
                {projPending > 0 ? (
                  <span className="chip chip-warn" title="Approvals waiting">
                    {projPending} approval{projPending === 1 ? '' : 's'}
                  </span>
                ) : null}
              </div>
              {p.goal ? <div className="muted small wrap clamp-3">{p.goal}</div> : null}
              <div className="muted small ellipsis">
                {p.is_general === true ? (
                  'general project'
                ) : lead ? (
                  <>
                    <span aria-hidden="true">⭐</span> Lead: <span className="strong">{lead.name}</span>
                  </>
                ) : (
                  'no lead yet'
                )}
              </div>
              {/* v4.0 (§32): the production host once a deployment has gone live. */}
              {p.cloudflare_url ? <div className="muted small ellipsis proj-live" title={p.cloudflare_url}>
                Cloudflare: <span className="mono">{hostOf(p.cloudflare_url)}</span>
              </div> : null}
              {p.vercel_url ? (
                <div className="muted small ellipsis proj-live" title={p.vercel_url}>
                  <span className={`dep-dot dep-dot-${stateClass(p.vercel_state)}`} aria-hidden="true" />{' '}
                  Live: <span className="mono">{hostOf(p.vercel_url)}</span>
                </div>
              ) : null}
              <div className="proj-agents">
                {agents.length === 0 ? (
                  <span className="muted small">
                    {p.status === 'planning' ? 'Administrator is planning…' : 'no agents'}
                  </span>
                ) : (
                  agents.map((a) => (
                    <span
                      className={`mini-agent${isLead(a, p) ? ' mini-agent-lead' : ''}`}
                      key={a.id}
                      title={a.status_detail ?? a.status}
                    >
                      <AgentLight agent={a} />
                      {a.name}
                      <FailureNotice agent={a} />
                    </span>
                  ))
                )}
              </div>
              <div className="muted small">
                {summary(p)}
                {p.usage_24h?.cost_usd != null ? ` · 24h ${fmtCost(p.usage_24h.cost_usd)}` : ''}
              </div>
              {p.budget_usd != null || p.spend_month_usd != null ? (
                <BudgetBar spend={p.spend_month_usd} budget={p.budget_usd} />
              ) : null}
              {p.current_plan ? (
                <div className="muted small">plan v{p.current_plan.version}</div>
              ) : null}
            </div>
          )
        })}
      </div>
    </div>
  )
}

export function ProjectFocus(props: Props) {
  const {
    state,
    selectedProjectId,
    onSelect,
    models,
    agentsById,
    cronForAgent,
    messages,
    refresh,
    approvals,
    channels,
    onSetupProvider,
    onModelsChanged,
    onOpenSettings,
    memoryTick = 0,
    repoProgress,
    workflowsTick = 0,
    workflowRuns,
    openWorkflowCreate = 0,
    checkpointTick = 0,
    lastCheckpoint = null,
    deployments = NO_DEPLOYMENTS,
    deploymentLogs = NO_LOGS,
    openDeploy = 0,
    onImport,
    liveTraces = NO_TRACES,
  } = props
  const [tab, setTab] = useState<FocusTab>(() => loadJson<FocusTab>(KEYS.focusTab, 'chats'))
  const [adding, setAdding] = useState(false)
  const [added, setAdded] = useState<string | null>(null)
  // v3.3 §25: a 404 here means the whole GitHub feature is missing, which is what
  // hides the repo chip and the Repo tab on an older backend.
  const [github, setGithub] = useState<GithubStatus | null>(null)
  const [githubGone, setGithubGone] = useState(false)
  const [linking, setLinking] = useState(false)
  // v4.0 §32: same probe for Vercel — a 404 hides the deploy chip and the tab.
  const [vercel, setVercel] = useState<VercelStatus | null>(null)
  const [vercelGone, setVercelGone] = useState(false)

  useEffect(() => {
    saveJson(KEYS.focusTab, tab)
  }, [tab])

  // v3.6 (§27.6): the tree's "New workflow…" selects the project, then asks for
  // this tab. The signal is consumed once — WorkflowsTab unmounts on every tab
  // switch, and a stale counter would re-open the dialog each time it came back.
  const [pendingCreate, setPendingCreate] = useState(0)
  useEffect(() => {
    if (openWorkflowCreate > 0) {
      setTab('workflows')
      setPendingCreate(openWorkflowCreate)
    }
  }, [openWorkflowCreate])
  const createHandled = useCallback(() => setPendingCreate(0), [])

  const loadGithub = useCallback(async () => {
    try {
      const res = await optional(api.githubStatus())
      if (res === null) {
        setGithubGone(true)
        setGithub(null)
      } else {
        setGithubGone(false)
        setGithub(res)
      }
    } catch {
      // A transient failure is not proof the endpoint is gone.
      setGithub(null)
    }
  }, [])

  // Re-read on mount and whenever a repo surface opens, so a token connected in
  // Settings in the meantime is picked up without a reload.
  const wantsGithub = linking || tab === 'repo'
  useEffect(() => {
    void loadGithub()
  }, [loadGithub, wantsGithub])

  const loadVercel = useCallback(async () => {
    try {
      const res = await optional(api.vercelStatus())
      if (res === null) {
        setVercelGone(true)
        setVercel(null)
      } else {
        setVercelGone(false)
        setVercel(res)
      }
    } catch {
      // A transient failure is not proof the endpoint is gone.
      setVercel(null)
    }
  }, [])

  // Once on mount, and again whenever the Deploy tab opens so a token pasted in
  // Settings in the meantime is picked up without a reload.
  const wantsVercel = tab === 'deploy'
  useEffect(() => {
    void loadVercel()
  }, [loadVercel, wantsVercel])

  const project = state.projects.find((p) => p.id === selectedProjectId) ?? null
  const repoAvailable = !githubGone || Boolean(project?.repo_url)
  const deployAvailable = !vercelGone || Boolean(project?.vercel_project_id)

  useEffect(() => {
    if (tab === 'repo' && !repoAvailable) setTab('chats')
    if (tab === 'deploy' && !deployAvailable) setTab('chats')
  }, [tab, repoAvailable, deployAvailable])

  // v4.0 (§32): the tree's "Deploy to Vercel…" selects the project, then asks
  // for this tab. A counter, like `openWorkflowCreate`, so repeats still work.
  useEffect(() => {
    if (openDeploy > 0) setTab('deploy')
  }, [openDeploy])

  if (!project) {
    return (
      <div className="focus">
        <Overview
          state={state}
          onSelect={onSelect}
          cronForAgent={cronForAgent}
          planningName={props.planningName}
          approvals={approvals}
          onImport={onImport}
        />
      </div>
    )
  }

  // v3.7 (§28): the lead first — it is who the user talks to about the project.
  const agents = orderedAgents(project)
  const progress = repoProgress?.[project.id] ?? null
  const cloning =
    progress?.status === 'cloning' ||
    (Boolean(project.repo_url) && isCloning(project.repo_status))
  const tabs = TABS.filter(
    (t) => (t.id !== 'repo' || repoAvailable) && (t.id !== 'deploy' || deployAvailable),
  )
  const latestDeployment = latestFor(deployments, project.id)

  return (
    <div className="focus">
      <div className="focus-head">
        <button className="btn btn-xs" onClick={() => onSelect('overview')}>
          ← Back to overview
        </button>
        <nav className="crumbs" aria-label="Breadcrumb">
          <button className="link" onClick={() => onSelect('overview')}>
            Projects
          </button>
          <span className="muted"> / </span>
          <span className="strong">{project.name}</span>
        </nav>
        <span className={`chip chip-status chip-${project.status}`}>{project.status}</span>
        {repoAvailable ? (
          <RepoChip
            project={project}
            cloning={cloning}
            onOpen={() => setTab('repo')}
            onLink={() => setLinking(true)}
          />
        ) : null}
        {deployAvailable ? (
          <DeployChip project={project} latest={latestDeployment} onOpen={() => setTab('deploy')} />
        ) : null}
        <span className="spacer" />
        {project.workspace_path ? (
          <span className="muted small mono ellipsis" title={project.workspace_path}>
            {project.workspace_path}
          </span>
        ) : null}
      </div>
      <ProjectBar project={project} refresh={refresh} />
      {project.goal ? <div className="focus-goal wrap">{project.goal}</div> : null}

      <ProjectDocument key={project.id} projectId={project.id} />

      <div className="tabs" role="tablist" aria-label="Project views" onKeyDown={(e) => {
        const keys = ['ArrowLeft', 'ArrowRight', 'Home', 'End']
        if (!keys.includes(e.key)) return
        e.preventDefault()
        const current = tabs.findIndex((t) => t.id === tab)
        const next = e.key === 'Home' ? 0 : e.key === 'End' ? tabs.length - 1 : (current + (e.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length
        setTab(tabs[next].id)
        e.currentTarget.querySelectorAll<HTMLButtonElement>('[role="tab"]')[next]?.focus()
      }}>
        {tabs.map((t) => (
          <button
            key={t.id}
            role="tab"
            id={`project-tab-${t.id}`}
            aria-controls="project-tab-panel"
            tabIndex={tab === t.id ? 0 : -1}
            aria-selected={tab === t.id}
            className={`tab${tab === t.id ? ' tab-on' : ''}`}
            onClick={() => setTab(t.id)}
          >
            {t.label}
          </button>
        ))}
      </div>

      <div className="focus-body" id="project-tab-panel" role="tabpanel" aria-labelledby={`project-tab-${tab}`} tabIndex={0}>
        {tab === 'chats' ? (
          <ProjectChats
            key={project.id}
            project={project}
            agents={agents}
            liveTraces={liveTraces}
            liveMessages={messages}
            agentsById={agentsById}
            onOpenAgent={(id) => onSelect({ type: 'agent', id })}
          />
        ) : null}
        {tab === 'agents' ? (
          <>
            <div className="tab-head">
              <span className="muted small">
                {agents.length} agent{agents.length === 1 ? '' : 's'}
              </span>
              {added ? <span className="muted small wrap">{added}</span> : null}
              <span className="spacer" />
              <button className="btn btn-xs btn-primary" onClick={() => setAdding(true)}>
                + Add agent
              </button>
            </div>
            {agents.length === 0 ? (
              <div className="empty">
                {project.status === 'planning'
                  ? 'Administrator is planning… agents appear as they are created.'
                  : 'This project has no agents — add one with “+ Add agent”.'}
              </div>
            ) : (
              <div className="cards">
                {agents.map((a) => (
                  <AgentCard
                    key={a.id}
                    agent={a}
                    lead={isLead(a, project)}
                    cron={cronForAgent(a.id)}
                    models={models}
                    agentsById={agentsById}
                    approvals={approvals}
                    channels={channels}
                    onChanged={refresh}
                    onSetupProvider={onSetupProvider}
                    onModelsChanged={onModelsChanged}
                    onOpenSettings={onOpenSettings}
                  />
                ))}
              </div>
            )}
          </>
        ) : null}
        {tab === 'plan' ? <PlanView project={project} /> : null}
        {tab === 'tasks' ? <TasksView key={project.id} project={project} /> : null}
        {tab === 'history' ? (
          <HistoryTab
            key={project.id}
            project={project}
            checkpointTick={checkpointTick}
            lastCheckpoint={lastCheckpoint}
            onChanged={refresh}
          />
        ) : null}
        {tab === 'workflows' ? (
          <WorkflowsTab
            key={project.id}
            project={project}
            liveRuns={workflowRuns ?? {}}
            workflowsTick={workflowsTick}
            openCreate={pendingCreate}
            onCreateHandled={createHandled}
            onOpenAgent={(id) => onSelect({ type: 'agent', id })}
            onChanged={refresh}
          />
        ) : null}
        {tab === 'activity' ? (
          <ActivityView key={project.id} project={project} agentsById={agentsById} liveMessages={messages} />
        ) : null}
        {tab === 'memory' ? (
          <ProjectMemory
            key={project.id}
            scope={`project:${project.id}`}
            label={project.name}
            tick={memoryTick}
          />
        ) : null}
        {tab === 'repo' && repoAvailable ? (
          <RepoTab
            key={project.id}
            project={project}
            progress={progress}
            github={githubGone ? null : github}
            onChanged={refresh}
            onLinkRepo={() => setLinking(true)}
          />
        ) : null}
        {tab === 'deploy' && deployAvailable ? (
          <HostingTab
            key={project.id}
            project={project}
            vercel={vercelGone ? null : vercel}
            liveDeployments={deployments}
            deploymentLogs={deploymentLogs}
            onChanged={refresh}
            onOpenSettings={onOpenSettings}
          />
        ) : null}
      </div>

      {adding ? (
        <AddAgentDialog
          projectId={project.id}
          projectName={project.name}
          project={project}
          models={models}
          onClose={() => setAdding(false)}
          onCreated={(agent) => {
            setAdding(false)
            setAdded(agent ? `Created “${agent.name}”.` : 'Agent created.')
            refresh()
          }}
          onSetupProvider={onSetupProvider}
          onModelsChanged={onModelsChanged}
        />
      ) : null}

      {linking ? (
        <LinkRepoDialog
          projectId={project.id}
          projectName={project.name}
          github={githubGone ? null : github}
          onClose={() => setLinking(false)}
          onLinked={() => {
            setLinking(false)
            setTab('repo')
            refresh()
          }}
        />
      ) : null}
    </div>
  )
}
