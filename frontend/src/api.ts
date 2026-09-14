import type { WalletState } from './components/settings/WalletTab'
import type {
  CloudflareStatus,
  CloudflareDeployment,
  ProjectCloudflare,
  Agent,
  AppStateSnapshot,
  Approval,
  ChannelBinding,
  ChannelInfo,
  CronJob,
  McpServerConfig,
  McpServerStatus,
  McpTestResult,
  Message,
  ModelsResponse,
  ModelTestResult,
  Plan,
  Project,
  ProjectStarter,
  GuidedProjectCreate,
  ProviderSetup,
  Skill,
  SkillCreate,
  SkillScanResult,
  SkillsListResponse,
  SkillUpdate,
  Trace,
  AgentChatResult,
  ConnectResult,
  OllamaPull,
  Settings,
  Task,
  TaskUsage,
  UsageSummary,
  UsageWindow,
  WsEvent,
  Memory,
  MemoryCreate,
  MemoryScopeInfo,
  MemoryUpdate,
  SkillProposal,
  SearchResponse,
  SearchResultType,
  SandboxStatus,
  BrowserStatus,
  AgentTemplate,
  AgentCreate,
  DigestInfo,
  VisionResult,
  // ---- v3.1 tools ----
  AgentToolsResponse,
  CustomTool,
  CustomToolCreate,
  CustomToolUpdate,
  OperateHelp,
  ToolCatalogue,
  ToolRescanResult,
  ToolTestResult,
  // ---- v3.2 tool files ----
  ToolDoc,
  // ---- v3.3 accounts + github ----
  ProviderAccount,
  ProviderAccountCreate,
  ProviderAccountUpdate,
  ProviderAccountResult,
  ProviderStrategy,
  GithubStatus,
  GithubConnectResult,
  GithubRepoSummary,
  ProjectRepo,
  RepoCommit,
  RepoPullRequest,
  RepoIssue,
  // ---- v3.6 workflows ----
  Workflow,
  WorkflowRun,
  WorkflowGraph,
  WorkflowTemplate,
  WorkflowCreate,
  WorkflowUpdate,
  // ---- v3.7 leads & rollback ----
  Checkpoint,
  CheckpointDiff,
  RollbackResult,
  TaskCheckpoints,
  RollbackPoint,
  // ---- v3.8 built-in local models ----
  LocalStatus,
  EngineStatus,
  LocalHardware,
  LocalCatalogEntry,
  LocalModel,
  LocalDownload,
  LocalDownloadRequest,
  LocalServer,
  LocalTestResult,
  LocalPool,
  // ---- v4.0 Vercel ----
  VercelStatus,
  VercelConnectResult,
  VercelProjectSummary,
  ProjectVercel,
  VercelLinkRequest,
  VercelDeployRequest,
  DeploymentRow,
  VercelEnvVar,
  VercelDomain,
  // ---- v4.1 import ----
  ImportSource,
  ImportScanResult,
  ImportManifest,
  ImportRunRequest,
  ImportJob,
  ImportHistoryEntry,
  ImportDescribeResult,
  // ---- v5.0 ChatGPT sign-in ----
  ClaudeStatus,
  ClaudeSignin,
  ChatGPTStatus,
  ChatGPTSignin,
  FoundKey,
  ModelInfo,
} from './types'

/** Optional bearer token (SPEC-v3 §14) — only needed when the backend is not on loopback. */
export function apiToken(): string {
  try {
    return localStorage.getItem('agentdesk_token') ?? ''
  } catch {
    return ''
  }
}

export function setApiToken(token: string): void {
  try {
    if (token) localStorage.setItem('agentdesk_token', token)
    else localStorage.removeItem('agentdesk_token')
  } catch {
    /* ignore */
  }
}


export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
    this.name = 'ApiError'
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  // FormData must keep the browser-generated multipart boundary.
  const isForm = typeof FormData !== 'undefined' && init?.body instanceof FormData
  const res = await fetch(path, {
    ...init,
    // Bound reads without timing out slow mutations that may still complete.
    signal: init?.signal ?? (!init?.method || init.method === 'GET' ? AbortSignal.timeout(20000) : undefined),
    headers: {
      ...(init?.body && !isForm ? { 'Content-Type': 'application/json' } : {}),
      ...(apiToken() ? { Authorization: `Bearer ${apiToken()}` } : {}),
      ...(init?.headers ?? {}),
    },
  })
  const text = await res.text()
  let body: unknown = null
  if (text) {
    try {
      body = JSON.parse(text)
    } catch {
      body = text
    }
  }
  if (!res.ok) {
    const detail =
      body && typeof body === 'object' && 'detail' in body
        ? String((body as Record<string, unknown>).detail)
        : typeof body === 'string' && body
          ? body
          : res.statusText
    throw new ApiError(res.status, detail || `HTTP ${res.status}`)
  }
  return body as T
}

/**
 * A GET that keeps the response as text — `request` parses JSON, which would
 * mangle a raw `TOOL.md` (SPEC-v3 §22 serves it as `text/markdown`). Failures
 * raise the same `ApiError`, so `optional`/`quiet` still work on it.
 */
async function getText(path: string): Promise<string> {
  const res = await fetch(path, {
    headers: { ...(apiToken() ? { Authorization: `Bearer ${apiToken()}` } : {}) },
  })
  const text = await res.text()
  if (!res.ok) {
    let detail = text
    try {
      const body: unknown = JSON.parse(text)
      if (body && typeof body === 'object' && 'detail' in body) {
        detail = String((body as Record<string, unknown>).detail)
      }
    } catch {
      /* a plain-text error body is the detail */
    }
    throw new ApiError(res.status, detail || res.statusText || `HTTP ${res.status}`)
  }
  return text
}

const get = <T>(p: string) => request<T>(p)
const post = <T>(p: string, body?: unknown) =>
  request<T>(p, { method: 'POST', body: body === undefined ? undefined : JSON.stringify(body) })
const patch = <T>(p: string, body?: unknown) =>
  request<T>(p, { method: 'PATCH', body: body === undefined ? undefined : JSON.stringify(body) })
const put = <T>(p: string, body?: unknown) =>
  request<T>(p, { method: 'PUT', body: body === undefined ? undefined : JSON.stringify(body) })
const del = <T>(p: string) => request<T>(p, { method: 'DELETE' })

export const api = {
  latestUserPrompt: (agentId?: number, projectId?: number) => {
    const query = new URLSearchParams()
    if (agentId != null) query.set('agent_id', String(agentId))
    if (projectId != null) query.set('project_id', String(projectId))
    return get<{ trace?: Trace; message?: Message } | null>(`/api/chat/latest-user-prompt?${query}`)
  },
  emailState: () => get<import('./types').EmailState>('/api/email'),
  setupEmailAgent: (model: string) => post<import('./types').EmailState>('/api/email/agent', { model }),
  unlockEmails: (password: string) => post<import('./types').EmailState>('/api/email/unlock', { password }),
  lockEmails: () => post<import('./types').EmailState>('/api/email/lock'),
  createEmail: (body: { provider: 'proton' | 'gmail'; username: string; shared: boolean; profile?: import('./types').EmailProfile }) => post<{ task_id: number; account_id: string }>('/api/email/accounts', body),
  addEmailLogin: (body: { email: string; password: string; login_url: string; shared: boolean; agent_id?: number }) => post<import('./types').EmailAccount>('/api/email/logins', body),
  continueEmail: (id: string) => post<{ task_id: number }>(`/api/email/accounts/${id}/continue`),
  shareEmail: (id: string, shared: boolean) => put<import('./types').EmailAccount>(`/api/email/accounts/${id}/sharing`, { shared }),
  removeEmail: (id: string) => del<{ removed: string }>(`/api/email/accounts/${id}`),
  // ---- connected social accounts ----
  socialState: () => get<import('./types').SocialState>('/api/social'),
  unlockSocial: (password: string) => post<import('./types').SocialState>('/api/social/unlock', { password }),
  lockSocial: () => post<import('./types').SocialState>('/api/social/lock'),
  connectSocial: (body: import('./types').SocialConnect) => post<import('./types').SocialAccount>('/api/social/accounts', body),
  grantSocial: (id: string, agentId: number, enabled: boolean) =>
    put<import('./types').SocialAccount>(`/api/social/accounts/${id}/agents/${agentId}`, { enabled }),
  removeSocial: (id: string) => del<{ removed: string }>(`/api/social/accounts/${id}`),
  startXSignIn: (body: { client_id: string; client_secret?: string; agent_ids?: number[] }) =>
    post<{ url: string; redirect_uri: string }>('/api/social/oauth/x/start', body),
  effortCapabilities: () => request<{ auto: boolean }>('/api/models/effort-capabilities'),
  walletSecurityCode: (code: string) => request<{ ready: boolean }>('/api/wallet/security-code', { method: 'POST', body: JSON.stringify({ code }) }),
  wallet: () => request<WalletState>('/api/wallet'),
  unlockWallet: (password: string) => request<WalletState>('/api/wallet/unlock', { method: 'POST', body: JSON.stringify({ password }) }),
  lockWallet: () => request<WalletState>('/api/wallet/lock', { method: 'POST' }),
  saveWallet: (fields: { card_number?: string; expiry: string; billing: Record<string, string>; origins: string[] }) => request<WalletState>('/api/wallet', { method: 'PUT', body: JSON.stringify(fields) }),
  attachWallet: (id: number, attached: boolean) => request<WalletState>(`/api/wallet/agents/${id}`, { method: 'PUT', body: JSON.stringify({ attached }) }),
  health: () => get<{ status?: string; ok?: boolean }>('/api/health'),
  state: () => get<AppStateSnapshot>('/api/state'),

  chat: (text: string, channel: 'chat' | 'voice' = 'chat', images?: { media_type: string; data: string }[]) =>
    post<{ reply: string; message_id?: number }>('/api/chat', images?.length ? { text, channel, images } : { text, channel }),
  /** Whether camera frames sent on `channel` reach a model that can see them. */
  chatVision: (channel: 'chat' | 'voice' = 'chat') =>
    get<{ available: boolean; agent: string; model: string; reason: string }>(`/api/chat/vision?channel=${channel}`),
  messages: (params?: { project_id?: number; agent_id?: number; limit?: number }) => {
    const q = new URLSearchParams()
    if (params?.project_id != null) q.set('project_id', String(params.project_id))
    if (params?.agent_id != null) q.set('agent_id', String(params.agent_id))
    q.set('limit', String(params?.limit ?? 200))
    return get<Message[] | { messages: Message[] }>(`/api/messages?${q.toString()}`)
  },

  projectDocument: (id: number) => get<{ content: string; version: string | null; exists: boolean }>(`/api/projects/${id}/document`),
  saveProjectDocument: (id: number, content: string, version: string | null) =>
    request<{ content: string; version: string | null; exists: boolean }>(`/api/projects/${id}/document`, { method: 'PUT', body: JSON.stringify({ content, version }) }),
  projects: () => get<Project[]>('/api/projects'),
  projectStarters: () => get<ProjectStarter[]>('/api/project-starters'),
  createProject: (
    name: string,
    goal: string,
    options?: { repo_url?: string; repo_branch?: string; starter_id?: string; vercel?: boolean },
  ) => post<Project>('/api/projects', { name, goal, ...(options ?? {}) }),
  createGuidedProject: (body: GuidedProjectCreate) => post<Project & { social_note?: string }>('/api/projects', body),
  project: (id: number) => get<Project>(`/api/projects/${id}`),
  patchProject: (id: number, body: Partial<Project>) => patch<Project>(`/api/projects/${id}`, body),
  deleteProject: (id: number, deleteFiles = false) =>
    del<{ deleted: number; files_removed?: boolean }>(`/api/projects/${id}${deleteFiles ? '?delete_files=1' : ''}`),
  currentPlan: (projectId: number) => get<Plan>(`/api/projects/${projectId}/plan`),

  agents: () => get<Agent[]>('/api/agents'),
  agent: (id: number) => get<Agent>(`/api/agents/${id}`),
  patchAgent: (
    id: number,
    // v3.1 (§18): `custom_tools` / `disabled_tools` ride the same PATCH.
    body: Partial<
      Pick<
        Agent,
        | 'model'
        | 'recommended_tier'
        | 'effort'
        | 'name'
        | 'role'
        | 'system_prompt'
        | 'skills'
        | 'custom_tools'
        | 'disabled_tools'
      >
    >,
  ) => patch<Agent>(`/api/agents/${id}`, body),
  deleteAgent: (id: number) => del<unknown>(`/api/agents/${id}`),
  /** Duplicate an agent's configuration (no tasks/transcript) into a project. */
  copyAgent: (id: number, projectId: number, name?: string) =>
    post<Agent>(`/api/agents/${id}/copy`, { project_id: projectId, ...(name ? { name } : {}) }),

  agentTasks: (id: number) => get<Task[]>(`/api/agents/${id}/tasks`),
  createTask: (id: number, title: string, instructions: string) =>
    post<Task>(`/api/agents/${id}/tasks`, { title, instructions }),

  agentTranscript: (id: number, opts?: { limit?: number; before_id?: number; task_id?: number }) => {
    const q = new URLSearchParams()
    if (opts?.limit) q.set('limit', String(opts.limit))
    if (opts?.before_id) q.set('before_id', String(opts.before_id))
    if (opts?.task_id != null) q.set('task_id', String(opts.task_id))
    const qs = q.toString()
    return get<{ agent_id: number; traces: Trace[]; has_more?: boolean }>(`/api/agents/${id}/transcript${qs ? `?${qs}` : ''}`)
  },
  /** Every agent's chat in one project, merged (backend `/projects/{id}/transcript`). */
  projectTranscript: (id: number, opts?: { limit?: number; before_id?: number; kinds?: string[] }) => {
    const q = new URLSearchParams()
    if (opts?.limit) q.set('limit', String(opts.limit))
    if (opts?.before_id) q.set('before_id', String(opts.before_id))
    if (opts?.kinds?.length) q.set('kinds', opts.kinds.join(','))
    const qs = q.toString()
    return get<{ project_id: number; traces: Trace[] }>(`/api/projects/${id}/transcript${qs ? `?${qs}` : ''}`)
  },
  agentChat: (id: number, text: string) => post<AgentChatResult>(`/api/agents/${id}/chat`, { text, enqueue_only: true }),
  agentCron: (id: number) => get<CronJob[]>(`/api/agents/${id}/cron`),
  createCron: (id: number, cron_expr: string, instructions: string) =>
    post<CronJob>(`/api/agents/${id}/cron`, { cron_expr, instructions }),
  patchCron: (cronId: number, enabled: boolean) =>
    patch<CronJob>(`/api/cron/${cronId}`, { enabled }),
  updateCron: (cronId: number, cron_expr: string, instructions: string) =>
    patch<CronJob>(`/api/cron/${cronId}`, { cron_expr, instructions }),
  deleteCron: (cronId: number) => del<unknown>(`/api/cron/${cronId}`),

  models: () => get<ModelsResponse>('/api/models'),
  refreshModels: (provider?: string) =>
    post<ModelsResponse>('/api/models/refresh', provider ? { provider } : {}),
  testModel: (provider: string, model?: string) =>
    post<ModelTestResult>('/api/models/test', model ? { provider, model } : { provider }),
  /** Backend answers `{providers: [...]}`; a bare array is also accepted. */
  providerSetup: async (): Promise<ProviderSetup[]> => {
    const res = await get<ProviderSetup[] | { providers?: ProviderSetup[] }>(
      '/api/providers/setup',
    )
    if (Array.isArray(res)) return res
    return Array.isArray(res?.providers) ? res.providers : []
  },
  openUrl: (url: string) => post<{ ok: boolean; url: string }>('/api/system/open', { url }),
  connectProvider: (id: string, body: { api_key?: string; base_url?: string }) =>
    post<ConnectResult>(`/api/providers/${id}/connect`, body),
  openrouterOauthStart: () => get<{ url: string; state: string }>('/api/providers/openrouter/oauth/start'),
  ollamaPull: (model: string) => post<OllamaPull>('/api/providers/ollama/pull', { model }),
  ollamaPulls: () => get<OllamaPull[]>('/api/providers/ollama/pulls'),

  settings: () => get<Settings>('/api/settings'),
  saveSettings: (s: Settings) => put<Settings>('/api/settings', s),

  // ---- v2: channels & bindings (SPEC-v2 B1/B2) ----
  channels: () => get<ChannelInfo[]>('/api/channels'),
  startChannel: (id: string) => post<unknown>(`/api/channels/${id}/start`),
  stopChannel: (id: string) => post<unknown>(`/api/channels/${id}/stop`),
  testChannel: (id: string) => post<{ ok?: boolean; error?: string }>(`/api/channels/${id}/test`),

  agentBindings: (agentId: number) => get<ChannelBinding[]>(`/api/agents/${agentId}/bindings`),
  createBinding: (agentId: number, channel_id: string, thread_key: string) =>
    post<ChannelBinding>(`/api/agents/${agentId}/bindings`, { channel_id, thread_key }),
  deleteBinding: (bindingId: number) => del<unknown>(`/api/bindings/${bindingId}`),

  // ---- v2: approvals (SPEC-v2 B3) ----
  approvals: (status: string = 'pending') =>
    get<Approval[]>(`/api/approvals?status=${encodeURIComponent(status)}`),
  approve: (id: number, note?: string) =>
    post<Approval>(`/api/approvals/${id}/approve`, note ? { note } : {}),
  deny: (id: number, note?: string) =>
    post<Approval>(`/api/approvals/${id}/deny`, note ? { note } : {}),

  // ---- v2: usage (SPEC-v2 A5) ----
  usageSummary: (window: UsageWindow = '24h') =>
    get<UsageSummary>(`/api/usage/summary?window=${window}`),
  agentUsage: (id: number, window: UsageWindow = '24h') =>
    get<UsageSummary>(`/api/usage/agents/${id}?window=${window}`),
  projectUsage: (id: number, window: UsageWindow = '24h') =>
    get<UsageSummary>(`/api/usage/projects/${id}?window=${window}`),

  // ---- v2: MCP (SPEC-v2 B4) ----
  mcp: () => get<McpServerStatus[]>('/api/mcp'),
  testMcp: (config: McpServerConfig) => post<McpTestResult>('/api/mcp/test', { config }),
  restartMcp: (id: string) => post<McpServerStatus>(`/api/mcp/${id}/restart`),

  // ---- v2.1: skills (SPEC-v2 E4) ----
  skills: () => get<Skill[] | SkillsListResponse>('/api/skills'),
  skill: (slug: string) => get<Skill>(`/api/skills/${encodeURIComponent(slug)}`),
  createSkill: (body: SkillCreate) => post<Skill>('/api/skills', body),
  updateSkill: (slug: string, body: SkillUpdate) =>
    put<Skill>(`/api/skills/${encodeURIComponent(slug)}`, body),
  deleteSkill: (slug: string) => del<unknown>(`/api/skills/${encodeURIComponent(slug)}`),
  /** JSON import: a raw/GitHub URL, or pasted SKILL.md text. */
  importSkill: (body: { url: string } | { text: string }) => post<Skill>('/api/skills/import', body),
  /** Multipart import of a zipped skill folder — field name `file`. */
  importSkillZip: (file: File) => {
    const form = new FormData()
    form.append('file', file, file.name)
    return request<Skill>('/api/skills/import', { method: 'POST', body: form })
  },
  rescanSkills: () => post<SkillScanResult>('/api/skills/rescan'),
  openSkillFolder: (slug: string) =>
    post<{ ok?: boolean; path?: string; error?: string }>(
      `/api/skills/${encodeURIComponent(slug)}/open`,
    ),

  sendSms: (to: string, body: string) =>
    post<unknown>('/api/channels/twilio/send', { to, body }),

  // ---- v3 (SPEC-v3.md): memory ----
  memories: (opts?: { scope?: string; q?: string; limit?: number }) => {
    const q = new URLSearchParams()
    if (opts?.scope) q.set('scope', opts.scope)
    if (opts?.q) q.set('q', opts.q)
    if (opts?.limit) q.set('limit', String(opts.limit))
    const qs = q.toString()
    return get<Memory[]>(`/api/memory${qs ? `?${qs}` : ''}`)
  },
  memoryScopes: () => get<MemoryScopeInfo[]>('/api/memory/scopes'),
  createMemory: (body: MemoryCreate) => post<Memory>('/api/memory', body),
  updateMemory: (id: number, body: MemoryUpdate) => put<Memory>(`/api/memory/${id}`, body),
  deleteMemory: (id: number) => del<unknown>(`/api/memory/${id}`),

  // ---- v3: skill proposals ----
  skillProposals: (status: 'pending' | 'accepted' | 'rejected' | 'all' = 'pending') =>
    get<SkillProposal[]>(`/api/skills/proposals?status=${status}`),
  acceptSkillProposal: (id: number, edits?: { name?: string; description?: string; body?: string }) =>
    post<Skill>(`/api/skills/proposals/${id}/accept`, edits ? { edits } : {}),
  rejectSkillProposal: (id: number) => post<SkillProposal>(`/api/skills/proposals/${id}/reject`),

  // ---- v3: control ----
  pauseAgent: (id: number) => post<Agent>(`/api/agents/${id}/pause`),
  resumeAgent: (id: number) => post<Agent>(`/api/agents/${id}/resume`),
  pauseProject: (id: number) => post<Project>(`/api/projects/${id}/pause`),
  resumeProject: (id: number) => post<Project>(`/api/projects/${id}/resume`),
  taskTranscript: (id: number, beforeId?: number) => get<{ traces: Trace[]; has_more?: boolean }>(`/api/tasks/${id}/transcript?limit=200${beforeId != null ? `&before_id=${beforeId}` : ''}`),
  taskUsage: (id: number) => get<TaskUsage>(`/api/usage/tasks/${id}`),
  task: (id: number) => get<Task>(`/api/tasks/${id}`),
  cancelTask: (id: number) => post<Task>(`/api/tasks/${id}/cancel`),
  retryTask: (id: number) => post<Task>(`/api/tasks/${id}/retry`),

  // ---- v3: budgets ----
  setProjectBudget: (id: number, budget_usd: number | null) =>
    patch<Project>(`/api/projects/${id}`, { budget_usd }),

  // ---- v3: search ----
  search: (q: string, opts?: { limit?: number; types?: SearchResultType[] }) => {
    const p = new URLSearchParams({ q })
    if (opts?.limit) p.set('limit', String(opts.limit))
    if (opts?.types?.length) p.set('types', opts.types.join(','))
    return get<SearchResponse>(`/api/search?${p.toString()}`)
  },

  // ---- v3: sandbox / browser / system ----
  sandboxStatus: () => get<SandboxStatus>('/api/system/sandbox'),
  browserStatus: () => get<BrowserStatus>('/api/browser/status'),
  browserInstall: () => post<BrowserStatus>('/api/browser/install'),
  backupUrl: (includeWorkspaces = false) => `/api/system/backup${includeWorkspaces ? '?workspaces=1' : ''}`,

  // ---- v3: export ----
  exportProjectUrl: (id: number, format: 'md' | 'json' = 'md') => `/api/projects/${id}/export.${format}`,

  // ---- v3: templates & manual agents ----
  templates: () => get<AgentTemplate[]>('/api/templates'),
  saveTemplate: (body: Omit<AgentTemplate, 'builtin'>) => post<AgentTemplate>('/api/templates', body),
  deleteTemplate: (id: string) => del<unknown>(`/api/templates/${id}`),
  createAgent: (projectId: number, body: AgentCreate) => post<Agent>(`/api/projects/${projectId}/agents`, body),

  // ---- v3: digest ----
  digest: () => get<DigestInfo>('/api/digest'),
  runDigest: () => post<DigestInfo>('/api/digest/run'),
  syncDigest: () => post<DigestInfo>('/api/digest/sync'),

  // ---- v3: vision ----
  describeImage: (body: { path?: string; url?: string; question?: string }) =>
    post<VisionResult>('/api/vision/describe', body),

  // ---- v3.1 tools ---- (SPEC-v3 §18–§20)
  /** Full catalogue: built-ins, plug-ins, MCP tools, custom tools, disabled names. */
  tools: () => get<ToolCatalogue>('/api/tools'),
  deleteBuiltinTool: (name: string) => del<unknown>(`/api/tools/builtin/${encodeURIComponent(name)}`),
  restoreBuiltinTool: (name: string) => post<unknown>(`/api/tools/builtin/${encodeURIComponent(name)}/restore`, {}),
  /** What one agent actually gets, plus the catalogue the toggles are drawn from. */
  agentTools: (id: number) => get<AgentToolsResponse>(`/api/agents/${id}/tools`),
  /** A bare array is specified; an object wrapper is tolerated (see `normalizeCustomTools`). */
  customTools: () =>
    get<CustomTool[] | { custom?: CustomTool[]; tools?: CustomTool[]; items?: CustomTool[] }>(
      '/api/tools/custom',
    ),
  createCustomTool: (body: CustomToolCreate) => post<CustomTool>('/api/tools/custom', body),
  updateCustomTool: (slug: string, body: CustomToolUpdate) =>
    put<CustomTool>(`/api/tools/custom/${encodeURIComponent(slug)}`, body),
  deleteCustomTool: (slug: string) => del<unknown>(`/api/tools/custom/${encodeURIComponent(slug)}`),
  /** Runs the tool as the user, with no approval gate (SPEC-v3 §19). */
  testCustomTool: (slug: string, args: Record<string, unknown>) =>
    post<ToolTestResult>(`/api/tools/custom/${encodeURIComponent(slug)}/test`, { arguments: args }),
  rescanTools: () => post<ToolRescanResult>('/api/tools/rescan'),
  /** An example `arguments` object built from the tool's schema. */
  toolExample: (slug: string) =>
    get<{ arguments?: Record<string, unknown> } & Record<string, unknown>>(
      `/api/tools/custom/${encodeURIComponent(slug)}/example`,
    ),
  /**
   * The `operate_agentdesk` action catalogue. SPEC-v3 §21 names a POST; a backend
   * that exposes it as a GET is accepted too rather than showing nothing.
   */
  operateHelp: async (): Promise<OperateHelp> => {
    try {
      return await post<OperateHelp>('/api/tools/operate/help')
    } catch (e) {
      if (e instanceof ApiError && (e.status === 404 || e.status === 405)) {
        return await get<OperateHelp>('/api/tools/operate/help')
      }
      throw e
    }
  },
  /**
   * Optional: reveals `<data_dir>/tools` in the file manager. `/api/system/open`
   * only accepts http(s), so this is the only way to open the folder — callers
   * try it quietly and fall back to showing the path.
   */
  openToolsFolder: () => post<{ ok?: boolean; path?: string; error?: string }>('/api/tools/open'),

  // ---- v3.2 tool files ---- (SPEC-v3 §22: one TOOL.md per tool, icons)
  /** The doc for any tool — built-in, plug-in, MCP or custom. 404 → no doc yet. */
  toolDoc: (name: string) => get<ToolDoc>(`/api/tools/${encodeURIComponent(name)}/doc`),
  /** Raw `TOOL.md` of a custom tool, as text. */
  toolMarkdown: (slug: string) =>
    getText(`/api/tools/custom/${encodeURIComponent(slug)}/markdown`),
  /** Saves a hand-edited `TOOL.md`; the backend parses, validates and reloads it. */
  saveToolMarkdown: (slug: string, text: string) =>
    put<CustomTool>(`/api/tools/custom/${encodeURIComponent(slug)}/markdown`, { text }),
  /** png/svg/jpg/webp ≤ 1 MB, multipart field `file`. */
  uploadToolIcon: (slug: string, file: File) => {
    const form = new FormData()
    form.append('file', file)
    return request<CustomTool>(`/api/tools/custom/${encodeURIComponent(slug)}/icon`, {
      method: 'POST',
      body: form,
    })
  },
  /**
   * Where an uploaded icon is served from. `<img>` cannot carry the bearer
   * header, so the token rides as `?token=` (the same escape hatch the
   * websocket uses, accepted by the auth middleware).
   */
  toolIconUrl: (slug: string) => {
    const path = `/api/tools/custom/${encodeURIComponent(slug)}/icon`
    const token = apiToken()
    return token ? `${path}?token=${encodeURIComponent(token)}` : path
  },

  // ---- v3.3: provider accounts (SPEC-v3 §24) ----
  providerAccounts: (provider: string) => get<ProviderAccount[]>(`/api/providers/${provider}/accounts`),
  addProviderAccount: (provider: string, body: ProviderAccountCreate) =>
    post<ProviderAccountResult>(`/api/providers/${provider}/accounts`, body),
  updateProviderAccount: (provider: string, accountId: string, body: ProviderAccountUpdate) =>
    put<ProviderAccount>(`/api/providers/${provider}/accounts/${accountId}`, body),
  deleteProviderAccount: (provider: string, accountId: string) =>
    del<{ ok: boolean; rewritten?: number }>(`/api/providers/${provider}/accounts/${accountId}`),
  testProviderAccount: (provider: string, accountId: string) =>
    post<{ ok: boolean; latency_ms?: number | null; error?: string | null }>(`/api/providers/${provider}/accounts/${accountId}/test`),
  setProviderStrategy: (provider: string, strategy: ProviderStrategy) =>
    put<{ provider: string; strategy: ProviderStrategy }>(`/api/providers/${provider}/strategy`, { strategy }),
  connectProviderAccount: (provider: string, account: string, body: { api_key?: string; base_url?: string }) =>
    post<ConnectResult>(`/api/providers/${provider}/connect`, { ...body, account }),
  openrouterOauthStartFor: (account: string) =>
    get<{ url: string; state: string }>(`/api/providers/openrouter/oauth/start?account=${encodeURIComponent(account)}`),

  // ---- v3.3: GitHub (SPEC-v3 §25) ----
  githubStatus: () => get<GithubStatus>('/api/github/status'),
  githubConnect: (token: string) => post<GithubConnectResult>('/api/github/connect', { token }),
  githubDisconnect: () => del<{ ok: boolean }>('/api/github/token'),
  githubRepos: (q?: string) => get<GithubRepoSummary[]>(`/api/github/repos${q ? `?q=${encodeURIComponent(q)}` : ''}`),
  projectRepo: (projectId: number) => get<ProjectRepo>(`/api/projects/${projectId}/repo`),
  linkRepo: (projectId: number, body: { repo_url: string; branch?: string; clone?: boolean }) =>
    post<ProjectRepo>(`/api/projects/${projectId}/repo`, body),
  unlinkRepo: (projectId: number, deleteFiles = false) =>
    del<{ ok: boolean }>(`/api/projects/${projectId}/repo${deleteFiles ? '?delete_files=1' : ''}`),
  syncRepo: (projectId: number) => post<ProjectRepo>(`/api/projects/${projectId}/repo/sync`),
  repoLog: (projectId: number, n = 20) => get<RepoCommit[]>(`/api/projects/${projectId}/repo/log?n=${n}`),
  repoPrs: (projectId: number) => get<RepoPullRequest[]>(`/api/projects/${projectId}/repo/prs`),
  repoIssues: (projectId: number) => get<RepoIssue[]>(`/api/projects/${projectId}/repo/issues`),
  createRepo: (projectId: number, body: { name: string; private?: boolean; description?: string }) =>
    post<ProjectRepo>(`/api/projects/${projectId}/repo/create`, body),


  // ---- v3.6: workflows (SPEC-v3 §27) ----
  workflows: (projectId: number) => get<Workflow[]>(`/api/projects/${projectId}/workflows`),
  createWorkflow: (projectId: number, body: WorkflowCreate) => post<Workflow>(`/api/projects/${projectId}/workflows`, body),
  workflowTemplates: () => get<WorkflowTemplate[]>('/api/workflows/templates'),
  workflow: (id: number) => get<Workflow>(`/api/workflows/${id}`),
  updateWorkflow: (id: number, body: WorkflowUpdate) => put<Workflow>(`/api/workflows/${id}`, body),
  deleteWorkflow: (id: number) => del<{ ok: boolean }>(`/api/workflows/${id}`),
  validateWorkflow: (id: number, graph: WorkflowGraph) => post<{ ok: boolean; errors: string[] }>(`/api/workflows/${id}/validate`, { graph }),
  runWorkflow: (id: number) => post<WorkflowRun>(`/api/workflows/${id}/run`),
  pauseWorkflow: (id: number) => post<Workflow>(`/api/workflows/${id}/pause`),
  resumeWorkflow: (id: number) => post<Workflow>(`/api/workflows/${id}/resume`),
  workflowRuns: (id: number, limit = 20) => get<WorkflowRun[]>(`/api/workflows/${id}/runs?limit=${limit}`),
  workflowRun: (runId: number) => get<WorkflowRun>(`/api/workflow-runs/${runId}`),
  cancelWorkflowRun: (runId: number) => post<WorkflowRun>(`/api/workflow-runs/${runId}/cancel`),
  approveWorkflowSchedule: (id: number) => post<Workflow>(`/api/workflows/${id}/schedule/approve`),
  rejectWorkflowSchedule: (id: number) => post<Workflow>(`/api/workflows/${id}/schedule/reject`),


  // ---- v3.7: leads (SPEC-v3 §28) ----
  addProjectLead: (projectId: number) => post<Agent>(`/api/projects/${projectId}/lead`),
  setProjectLead: (projectId: number, agentId: number) =>
    request<Agent>(`/api/projects/${projectId}/lead/${agentId}`, { method: 'PUT' }),
  setProjectGeneral: (projectId: number, is_general: boolean) =>
    patch<Project>(`/api/projects/${projectId}`, { is_general }),

  // ---- v3.7: checkpoints & rollback (SPEC-v3 §29) ----
  checkpoints: (projectId: number, limit = 100) => get<Checkpoint[]>(`/api/projects/${projectId}/checkpoints?limit=${limit}`),
  createCheckpoint: (projectId: number, label: string) => post<Checkpoint>(`/api/projects/${projectId}/checkpoints`, { label }),
  checkpointDiff: (checkpointId: number, patchText = false) => get<CheckpointDiff>(`/api/checkpoints/${checkpointId}/diff${patchText ? '?patch=1' : ''}`),
  rollback: (checkpointId: number, cancelRunning = false) =>
    post<RollbackResult>(`/api/checkpoints/${checkpointId}/rollback`, { cancel_running: cancelRunning }),
  taskCheckpoints: (taskId: number) => get<TaskCheckpoints>(`/api/tasks/${taskId}/checkpoints`),
  messageRollbackPoints: (messageId: number) => get<RollbackPoint[]>(`/api/messages/${messageId}/rollback-points`),

  // ---- v3.8: built-in local models (SPEC-v3 §30) ----
  localStatus: () => get<LocalStatus>('/api/local'),
  localHardware: () => get<LocalHardware>('/api/local/hardware'),
  localEngine: () => get<EngineStatus>('/api/local/engine'),
  installLocalEngine: (body: { url?: string; version?: string } = {}) => post<EngineStatus>('/api/local/engine/install', body),
  removeLocalEngine: () => del<EngineStatus>('/api/local/engine'),
  localCatalog: () => get<LocalCatalogEntry[]>('/api/local/catalog'),
  localModels: () => get<LocalModel[]>('/api/local/models'),
  downloadLocalModel: (body: LocalDownloadRequest) => post<LocalDownload>('/api/local/models/download', body),
  importLocalModel: (path: string, mode: 'link' | 'copy' | 'move' = 'link') =>
    post<LocalModel>('/api/local/models/import', { path, mode }),
  deleteLocalModel: (id: string, force = false) =>
    del<{ ok: boolean }>(`/api/local/models/${encodeURIComponent(id)}${force ? '?force=1' : ''}`),
  localDownloads: () => get<LocalDownload[]>('/api/local/downloads'),
  cancelLocalDownload: (id: string) => del<LocalDownload>(`/api/local/downloads/${encodeURIComponent(id)}`),
  // v3.9 (§31): one instance per model — `pin` keeps it loaded; stop with no model stops all.
  startLocalServer: (model: string, pin?: boolean) =>
    post<LocalServer>('/api/local/server/start', pin === undefined ? { model } : { model, pin }),
  stopLocalServer: (model?: string) =>
    post<{ ok: boolean; stopped: string[] }>('/api/local/server/stop', model ? { model } : {}),
  pinLocalModel: (id: string, pinned: boolean) =>
    post<LocalServer>(`/api/local/models/${encodeURIComponent(id)}/pin`, { pinned }),
  localServers: () => get<LocalServer[]>('/api/local/servers'),
  localPool: () => get<LocalPool>('/api/local/pool'),
  localServerLog: (n = 100, model?: string) =>
    get<{ lines: string[] }>(`/api/local/server/log?n=${n}${model ? `&model=${encodeURIComponent(model)}` : ''}`),
  testLocalModel: (model?: string) => post<LocalTestResult>('/api/local/test', model ? { model } : {}),

  // ---- v4.0: Vercel (SPEC-v3 §32) ----
  cloudflareStatus: () => get<CloudflareStatus>('/api/cloudflare/status'),
  cloudflareConnect: (token: string, account_id: string) => post<CloudflareStatus>('/api/cloudflare/connect', { token, account_id }),
  cloudflareDisconnect: () => del<CloudflareStatus>('/api/cloudflare/token'),
  cloudflareProjects: () => get<Array<{ name: string; subdomain: string }>>('/api/cloudflare/projects'),
  projectCloudflare: (id: number) => get<ProjectCloudflare>(`/api/projects/${id}/cloudflare`),
  linkCloudflare: (id: number, body: { name?: string; create?: boolean; deploy_root?: string }) => post<ProjectCloudflare>(`/api/projects/${id}/cloudflare/link`, body),
  unlinkCloudflare: (id: number) => del<ProjectCloudflare>(`/api/projects/${id}/cloudflare`),
  deployCloudflare: (id: number, body: { production?: boolean; directory?: string }) => post<CloudflareDeployment>(`/api/projects/${id}/cloudflare/deploy`, body),
  addCloudflareDomain: (id: number, name: string) => post<ProjectCloudflare>(`/api/projects/${id}/cloudflare/domains`, { name }),
  vercelStatus: () => get<VercelStatus>('/api/vercel/status'),
  vercelConnect: (token: string) => post<VercelConnectResult>('/api/vercel/connect', { token }),
  vercelTeam: (team_id: string, team_slug = '') => post<VercelStatus>('/api/vercel/team', { team_id, team_slug }),
  vercelDisconnect: () => del<{ configured: boolean }>('/api/vercel/token'),
  vercelProjects: (q = '') => get<VercelProjectSummary[]>(`/api/vercel/projects${q ? `?q=${encodeURIComponent(q)}` : ''}`),
  projectVercel: (projectId: number) => get<ProjectVercel>(`/api/projects/${projectId}/vercel`),
  linkVercel: (projectId: number, body: VercelLinkRequest = {}) => post<ProjectVercel>(`/api/projects/${projectId}/vercel/link`, body),
  unlinkVercel: (projectId: number) => del<ProjectVercel>(`/api/projects/${projectId}/vercel`),
  deployProject: (projectId: number, body: VercelDeployRequest = {}) => post<DeploymentRow>(`/api/projects/${projectId}/vercel/deploy`, body),
  projectDeployments: (projectId: number, limit = 20) => get<DeploymentRow[]>(`/api/projects/${projectId}/vercel/deployments?limit=${limit}`),
  deployment: (id: number) => get<DeploymentRow>(`/api/deployments/${id}`),
  cancelDeployment: (id: number) => post<DeploymentRow>(`/api/deployments/${id}/cancel`),
  promoteDeployment: (id: number) => post<DeploymentRow>(`/api/deployments/${id}/promote`),
  rollbackDeployment: (id: number) => post<DeploymentRow>(`/api/deployments/${id}/rollback`),
  vercelEnv: (projectId: number) => get<VercelEnvVar[]>(`/api/projects/${projectId}/vercel/env`),
  setVercelEnv: (projectId: number, key: string, value: string, targets?: string[]) =>
    post<VercelEnvVar[]>(`/api/projects/${projectId}/vercel/env`, targets ? { key, value, targets } : { key, value }),
  removeVercelEnv: (projectId: number, envId: string) =>
    del<VercelEnvVar[]>(`/api/projects/${projectId}/vercel/env/${encodeURIComponent(envId)}`),
  vercelDomains: (projectId: number) => get<VercelDomain[]>(`/api/projects/${projectId}/vercel/domains`),
  addVercelDomain: (projectId: number, name: string) => post<VercelDomain[]>(`/api/projects/${projectId}/vercel/domains`, { name }),

  // ---- v4.1: import from other agent tools (SPEC-v3 §33) ----
  importSources: () => get<ImportSource[]>('/api/import/sources'),
  importScan: (source: string, path?: string) => post<ImportScanResult>('/api/import/scan', path ? { source, path } : { source }),
  importPreview: (source: string, candidate_id: string, path?: string) =>
    post<ImportManifest>('/api/import/preview', path ? { source, candidate_id, path } : { source, candidate_id }),
  importRun: (body: ImportRunRequest) => post<{ job_id: string }>('/api/import/run', body),
  importJob: (jobId: string) => get<ImportJob>(`/api/import/jobs/${encodeURIComponent(jobId)}`),
  importDescribe: (text: string, name?: string) => post<ImportDescribeResult>('/api/import/describe', name ? { text, name } : { text }),
  importHistory: () => get<ImportHistoryEntry[]>('/api/import/history'),
  forgetImport: (projectId: number) => del<{ ok: boolean }>(`/api/import/history/${projectId}`),

  // ---- v5.0: Sign in with ChatGPT via the Codex app-server (SPEC-v3 §34) ----
  // ---- v5.1: Claude subscription via the Claude Code CLI ----
  claudeStatus: () => get<ClaudeStatus>('/api/claude/status'),
  claudeRecheck: () => post<ClaudeStatus>('/api/claude/recheck', {}),
  claudeInstall: () => post<{ ok: boolean; started: boolean }>('/api/claude/install', {}),
  claudeTest: () => post<Record<string, unknown>>('/api/claude/test', {}),
  claudeSignin: () => post<ClaudeSignin>('/api/claude/signin', {}),
  claudeCancelSignin: () => post<{ ok: boolean }>('/api/claude/signin/cancel', {}),
  claudeSigninCode: (code: string) => post<ClaudeStatus>('/api/claude/signin/code', { code }),
  claudeSignout: () => post<ClaudeStatus>('/api/claude/signout', {}),
  chatgptStatus: () => get<ChatGPTStatus>('/api/chatgpt/status'),
  chatgptSignin: (device = false) => post<ChatGPTSignin>('/api/chatgpt/signin', device ? { device: true } : {}),
  chatgptCancelSignin: (login_id: string) => post<{ ok: boolean }>('/api/chatgpt/signin/cancel', { login_id }),
  chatgptSignout: () => post<ChatGPTStatus>('/api/chatgpt/signout'),
  chatgptInstall: () => post<{ ok: boolean; started: boolean }>('/api/chatgpt/install'),
  chatgptModels: () => get<ModelInfo[]>('/api/chatgpt/models'),
  chatgptRestart: () => post<ChatGPTStatus>('/api/chatgpt/restart'),
  // §34.5: keys already on this Mac, masked — `use` stores one through the normal connect path.
  foundKeys: (provider: string) => get<FoundKey[]>(`/api/providers/${encodeURIComponent(provider)}/found-keys`),
  useFoundKey: (provider: string, source: string) =>
    post<ConnectResult>(`/api/providers/${encodeURIComponent(provider)}/use-found-key`, { source }),

}

/**
 * Wraps any api call so a missing endpoint (older backend) yields `null`
 * instead of throwing — SPEC-v2 C requires the UI to degrade gracefully.
 */
export async function optional<T>(p: Promise<T>): Promise<T | null> {
  try {
    return await p
  } catch (e) {
    if (e instanceof ApiError && (e.status === 404 || e.status === 405 || e.status === 501)) {
      return null
    }
    throw e
  }
}

/** Like `optional`, but swallows every failure (offline backend included). */
export async function quiet<T>(p: Promise<T>): Promise<T | null> {
  try {
    return await p
  } catch {
    return null
  }
}

export function errMsg(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

// ---------------------------------------------------------------------------
// WebSocket client with reconnect + exponential backoff
// ---------------------------------------------------------------------------

export type WsStatus = 'connecting' | 'open' | 'closed'

export interface WsClientOptions {
  onEvent: (ev: WsEvent) => void
  onStatus?: (status: WsStatus) => void
  path?: string
}

export class WsClient {
  private ws: WebSocket | null = null
  private attempt = 0
  private timer: number | null = null
  private stopped = false
  private readonly opts: WsClientOptions

  constructor(opts: WsClientOptions) {
    this.opts = opts
  }

  private url(): string {
    const path = this.opts.path ?? '/ws'
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    const token = apiToken()
    return `${proto}//${window.location.host}${path}${token ? `?token=${encodeURIComponent(token)}` : ''}`
  }

  connect(): void {
    if (this.stopped) return
    this.opts.onStatus?.('connecting')
    let ws: WebSocket
    try {
      ws = new WebSocket(this.url())
    } catch {
      this.scheduleReconnect()
      return
    }
    this.ws = ws

    ws.onopen = () => {
      this.attempt = 0
      this.opts.onStatus?.('open')
    }
    ws.onmessage = (ev) => {
      let parsed: unknown
      try {
        parsed = JSON.parse(String(ev.data))
      } catch {
        return
      }
      if (parsed && typeof parsed === 'object' && 'type' in parsed) {
        this.opts.onEvent(parsed as WsEvent)
      }
    }
    ws.onerror = () => {
      /* handled by onclose */
    }
    ws.onclose = () => {
      this.ws = null
      this.opts.onStatus?.('closed')
      this.scheduleReconnect()
    }
  }

  private scheduleReconnect(): void {
    if (this.stopped) return
    if (this.timer != null) return
    const delay = Math.min(30000, 500 * Math.pow(2, this.attempt)) + Math.random() * 250
    this.attempt = Math.min(this.attempt + 1, 6)
    this.timer = window.setTimeout(() => {
      this.timer = null
      this.connect()
    }, delay)
  }

  send(data: unknown): void {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(data))
    }
  }

  reconnect(): void {
    this.close()
    this.stopped = false
    this.attempt = 0
    this.connect()
  }

  close(): void {
    this.stopped = true
    if (this.timer != null) {
      window.clearTimeout(this.timer)
      this.timer = null
    }
    if (this.ws) {
      this.ws.onopen = null
      this.ws.onmessage = null
      this.ws.onerror = null
      this.ws.onclose = null
      this.ws.close()
      this.ws = null
    }
  }
}
