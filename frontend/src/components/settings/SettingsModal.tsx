import { WalletTab } from './WalletTab'
import { AccountsTab } from './AccountsTab'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, errMsg, quiet, setApiToken } from '../../api'
import { ModelsTab } from './ModelsTab'
import { ChannelsTab } from './ChannelsTab'
import { SafetyTab } from './SafetyTab'
import { MemoryTab } from './MemoryTab'
import { SkillsTab } from './SkillsTab'
import { ToolsTab } from './ToolsTab'
import { McpTab } from './McpTab'
import { GeneralTab } from './GeneralTab'
import { EmailsTab } from '../EmailsTab'
import { MASK } from './fields'
import { KEYS, loadJson, saveJson } from '../../storage'
import {
  SECRET_KEY_RE,
  type Agent,
  type ChannelInfo,
  type ChatGPTStatus,
  type ClaudeStatus,
  type CodexInstallEvent,
  type EngineInstall,
  type LocalDownload,
  type LocalPool,
  type LocalServer,
  type ModelsResponse,
  type OllamaPull,
  type Settings,
} from '../../types'

/** Stable empty defaults — a fresh `{}` per render would defeat the body memo. */
const NO_DOWNLOADS: Record<string, LocalDownload> = {}
const NO_LINES: string[] = []
const NO_SERVERS: Record<string, LocalServer> = {}
const NO_LOGS: Record<string, string[]> = {}

export type SettingsTab =
  | 'wallet'
  /** Connected social accounts (X, Bluesky, Mastodon) agents may act through. */
  | 'accounts'
  | 'emails'
  | 'models'
  | 'channels'
  | 'safety'
  | 'skills'
  /** v3.1 §21 — the tool catalogue and custom tools. */
  | 'tools'
  | 'memory'
  | 'mcp'
  | 'general'

const TABS: { id: SettingsTab; label: string }[] = [
  { id: 'wallet', label: 'Wallet' },
  { id: 'accounts', label: 'Connected Accounts' },
  { id: 'emails', label: 'Emails' },
  { id: 'models', label: 'Models' },
  { id: 'channels', label: 'Channels' },
  { id: 'safety', label: 'Safety' },
  { id: 'skills', label: 'Skills' },
  { id: 'tools', label: 'Tools' },
  { id: 'memory', label: 'Memory' },
  { id: 'mcp', label: 'MCP' },
  { id: 'general', label: 'General' },
]

/**
 * The v2 id `approvals` (now Safety) and anything stale in localStorage resolve
 * to a tab that actually exists.
 */
function normalizeTab(tab: string | null | undefined): SettingsTab {
  if (tab === 'approvals') return 'safety'
  return tab && TABS.some((t) => t.id === tab) ? (tab as SettingsTab) : 'models'
}

export interface SettingsTarget {
  /** A tab id; the v2 `approvals` id is still accepted and lands on Safety. */
  agentId?: number
  tab?: SettingsTab
  provider?: string
  autoConnect?: boolean
  /** Opens the existing-login form for an agent from its context menu. */
  emailLoginRequest?: number
  /** v4.0 (§32): a block on the tab to scroll to and highlight (`vercel`). */
  focus?: string | null
}

/**
 * Last `browser_install` websocket event (SPEC-v3 §11), shaped so the app shell's
 * event object can be handed straight in. When it is absent the Safety tab polls
 * `/api/browser/status` instead.
 */
export interface BrowserInstallProgress {
  status: string
  line?: string | null
}

/** Last `digest` websocket event (SPEC-v3 §13). */
export interface DigestProgress {
  last_run_at?: string | null
  next_run_at?: string | null
}

export function SettingsModal({
  models,
  channels,
  channelsError,
  agents,
  target,
  onClose,
  onSaved,
  reloadModels,
  reloadChannels,
  pulls,
  providerTick = 0,
  engineInstall = null,
  downloads = NO_DOWNLOADS,
  localServer = null,
  localServerLog = NO_LINES,
  localServers = NO_SERVERS,
  localPool = null,
  localServerLogs = NO_LOGS,
  chatgptStatus = null,
  codexInstall = null,
  codexInstallLog = NO_LINES,
  claudeStatus = null,
  claudeInstall = null,
  claudeInstallLog = NO_LINES,
  skillsTick = 0,
  skillsRoot = null,
  toolsTick = 0,
  memoryTick = 0,
  pendingProposals = 0,
  browserInstall = null,
  digest = null,
  onOpenSettings,
  onSetupProvider,
  onImport,
}: {
  models: ModelsResponse | null
  channels: ChannelInfo[] | null
  channelsError: string | null
  agents: Agent[]
  target?: SettingsTarget | null
  onClose: () => void
  onSaved?: () => void
  reloadModels: () => void
  reloadChannels: () => void
  pulls?: Record<string, OllamaPull>
  /** v3.8 (§30): bumped on `provider_connected` — the Built-in card re-reads on it. */
  providerTick?: number
  /** v3.8 (§30): live llama-server install progress for the Built-in card. */
  engineInstall?: EngineInstall | null
  /** v3.8 (§30): live model downloads by id. */
  downloads?: Record<string, LocalDownload>
  /** v3.8 (§30): the last llama-server state event. */
  localServer?: LocalServer | null
  /** v3.8 (§30): the last llama-server output lines. */
  localServerLog?: string[]
  /** v3.9 (§31): the server pool — one instance per model id. */
  localServers?: Record<string, LocalServer>
  /** v3.9 (§31): the last `local_pool` event — memory budget and usage. */
  localPool?: LocalPool | null
  /** v3.9 (§31): the last output lines per model id. */
  localServerLogs?: Record<string, string[]>
  /** v5.0 (§34): the last `chatgpt_status` event — the ChatGPT (Codex) card's live state. */
  chatgptStatus?: ChatGPTStatus | null
  /** v5.0 (§34): the last `codex_install` event. */
  codexInstall?: CodexInstallEvent | null
  /** v5.0 (§34): the Codex install output lines, oldest first. */
  codexInstallLog?: string[]
  /** v5.1: the Claude (subscription) card's live state and install output. */
  claudeStatus?: ClaudeStatus | null
  claudeInstall?: CodexInstallEvent | null
  claudeInstallLog?: string[]
  /** Bumped on every `skills_changed` WS event so the Skills tab reloads. */
  skillsTick?: number
  /** `state.settings.skills_root` — authoritative folder for the Skills tab. */
  skillsRoot?: string | null
  /** Bumped on every `tools_changed` WS event so the Tools tab reloads (§19). */
  toolsTick?: number
  /** Bumped on every `memory_changed` WS event so the Memory tab reloads. */
  memoryTick?: number
  /** Pending skill proposals; a change reloads the Skills tab's proposal list. */
  pendingProposals?: number
  /** Live `browser_install` progress for the Safety tab (polling is the fallback). */
  browserInstall?: BrowserInstallProgress | null
  /** Live `digest` run times for the General tab. */
  digest?: DigestProgress | null
  /** Navigate between Settings tabs while retaining tab-specific focus. */
  onOpenSettings: (target: SettingsTarget) => void
  /** Opens Models at the requested provider connection flow. */
  onSetupProvider: (providerId: string) => void
  /** v4.1 (§33): General ▸ Import ▸ "Import projects…" — the shell opens its dialog. */
  onImport?: () => void
}) {
  const [settings, setSettings] = useState<Settings | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [saved, setSaved] = useState(false)
  const [tab, setTab] = useState<SettingsTab>(() =>
    normalizeTab(target?.tab ?? loadJson<string>(KEYS.settingsTab, 'models')),
  )
  const touched = useRef<Set<string>>(new Set())

  useEffect(() => {
    if (target?.tab) setTab(normalizeTab(target.tab))
  }, [target])

  useEffect(() => saveJson(KEYS.settingsTab, tab), [tab])

  useEffect(() => {
    api
      .settings()
      .then((s) => setSettings(s ?? {}))
      .catch((e) => {
        setErr(errMsg(e))
        setSettings({})
      })
  }, [])

  const dialogRef = useRef<HTMLDivElement | null>(null)
  /** True while a mouse gesture started inside the dialog (see onMouseDown). */
  const pressInside = useRef(false)

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        onClose()
        return
      }
      // Keep Tab inside the dialog: an unsaved settings form should not hand focus
      // to the page behind it.
      if (e.key !== 'Tab') return
      const root = dialogRef.current
      if (!root) return
      const focusable = Array.from(
        root.querySelectorAll<HTMLElement>(
          'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
        ),
      ).filter((el) => el.offsetParent !== null || el === document.activeElement)
      if (focusable.length === 0) return
      const first = focusable[0]
      const last = focusable[focusable.length - 1]
      const active = document.activeElement as HTMLElement | null
      if (!active || !root.contains(active)) {
        e.preventDefault()
        first.focus()
      } else if (e.shiftKey && active === first) {
        e.preventDefault()
        last.focus()
      } else if (!e.shiftKey && active === last) {
        e.preventDefault()
        first.focus()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  // Move focus into the dialog once, so Escape and Tab work without a click.
  useEffect(() => {
    dialogRef.current?.focus()
  }, [])

  const set = useCallback((k: string, v: unknown) => {
    touched.current.add(k)
    setSettings((s) => ({ ...(s ?? {}), [k]: v }))
    setSaved(false)
  }, [])

  /**
   * Secrets read back as "***". Only keys the user actually edited are sent, so
   * a masked value can never overwrite a stored secret (SPEC-v2 A2).
   */
  const payload = useCallback((s: Settings): Settings => {
    const out: Settings = {}
    for (const [k, v] of Object.entries(s)) {
      if (SECRET_KEY_RE.test(k) && !touched.current.has(k)) continue
      out[k] = v
    }
    return out
  }, [])

  const doSave = useCallback(async () => {
    if (!settings) return
    await api.saveSettings(payload(settings))
  }, [settings, payload])

  const save = async () => {
    setBusy(true)
    setErr(null)
    setSaved(false)
    try {
      await doSave()
      // SPEC-v3 §14: keep the browser's copy of the token in step with the one the
      // backend now requires, so the UI keeps working after a remote-access change.
      if (touched.current.has('api_token')) {
        const t = settings?.api_token
        setApiToken(typeof t === 'string' && t !== MASK ? t : '')
      }
      touched.current.clear()
      setSaved(true)
      // SPEC-v3 §13: the digest job follows the saved cron/channel.
      void quiet(api.syncDigest())
      reloadModels()
      reloadChannels()
      onSaved?.()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const s = settings
  const body = useMemo(() => {
    if (!s) return null
    switch (tab) {
      case 'wallet':
        return <WalletTab agents={agents} focusAgentId={target?.agentId} />
      case 'accounts':
        return <AccountsTab agents={agents} focusAgentId={target?.agentId} />
      case 'emails': {
        const loginAgent = agents.find((agent) => agent.id === target?.agentId)
        return (
          <EmailsTab
            models={models}
            agents={agents}
            onOpenSettings={onOpenSettings}
            onSetupProvider={onSetupProvider}
            onModelsChanged={reloadModels}
            addLoginTarget={loginAgent && target?.emailLoginRequest
              ? { agent: loginAgent, request: target.emailLoginRequest }
              : null}
          />
        )
      }
      case 'models':
        return (
          <ModelsTab
            settings={s}
            set={set}
            models={models}
            reloadModels={reloadModels}
            focusProvider={target?.provider ?? null}
            autoConnect={Boolean(target?.autoConnect)}
            pulls={pulls}
            providerTick={providerTick}
            engineInstall={engineInstall}
            downloads={downloads}
            localServer={localServer}
            localServerLog={localServerLog}
            localServers={localServers}
            localPool={localPool}
            localServerLogs={localServerLogs}
            chatgptStatus={chatgptStatus}
            codexInstall={codexInstall}
            codexInstallLog={codexInstallLog}
            claudeStatus={claudeStatus}
            claudeInstall={claudeInstall}
            claudeInstallLog={claudeInstallLog}
          />
        )
      case 'channels':
        return (
          <ChannelsTab
            agent={agents.find((agent) => agent.id === target?.agentId)}
            channels={channels}
            channelsError={channelsError}
            settings={s}
            set={set}
            reload={reloadChannels}
          />
        )
      case 'safety':
        return (
          <SafetyTab settings={s} set={set} channels={channels} browserInstall={browserInstall} />
        )
      case 'memory':
        return <MemoryTab agents={agents} memoryTick={memoryTick} />
      case 'skills':
        return (
          <SkillsTab
            skillsTick={skillsTick}
            root={skillsRoot}
            agents={agents}
            pendingProposals={pendingProposals}
          />
        )
      case 'tools':
        return <ToolsTab settings={s} set={set} toolsTick={toolsTick} onOpenTab={setTab} />
      case 'mcp':
        return <McpTab settings={s} set={set} agents={agents} />
      case 'general':
        return (
          <GeneralTab
            settings={s}
            set={set}
            channels={channels}
            digest={digest}
            focus={target?.focus ?? null}
            onImport={onImport}
          />
        )
      default:
        return null
    }
  }, [
    s,
    tab,
    set,
    models,
    reloadModels,
    target,
    channels,
    channelsError,
    reloadChannels,
    agents,
    skillsTick,
    skillsRoot,
    toolsTick,
    memoryTick,
    pendingProposals,
    browserInstall,
    digest,
    onImport,
    onOpenSettings,
    onSetupProvider,
    // Ollama pull progress arrives through `pulls`: without it the memo pins the
    // Models tab to the first snapshot and the download bar never moves.
    pulls,
    // v3.8 §30: the Built-in card's install bar, download rows and server line
    // move on these the same way.
    providerTick,
    engineInstall,
    downloads,
    localServer,
    localServerLog,
    // v3.9 §31: the Running-now rows and the memory bar move on these.
    localServers,
    localPool,
    localServerLogs,
    // v5.0 §34: the ChatGPT card's pill, sign-in state and install log move on these.
    chatgptStatus,
    codexInstall,
    codexInstallLog,
    claudeStatus,
    claudeInstall,
    claudeInstallLog,
  ])

  return (
    <div
      className="modal-backdrop"
      // Close only when the whole gesture happened on the backdrop: a text
      // selection that starts in the dialog and ends outside used to discard
      // every unsaved edit.
      onMouseDown={(e) => {
        pressInside.current = e.target !== e.currentTarget
      }}
      onClick={(e) => {
        if (e.target === e.currentTarget && !pressInside.current) onClose()
        pressInside.current = false
      }}
    >
      <div
        ref={dialogRef}
        className="modal modal-wide"
        role="dialog"
        aria-modal="true"
        aria-label="Settings"
        tabIndex={-1}
      >
        <div className="modal-head">
          <h2>Settings</h2>
          <button className="btn btn-xs" onClick={onClose}>
            Close
          </button>
        </div>

        <div className="tabs" role="tablist">
          {TABS.map((t) => (
            <button
              key={t.id}
              role="tab"
              id={`settings-${t.id}-tab`}
              aria-controls={`settings-${t.id}-panel`}
              aria-selected={tab === t.id}
              className={`tab${tab === t.id ? ' tab-on' : ''}`}
              onClick={() => setTab(t.id)}
            >
              {t.label}
            </button>
          ))}
        </div>

        {!s ? <div className="empty">Loading settings…</div> : <div className="modal-body" role="tabpanel" id={`settings-${tab}-panel`} aria-labelledby={`settings-${tab}-tab`}>{body}</div>}

        <div className="modal-foot">
          {err ? <span className="error small">{err}</span> : null}
          {saved && !err ? <span className="muted small">Saved.</span> : null}
          <span className="spacer" />
          <button className="btn btn-xs" onClick={onClose}>
            Cancel
          </button>
          <button className="btn btn-xs btn-primary" disabled={busy || !s || tab === 'wallet' || tab === 'accounts' || tab === 'emails'} onClick={() => void save()}>
            Save settings
          </button>
        </div>
      </div>
    </div>
  )
}
