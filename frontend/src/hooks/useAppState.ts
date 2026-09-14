import { liveStream } from '../liveStream'
import { boundedMessages } from '../listState'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { detailFailure, recordTask, snapshotFailures, type FailureLedger } from '../agentState'
import { ApiError, api, errMsg, quiet, setApiToken, WsClient, type WsStatus } from '../api'
import type {
  Agent,
  AppStateSnapshot,
  Approval,
  ChannelInfo,
  CronJob,
  McpServerStatus,
  Message,
  Plan,
  Project,
  Skill,
  Task,
  UsageTotals,
  WsEvent,
  OllamaPull,
  Trace,
  NotifyLevel,
  NotifyLink,
  WorkflowRun,
  Checkpoint,
  EngineInstall,
  LocalDownload,
  LocalPool,
  LocalServer,
  WsEventV38,
  WsEventV50,
  ChatGPTStatus,
  ClaudeStatus,
  CodexInstallEvent,
  DeploymentRow,
  ImportProgress,
  // The DOM also has a `Notification`; alias so `window.Notification` stays usable.
  Notification as Notice,
} from '../types'

/** v3.8 (§30): one member of the local-models event union, picked by `type`. */
type LocalEvent<T extends WsEventV38['type']> = Extract<WsEventV38, { type: T }>

/** v5.0 (§34): one member of the ChatGPT/Codex event union, picked by `type`. */
type V50Event<T extends WsEventV50['type']> = Extract<WsEventV50, { type: T }>

const EMPTY: AppStateSnapshot = { concierge: null, administrator: null, projects: [], cron: [] }

/** SPEC-v3 §8 — how many notifications the bell keeps. */
const NOTIFY_CAP = 50

/** SPEC-v3 §25 — how many clone lines the Repo tab shows. */
const REPO_LINE_CAP = 8

/** SPEC-v3 §27 — how many live workflow runs the app keeps in memory. */
const RUN_CAP = 50

/** SPEC-v3 §30 — how long a finished/cancelled model download stays listed. */
const DOWNLOAD_LINGER_MS = 60_000

/** SPEC-v3 §30 — how many llama-server output lines the app keeps. */
const LOCAL_LOG_CAP = 50

/** SPEC-v3 §32 — how many live deployment rows the app keeps, by local id. */
const DEPLOYMENT_CAP = 100

/** SPEC-v3 §32 — how many build-log lines the app keeps per deployment. */
const DEPLOY_LOG_CAP = 200

/** SPEC-v3 §33 — how many import jobs the app keeps the last progress event for. */
const IMPORT_JOB_CAP = 20

/** SPEC-v3 §34 — how many `codex_install` output lines the app keeps. */
const CODEX_LOG_CAP = 50

export interface BrowserInstallEvent {
  status: string
  line: string | null
}

/** Live `repo_progress` for one project (SPEC-v3 §25). */
export interface RepoProgress {
  /** `cloning` | `done` | `error`, as the backend sent it. */
  status: string
  /** The last few git lines, oldest first. */
  lines: string[]
}

export interface DigestState {
  last_run_at?: string | null
  next_run_at?: string | null
}

function payload<T>(ev: Record<string, unknown>, key: string): T | null {
  const v = (ev[key] ?? ev.data ?? null) as T | null
  return v && typeof v === 'object' ? v : null
}

/** Normalise a snapshot, keeping every block the backend sends. */
function adopt(snap: AppStateSnapshot): AppStateSnapshot {
  return {
    concierge: snap.concierge ?? null,
    administrator: snap.administrator ?? null,
    projects: snap.projects ?? [],
    cron: snap.cron ?? [],
    agents: snap.agents ?? [],
    settings: snap.settings ?? null,
    skills: snap.skills ?? [],
    usage_24h: snap.usage_24h ?? null,
    // v3 blocks (SPEC-v3 §5/§2): absent on older backends, so `null`/`0` keeps
    // the readers (budget pill, bell) from crashing.
    budget: snap.budget ?? null,
    pending_proposals: snap.pending_proposals ?? 0,
    pending_approvals: snap.pending_approvals ?? [],
  }
}

/** Every agent in a snapshot, deduplicated — used to seed the running-task map. */
function agentsOf(snap: AppStateSnapshot): Agent[] {
  const out: Agent[] = []
  const seen = new Set<number>()
  const push = (a: Agent | null | undefined) => {
    if (!a || seen.has(a.id)) return
    seen.add(a.id)
    out.push(a)
  }
  push(snap.concierge)
  push(snap.administrator)
  for (const p of snap.projects ?? []) for (const a of p.agents ?? []) push(a)
  for (const a of snap.agents ?? []) push(a)
  return out
}

/**
 * SPEC-v3 §4 — which task the Cancel button should target, per agent.
 * The snapshot is authoritative where it carries `current_task`; entries for
 * agents that are demonstrably not working any more are dropped, and everything
 * else (a `task` event seen since the snapshot) is kept.
 */
function mergeRunning(prev: Record<number, Task>, snap: AppStateSnapshot): Record<number, Task> {
  const next = { ...prev }
  for (const a of agentsOf(snap)) {
    const ct = a.current_task
    if (ct && ct.status === 'running') next[a.id] = ct
    else if (a.status !== 'green') delete next[a.id]
  }
  return next
}

/** SPEC-v3 §8 — a desktop notification, but only for a window nobody is watching. */
function nativeNotify(n: Notice): void {
  try {
    if (typeof document === 'undefined' || !document.hidden) return
    const Ctor = window.Notification
    if (!Ctor || Ctor.permission !== 'granted') return
    new Ctor(n.title, { body: n.body ?? undefined })
  } catch {
    /* a browser that refuses the constructor is not worth a crash */
  }
}

/**
 * `bus.publish("project"/"agent", …)` marks a removal by sending
 * `{id, deleted: true}` *inside* the payload, not beside it — reading only the
 * top level treated a delete as an upsert of a nameless stub.
 */
function isDeleted(ev: Record<string, unknown>, key: string): boolean {
  const record = (ev[key] ?? ev.data) as Record<string, unknown> | null | undefined
  return Boolean(record?.deleted) || Boolean(ev.deleted)
}

/**
 * Merge one agent wherever it already lives in the snapshot, or drop it.
 * Creation is not handled here on purpose: the backend always follows an `agent`
 * event with a full `state_snapshot`, which is what introduces new agents (and
 * carries the `cron` / `usage_24h` / `bindings` decorations a bare agent lacks).
 */
function upsertAgent(state: AppStateSnapshot, agent: Agent, deleted: boolean): AppStateSnapshot {
  if (deleted) {
    return {
      ...state,
      concierge: state.concierge?.id === agent.id ? null : state.concierge,
      administrator: state.administrator?.id === agent.id ? null : state.administrator,
      agents: (state.agents ?? []).filter((a) => a.id !== agent.id),
      projects: state.projects.map((p) =>
        p.agents?.some((a) => a.id === agent.id)
          ? { ...p, agents: p.agents.filter((a) => a.id !== agent.id) }
          : p,
      ),
    }
  }
  // A patched agent payload has no `cron` / `usage_24h` / `bindings`: merge so the
  // decorations from the last snapshot survive.
  return applyStatus(state, agent.id, agent)
}

function applyStatus(
  state: AppStateSnapshot,
  agentId: number,
  patch: Partial<Agent>,
): AppStateSnapshot {
  const fix = (a: Agent | null | undefined): Agent | null | undefined =>
    a && a.id === agentId ? { ...a, ...patch } : a
  return {
    ...state,
    concierge: fix(state.concierge) ?? null,
    administrator: fix(state.administrator) ?? null,
    // The flat list is part of the snapshot, so it has to move with the nested copies.
    agents: state.agents?.map((a) => (a.id === agentId ? { ...a, ...patch } : a)),
    projects: state.projects.map((p) =>
      p.agents?.some((a) => a.id === agentId)
        ? { ...p, agents: p.agents.map((a) => (a.id === agentId ? { ...a, ...patch } : a)) }
        : p,
    ),
  }
}

function upsertProject(state: AppStateSnapshot, project: Project, deleted?: boolean): AppStateSnapshot {
  if (deleted) {
    return { ...state, projects: state.projects.filter((p) => p.id !== project.id) }
  }
  const idx = state.projects.findIndex((p) => p.id === project.id)
  if (idx === -1) return { ...state, projects: [...state.projects, project] }
  const prev = state.projects[idx]
  const merged: Project = {
    ...prev,
    ...project,
    // Keep previously known children when the event omits them.
    agents: project.agents ?? prev.agents,
    current_plan: project.current_plan ?? prev.current_plan,
    tasks: project.tasks ?? prev.tasks,
    tasks_summary: project.tasks_summary ?? prev.tasks_summary,
    usage_24h: project.usage_24h ?? prev.usage_24h,
    // v3 budgets: `null` is a real value ("no budget"), so only an *absent* key
    // falls back to what we already knew.
    ...('budget_usd' in project ? {} : { budget_usd: prev.budget_usd }),
    ...('spend_month_usd' in project ? {} : { spend_month_usd: prev.spend_month_usd }),
  }
  const projects = state.projects.slice()
  projects[idx] = merged
  return { ...state, projects }
}

function upsertTask(state: AppStateSnapshot, task: Task): AppStateSnapshot {
  return {
    ...state,
    projects: state.projects.map((p) => {
      if (task.project_id != null && p.id !== task.project_id) return p
      if (task.project_id == null && !p.agents?.some((a) => a.id === task.agent_id)) return p
      const tasks = p.tasks ?? []
      const idx = tasks.findIndex((t) => t.id === task.id)
      const next = idx === -1 ? [task, ...tasks] : tasks.map((t) => (t.id === task.id ? { ...t, ...task } : t))
      const agents = p.agents?.map((a) =>
        a.id === task.agent_id
          ? { ...a, current_task: task.status === 'running' ? task : a.current_task?.id === task.id ? null : a.current_task }
          : a,
      )
      return { ...p, tasks: next, agents }
    }),
  }
}

function setCron(state: AppStateSnapshot, agentId: number, cron: CronJob[]): AppStateSnapshot {
  const others = state.cron.filter((c) => c.agent_id !== agentId)
  const withCron = applyStatus(state, agentId, { cron })
  return { ...withCron, cron: [...others, ...cron] }
}

function addUsage(a: UsageTotals | null | undefined, d: UsageTotals): UsageTotals {
  const cur = a ?? {}
  const inTok = Number(cur.input ?? cur.input_tokens ?? 0) + Number(d.input_tokens ?? d.input ?? 0)
  const outTok = Number(cur.output ?? cur.output_tokens ?? 0) + Number(d.output_tokens ?? d.output ?? 0)
  const cost =
    typeof d.cost_usd === 'number'
      ? Number(cur.cost_usd ?? 0) + d.cost_usd
      : (cur.cost_usd ?? null)
  return { input: inTok, output: outTok, cost_usd: cost, calls: Number(cur.calls ?? 0) + 1 }
}

/** Fold a `usage` WS event into agent + project totals so the UI updates live. */
function applyUsage(
  state: AppStateSnapshot,
  agentId: number | null,
  projectId: number | null,
  delta: UsageTotals,
): AppStateSnapshot {
  let next = state
  if (agentId != null) {
    const cur =
      (next.concierge?.id === agentId && next.concierge) ||
      (next.administrator?.id === agentId && next.administrator) ||
      next.projects.flatMap((p) => p.agents ?? []).find((a) => a.id === agentId)
    if (cur) next = applyStatus(next, agentId, { usage_24h: addUsage(cur.usage_24h, delta) })
  }
  if (projectId != null) {
    next = {
      ...next,
      projects: next.projects.map((p) =>
        p.id === projectId ? { ...p, usage_24h: addUsage(p.usage_24h, delta) } : p,
      ),
    }
  }
  return next
}

/**
 * v4.0 (§32): a `deployment` event carries the chip's facts before any `project`
 * event does — `vercel_state` follows every transition, and a production
 * deployment that reaches READY is the new live URL.
 */
function applyDeployment(state: AppStateSnapshot, dep: DeploymentRow): AppStateSnapshot {
  const idx = state.projects.findIndex((p) => p.id === dep.project_id)
  if (idx === -1) return state
  const prev = state.projects[idx]
  const live = dep.state === 'READY' && dep.target === 'production' && dep.url
  const next: Project = {
    ...prev,
    vercel_state: dep.state,
    ...(live ? { vercel_url: dep.url } : {}),
  }
  if (next.vercel_state === prev.vercel_state && next.vercel_url === prev.vercel_url) return state
  const projects = state.projects.slice()
  projects[idx] = next
  return { ...state, projects }
}

function upsertApproval(list: Approval[], a: Approval): Approval[] {
  const status = a.status ?? 'pending'
  const rest = list.filter((x) => x.id !== a.id)
  return status === 'pending' ? [a, ...rest] : rest
}

export interface UseAppState {
  state: AppStateSnapshot
  loading: boolean
  error: string | null
  wsStatus: WsStatus
  failures: FailureLedger
  resyncEpoch: number
  syncing: boolean
  syncError: string | null
  retryConnection: () => void
  messagesLoading: boolean
  messagesError: string | null
  refreshMessages: () => Promise<void>
  messages: Message[]
  addMessage: (m: Message) => void
  refresh: () => Promise<void>
  agentsById: Map<number, Agent>
  allAgents: Agent[]
  cronForAgent: (agentId: number) => CronJob[]
  approvals: Approval[]
  approvalsError: string | null
  refreshApprovals: () => Promise<void>
  channels: ChannelInfo[] | null
  channelsError: string | null
  refreshChannels: () => Promise<void>
  mcpStatuses: McpServerStatus[]
  /** Bumped on every `usage` event so panels can re-fetch. */
  usageTick: number
  /** Bumped on every `skills_changed` event so skill lists can re-fetch. */
  skillsTick: number
  /** v3.1 (§19): bumped on every `tools_changed` event so tool lists re-fetch. */
  toolsTick: number
  providerTick: number
  liveTraces: Trace[]
  pulls: Record<string, OllamaPull>
  // ---- v3 (SPEC-v3 §16) ----
  /** `notify` events, newest first, capped at 50. */
  notifications: Notice[]
  /** How many have arrived since the bell was last opened. */
  unread: number
  markNotificationsRead: () => void
  clearNotifications: () => void
  /** Pending skill proposals (snapshot count + live `skill_proposal` events). */
  pendingProposals: number
  /** Bumped on every `memory_changed` event so memory lists can re-fetch. */
  memoryTick: number
  /** Last `browser_install` event, for the Safety tab / install progress. */
  browserInstall: BrowserInstallEvent | null
  /** Last `digest` event. */
  digest: DigestState | null
  /** v3.3 (§25): live clone progress per project id — status + the last lines. */
  repoProgress: Record<number, RepoProgress>
  /** v3.6 (§27): the last 50 `workflow_run` payloads, by run id. */
  workflowRuns: Record<number, WorkflowRun>
  /** v3.6 (§27): bumped on every `workflow` event so lists re-read. */
  workflowsTick: number
  /** v3.7 (§29): bumped on every `checkpoint` event so History appends live. */
  checkpointTick: number
  /** v3.7 (§29): the checkpoint that event carried. */
  lastCheckpoint: Checkpoint | null
  /** v3.8 (§30): the last `engine_install` event — llama-server install progress. */
  engineInstall: EngineInstall | null
  /**
   * v3.8 (§30): live model downloads by download id. `done` / `cancelled`
   * entries linger for a minute so the row can show its final state, then drop.
   */
  downloads: Record<string, LocalDownload>
  /**
   * v3.8 (§30): the last `local_server` event. Since v3.9 (§31) every event is
   * about one instance, so this is "the last thing that happened", not a
   * summary — `localServers` holds the pool.
   */
  localServer: LocalServer | null
  /** v3.8 (§30): the last 50 llama-server output lines, oldest first (every instance). */
  localServerLog: string[]
  /**
   * v3.9 (§31): one llama-server instance per model id — `starting`, `running`
   * or `error`. A `stopped` event removes its key; events without a `model`
   * only reach `localServer`.
   */
  localServers: Record<string, LocalServer>
  /** v3.9 (§31): the last `local_pool` event — budget, usage, running and pinned models. */
  localPool: LocalPool | null
  /** v3.9 (§31): the last 50 output lines per model id, oldest first. */
  localServerLogs: Record<string, string[]>
  /**
   * v4.0 (§32): every `deployment` event's row, by local deployment id — the
   * last 100. The Deploy tab overlays these on its REST list for live state.
   */
  deployments: Record<number, DeploymentRow>
  /** v4.0 (§32): streamed build-log lines per deployment id, oldest first, last 200. */
  deploymentLogs: Record<number, string[]>
  /** v4.0 (§32): bumped on every `deployment` event so panels can re-read. */
  deploymentTick: number
  /**
   * v4.1 (§33): the last `import_progress` event per job id — the Import
   * dialog's progress bar reads it (and polls the job as a fallback). At most
   * the 20 newest jobs are kept.
   */
  importJobs: Record<string, ImportProgress>
  /**
   * v5.0 (§34): the last `chatgpt_status` event — Codex's install state, the
   * signed-in account and any sign-in in flight. The ChatGPT card merges it over
   * the snapshot from `GET /api/chatgpt/status`; null until an event arrives.
   */
  chatgptStatus: ChatGPTStatus | null
  /** v5.0 (§34): the last `codex_install` event — `npm install -g @openai/codex`. */
  codexInstall: CodexInstallEvent | null
  /** v5.0 (§34): the last 50 Codex install output lines, oldest first. */
  codexInstallLog: string[]
  /** v5.1: the last `claude_status` event and the Claude Code install output. */
  claudeStatus: ClaudeStatus | null
  claudeInstall: CodexInstallEvent | null
  claudeInstallLog: string[]
  /** Running task per agent id — what the console's Cancel button targets. */
  runningTaskByAgent: Record<number, Task>
  /** /api/state answered 401/403 — the app needs an API token (SPEC-v3 §14). */
  authError: boolean
  /** Store a bearer token, then reload the state and reconnect the socket. */
  retainProjectMessages: (id: number | null) => void
  applyToken: (token: string) => void
}

export function useAppState(): UseAppState {
  const activeProject = useRef<number | null>(null)
  const retainProjectMessages = useCallback((id: number | null) => { activeProject.current = id; setMessages((rows) => boundedMessages(rows, id)) }, [])
  const [failures, setFailures] = useState<FailureLedger>({})
  const [resyncEpoch, setResyncEpoch] = useState(0)
  const [connectionEpoch, setConnectionEpoch] = useState(0)
  const [syncing, setSyncing] = useState(false)
  const [syncError, setSyncError] = useState<string | null>(null)
  const [messagesLoading, setMessagesLoading] = useState(true)
  const [messagesError, setMessagesError] = useState<string | null>(null)
  const syncSequence = useRef(0)
  const messageSequence = useRef(0)
  const [state, setState] = useState<AppStateSnapshot>(EMPTY)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [wsStatus, setWsStatus] = useState<WsStatus>('connecting')
  const [messages, setMessages] = useState<Message[]>([])
  const [approvals, setApprovals] = useState<Approval[]>([])
  const [approvalsError, setApprovalsError] = useState<string | null>(null)
  const [channels, setChannels] = useState<ChannelInfo[] | null>(null)
  const [channelsError, setChannelsError] = useState<string | null>(null)
  const [mcpStatuses, setMcpStatuses] = useState<McpServerStatus[]>([])
  const [usageTick, setUsageTick] = useState(0)
  const [skillsTick, setSkillsTick] = useState(0)
  const [toolsTick, setToolsTick] = useState(0)
  const [providerTick, setProviderTick] = useState(0)
  const [liveTraces, setLiveTraces] = useState<Trace[]>([])
  const [pulls, setPulls] = useState<Record<string, OllamaPull>>({})
  const [notifications, setNotifications] = useState<Notice[]>([])
  const [unread, setUnread] = useState(0)
  const [pendingProposals, setPendingProposals] = useState(0)
  const [memoryTick, setMemoryTick] = useState(0)
  const [browserInstall, setBrowserInstall] = useState<BrowserInstallEvent | null>(null)
  const [digest, setDigest] = useState<DigestState | null>(null)
  const [repoProgress, setRepoProgress] = useState<Record<number, RepoProgress>>({})
  const [workflowRuns, setWorkflowRuns] = useState<Record<number, WorkflowRun>>({})
  const [workflowsTick, setWorkflowsTick] = useState(0)
  const [checkpointTick, setCheckpointTick] = useState(0)
  const [lastCheckpoint, setLastCheckpoint] = useState<Checkpoint | null>(null)
  const [engineInstall, setEngineInstall] = useState<EngineInstall | null>(null)
  const [downloads, setDownloads] = useState<Record<string, LocalDownload>>({})
  const [localServer, setLocalServer] = useState<LocalServer | null>(null)
  const [localServerLog, setLocalServerLog] = useState<string[]>([])
  const [localServers, setLocalServers] = useState<Record<string, LocalServer>>({})
  const [localPool, setLocalPool] = useState<LocalPool | null>(null)
  const [localServerLogs, setLocalServerLogs] = useState<Record<string, string[]>>({})
  const [deployments, setDeployments] = useState<Record<number, DeploymentRow>>({})
  const [deploymentLogs, setDeploymentLogs] = useState<Record<number, string[]>>({})
  const [deploymentTick, setDeploymentTick] = useState(0)
  const [importJobs, setImportJobs] = useState<Record<string, ImportProgress>>({})
  const [chatgptStatus, setChatgptStatus] = useState<ChatGPTStatus | null>(null)
  const [codexInstall, setCodexInstall] = useState<CodexInstallEvent | null>(null)
  const [codexInstallLog, setCodexInstallLog] = useState<string[]>([])
  const [claudeStatus, setClaudeStatus] = useState<ClaudeStatus | null>(null)
  const [claudeInstall, setClaudeInstall] = useState<CodexInstallEvent | null>(null)
  const [claudeInstallLog, setClaudeInstallLog] = useState<string[]>([])
  const [runningTaskByAgent, setRunningTasks] = useState<Record<number, Task>>({})
  const [authError, setAuthError] = useState(false)
  const [tokenTick, setTokenTick] = useState(0)
  const wsRef = useRef<WsClient | null>(null)
  /** v3.8 (§30): one pending drop per settled download id. */
  const dropTimers = useRef<Record<string, number>>({})

  // The drop timers outlive a socket reconnect but not the hook itself.
  useEffect(
    () => () => {
      for (const id of Object.values(dropTimers.current)) window.clearTimeout(id)
      dropTimers.current = {}
    },
    [],
  )

  /** Everything a fresh snapshot owns, from either the REST call or the socket. */
  const takeSnapshot = useCallback((snap: AppStateSnapshot) => {
    setState(adopt(snap))
    setFailures((prev) => snapshotFailures(prev, snap))
    if (Array.isArray(snap.pending_approvals)) {
      setApprovals(snap.pending_approvals)
      setApprovalsError(null)
    }
    // Absent on an older backend: keep whatever the WS events have told us.
    if (typeof snap.pending_proposals === 'number') setPendingProposals(snap.pending_proposals)
    setRunningTasks((cur) => mergeRunning(cur, snap))
  }, [])

  const refresh = useCallback(async () => {
    try {
      const snap = await api.state()
      takeSnapshot(snap)
      setError(null)
      setAuthError(false)
    } catch (e) {
      if (e instanceof ApiError && (e.status === 401 || e.status === 403)) setAuthError(true)
      setError(errMsg(e))
    } finally {
      setLoading(false)
    }
  }, [takeSnapshot])

  const markNotificationsRead = useCallback(() => setUnread(0), [])
  const clearNotifications = useCallback(() => {
    setNotifications([])
    setUnread(0)
  }, [])

  const applyToken = useCallback((token: string) => {
    setApiToken(token)
    setAuthError(false)
    setError(null)
    setLoading(true)
    // Reloads the state and reconnects the websocket (the token is a query param).
    setTokenTick((n) => n + 1)
  }, [])

  const refreshApprovals = useCallback(async () => {
    const res = await quiet(api.approvals('pending'))
    if (res) {
      setApprovals(Array.isArray(res) ? res : [])
      setApprovalsError(null)
    } else {
      setApprovalsError('approvals endpoint unavailable')
    }
  }, [])

  const refreshChannels = useCallback(async () => {
    const res = await quiet(api.channels())
    if (res) {
      setChannels(Array.isArray(res) ? res : [])
      setChannelsError(null)
    } else {
      setChannels([])
      setChannelsError('endpoint unavailable')
    }
  }, [])

  const addMessage = useCallback((m: Message) => {
    setMessages((prev) => (prev.some((x) => x.id === m.id) ? prev : boundedMessages([...prev, m], activeProject.current)))
  }, [])

  const refreshMessages = useCallback(async () => {
    const seq = ++messageSequence.current
    setMessagesLoading(true)
    setMessagesError(null)
    try {
      const res = await api.messages({ limit: 200 })
      if (seq !== messageSequence.current) return
      const list = Array.isArray(res) ? res : (res?.messages ?? [])
      setMessages((prev) => boundedMessages([...prev, ...list], activeProject.current))
    } catch (e) {
      if (seq === messageSequence.current) setMessagesError(`Could not load chat history: ${errMsg(e)}`)
    } finally {
      if (seq === messageSequence.current) setMessagesLoading(false)
    }
  }, [])

  // Reload every independently fetched daily view after a socket opens again.
  const resync = useCallback(async () => {
    const seq = ++syncSequence.current
    setSyncing(true)
    setSyncError(null)
    setResyncEpoch((n) => n + 1)
    const results = await Promise.allSettled([
      api.state().then(async (snap) => {
        if (seq !== syncSequence.current) return
        takeSnapshot(snap)
        setError(null)
        setLoading(false)
        setAuthError(false)
        // Older servers lack persistent failures on agents; reload task history.
        await Promise.all(agentsOf(snap).filter((a) => !('last_error' in a)).map(async (a) => {
          const tasks = await api.agentTasks(a.id)
          if (seq === syncSequence.current) setFailures((prev) => tasks.reduce(recordTask, prev))
        }))
      }),
      api.channels().then((res) => { if (seq === syncSequence.current) { setChannels(res ?? []); setChannelsError(null) } }),
      api.approvals('pending').then((res) => { if (seq === syncSequence.current) { setApprovals(res ?? []); setApprovalsError(null) } }),
      refreshMessages(),
    ])
    if (seq !== syncSequence.current) return
    const failed = results.filter((r): r is PromiseRejectedResult => r.status === 'rejected')
    setSyncError(failed.length ? `Some data could not refresh: ${failed.map((r) => errMsg(r.reason)).join('; ')}` : null)
    setSyncing(false)
  }, [refreshMessages, takeSnapshot])

  useEffect(() => {
    void refresh()
    void refreshApprovals()
    void refreshChannels()
    void refreshMessages()
  }, [refresh, refreshApprovals, refreshChannels, refreshMessages, tokenTick])

  useEffect(() => {
    const onEvent = (ev: WsEvent) => {
      const rec = ev as Record<string, unknown>
      switch (ev.type) {
        case 'state_snapshot': {
          const snap = payload<AppStateSnapshot>(rec, 'state')
          if (snap) {
            takeSnapshot(snap)
            setError(null)
            setAuthError(false)
            setLoading(false)
          }
          break
        }
        case 'agent_status': {
          const id = Number(rec.agent_id)
          if (!Number.isFinite(id)) break
          const patch: Partial<Agent> = {
            status: rec.status as Agent['status'],
            status_detail: (rec.status_detail ?? null) as string | null,
            waiting_on_agent_id: (rec.waiting_on_agent_id ?? null) as number | null,
          }
          // v3: the event carries the pause flag; older backends omit it.
          if (typeof rec.paused === 'boolean') patch.paused = rec.paused
          if ('last_error' in rec) patch.last_error = rec.last_error as Agent['last_error']
          const failure = detailFailure({ ...patch, id } as Agent)
          if (failure) setFailures((prev) => ({ ...prev, [id]: { ...prev[id], ...failure } }))
          setState((s) => applyStatus(s, id, patch))
          break
        }
        case 'agent': {
          const a = payload<Agent>(rec, 'agent')
          if (a && typeof a.id === 'number') {
            const gone = isDeleted(rec, 'agent')
            setState((s) => upsertAgent(s, a, gone))
          }
          break
        }
        case 'agent_cron': {
          const id = Number(rec.agent_id)
          const cron = (rec.cron ?? []) as CronJob[]
          if (Number.isFinite(id)) setState((s) => setCron(s, id, cron))
          break
        }
        case 'message': {
          const m = payload<Message>(rec, 'message')
          if (m && typeof m.id === 'number') addMessage(m)
          break
        }
        case 'task': {
          const t = payload<Task>(rec, 'task')
          if (t) {
            if (t.agent_id != null && ['done', 'failed', 'cancelled'].includes(t.status)) liveStream.settle(t.agent_id, t.id, typeof rec.seq === 'number' ? rec.seq : undefined)
            setState((s) => upsertTask(s, t))
            setFailures((prev) => recordTask(prev, t))
            // v3 §4: remember what is running so the console can cancel it.
            const agentId = t.agent_id
            if (agentId != null) {
              setRunningTasks((cur) => {
                if (t.status === 'running') return { ...cur, [agentId]: t }
                if (cur[agentId]?.id !== t.id) return cur
                const next = { ...cur }
                delete next[agentId]
                return next
              })
            }
          }
          break
        }
        case 'project': {
          const p = payload<Project>(rec, 'project')
          if (p && typeof p.id === 'number') {
            const gone = isDeleted(rec, 'project')
            setState((s) => upsertProject(s, p, gone))
          } else void refresh()
          break
        }
        case 'plan': {
          const plan = payload<Plan>(rec, 'plan')
          if (plan) {
            setState((s) => ({
              ...s,
              projects: s.projects.map((p) =>
                p.id === plan.project_id ? { ...p, current_plan: plan } : p,
              ),
            }))
          }
          break
        }
        // ---- SPEC-v2 C7 ----
        case 'usage': {
          const agentId = rec.agent_id == null ? null : Number(rec.agent_id)
          const projectId = rec.project_id == null ? null : Number(rec.project_id)
          const delta: UsageTotals = {
            input_tokens: Number(rec.input_tokens ?? 0) || 0,
            output_tokens: Number(rec.output_tokens ?? 0) || 0,
            cost_usd: typeof rec.cost_usd === 'number' ? rec.cost_usd : null,
          }
          setState((s) =>
            applyUsage(
              s,
              agentId != null && Number.isFinite(agentId) ? agentId : null,
              projectId != null && Number.isFinite(projectId) ? projectId : null,
              delta,
            ),
          )
          setUsageTick((n) => n + 1)
          break
        }
        case 'approval': {
          const a = payload<Approval>(rec, 'approval')
          if (a && typeof a.id === 'number') {
            setApprovals((list) => upsertApproval(list, a))
            setApprovalsError(null)
          } else {
            void refreshApprovals()
          }
          break
        }
        // channels/base.py publishes flat fields, never a nested channel object.
        case 'channel_status': {
          const id = typeof rec.channel_id === 'string' ? rec.channel_id : null
          if (!id) break
          const patch: Partial<ChannelInfo> = {
            status: (rec.status ?? null) as ChannelInfo['status'],
            last_error: (rec.last_error ?? null) as string | null,
          }
          if (typeof rec.configured === 'boolean') patch.configured = rec.configured
          if (typeof rec.enabled === 'boolean') patch.enabled = rec.enabled
          setChannels((list) => {
            // `null` means "not loaded yet": GET /api/channels owns the roster, so
            // a status event must not turn it into a one-entry list.
            if (list === null) return list
            const idx = list.findIndex((x) => x.id === id)
            if (idx === -1) return [...list, { id, ...patch }]
            const next = list.slice()
            next[idx] = { ...list[idx], ...patch }
            return next
          })
          break
        }
        // SPEC-v2 E4: any skill mutation → reload the lists that show skills.
        // The event carries the fresh list; a `state_snapshot` follows it, which
        // is what refreshes `skills` / `effective_skills` on the agent payloads.
        case 'skills_changed': {
          const skills = Array.isArray(rec.skills) ? (rec.skills as Skill[]) : null
          if (skills) setState((s) => ({ ...s, skills }))
          setSkillsTick((n) => n + 1)
          // An accepted proposal fires this event: re-count so the bell settles
          // even if no snapshot follows. Silent when the endpoint is missing.
          void quiet(api.skillProposals('pending')).then((list) => {
            if (Array.isArray(list)) setPendingProposals(list.length)
          })
          break
        }
        // SPEC-v3 §19: a custom tool was created/edited/deleted or a rescan ran.
        // The catalogue is fetched by whoever shows it, so a counter is enough;
        // an `agent`/`state_snapshot` event follows for `effective_tools`.
        case 'tools_changed': {
          setToolsTick((n) => n + 1)
          break
        }
        // runtime/mcp.py publishes {server_id, status, tools_count, last_error}.
        case 'mcp_status': {
          const id = typeof rec.server_id === 'string' ? rec.server_id : null
          if (!id) break
          const patch: Partial<McpServerStatus> = {
            status: (rec.status ?? null) as string | null,
            last_error: (rec.last_error ?? null) as string | null,
            tools_count: typeof rec.tools_count === 'number' ? rec.tools_count : null,
          }
          setMcpStatuses((list) => {
            const idx = list.findIndex((x) => x.id === id)
            if (idx === -1) return [...list, { id, ...patch }]
            const next = list.slice()
            next[idx] = { ...list[idx], ...patch }
            return next
          })
          break
        }
        case 'trace_delta': { liveStream.delta(rec); break }
        case 'trace': {
          const t = (rec.trace ?? null) as Trace | null
          if (t && typeof t.id === 'number') {
            if (['assistant', 'final', 'error'].includes(t.kind)) liveStream.settle(t.agent_id, t.task_id, typeof rec.seq === 'number' ? rec.seq : undefined)
            if (t.kind === 'error' && t.task_id != null) setFailures((prev) => recordTask(prev, { id: t.task_id!, agent_id: t.agent_id, title: '', status: 'failed', result: t.content, finished_at: t.created_at }))
            setLiveTraces((cur) => {
              if (cur.length && cur[cur.length - 1].id >= t.id && cur.some((x) => x.id === t.id)) return cur
              const next = [...cur, t]
              return next.length > 800 ? next.slice(next.length - 800) : next
            })
          }
          break
        }
        case 'provider_connected': {
          setProviderTick((n) => n + 1)
          break
        }
        case 'ollama_pull': {
          const p = ev as OllamaPull & { type: string }
          setPulls((cur) => ({ ...cur, [p.model]: { model: p.model, status: p.status, progress: p.progress, detail: p.detail, error: p.error } }))
          if (p.status === 'done') setProviderTick((n) => n + 1)
          break
        }

        // ---- SPEC-v3 §16 -------------------------------------------------
        case 'notify': {
          const n: Notice = {
            id: (rec.id as number | string | null) ?? `local-${Date.now()}-${Math.random()}`,
            title: typeof rec.title === 'string' && rec.title ? rec.title : 'GrokPot',
            body: typeof rec.body === 'string' ? rec.body : null,
            level: (typeof rec.level === 'string' ? rec.level : 'info') as NotifyLevel,
            link: (rec.link ?? null) as NotifyLink | null,
            created_at: typeof rec.created_at === 'string' ? rec.created_at : new Date().toISOString(),
          }
          setNotifications((cur) => [n, ...cur.filter((x) => x.id !== n.id)].slice(0, NOTIFY_CAP))
          setUnread((u) => u + 1)
          nativeNotify(n)
          break
        }
        case 'skill_proposal': {
          setPendingProposals((n) => n + 1)
          break
        }
        case 'memory_changed': {
          setMemoryTick((n) => n + 1)
          break
        }
        case 'browser_install': {
          setBrowserInstall({
            status: typeof rec.status === 'string' ? rec.status : '',
            line: typeof rec.line === 'string' ? rec.line : null,
          })
          break
        }
        case 'digest': {
          setDigest({
            last_run_at: (rec.last_run_at ?? null) as string | null,
            next_run_at: (rec.next_run_at ?? null) as string | null,
          })
          break
        }

        // ---- v3.3 §25: git clone progress -------------------------------
        case 'repo_progress': {
          const projectId = Number(rec.project_id)
          if (!Number.isFinite(projectId)) break
          const status = typeof rec.status === 'string' ? rec.status : ''
          const line = typeof rec.line === 'string' ? rec.line.trim() : ''
          setRepoProgress((cur) => {
            const prev = cur[projectId]
            const lines = line
              ? [...(prev?.lines ?? []), line].slice(-REPO_LINE_CAP)
              : (prev?.lines ?? [])
            return { ...cur, [projectId]: { status, lines } }
          })
          // A finished (or failed) clone changes `repo_status`, which rides on the
          // project payload — re-read so the chip and the Repo tab settle.
          if (status === 'done' || status === 'error') void refresh()
          break
        }

        // ---- v3.6 §27: workflows ----------------------------------------
        // The list, the editor and the project card all re-read on the tick;
        // a counter keeps this hook out of the business of merging graphs.
        case 'workflow': {
          setWorkflowsTick((n) => n + 1)
          break
        }
        case 'workflow_run': {
          const run = payload<WorkflowRun>(rec, 'run')
          if (!run || typeof run.id !== 'number') break
          setWorkflowRuns((cur) => {
            const next = { ...cur, [run.id]: run }
            const ids = Object.keys(next)
              .map(Number)
              .sort((a, b) => b - a)
            for (const id of ids.slice(RUN_CAP)) delete next[id]
            return next
          })
          // A finished run changes `last_run` / `last_run_at` on the workflow,
          // which only a re-read brings in; every transition would be churn.
          if (run.status === 'done' || run.status === 'failed' || run.status === 'cancelled') {
            setWorkflowsTick((n) => n + 1)
          }
          break
        }

        // ---- v3.7 §29: rollback checkpoints ------------------------------
        // One row per event (a task files `before` and `after`); the History tab
        // appends it instead of re-reading the whole list.
        case 'checkpoint': {
          const cp = payload<Checkpoint>(rec, 'checkpoint')
          if (!cp || typeof cp.id !== 'number') break
          setLastCheckpoint(cp)
          setCheckpointTick((n) => n + 1)
          break
        }

        // ---- v3.8 §30: built-in local models -----------------------------
        // The payloads are the API shapes with a `type` on top (like
        // `ollama_pull`), so the union member *is* the state; the Models tab
        // re-reads /api/local on every transition.
        case 'engine_install': {
          const install: EngineInstall = ev as LocalEvent<'engine_install'>
          setEngineInstall(install)
          break
        }
        case 'model_download': {
          const download: LocalDownload = ev as LocalEvent<'model_download'>
          const id = typeof download.id === 'string' ? download.id : ''
          if (!id) break
          setDownloads((cur) => ({ ...cur, [id]: download }))
          // A finished row keeps its "done" for a minute, then leaves the list;
          // a fresh event for the same id (a resumed download) cancels the drop.
          const pending = dropTimers.current[id]
          if (pending != null) {
            window.clearTimeout(pending)
            delete dropTimers.current[id]
          }
          if (download.status === 'done' || download.status === 'cancelled') {
            dropTimers.current[id] = window.setTimeout(() => {
              delete dropTimers.current[id]
              setDownloads((cur) => {
                if (!(id in cur)) return cur
                const next = { ...cur }
                delete next[id]
                return next
              })
            }, DOWNLOAD_LINGER_MS)
          }
          break
        }
        case 'local_server': {
          const server: LocalServer = ev as LocalEvent<'local_server'>
          setLocalServer(server)
          const line = typeof server.line === 'string' ? server.line.trim() : ''
          if (line) setLocalServerLog((cur) => [...cur, line].slice(-LOCAL_LOG_CAP))
          // v3.9 (§31): the pool — one entry per model. A state change replaces
          // the entry; an output line (`{model, port, status, line}`, a partial
          // payload) only refreshes an entry that exists, so a throttled late
          // line never resurrects a stopped instance.
          const model = typeof server.model === 'string' ? server.model.trim() : ''
          if (!model) break
          if (server.status === 'stopped') {
            setLocalServers((cur) => {
              if (!(model in cur)) return cur
              const next = { ...cur }
              delete next[model]
              return next
            })
            break
          }
          if (line) {
            setLocalServerLogs((cur) => ({
              ...cur,
              [model]: [...(cur[model] ?? []), line].slice(-LOCAL_LOG_CAP),
            }))
            setLocalServers((cur) => {
              const prev = cur[model]
              if (!prev) return cur
              const entry: LocalServer = { ...prev, ...server }
              delete entry.line
              return { ...cur, [model]: entry }
            })
          } else {
            setLocalServers((cur) => ({ ...cur, [model]: server }))
          }
          break
        }
        case 'local_pool': {
          const pool: LocalPool = ev as LocalEvent<'local_pool'>
          setLocalPool(pool)
          break
        }

        // ---- v4.0 §32: Vercel deployments ----------------------------------
        // The engine publishes the whole row on every state change; the map is
        // what the Deploy tab overlays on its REST list, and the project entry
        // gets the chip's facts straight away instead of after a re-read.
        case 'deployment': {
          const dep = payload<DeploymentRow>(rec, 'deployment')
          if (!dep || typeof dep.id !== 'number') break
          const projectId = Number(rec.project_id)
          const row: DeploymentRow =
            typeof dep.project_id === 'number' || !Number.isFinite(projectId)
              ? dep
              : { ...dep, project_id: projectId }
          setDeployments((cur) => {
            const next = { ...cur, [row.id]: row }
            const ids = Object.keys(next)
              .map(Number)
              .sort((a, b) => b - a)
            for (const id of ids.slice(DEPLOYMENT_CAP)) delete next[id]
            return next
          })
          if (typeof row.project_id === 'number') setState((s) => applyDeployment(s, row))
          setDeploymentTick((n) => n + 1)
          break
        }
        case 'deployment_log': {
          const id = Number(rec.deployment_id)
          if (!Number.isFinite(id)) break
          const lines = Array.isArray(rec.lines)
            ? rec.lines.filter((l): l is string => typeof l === 'string')
            : []
          if (lines.length === 0) break
          setDeploymentLogs((cur) => ({
            ...cur,
            [id]: [...(cur[id] ?? []), ...lines].slice(-DEPLOY_LOG_CAP),
          }))
          break
        }

        // ---- v4.1 §33: import from other agent tools -----------------------
        // One event per step; only the newest per job matters (the dialog also
        // polls the job for its result), so the map holds the last one each,
        // re-inserted so key order is recency and the oldest jobs drop first.
        case 'import_progress': {
          const jobId =
            typeof rec.job_id === 'string'
              ? rec.job_id
              : typeof rec.job_id === 'number'
                ? String(rec.job_id)
                : ''
          if (!jobId) break
          const progress: ImportProgress = {
            job_id: jobId,
            status: typeof rec.status === 'string' ? rec.status : 'running',
            step: typeof rec.step === 'string' ? rec.step : null,
            done: typeof rec.done === 'number' ? rec.done : null,
            total: typeof rec.total === 'number' ? rec.total : null,
            message: typeof rec.message === 'string' ? rec.message : null,
            project_id: typeof rec.project_id === 'number' ? rec.project_id : null,
          }
          setImportJobs((cur) => {
            const next = { ...cur }
            delete next[jobId]
            next[jobId] = progress
            const ids = Object.keys(next)
            for (const id of ids.slice(0, Math.max(0, ids.length - IMPORT_JOB_CAP))) delete next[id]
            return next
          })
          // The projects it created reach the tree with the next snapshot; a
          // finished job re-reads so nothing waits on that.
          if (progress.status === 'done') void refresh()
          break
        }

        // ---- v5.0 §34: Sign in with ChatGPT (Codex app-server) -------------
        // Every state change publishes the whole status, so the event *is* the
        // state; the card merges it over its own `GET /api/chatgpt/status`.
        case 'chatgpt_status': {
          const status: ChatGPTStatus = ev as V50Event<'chatgpt_status'>
          setChatgptStatus(status)
          // No `providerTick` bump: /api/models asks Codex for its models, so a
          // re-read on every status event could feed itself. The card reloads
          // the model list itself when a sign-in lands.
          break
        }
        case 'codex_install': {
          const install: CodexInstallEvent = ev as V50Event<'codex_install'>
          setCodexInstall(install)
          const line = typeof install.line === 'string' ? install.line.trim() : ''
          if (line) setCodexInstallLog((cur) => [...cur, line].slice(-CODEX_LOG_CAP))
          break
        }
        // ---- v5.1: Claude subscription (Claude Code CLI) --------------------
        case 'claude_status': {
          setClaudeStatus(ev as V50Event<'claude_status'>)
          break
        }
        case 'claude_install': {
          const install: CodexInstallEvent = ev as V50Event<'claude_install'>
          setClaudeInstall(install)
          const line = typeof install.line === 'string' ? install.line.trim() : ''
          if (line) setClaudeInstallLog((cur) => [...cur, line].slice(-CODEX_LOG_CAP))
          break
        }
        default:
          break
      }
    }

    const client = new WsClient({ onEvent, onStatus: (status) => {
      if (status !== 'open') liveStream.reset()
      setWsStatus(status)
      if (status === 'open') setConnectionEpoch((n) => n + 1)
    } })
    wsRef.current = client
    client.connect()
    return () => {
      liveStream.reset()
      client.close()
      wsRef.current = null
    }
    // `tokenTick` forces a reconnect so the new bearer token reaches /ws.
  }, [addMessage, refresh, refreshApprovals, takeSnapshot, tokenTick])

  useEffect(() => {
    if (connectionEpoch > 0) void resync()
  }, [connectionEpoch, resync])

  const retryConnection = useCallback(() => {
    if (wsStatus === 'open') void resync()
    else wsRef.current?.reconnect()
  }, [resync, wsStatus])

  const allAgents = useMemo(() => {
    const out: Agent[] = []
    if (state.concierge) out.push(state.concierge)
    if (state.administrator) out.push(state.administrator)
    for (const p of state.projects) for (const a of p.agents ?? []) out.push(a)
    return out
  }, [state.concierge, state.administrator, state.projects])

  const agentsById = useMemo(() => new Map(allAgents.map((a) => [a.id, a])), [allAgents])

  const cronForAgent = useCallback(
    (agentId: number) => {
      const inline = allAgents.find((a) => a.id === agentId)?.cron
      if (inline && inline.length) return inline
      return state.cron.filter((c) => c.agent_id === agentId)
    },
    [allAgents, state.cron],
  )

  return {
    state,
    loading,
    error,
    wsStatus,
    failures, resyncEpoch, syncing, syncError, retryConnection,
    messagesLoading, messagesError, refreshMessages,
    messages,
    addMessage,
    refresh,
    agentsById,
    allAgents,
    cronForAgent,
    approvals,
    approvalsError,
    refreshApprovals,
    channels,
    channelsError,
    refreshChannels,
    mcpStatuses,
    usageTick,
    skillsTick,
    toolsTick,
    providerTick,
    liveTraces,
    pulls,
    notifications,
    unread,
    markNotificationsRead,
    clearNotifications,
    pendingProposals,
    memoryTick,
    browserInstall,
    digest,
    repoProgress,
    workflowRuns,
    workflowsTick,
    checkpointTick,
    lastCheckpoint,
    engineInstall,
    downloads,
    localServer,
    localServerLog,
    localServers,
    localPool,
    localServerLogs,
    deployments,
    deploymentLogs,
    deploymentTick,
    importJobs,
    chatgptStatus,
    codexInstall,
    codexInstallLog,
    claudeStatus,
    claudeInstall,
    claudeInstallLog,
    runningTaskByAgent,
    authError,
    applyToken, retainProjectMessages,
  }
}
