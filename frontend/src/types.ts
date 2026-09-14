// Shapes mirror SPEC.md sections 2, 3, 9 and SPEC-v2.md sections A, B.
// Everything the backend may omit is optional so the UI degrades gracefully
// instead of crashing when it talks to an older backend.

/**
 * A string union that stays open: the known values are documented (and offered
 * by autocomplete) but an unexpected value from the backend still type-checks
 * instead of forcing a cast at every use site.
 */
export type Known<T extends string> = T | (string & {})

export type AgentStatus = 'green' | 'yellow' | 'red'
export type AgentKind = 'worker' | 'lead' | 'administrator' | 'concierge'
export type Tier = 'frontier' | 'standard' | 'fast' | 'local'
export const TIERS: Tier[] = ['frontier', 'standard', 'fast', 'local']
export type ProjectStatus = 'planning' | 'active' | 'paused' | 'done'
export type TaskStatus = 'queued' | 'running' | 'blocked' | 'done' | 'failed' | 'cancelled'
/** v1 channels plus every v2 channel id (SPEC-v2 B1). */
export type Channel =
  | 'chat'
  | 'voice'
  | 'sms'
  | 'internal'
  | 'telegram'
  | 'discord'
  | 'slack'
  | 'whatsapp'
  | 'email'
  | 'imessage'
  | 'twilio_sms'
export type Role = 'user' | 'assistant' | 'system' | 'tool'
export type ModelMode = 'auto' | 'default' | 'explicit'

export interface CronJob {
  /** v3.6: false until the user approves an Administrator-scheduled job */
  approved?: boolean
  id: number
  agent_id: number
  cron_expr: string
  human_freq?: string | null
  instructions?: string | null
  enabled: boolean
  last_run_at?: string | null
  next_run_at?: string | null
}

// ---- usage (SPEC-v2 A5) ----------------------------------------------------

export interface UsageTotals {
  input?: number | null
  output?: number | null
  input_tokens?: number | null
  output_tokens?: number | null
  cached_tokens?: number | null
  cost_usd?: number | null
  calls?: number | null
}

export interface UsageRow extends UsageTotals {
  agent_id?: number | null
  project_id?: number | null
  name?: string | null
  provider?: string | null
  model?: string | null
}

/** One plan window (ChatGPT has a 5-hour and a weekly one). */
export interface SubscriptionWindow {
  used_percent: number
  window_minutes?: number | null
  resets_at?: string | null
}

export interface SubscriptionLimits {
  plan?: string | null
  primary?: SubscriptionWindow | null
  secondary?: SubscriptionWindow | null
  checked_at?: string | null
}

/** Usage on a provider billed by subscription, not by the token (cost is always $0). */
export interface SubscriptionUsage {
  provider: string
  label?: string
  plan?: string | null
  email?: string | null
  input: number
  output: number
  calls: number
  limits?: SubscriptionLimits | null
}

export interface UsageSummary {
  /** Subscription providers used in the window, with their live plan windows. */
  subscriptions?: SubscriptionUsage[]
  by_account?: UsageByAccount[]
  window?: string
  total?: UsageTotals | null
  by_project?: UsageRow[]
  by_agent?: UsageRow[]
  by_model?: UsageRow[]
}

/** Whole-run totals are independent of the returned usage-row limit. */
export interface TaskUsage {
  task_id: number
  rows: UsageRow[]
  totals: UsageTotals
}

export type UsageWindow = '24h' | '7d' | '30d' | 'all'
export const USAGE_WINDOWS: UsageWindow[] = ['24h', '7d', '30d', 'all']

// ---- skills (SPEC-v2 E) ----------------------------------------------------

export type SkillScope = 'all' | 'assigned'
export type SkillSource = 'local' | 'import' | 'folder'

export interface Skill {
  use_count?: number | null
  last_used_at?: string | null
  id: number | string
  slug: string
  name: string
  description: string
  tags: string[]
  version?: string | null
  source: Known<SkillSource>
  source_url?: string | null
  path: string
  enabled: boolean
  scope: SkillScope
  updated_at?: string | null
  /** Names of the agents this skill is attached to. */
  used_by: string[]
  /** Only returned by GET /api/skills/{slug}. */
  body?: string | null
  files?: string[]
}

/**
 * The list endpoint is specified as a bare array; an object wrapper carrying
 * `skills_root` is also accepted so the header can show the folder path
 * without guessing it from the first row.
 */
export interface SkillsListResponse {
  skills?: Skill[]
  items?: Skill[]
  skills_root?: string | null
  root?: string | null
}

export interface SkillCreate {
  name: string
  description: string
  body: string
  tags?: string[]
  scope?: SkillScope
  enabled?: boolean
}

export interface SkillUpdate {
  name?: string
  description?: string
  body?: string
  tags?: string[]
  enabled?: boolean
  scope?: SkillScope
}

export interface SkillScanResult {
  added?: number | string[] | null
  updated?: number | string[] | null
  removed?: number | string[] | null
  [k: string]: unknown
}

/** One entry of `Agent.effective_skills` (attached ∪ enabled scope-"all"). */
export interface EffectiveSkill {
  slug: string
  name?: string | null
  description?: string | null
  scope?: SkillScope | null
}

// ---- channel bindings (SPEC-v2 B2) -----------------------------------------

export interface ChannelBinding {
  id: number
  channel_id: string
  thread_key: string
  agent_id?: number | null
  created_at?: string | null
}

// ---- agents / projects -----------------------------------------------------

export interface Agent {
  parent_agent_id?: number | null
  id: number
  /** v5.1: reasoning effort — '' (model default) | low | medium | high | xhigh | max. */
  effort?: string | null
  /** v3: paused agents keep their queue but do not start work. */
  paused?: boolean
  project_id?: number | null
  kind: AgentKind
  name: string
  role?: string | null
  system_prompt?: string | null
  model: string
  recommended_tier?: Tier | null
  rationale?: string | null
  status: AgentStatus
  status_detail?: string | null
  /** Optional persistent failure; absent on older servers. */
  last_error?: { message: string; task_id?: number | null; at?: string | null } | null
  waiting_on_agent_id?: number | null
  created_at?: string | null
  cron?: CronJob[]
  cron_badge?: string | null
  waiting_on_agent_name?: string | null
  current_task?: Task | null
  resolved_model?: string | null
  /** v2: "auto" | "default" | "explicit" (derived from `model` when absent). */
  model_mode?: ModelMode | null
  usage_24h?: UsageTotals | null
  bindings?: ChannelBinding[]
  /** v2.1: slugs explicitly attached to this agent (SPEC-v2 E1). */
  skills?: string[]
  /** Attached skills ∪ every enabled skill with scope "all". */
  effective_skills?: EffectiveSkill[]
  /** v3.1 (§18): built-in/plug-in tool names this agent must not get. */
  disabled_tools?: string[]
  /** v3.1 (§18): custom tool slugs attached to this agent. */
  custom_tools?: string[]
  /** v3.1 (§18): what `tools_for` would actually hand this agent. */
  effective_tools?: EffectiveTool[]
}

export interface PlannedAgent {
  name: string
  role?: string
  responsibilities?: string | string[]
  recommended_tier?: Tier
  rationale?: string
  tools?: string[]
  /** v2.1: slugs the plan assigns to this agent (SPEC-v2 E3). */
  skills?: string[]
}

export interface PlanJson {
  summary?: string
  phases?: unknown[]
  agents?: PlannedAgent[]
  risks?: unknown
  [k: string]: unknown
}

export interface Plan {
  id: number
  project_id: number
  version: number
  markdown?: string | null
  json?: PlanJson | null
  created_at?: string | null
}

export interface Task {
  id: number
  project_id?: number | null
  agent_id?: number | null
  title: string
  instructions?: string | null
  status: TaskStatus
  result?: string | null
  created_at?: string | null
  finished_at?: string | null
}

export interface TasksSummary {
  queued?: number
  running?: number
  blocked?: number
  done?: number
  failed?: number
  total?: number
  [k: string]: number | undefined
}

export interface Project {
  id: number
  name: string
  /** v4.0 Vercel (SPEC-v3 §32): the linked Vercel project, its production URL and the latest deployment state. */
  cloudflare_project_name?: string
  cloudflare_account_id?: string
  cloudflare_deploy_root?: string
  cloudflare_url?: string
  cloudflare_note?: string
  vercel_project_id?: string | null
  vercel_project_name?: string | null
  vercel_url?: string | null
  vercel_state?: string | null // DeploymentState
  /** v3.7 leads */
  is_general?: boolean
  lead_agent_id?: number | null
  /** v3.6 workflows */
  workflows?: WorkflowSummary[]
  /** v3.3 GitHub */
  repo_url?: string | null
  repo_branch?: string | null
  repo_status?: RepoStatus | null
  /** v3 budgets */
  budget_usd?: number | null
  spend_month_usd?: number | null
  paused_agent_ids?: number[]
  goal?: string | null
  status: ProjectStatus
  created_at?: string | null
  workspace_path?: string | null
  agents?: Agent[]
  current_plan?: Plan | null
  tasks_summary?: TasksSummary | null
  tasks?: Task[]
  usage_24h?: UsageTotals | null
}

/** One role previewed by the guided New Project page. */
export interface ProjectStarterAgent {
  key: string
  name: string
  template: string
  role: string
  responsibilities: string[]
  first_task: string
  disabled_tools?: string[]
  custom_tools?: string[]
  skills: string[]
  tools: string[]
}

/** Server-owned starter: the UI previews exactly the roster the backend creates. */
export interface ProjectStarter {
  id: string
  title: string
  icon: string
  description: string
  goal_placeholder: string
  integrations: Array<'github' | 'vercel' | 'cloudflare' | 'social'>
  deliverables: string[]
  lead: ProjectStarterAgent
  agents: ProjectStarterAgent[]
  agent_options?: ProjectStarterAgent[]
  risks: string[]
}

export interface GuidedProjectCreate {
  reference_urls?: string[]
  name: string
  goal: string
  starter_id: string
  custom_agents?: Array<{ key: string; name: string; template: string; skills?: string[]; disabled_tools?: string[]; custom_tools?: string[] }>
  social_accounts?: Array<{ account_id: string; agent_keys: string[] }>
  repo_url?: string
  repo_branch?: string
  cloudflare?: boolean
  vercel?: boolean
}

// ---- approvals (SPEC-v2 B3) ------------------------------------------------

export type ApprovalStatus = 'pending' | 'approved' | 'denied' | 'expired'
export type ApprovalMode = 'off' | 'risky' | 'all'

export interface Approval {
  id: number
  agent_id?: number | null
  agent_name?: string | null
  project_id?: number | null
  task_id?: number | null
  tool: string
  /** Backends may send a parsed object or the raw JSON string. */
  arguments?: Record<string, unknown> | null
  arguments_json?: string | null
  reason?: string | null
  status?: ApprovalStatus | null
  created_at?: string | null
  decided_at?: string | null
  decided_via?: string | null
}

/** The `settings` block of the state snapshot (store.build_state). */
export interface StateSettings {
  default_model?: string | null
  tier_models?: Record<string, string> | null
  model_favorites?: string[] | null
  approval_mode?: ApprovalMode | null
  preferred_channel?: string | null
  /** Absolute path of the skills folder currently in use. */
  skills_root?: string | null
}

export interface AppStateSnapshot {
  concierge?: Agent | null
  administrator?: Agent | null
  projects: Project[]
  cron: CronJob[]
  /** Flat list the backend also sends; the UI reads the nested copies. */
  agents?: Agent[]
  settings?: StateSettings | null
  skills?: Skill[]
  pending_approvals?: Approval[]
  usage_24h?: UsageTotals | null
  /** v3 */
  budget?: { monthly_budget_usd: number; spend_month_usd: number } | null
  pending_proposals?: number
}

export type TraceKind = 'task_start' | 'user' | 'assistant' | 'tool_call' | 'tool_result' | 'final' | 'error' | 'compaction'

export interface EmailAccount {
  id: string
  provider: 'proton' | 'gmail' | 'custom'
  provider_label?: string
  login_url?: string
  imported?: boolean
  username: string
  status: 'draft' | 'blocked' | 'needs_user' | 'ready'
  shared: boolean
  /** Specific agents allowed to use this login even when it is not shared globally. */
  agent_ids?: number[]
  created_at: string
  task_id: number | null
  task_status?: string | null
  /** Why an unfinished signup stopped (checkpoint or provider refusal); empty once ready. */
  blocker?: string
  has_profile?: boolean
}
export interface EmailState {
  exists: boolean
  locked: boolean
  /** Verified accounts only: a signup becomes one after the agent confirms it in the inbox. */
  accounts: EmailAccount[]
  /** Unfinished attempts (draft, needs_user, blocked); never usable as accounts. */
  signups: EmailAccount[]
  agent: Agent | null
  busy: boolean
}
/** Details a provider insists on (Google: first name, birthday, gender). Supplied by the user. */
export interface EmailProfile {
  first_name?: string
  last_name?: string
  birthday?: string
  gender?: string
}

/** Connected social accounts (Settings → Connected Accounts); credentials never leave the backend. */
export type SocialProviderId = 'x' | 'bluesky' | 'mastodon' | 'linkedin' | 'youtube'
export type SocialAuth = 'token' | 'app_password' | 'oauth1' | 'oauth2'
export interface SocialAccount {
  id: string
  provider: SocialProviderId
  handle: string
  display_name: string
  instance: string
  auth: SocialAuth
  agent_ids: number[]
  created_at: string
}
export interface SocialProvider {
  id: SocialProviderId
  label: string
  instance: string
  fixed_instance: boolean
  auths: SocialAuth[]
  actions: string[]
  limitations: string
}
export interface SocialState {
  exists: boolean
  locked: boolean
  accounts: SocialAccount[]
  providers: SocialProvider[]
  oauth_pending: boolean
}
export interface SocialConnect {
  provider: SocialProviderId
  auth: SocialAuth
  instance?: string
  credentials: Record<string, string>
  agent_ids?: number[]
}

export interface Trace {
  id: number
  agent_id: number
  task_id?: number | null
  project_id?: number | null
  kind: Known<TraceKind>
  content: string
  meta?: {
    route?: { origin: string; sender_agent_id?: number | null; sender_name?: string; recipient_agent_id?: number; recipient_name?: string }
    tool?: string
    arguments?: Record<string, unknown>
    call_id?: string
    model?: string
    task?: { id: number; title?: string; status?: string }
  }
  created_at?: string | null
}

export interface AgentChatResult {
  task?: Task
  reply: string | null
  task_id?: number
  queued?: boolean
  detail?: string
}

export interface Message {
  id: number
  project_id?: number | null
  from_agent_id?: number | null
  to_agent_id?: number | null
  channel: Known<Channel>
  role: Role
  content: string
  created_at?: string | null
}

// ---- /api/models (SPEC-v2 A3) ---------------------------------------------

export interface ModelInfo {
  id: string
  label?: string | null
  provider?: string | null
  context_length?: number | null
  input_price_per_m?: number | null
  output_price_per_m?: number | null
  tags?: string[]
}

export type ProviderKind = 'cloud' | 'local' | 'custom'
export type ProviderNeeds = 'api_key' | 'base_url' | null

/**
 * v2 providers are keyed by `id` with `ModelInfo[]`; v1 backends sent
 * `provider`/`label` with `string[]` models and a `tiers` map. Both are typed
 * here and normalised by `normalizeProvider` in ModelPicker.
 */
export interface ProviderModels {
  /** v3.3 */
  accounts?: ProviderAccount[]
  strategy?: string // ProviderStrategy
  verified?: boolean | null
  verify_error?: string | null
  key_url?: string | null
  connect?: ProviderConnect | null
  free_tier?: boolean | null
  id?: string
  name?: string | null
  kind?: ProviderKind | null
  configured: boolean
  reachable?: boolean | null
  error?: string | null
  needs?: ProviderNeeds
  signup_url?: string | null
  models?: (ModelInfo | string)[]
  cached_at?: string | null
  /** v1 fields, still accepted. */
  provider?: string
  label?: string
  tiers?: Partial<Record<Tier, string>>
}

export interface ModelsResponse {
  default_model?: string | null
  resolved_default?: string | null
  tier_models?: Record<string, string> | null
  favorites?: string[] | null
  providers?: ProviderModels[]
  /** Server-side tier suggestion — the key the backend actually sends. */
  tier_suggestions?: Record<string, string> | null
  /** What each tier resolves to right now, suggestions included. */
  resolved_tier_models?: Record<string, string> | null
  /** Older alias for `tier_suggestions`, still accepted. */
  suggested_tier_models?: Record<string, string> | null
}

export interface ModelTestResult {
  ok?: boolean
  latency_ms?: number | null
  error?: string | null
}

/** GET /api/providers/setup */
/**
 * v3.8: `builtin` = the Built-in (llama.cpp) provider — set up inside GrokPot.
 * v5.0: `signin` = a browser sign-in with no key at all (ChatGPT via Codex, §34).
 */
export type ProviderConnect = 'paste' | 'oauth' | 'install' | 'builtin' | 'signin'

export interface ConnectResult {
  provider: string
  name?: string
  configured: boolean
  ok: boolean
  models_count: number
  error?: string | null
  latency_ms?: number | null
  model?: string
}

export type OllamaPullStatus = 'pulling' | 'done' | 'error'

export interface OllamaPull {
  model: string
  status: Known<OllamaPullStatus>
  progress: number
  detail?: string
  error?: string | null
}

export interface ProviderSetup {
  id: string
  name?: string | null
  signup_url?: string | null
  key_url?: string | null
  key_field?: string | null
  connect?: ProviderConnect | null
  recommended_models?: string[]
  key_hint?: string | null
  steps?: string[]
  free_tier?: boolean | null
  notes?: string | null
}

// ---- channels (SPEC-v2 B1) -------------------------------------------------

export type ChannelStatus = 'stopped' | 'starting' | 'running' | 'error'

export interface ChannelBoundAgent {
  agent_id: number
  name?: string | null
  thread_key?: string | null
}

export interface ChannelSetup {
  steps?: string[]
  needs?: string[]
  docs_url?: string | null
}

export interface ChannelInfo {
  id: string
  label?: string | null
  configured?: boolean
  enabled?: boolean
  status?: ChannelStatus | null
  last_error?: string | null
  bound_agents?: ChannelBoundAgent[]
  setup?: ChannelSetup | null
}

// ---- MCP (SPEC-v2 B4) -----------------------------------------------------

export type McpTransport = 'stdio' | 'http'

export interface McpServerConfig {
  id: string
  name?: string
  transport: McpTransport
  command?: string
  args?: string[]
  env?: Record<string, string>
  url?: string
  headers?: Record<string, string>
  enabled?: boolean
  requires_approval?: boolean
  /** "all" or a list of agent ids. */
  agents?: 'all' | number[]
}

export interface McpTool {
  name: string
  description?: string | null
}

export interface McpServerStatus {
  id: string
  name?: string | null
  status?: string | null
  tools?: McpTool[]
  /** `mcp_status` events carry only the count, not the tool list. */
  tools_count?: number | null
  last_error?: string | null
}

export interface McpTestResult {
  ok?: boolean
  tools?: McpTool[]
  error?: string | null
}

// ---- settings --------------------------------------------------------------

export interface CustomProvider {
  id: string
  name: string
  base_url: string
  api_key?: string
}

export interface Settings {
  default_model?: string
  tier_models?: Record<string, string>
  model_favorites?: string[]
  custom_providers?: CustomProvider[]

  anthropic_api_key?: string
  openai_api_key?: string
  openrouter_api_key?: string
  gemini_api_key?: string
  groq_api_key?: string
  xai_api_key?: string
  mistral_api_key?: string
  deepseek_api_key?: string
  ollama_base_url?: string
  lmstudio_base_url?: string

  channels_enabled?: Record<string, boolean>
  preferred_channel?: string

  approval_mode?: ApprovalMode
  approval_timeout_seconds?: number
  approval_notify_channel?: string
  approval_keywords?: string[]

  mcp_servers?: McpServerConfig[]

  /** v3.1 (§18): tool names switched off for every agent. */
  disabled_tools?: string[]

  twilio_account_sid?: string
  twilio_auth_token?: string
  twilio_from_number?: string
  twilio_allowed_numbers?: string[]
  workspace_root?: string
  [k: string]: unknown
}

/** Settings keys that hold secrets — never echoed back unless retyped. */
export const SECRET_KEY_RE = /(_api_key|_token|_password|_secret)$/

// ---- selection (SPEC-v2 C1) -----------------------------------------------

export type Selection =
  | 'overview'
  | { type: 'project'; id: number }
  | { type: 'agent'; id: number }
  | { type: 'task'; id: number; traceId?: number }

export function selectionKey(sel: Selection): string {
  return sel === 'overview' ? 'overview' : `${sel.type}:${sel.id}`
}

// ---- websocket events (spec §3, §9 + SPEC-v2 C7) --------------------------

/**
 * A payload the backend may report as deleted. `bus.publish("project", …)` and
 * `bus.publish("agent", …)` send `{id, deleted: true}` in place of the record.
 */
export type MaybeDeleted<T> = T | { id: number; deleted: true }

export type WsEvent =
  | WsEventV3
  | WsEventV33
  | WsEventV36
  | WsEventV37
  | WsEventV38
  | WsEventV40
  | WsEventV41
  | WsEventV50
  /** v3.1 (§19): any custom-tool mutation or rescan. */
  | WsEventV31
  | { type: 'trace'; trace: Trace }
  | { type: 'provider_connected'; provider: string; models_count?: number | null }
  | {
      type: 'ollama_pull'
      model: string
      status: Known<OllamaPullStatus>
      progress: number
      detail?: string
      error?: string | null
    }
  | { type: 'state_snapshot'; state?: AppStateSnapshot; data?: AppStateSnapshot }
  | {
      type: 'agent_status'
      agent_id: number
      status: AgentStatus
      status_detail?: string | null
      waiting_on_agent_id?: number | null
    }
  /** Whole-agent update after PATCH /api/agents/{id} or a delete. */
  | { type: 'agent'; agent?: MaybeDeleted<Agent> }
  | { type: 'agent_cron'; agent_id: number; cron: CronJob[] }
  | { type: 'message'; message?: Message; data?: Message }
  | { type: 'task'; task?: Task; data?: Task }
  | { type: 'project'; project?: MaybeDeleted<Project>; data?: Project }
  | { type: 'plan'; plan?: Plan; data?: Plan }
  | {
      type: 'usage'
      agent_id?: number | null
      project_id?: number | null
      input_tokens?: number | null
      output_tokens?: number | null
      cost_usd?: number | null
    }
  | { type: 'approval'; approval?: Approval; data?: Approval }
  /** Flat fields — channels/base.py never sends a nested channel object. */
  | {
      type: 'channel_status'
      channel_id: string
      status?: ChannelStatus | null
      last_error?: string | null
      configured?: boolean
      enabled?: boolean
    }
  /** Flat fields, and only a tool *count* — runtime/mcp.py. */
  | {
      type: 'mcp_status'
      server_id: string
      status?: string | null
      tools_count?: number | null
      last_error?: string | null
    }
  /** Carries the full, fresh skill list. */
  | { type: 'skills_changed'; skills?: Skill[] }
  | { type: string; [k: string]: unknown }


// ============================================================================
// v3 (SPEC-v3.md) — shared contract. Do not edit from feature streams.
// ============================================================================

export type MemoryScope = string // 'global' | `agent:${id}` | `project:${id}`

export interface Memory {
  id: number
  scope: MemoryScope
  key?: string | null
  content: string
  tags?: string[]
  source?: string | null
  pinned?: boolean
  created_at?: string | null
  updated_at?: string | null
  last_used_at?: string | null
}

export interface MemoryScopeInfo {
  scope: MemoryScope
  label: string
  count: number
}

export interface MemoryCreate {
  scope: MemoryScope
  key?: string
  content: string
  tags?: string[]
  pinned?: boolean
}

export type MemoryUpdate = Partial<MemoryCreate>

export interface SkillProposal {
  id: number
  slug: string
  name: string
  description: string
  body: string
  rationale?: string | null
  proposed_by_agent_id?: number | null
  proposed_by?: string | null
  project_id?: number | null
  status: 'pending' | 'accepted' | 'rejected'
  existing_slug?: string | null
  created_at?: string | null
  decided_at?: string | null
}

export type SearchResultType = 'trace' | 'message' | 'skill' | 'memory' | 'agent' | 'project'

export interface SearchResult {
  type: SearchResultType
  id: number | string
  title: string
  snippet?: string | null
  agent_id?: number | null
  project_id?: number | null
  task_id?: number | null
  created_at?: string | null
  score?: number | null
}

export interface SearchResponse {
  results: SearchResult[]
}

export type NotifyLevel = 'info' | 'warning' | 'error'

export interface NotifyLink {
  type: 'agent' | 'project' | 'approval' | 'proposal' | 'settings' | 'task'
  id?: number | string | null
  tab?: string | null
  /** v4.0 (§32): a deployment notification opens this URL in the browser instead. */
  url?: string | null
}

export interface Notification {
  id: number | string
  title: string
  body?: string | null
  level: NotifyLevel
  link?: NotifyLink | null
  created_at?: string | null
}

export interface SandboxStatus {
  docker_available: boolean
  docker_version?: string | null
  backend: string // 'local' | 'docker'
  image?: string | null
  error?: string | null
}

export interface BrowserStatus {
  available: boolean
  reason?: string | null
  install_cmd?: string | null
  installing?: boolean
}

export interface AgentTemplate {
  id: string
  name: string
  role: string
  system_prompt: string
  recommended_tier: Tier
  rationale?: string | null
  suggested_skills?: string[]
  tools_note?: string | null
  builtin?: boolean
}

export interface AgentCreate {
  template_id?: string
  /** v3.7: 'lead' creates the project's lead (one per project, not for general projects). */
  kind?: 'worker' | 'lead'
  name?: string
  role?: string
  system_prompt?: string
  recommended_tier?: Tier
  model?: string
  skills?: string[]
}

export interface DigestInfo {
  enabled: boolean
  cron: string
  channel: string
  last_run_at?: string | null
  next_run_at?: string | null
}

export interface VisionResult {
  text: string
  model?: string | null
}

export type WsEventV3 =
  | { type: 'memory_changed'; scope?: string }
  | { type: 'skill_proposal'; proposal: SkillProposal }
  | { type: 'notify'; id: number | string; title: string; body?: string | null; level: NotifyLevel; link?: NotifyLink | null; created_at?: string | null }
  | { type: 'browser_install'; status: string; line?: string | null }
  | { type: 'digest'; last_run_at?: string | null; next_run_at?: string | null }


// ============================================================================
// ---- v3.1 tools ---- (SPEC-v3 §18–§21: catalogue, custom tools, operate)
//
// Everything the backend may omit stays optional: the whole Tools surface has to
// degrade to an inline note when `/api/tools` 404s on an older backend.
// ============================================================================

/** `group` of a catalogue entry (SPEC-v3 §18). */
export type ToolGroup =
  | 'web'
  | 'files'
  | 'shell'
  | 'agents'
  | 'planning'
  | 'skills'
  | 'memory'
  | 'vision'
  | 'browser'
  | 'messaging'
  | 'control'
  | 'mcp'
  | 'custom'

/** Display order of the built-in sections. */
export const TOOL_GROUPS: ToolGroup[] = [
  'web',
  'files',
  'shell',
  'agents',
  'planning',
  'skills',
  'memory',
  'vision',
  'browser',
  'messaging',
  'control',
  'mcp',
  'custom',
]

export type ToolSource = 'builtin' | 'plugin' | 'mcp'

/** Which agent kinds a tool is offered to — the same words as `AgentKind`. */
export type ToolKind = AgentKind
export const TOOL_KINDS: ToolKind[] = ['worker', 'administrator', 'concierge']

export type CustomToolKind = 'http' | 'script'
export type ToolScope = 'all' | 'assigned'
export type ToolParamType = 'string' | 'number' | 'integer' | 'boolean'
export const TOOL_PARAM_TYPES: ToolParamType[] = ['string', 'number', 'integer', 'boolean']

export type HttpMethod = 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'
export const HTTP_METHODS: HttpMethod[] = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE']

export type ScriptArgsMode = 'json_stdin' | 'argv' | 'env'
export const SCRIPT_ARGS_MODES: ScriptArgsMode[] = ['json_stdin', 'argv', 'env']

/** One `properties` entry of a custom tool's JSON schema. */
export interface ToolParameterProperty {
  type?: Known<ToolParamType>
  description?: string | null
  enum?: (string | number)[]
  default?: unknown
}

/** `{type:"object", properties:{…}, required:[…]}` — SPEC-v3 §19. */
export interface ToolParameterSchema {
  type?: string
  properties?: Record<string, ToolParameterProperty>
  required?: string[]
}

/** One row of `GET /api/tools` → `builtin` (plug-in and MCP tools included). */
export interface ToolCatalogueEntry {
  use_count?: number | null
  name: string
  description?: string | null
  group?: Known<ToolGroup> | null
  /** Which agent kinds get it; absent means "every kind". */
  kinds?: Known<ToolKind>[]
  /** `false` → the tool goes through the approval gate in risky mode. */
  safe?: boolean
  source?: Known<ToolSource> | null
  /** Set for `source: "mcp"` — which server the tool came from. */
  server_id?: string | null
}

export interface HttpToolConfig {
  method?: Known<HttpMethod>
  url?: string
  headers?: Record<string, string>
  query?: Record<string, string>
  /** A JSON object or a raw string, both with `{param}` placeholders. */
  body?: string | Record<string, unknown> | null
  response?: 'json' | 'text'
  max_chars?: number
}

export interface ScriptToolConfig {
  command?: string | string[]
  cwd?: string
  args_mode?: Known<ScriptArgsMode>
  env?: Record<string, string>
  max_chars?: number
}

/** `config_json` — the shape depends on `kind`, so both views are merged. */
export interface CustomToolConfig extends HttpToolConfig, ScriptToolConfig {
  [k: string]: unknown
}

export interface CustomTool {
  id?: number | string
  slug: string
  name: string
  description?: string | null
  kind: Known<CustomToolKind>
  parameters?: ToolParameterSchema | null
  config?: CustomToolConfig | null
  scope?: ToolScope | null
  kinds?: Known<ToolKind>[]
  enabled?: boolean
  requires_approval?: boolean
  timeout_seconds?: number | null
  created_at?: string | null
  updated_at?: string | null
  last_used_at?: string | null
  use_count?: number | null
  /** `<data_dir>/tools/<slug>/`, when the backend reports it. */
  path?: string | null
  /** True for a seeded starter example, when the backend marks them (§19). */
  starter?: boolean
  /** Older/alternate spelling of the same flag. */
  seeded?: boolean
}

/** `GET /api/tools`. */
export interface ToolCatalogue {
  deleted_builtin?: string[]
  builtin?: ToolCatalogueEntry[]
  custom?: CustomTool[]
  /** Tool names disabled globally (`settings.disabled_tools`). */
  disabled?: string[]
  /** Absolute path of `<data_dir>/tools`, when the backend reports it. */
  tools_root?: string | null
  root?: string | null
}

/** One entry of `Agent.effective_tools`. */
export interface EffectiveTool {
  name: string
  group?: Known<ToolGroup> | null
  source?: Known<ToolSource> | null
}

/**
 * `GET /api/agents/{id}/tools` — effective list plus the full catalogue.
 *
 * The backend (`routers/tools.py: agent_tools`) nests the catalogue under
 * `catalogue`; the flat `ToolCatalogue` fields are kept for a backend that
 * returns it inline. `normalizeCatalogue` reads either shape.
 */
export interface AgentToolsResponse extends ToolCatalogue {
  agent_id?: number
  kind?: Known<AgentKind>
  catalogue?: ToolCatalogue | null
  effective_tools?: EffectiveTool[]
  /** The agent's own lists, echoed back when the backend includes them. */
  custom_tools?: string[]
  disabled_tools?: string[]
}

/** `POST /api/tools/custom/{slug}/test`. */
export interface ToolTestResult {
  ok?: boolean
  output?: string | null
  elapsed_ms?: number | null
  error?: string | null
}

export interface CustomToolCreate {
  name: string
  description: string
  kind: CustomToolKind
  parameters: ToolParameterSchema
  config: CustomToolConfig
  scope?: ToolScope
  kinds?: ToolKind[]
  enabled?: boolean
  requires_approval?: boolean
  timeout_seconds?: number
}

export type CustomToolUpdate = Partial<CustomToolCreate>

/** `POST /api/tools/rescan` — counts or the names, like the skills rescan. */
export interface ToolRescanResult {
  added?: number | string[] | null
  updated?: number | string[] | null
  removed?: number | string[] | null
  [k: string]: unknown
}

/** One action of the `operate_agentdesk` catalogue (SPEC-v3 §20). */
export interface OperateAction {
  action: string
  area?: string | null
  description?: string | null
  /** A list of names, a `{name: type}` map, or a ready-made signature string. */
  params?: string[] | Record<string, unknown> | string | null
  destructive?: boolean
}

/**
 * The `operate_agentdesk` help payload. Backends differ on how they group it, so
 * every plausible shape is accepted and flattened by `normalizeOperateActions`.
 */
export interface OperateHelp {
  actions?: OperateAction[] | Record<string, unknown> | string[]
  areas?: Record<string, unknown>
  description?: string | null
  destructive?: string[]
  [k: string]: unknown
}

export type WsEventV31 = { type: 'tools_changed'; tools?: ToolCatalogue }


// ============================================================================
// ---- v3.2 tool files ---- (SPEC-v3 §22–§23: TOOL.md, icons, tiles)
//
// The fields below are added to the v3.1 shapes by interface merging, so the
// v3.1 block stays as it is. Every one of them is optional: a backend that has
// not shipped §22 sends no `title`, `icon`, `doc` or `body`, and the UI falls
// back to a prettified name plus a per-group emoji (see `tools.ts`).
// ============================================================================

/**
 * A tool's icon: an emoji from the `TOOL.md` front-matter, or the URL the
 * backend serves an uploaded image from. A backend that sends the raw
 * front-matter value (a bare emoji or a file name) is tolerated too — see
 * `resolveToolIcon` in `tools.ts`.
 */
export interface ToolIcon {
  emoji?: string | null
  url?: string | null
}

/** The raw front-matter spelling, for readers that have to accept both. */
export type ToolIconValue = ToolIcon | string | null

export interface ToolCatalogueEntry {
  /** Display name from `tooldocs/<name>.md`; falls back to a prettified `name`. */
  title?: string | null
  icon?: ToolIconValue
  /** Markdown body of the tool's doc, when the catalogue inlines it. */
  doc?: string | null
}

export interface CustomTool {
  title?: string | null
  icon?: ToolIconValue
  /** Markdown body of `TOOL.md` — what the About panel renders. */
  body?: string | null
  /** `<data_dir>/tools/<slug>/TOOL.md`, when the backend reports it. */
  markdown_path?: string | null
}

export interface CustomToolCreate {
  title?: string
  /** Emoji only — an image is uploaded separately (`POST …/icon`). */
  icon?: string
  body?: string
}

/** `GET /api/tools/{name}/doc` — for built-in, plug-in, MCP and custom tools. */
export interface ToolDoc {
  name?: string
  title?: string | null
  icon?: ToolIconValue
  markdown?: string | null
  /** Older spelling of the same field. */
  doc?: string | null
  body?: string | null
}


// ============================================================================
// v3.3 (SPEC-v3.md §24–26) — shared contract. Do not edit from feature streams.
// ============================================================================

export type ProviderStrategy = 'failover' | 'round_robin' | 'default'

export interface ProviderAccount {
  /** Optional provider-reported ISO key expiry; absent/null means unknown. */
  key_expires_at?: string | null
  id: string
  label: string
  configured: boolean
  verified?: boolean | null
  verify_error?: string | null
  is_default: boolean
  enabled: boolean
  masked_key?: string | null
  base_url?: string | null
  org_id?: string | null
}

export interface ProviderAccountCreate {
  id?: string
  label: string
  api_key: string
  base_url?: string
  org_id?: string
}

export interface ProviderAccountUpdate {
  label?: string
  api_key?: string
  base_url?: string
  org_id?: string
  enabled?: boolean
}

export interface ProviderAccountResult {
  account: ProviderAccount
  ok: boolean
  error?: string | null
  models_count?: number
}

export interface UsageByAccount {
  provider: string
  account: string
  label?: string | null
  input: number
  output: number
  cost_usd: number | null
  calls: number
}

export interface GithubStatus {
  configured: boolean
  login?: string | null
  name?: string | null
  avatar_url?: string | null
  verified?: boolean | null
  error?: string | null
}

export interface GithubConnectResult {
  ok: boolean
  login?: string | null
  name?: string | null
  avatar_url?: string | null
  error?: string | null
}

export interface GithubRepoSummary {
  full_name: string
  private: boolean
  default_branch: string
  description?: string | null
  html_url: string
  pushed_at?: string | null
}

export interface RepoStatus {
  cloned: boolean
  branch?: string | null
  ahead?: number | null
  behind?: number | null
  dirty?: boolean | number | null
  last_commit?: { sha?: string; message?: string; author?: string; date?: string } | string | null
  checked_at?: string | null
  cloning?: boolean
  error?: string | null
}

export interface ProjectRepo {
  repo_url: string
  owner?: string | null
  name?: string | null
  html_url?: string | null
  branch?: string | null
  path?: string | null
  status: RepoStatus
  open_prs?: number | null
  open_issues?: number | null
}

export interface RepoCommit {
  sha: string
  message: string
  author?: string | null
  date?: string | null
}

export interface RepoPullRequest {
  number: number
  title: string
  state: string
  html_url: string
  user?: string | null
  head?: string | null
  base?: string | null
  draft?: boolean
  updated_at?: string | null
}

export interface RepoIssue {
  number: number
  title: string
  state: string
  html_url: string
  user?: string | null
  labels?: string[]
  updated_at?: string | null
}

export type WsEventV33 =
  | { type: 'repo_progress'; project_id: number; status: string; line?: string | null }


// ============================================================================
// v3.6 (SPEC-v3.md §27) — workflows. Shared contract; do not edit from feature streams.
// ============================================================================

export type WorkflowNodeType = 'start' | 'step' | 'gate' | 'branch' | 'join' | 'end'
export type WorkflowNodeStatus = 'pending' | 'running' | 'waiting' | 'done' | 'failed' | 'skipped'
export type WorkflowStatus = 'active' | 'paused' | 'draft'
export type WorkflowRunStatus = 'queued' | 'running' | 'waiting' | 'done' | 'failed' | 'cancelled'
export type WorkflowTriggerType = 'manual' | 'schedule' | 'event'

export interface WorkflowNode {
  id: string
  type: WorkflowNodeType
  title: string
  agent_id?: number | null
  agent_name?: string | null
  instructions?: string | null
  on_fail?: 'stop' | 'continue' | 'retry'
  retries?: number | null
  condition?: string | null
  position?: { x: number; y: number } | null
}

export interface WorkflowEdge {
  id: string
  from: string
  to: string
  label?: string | null
}

export interface WorkflowGraph {
  nodes: WorkflowNode[]
  edges: WorkflowEdge[]
}

export interface WorkflowTrigger {
  type: WorkflowTriggerType
  cron_expr?: string | null
  human_freq?: string | null
  source?: string | null
  filter?: Record<string, unknown> | null
}

export interface WorkflowRunNodeState {
  status: WorkflowNodeStatus
  task_id?: number | null
  approval_id?: number | null
  output?: string | null
  error?: string | null
  decision?: string | null
  started_at?: string | null
  finished_at?: string | null
}

export interface WorkflowRunState {
  nodes: Record<string, WorkflowRunNodeState>
  outputs?: Record<string, string>
  current?: string[]
}

export interface WorkflowRun {
  id: number
  workflow_id: number
  project_id?: number | null
  status: WorkflowRunStatus
  trigger: string
  state: WorkflowRunState
  error?: string | null
  started_at?: string | null
  finished_at?: string | null
}

export interface Workflow {
  id: number
  project_id: number
  name: string
  description?: string | null
  trigger: WorkflowTrigger
  graph: WorkflowGraph
  status: WorkflowStatus
  version: number
  created_by?: string | null
  schedule_approved: boolean
  created_at?: string | null
  updated_at?: string | null
  last_run_at?: string | null
  last_run?: WorkflowRun | null
  runs_count?: number
}

export interface WorkflowSummary {
  id: number
  name: string
  status: WorkflowStatus
  trigger_type: WorkflowTriggerType
  schedule_approved: boolean
  last_run_status?: WorkflowRunStatus | null
}

export interface WorkflowTemplate {
  id: string
  name: string
  description?: string | null
}

export interface WorkflowCreate {
  name: string
  description?: string
  trigger?: WorkflowTrigger
  graph?: WorkflowGraph
  template?: string
}

export interface WorkflowUpdate {
  name?: string
  description?: string
  trigger?: WorkflowTrigger
  graph?: WorkflowGraph
  status?: WorkflowStatus
}

export type WsEventV36 =
  | { type: 'workflow'; workflow: Workflow | { id: number; deleted: true } }
  | { type: 'workflow_run'; run: WorkflowRun }


// ============================================================================
// v3.7 (SPEC-v3.md §28–29) — leads & rollback. Shared contract; do not edit from feature streams.
// ============================================================================

export type CheckpointPhase = 'before' | 'after' | 'manual' | 'pre-rollback'

export interface Checkpoint {
  id: number
  project_id: number
  task_id?: number | null
  agent_id?: number | null
  agent_name?: string | null
  task_title?: string | null
  phase: string // CheckpointPhase
  label?: string | null
  commit_sha?: string | null
  repo_head?: string | null
  repo_branch?: string | null
  files_changed?: number | null
  summary?: string | null
  created_at?: string | null
}

export interface CheckpointFile {
  path: string
  status: string // 'A' | 'M' | 'D'
  additions?: number | null
  deletions?: number | null
}

export interface ExternalAction {
  trace_id?: number | null
  tool: string
  action?: string | null
  summary: string
  created_at?: string | null
}

export interface CheckpointDiff {
  checkpoint: Checkpoint
  files: CheckpointFile[]
  /** Returned when patch=1 is supported and requested. */
  patch?: string | null
  patch_truncated?: boolean
  repo?: { head?: string | null; dirty?: boolean | number | null; ahead_of_checkpoint?: number | null } | null
  external: ExternalAction[]
}

export interface RollbackResult {
  ok: boolean
  restored?: { files_restored?: number; files_removed?: number } | null
  repo?: Record<string, unknown> | null
  external_not_undone?: ExternalAction[]
  checkpoint?: Checkpoint | null
  error?: string | null
}

export interface TaskCheckpoints {
  before: Checkpoint | null
  after: Checkpoint | null
}

export interface RollbackPoint {
  project_id: number
  project_name: string
  checkpoint: Checkpoint
}

export type WsEventV37 = { type: 'checkpoint'; checkpoint: Checkpoint }


// ============================================================================
// v3.8 (SPEC-v3.md §30) — built-in local models (llama.cpp). Shared contract; do not edit from feature streams.
// ============================================================================

export type EngineSource = 'download' | 'path' | 'setting'
export type EngineInstallStatus = 'resolving' | 'downloading' | 'extracting' | 'done' | 'error'
export type DownloadStatus = 'queued' | 'downloading' | 'done' | 'error' | 'cancelled'
export type LocalServerStatus = 'stopped' | 'starting' | 'running' | 'error'
export type ModelFit = 'fits' | 'tight' | 'too_big' | 'unknown'

export interface EngineInstall {
  status: string // EngineInstallStatus
  progress?: number | null
  downloaded_bytes?: number | null
  total_bytes?: number | null
  version?: string | null
  asset?: string | null
  url?: string | null
  error?: string | null
  started_at?: string | null
  finished_at?: string | null
}

export interface EngineStatus {
  installed: boolean
  source?: string | null // EngineSource
  binary?: string | null
  version?: string | null
  installing?: boolean
  install?: EngineInstall | null
  platform?: { os?: string | null; arch?: string | null } | null
  asset?: string | null
  error?: string | null
}

export interface LocalCatalogEntry {
  id: string
  name: string
  repo: string
  file: string
  mmproj?: string | null
  params?: string | null
  size_bytes?: number | null
  size_label?: string | null
  family?: string | null
  tags?: string[]
  notes?: string | null
  min_ram_gb?: number | null
  recommended?: boolean
  hf_url?: string | null
  /** Only in the API payloads. */
  downloaded?: boolean
  downloading?: LocalDownload | null
  fit?: string | null // ModelFit
}

export interface LocalModel {
  id: string
  file: string
  path: string
  size_bytes?: number | null
  size_label?: string | null
  catalog_id?: string | null
  name?: string | null
  family?: string | null
  params?: string | null
  quant?: string | null
  tags?: string[]
  fit?: string | null // ModelFit
  loaded?: boolean
  vision?: boolean
  modified_at?: string | null
  /** v3.9 (§31) */
  pinned?: boolean
  memory_estimate_bytes?: number | null
}

export interface LocalDownload {
  id: string
  status: string // DownloadStatus
  repo?: string | null
  file?: string | null
  url?: string | null
  target?: string | null
  model_id?: string | null
  catalog_id?: string | null
  progress?: number | null
  downloaded_bytes?: number | null
  total_bytes?: number | null
  speed_bps?: number | null
  eta_seconds?: number | null
  error?: string | null
  started_at?: string | null
  finished_at?: string | null
}

export interface LocalServer {
  status: string // LocalServerStatus
  model?: string | null
  port?: number | null
  pid?: number | null
  base_url?: string | null
  started_at?: string | null
  last_used_at?: string | null
  restart_needed?: boolean
  error?: string | null
  idle_stop_minutes?: number | null
  /** Only on `local_server` events: one line of server output. */
  line?: string | null
  // ---- v3.9 (§31): one instance per model ----
  /** In-flight chat calls on this instance. */
  active_requests?: number | null
  /** Keep loaded: exempt from idle stop and eviction, started with GrokPot. */
  pinned?: boolean
  /** Estimated RAM this instance takes (file + KV cache). */
  memory_bytes?: number | null
}

export interface LocalHardware {
  os?: string | null
  arch?: string | null
  cpu_count?: number | null
  ram_gb?: number | null
  gpu?: string | null
  gpu_name?: string | null
  recommended_max_gb?: number | null
}

export interface LocalSettingsView {
  port?: number
  context?: number
  gpu_layers?: number
  threads?: number
  parallel?: number
  auto_start?: boolean
  idle_stop_minutes?: number
  extra_args?: string
  server_binary?: string
  /** v3.9 (§31) */
  max_servers?: number
  memory_budget_gb?: number
  admission_timeout?: number
}

/** v3.9 (§31): the pool of llama-server instances. */
export interface LocalPool {
  budget_bytes?: number | null
  budget_gb?: number | null
  usage_bytes?: number | null
  usage_gb?: number | null
  max_servers?: number | null
  running?: string[]
  pinned?: string[]
  ram_gb?: number | null
}

export interface LocalStatus {
  engine: EngineStatus
  /** Summary of the pool (kept for older UIs): running if any instance runs. */
  server: LocalServer
  hardware: LocalHardware
  models: LocalModel[]
  downloads: LocalDownload[]
  catalog?: LocalCatalogEntry[]
  engine_dir?: string | null
  models_dir?: string | null
  settings?: LocalSettingsView | null
  /** v3.9 (§31): one entry per running/starting instance. */
  servers?: LocalServer[]
  pool?: LocalPool | null
}

export interface LocalDownloadRequest {
  catalog_id?: string
  repo?: string
  file?: string
  url?: string
}

export interface LocalTestResult {
  ok: boolean
  model?: string | null
  latency_ms?: number | null
  reply?: string | null
  error?: string | null
}

export type WsEventV38 =
  | ({ type: 'engine_install' } & EngineInstall)
  | ({ type: 'model_download' } & LocalDownload)
  | ({ type: 'local_server' } & LocalServer)
  /** v3.9 (§31): after every start/stop of any instance. */
  | ({ type: 'local_pool' } & LocalPool)


// ============================================================================
// v4.0 (SPEC-v3.md §32) — Vercel. Shared contract; do not edit from feature streams.
// ============================================================================

export type DeploymentState = 'QUEUED' | 'INITIALIZING' | 'BUILDING' | 'READY' | 'ERROR' | 'CANCELED'
export type DeploymentTarget = 'production' | 'preview'
export type DeploymentSource = 'git' | 'files'

export interface VercelTeam {
  id: string
  slug?: string | null
  name?: string | null
}

export interface VercelStatus {
  configured: boolean
  verified?: boolean | null
  username?: string | null
  email?: string | null
  team_id?: string | null
  team_slug?: string | null
  teams?: VercelTeam[]
  token_page?: string | null
  github_app_url?: string | null
  error?: string | null
}

export interface VercelConnectResult {
  configured: boolean
  verified: boolean
  username?: string | null
  email?: string | null
  teams?: VercelTeam[]
  error?: string | null
}

export interface VercelProjectSummary {
  id: string
  name: string
  framework?: string | null
  link?: { type?: string | null; org?: string | null; repo?: string | null; production_branch?: string | null } | null
  production_url?: string | null
  updated_at?: string | null
}

export interface DeploymentTrigger {
  agent_id?: number | null
  agent_name?: string | null
  task_id?: number | null
}

export interface DeploymentRow {
  id: number
  project_id: number
  vercel_id?: string | null
  url?: string | null
  inspector_url?: string | null
  state: string // DeploymentState
  target: string // DeploymentTarget
  source?: string | null // DeploymentSource
  ref?: string | null
  sha?: string | null
  triggered_by?: DeploymentTrigger | null
  error?: string | null
  created_at?: string | null
  ready_at?: string | null
  duration_seconds?: number | null
  /** Only from GET /api/deployments/{id}: the last build-log lines. */
  events?: { text: string; created?: string | null }[]
}

export interface ProjectVercel {
  connected: boolean
  linked: boolean
  vercel_project_id?: string | null
  vercel_project_name?: string | null
  vercel_url?: string | null
  deploy_root?: string | null
  deploy_source?: string | null // DeploymentSource
  framework?: string | null
  git?: { org?: string | null; repo?: string | null; branch?: string | null } | null
  last_deployment?: DeploymentRow | null
  production_deployment?: DeploymentRow | null
  error?: string | null
}

export interface VercelLinkRequest {
  vercel_project?: string
  create?: boolean
  name?: string
  deploy_root?: string
  framework?: string
}

export interface VercelDeployRequest {
  production?: boolean
  source?: 'auto' | 'git' | 'files'
  ref?: string
}

export interface VercelEnvVar {
  id: string
  key: string
  target?: string[]
  type?: string | null
  updated_at?: string | null
}

export interface VercelDomain {
  name: string
  verified?: boolean | null
  redirect?: string | null
}

export type WsEventV40 =
  | { type: 'deployment'; project_id: number; deployment: DeploymentRow }
  | { type: 'deployment_log'; project_id: number; deployment_id: number; lines: string[] }


// ============================================================================
// v4.1 (SPEC-v3.md §33) — import from other agent tools. Shared contract; do not edit from feature streams.
// ============================================================================

export type ImportSourceId = 'claude_code' | 'codex' | 'openclaw' | 'hermes' | 'folder' | 'describe'

export interface ImportSource {
  id: string // ImportSourceId
  name: string
  found: boolean
  home?: string | null
  note?: string | null
  candidates?: number | null
  blurb?: string | null
}

export interface ImportCounts {
  sessions?: number
  agents?: number
  skills?: number
  memories?: number
  cron?: number
  mcp?: number
}

export interface ImportMarker {
  project_id: number
  imported_at?: string | null
  name?: string | null
}

export interface ImportCandidate {
  id: string
  source: string
  name: string
  path?: string | null
  kind?: string | null // 'project' | 'agent' | 'profile'
  updated_at?: string | null
  counts?: ImportCounts
  already_imported?: ImportMarker | null
  note?: string | null
}

export interface ImportScanResult {
  source: string
  home?: string | null
  found: boolean
  candidates: ImportCandidate[]
  warnings?: string[]
}

export interface ImportManifestAgent {
  name: string
  role?: string | null
  tier?: string | null
  prompt_chars?: number | null
  source_file?: string | null
}

export interface ImportManifestSession {
  id: string
  title?: string | null
  messages?: number | null
  updated_at?: string | null
}

export interface ImportManifest {
  source: string
  candidate_id: string
  name: string
  path?: string | null
  goal?: string | null
  instructions_chars?: number | null
  agents?: ImportManifestAgent[]
  skills?: { slug: string; name?: string | null; path?: string | null }[]
  memories?: number | null
  sessions?: ImportManifestSession[]
  cron?: { name?: string | null; schedule?: string | null; prompt?: string | null }[]
  mcp?: { id: string; transport?: string | null }[]
  workspace?: ImportWorkspaceStats | null
  warnings?: string[]
  already_imported?: ImportMarker | null
}

/** Size of the folder a copy would bring over, against the `import_copy_max_*` limits. */
export interface ImportWorkspaceStats {
  path?: string | null
  files?: number | null
  bytes?: number | null
  /** Files above the per-file limit (skipped by a copy). */
  large_files?: number | null
  /** The walk stopped early — the folder is even bigger than `files`/`bytes` say. */
  capped?: boolean
  exceeds_copy_limits?: boolean
  limits?: { file_bytes?: number | null; total_bytes?: number | null; files?: number | null } | null
}

export interface ImportOptions {
  workspace?: 'link' | 'copy'
  sessions?: number
  messages_per_session?: number
  memory?: boolean
  skills?: boolean
  cron?: boolean
  mcp?: boolean
  personal?: boolean
}

export interface ImportRunRequest {
  source: string
  candidate_ids: string[]
  options?: ImportOptions
  path?: string
}

export interface ImportedProject {
  id: number
  name: string
  source?: string | null
  candidate_id?: string | null
}

export interface ImportJob {
  job_id: string
  status: string // 'running' | 'done' | 'error'
  step?: string | null
  done?: number | null
  total?: number | null
  message?: string | null
  projects?: ImportedProject[]
  warnings?: string[]
  error?: string | null
}

export interface ImportProgress {
  job_id: string
  status: string
  step?: string | null
  done?: number | null
  total?: number | null
  message?: string | null
  project_id?: number | null
}

export interface ImportHistoryEntry {
  source: string
  candidate_id: string
  project_id: number
  name?: string | null
  imported_at?: string | null
}

export interface ImportDescribeResult {
  project_id: number
  task_id?: number | null
  name?: string | null
}

export type WsEventV41 = { type: 'import_progress' } & ImportProgress


// ============================================================================
// v5.0 (SPEC-v3.md §34) — Sign in with ChatGPT (Codex app-server). Shared contract;
// do not edit from feature streams.
// ============================================================================

export interface ChatGPTSignin {
  login_id: string
  /** Browser flow: open this in the user's browser. */
  auth_url?: string | null
  /** Device flow: show the code and send the user to the URL. */
  verification_url?: string | null
  user_code?: string | null
}

export interface ChatGPTStatus {
  /** The Codex CLI was found on this machine. */
  installed: boolean
  binary?: string | null
  version?: string | null
  /** This Codex build speaks the app-server protocol. */
  app_server?: boolean
  signed_in: boolean
  email?: string | null
  /** 'pro' | 'plus' | 'business' | null — whatever Codex reports. */
  plan?: string | null
  auth_mode?: string | null
  models?: number | null
  default_model?: string | null
  signing_in?: ChatGPTSignin | null
  installing?: boolean
  error?: string | null
  install_command?: string | null
  network_access?: boolean
  /** The plan's live usage windows, when Codex reports them. */
  rate_limits?: SubscriptionLimits | null
}

export interface CodexInstallEvent {
  status: string // 'running' | 'done' | 'error'
  line?: string | null
}

/** v5.0 §34.5: a key already on this machine, masked — never the full value. */
export interface FoundKey {
  source: string
  label?: string | null
  masked: string
  env?: string | null
}

/** v5.1: the `claude` provider — Claude Pro/Max through the Claude Code CLI. */
export interface ClaudeStatus {
  installed: boolean
  binary?: string | null
  version?: string | null
  /** The Python `claude-agent-sdk` package is importable in the backend. */
  sdk_installed?: boolean
  signed_in: boolean
  /** 'token' (a pasted setup-token) | 'machine' (the CLI's own sign-in) | null */
  method?: string | null
  email?: string | null
  organization?: string | null
  plan?: string | null
  has_token?: boolean
  default_model?: string | null
  models?: number | null
  error?: string | null
  install_command?: string | null
  sdk_install_command?: string | null
  signin_command?: string | null
  token_command?: string | null
  docs_url?: string | null
  installing?: boolean
  /** A sign-in in flight: how it was started and what to open. */
  signing_in?: ClaudeSignin | null
}

export interface ClaudeSignin {
  mode: 'browser' | 'terminal'
  auth_url?: string | null
  pending?: boolean
  /** The browser page shows a code the CLI wants pasted back. */
  wants_code?: boolean
  code_sent?: boolean
  /** The CLI's last output lines (what it is asking for). */
  output?: string[]
  error?: string | null
}

export type WsEventV50 =
  | ({ type: 'chatgpt_status' } & ChatGPTStatus)
  | ({ type: 'codex_install' } & CodexInstallEvent)
  | ({ type: 'claude_status' } & ClaudeStatus)
  | ({ type: 'claude_install' } & CodexInstallEvent)

export interface CloudflareStatus {
  configured: boolean
  verified: boolean
  account_id: string
  error: string
}
export interface CloudflareDeployment {
  id: string
  url: string
  environment: string
  stage: string
  status: string
  created_on: string
}
export interface ProjectCloudflare {
  connected: boolean
  linked: boolean
  name: string
  account_id: string
  deploy_root: string
  url: string
  deployments: CloudflareDeployment[]
  domains: Array<{ name: string; status: string }>
  error: string
}
