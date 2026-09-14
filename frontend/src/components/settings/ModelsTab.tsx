import { useCallback, useEffect, useMemo, useState } from 'react'
import { api, quiet } from '../../api'
import { BUILTIN_PROVIDER, ModelPicker, normalizeProviders, thisMachine, type NormalizedProvider } from '../ModelPicker'
import { ChatGPTCard } from './ChatGPTCard'
import { ClaudeCard, CLAUDE_PROVIDER } from './ClaudeCard'
import { LocalModelsCard } from './LocalModelsCard'
import { ProviderConnect } from './ProviderConnect'
import {
  TIERS,
  type ChatGPTStatus,
  type ClaudeStatus,
  type CodexInstallEvent,
  type CustomProvider,
  type EngineInstall,
  type LocalDownload,
  type LocalPool,
  type LocalServer,
  type ModelsResponse,
  type OllamaPull,
  type ProviderSetup,
  type Settings,
  type Tier,
} from '../../types'

/** SPEC-v3 §34 — the provider that signs in to a ChatGPT subscription via Codex. */
const CHATGPT_PROVIDER = 'chatgpt'

const PREF_ORDER = [
  // v5.1: mirrors CLOUD_PREFERENCE — a Claude subscription beats the metered key.
  'claude',
  'anthropic',
  // v5.0 (§34.3): mirrors CLOUD_PREFERENCE — the ChatGPT subscription sits right
  // after Anthropic, ahead of the metered OpenAI key.
  CHATGPT_PROVIDER,
  'openai',
  'openrouter',
  // v4.0 (§32.4): mirrors CLOUD_PREFERENCE — the gateway right after OpenRouter.
  'vercel',
  'gemini',
  'groq',
  'xai',
  'mistral',
  'deepseek',
]

/** Stable empty defaults — a fresh `{}` per render would re-run the card's effects. */
const NO_DOWNLOADS: Record<string, LocalDownload> = {}
const NO_LINES: string[] = []
const NO_SERVERS: Record<string, LocalServer> = {}
const NO_LOGS: Record<string, string[]> = {}

const TIER_RE: Record<Tier, RegExp> = {
  frontier: /(opus|gpt-5(?!-mini|-nano)|o[13]-pro|-pro\b|large-latest|reasoner|grok-4|405b|70b-instruct)/i,
  standard: /(sonnet|gpt-5-mini|gpt-4\.1(?!-mini)|gpt-4o(?!-mini)|flash(?!-lite)|deepseek-chat|medium|grok-3(?!-mini))/i,
  fast: /(haiku|nano|mini|flash-lite|instant|8b|7b|small)/i,
  local: /.*/,
}

/**
 * Client-side stand-in for `providers/tiers.py: suggest_tier_models`. Used when
 * the backend does not send `suggested_tier_models` on /api/models.
 */
export function suggestTierModels(providers: NormalizedProvider[]): Record<string, string> {
  const out: Record<string, string> = {}
  const configured = providers.filter((p) => p.configured && p.models.length)
  const ordered = [
    ...PREF_ORDER.map((id) => configured.find((p) => p.id === id)).filter(
      (p): p is NormalizedProvider => Boolean(p),
    ),
    ...configured.filter((p) => !PREF_ORDER.includes(p.id) && p.kind !== 'local'),
  ]

  for (const tier of ['frontier', 'standard', 'fast'] as Tier[]) {
    for (const p of ordered) {
      const hit = p.models.find((m) => TIER_RE[tier].test(m.id))
      if (hit) {
        out[tier] = `${p.id}:${hit.id}`
        break
      }
    }
    if (!out[tier] && ordered.length && ordered[0].models.length) {
      out[tier] = `${ordered[0].id}:${ordered[0].models[0].id}`
    }
  }

  // v3.8 (§30.1): `tiers.LOCAL_PREFERENCE` is ("local", "ollama", "lmstudio"),
  // and within the built-in engine the first model tagged `tools` wins.
  const local =
    configured.find((p) => p.id === BUILTIN_PROVIDER) ??
    configured.find((p) => p.id === 'ollama') ??
    configured.find((p) => p.id === 'lmstudio') ??
    configured.find((p) => p.kind === 'local')
  if (local && local.models.length) {
    const pick =
      (local.id === BUILTIN_PROVIDER ? local.models.find((m) => m.tags?.includes('tools')) : undefined) ??
      local.models[0]
    out.local = `${local.id}:${pick.id}`
  }

  return out
}

function CustomProviderForm({
  settings,
  set,
}: {
  settings: Settings
  set: (k: string, v: unknown) => void
}) {
  const [open, setOpen] = useState(false)
  const [name, setName] = useState('')
  const [baseUrl, setBaseUrl] = useState('')
  const [apiKey, setApiKey] = useState('')
  const list = Array.isArray(settings.custom_providers) ? settings.custom_providers : []

  const add = () => {
    const slug =
      name
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, '-')
        .replace(/^-|-$/g, '') || `custom-${list.length + 1}`
    const entry: CustomProvider = { id: slug, name: name.trim(), base_url: baseUrl.trim(), api_key: apiKey }
    set('custom_providers', [...list, entry])
    setName('')
    setBaseUrl('')
    setApiKey('')
    setOpen(false)
  }

  return (
    <div className="custom-prov">
      {list.length ? (
        <ul className="bindings-list">
          {list.map((c, i) => (
            <li key={c.id ?? i}>
              <span className="chip">{c.id}</span>
              <span className="strong">{c.name}</span>
              <code className="mono ellipsis">{c.base_url}</code>
              <span className="spacer" />
              <button
                className="btn btn-xs btn-danger"
                onClick={() => set('custom_providers', list.filter((_, j) => j !== i))}
              >
                Remove
              </button>
            </li>
          ))}
        </ul>
      ) : null}
      {open ? (
        <div className="inline-form">
          <div className="row-2">
            <input
              className="input"
              placeholder="Name (e.g. Together)"
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
            <input
              className="input mono"
              placeholder="https://api.example.com/v1"
              value={baseUrl}
              onChange={(e) => setBaseUrl(e.target.value)}
            />
          </div>
          <input
            className="input mono"
            type="password"
            placeholder="API key (optional)"
            value={apiKey}
            onChange={(e) => setApiKey(e.target.value)}
          />
          <div className="row-right">
            <button className="btn btn-xs" onClick={() => setOpen(false)}>
              Cancel
            </button>
            <button
              className="btn btn-xs btn-primary"
              disabled={!name.trim() || !baseUrl.trim()}
              onClick={add}
            >
              Add provider
            </button>
          </div>
        </div>
      ) : (
        <button className="btn btn-xs" onClick={() => setOpen(true)}>
          + Add custom OpenAI-compatible provider
        </button>
      )}
    </div>
  )
}

export function ModelsTab({
  settings,
  set,
  models,
  reloadModels,
  focusProvider,
  autoConnect = false,
  pulls = {},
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
}: {
  settings: Settings
  set: (k: string, v: unknown) => void
  models: ModelsResponse | null
  reloadModels: () => void
  focusProvider?: string | null
  autoConnect?: boolean
  pulls?: Record<string, OllamaPull>
  /** v3.8 (§30): live state for the Built-in (llama.cpp) card. */
  providerTick?: number
  engineInstall?: EngineInstall | null
  downloads?: Record<string, LocalDownload>
  localServer?: LocalServer | null
  localServerLog?: string[]
  /** v3.9 (§31): the server pool — instances by model, budget/usage, logs by model. */
  localServers?: Record<string, LocalServer>
  localPool?: LocalPool | null
  localServerLogs?: Record<string, string[]>
  /** v5.0 (§34): live state for the ChatGPT (Codex) card. */
  chatgptStatus?: ChatGPTStatus | null
  codexInstall?: CodexInstallEvent | null
  codexInstallLog?: string[]
  /** v5.1: live state for the Claude (subscription) card. */
  claudeStatus?: ClaudeStatus | null
  claudeInstall?: CodexInstallEvent | null
  claudeInstallLog?: string[]
}) {
  const machine = thisMachine()
  const providers = useMemo(
    () =>
      normalizeProviders(models).filter(
        (p) => p.id !== 'mock' || String(settings.default_model ?? '').startsWith('mock'),
      ),
    [models, settings.default_model],
  )
  const [setups, setSetups] = useState<ProviderSetup[] | null>(null)
  const [expanded, setExpanded] = useState<string | null>(focusProvider ?? null)
  /** Only mention extra subscriptions on a backend that reports accounts (§24). */
  const multiAccount = useMemo(() => providers.some((p) => p.accounts.length > 0), [providers])
  /** v5.0 (§34.6): the OpenAI card may point at the ChatGPT card only if there is one. */
  const hasChatGPT = useMemo(() => providers.some((p) => p.id === CHATGPT_PROVIDER), [providers])
  const hasClaude = useMemo(() => providers.some((p) => p.id === CLAUDE_PROVIDER), [providers])
  const openProvider = useCallback((id: string) => {
    setExpanded(id)
    window.setTimeout(() => {
      document
        .querySelector<HTMLElement>(`[data-provider="${id}"]`)
        ?.scrollIntoView({ block: 'center' })
    }, 50)
  }, [])

  useEffect(() => {
    if (focusProvider) setExpanded(focusProvider)
  }, [focusProvider])

  useEffect(() => {
    let live = true
    void quiet(api.providerSetup()).then((res) => {
      if (live) setSetups(res ?? [])
    })
    return () => {
      live = false
    }
  }, [])

  // Scroll the requested provider into view when Settings is deep-linked.
  useEffect(() => {
    if (!focusProvider) return
    const el = document.querySelector<HTMLElement>(`[data-provider="${focusProvider}"]`)
    el?.scrollIntoView({ block: 'center' })
  }, [focusProvider, providers.length])

  const setupFor = useCallback(
    (id: string) => setups?.find((s) => s.id === id),
    [setups],
  )

  const tierModels: Record<string, string> = settings.tier_models ?? {}
  const suggest = () => {
    // `/api/models` calls this `tier_suggestions`; `suggested_tier_models` is the
    // older alias. Only fall back to the local heuristic when neither is there.
    const fromServer = models?.tier_suggestions ?? models?.suggested_tier_models
    const next =
      fromServer && Object.keys(fromServer).length ? fromServer : suggestTierModels(providers)
    set('tier_models', { ...tierModels, ...next })
  }

  return (
    <div className="tab-body">
      <div className="tab-head">
        <h3 className="section-title">Providers</h3>
        <span className="spacer" />
        <button
          className="btn btn-xs"
          onClick={() => {
            void quiet(api.refreshModels()).then(reloadModels)
          }}
        >
          Refresh all
        </button>
      </div>
      <div className="hint">
        Press <b>Connect</b> on a provider: the key page opens in your browser, and the key is saved
        and tested the moment you paste it. OpenRouter signs in with one click and needs no key at
        all. <b>Built-in</b> runs models on this {machine} with no install at all — press Set up and
        pick a model. Ollama and LM Studio also run on this {machine} — install, then Detect.
      </div>
      <div className="hint">
        <b>Two ways to pay.</b> Cards marked <i>pay per token</i> bill your API key per call (Anthropic,
        OpenAI, OpenRouter, Gemini…); cards marked <i>subscription</i> sign in to a plan you already
        pay for — <b>ChatGPT (Codex)</b> for ChatGPT Plus/Pro and <b>Claude (subscription)</b> for
        Claude Pro/Max — with no key and no per-token charge. Mix them freely: each agent picks its
        own model, and Auto prefers a signed-in subscription over a metered key.
      </div>
      {multiAccount ? (
        <div className="hint">
          Two subscriptions with the same provider? Open its card and add one under{' '}
          <b>Accounts</b>. Models then appear once per account in every picker (“Anthropic · Work”),
          and calls fail over between them when one runs out of credit.
        </div>
      ) : null}

      {providers.length === 0 ? (
        <div className="empty small">
          /api/models returned no providers. Older backends only list Anthropic, OpenAI and Ollama.
        </div>
      ) : (
        <div className="prov-grid">
          {providers.map((p) =>
            p.id === BUILTIN_PROVIDER ? (
              // v3.8 (§30.6): the built-in engine has its own card — install,
              // library, downloads and the server live there, not a key field.
              <LocalModelsCard
                key={p.id}
                provider={p}
                setup={setupFor(p.id)}
                settings={settings}
                set={set}
                reloadModels={reloadModels}
                expanded={expanded === p.id}
                onToggle={() => setExpanded((cur) => (cur === p.id ? null : p.id))}
                autoStart={autoConnect && focusProvider === p.id}
                engineInstall={engineInstall}
                downloads={downloads}
                localServer={localServer}
                localServerLog={localServerLog}
                localServers={localServers}
                localPool={localPool}
                localServerLogs={localServerLogs}
                providerTick={providerTick}
              />
            ) : p.id === CHATGPT_PROVIDER ? (
              // v5.0 (§34.6): signing in to a ChatGPT subscription through Codex
              // is an install plus a browser sign-in, not a key field.
              <ChatGPTCard
                key={p.id}
                provider={p}
                setup={setupFor(p.id)}
                settings={settings}
                set={set}
                reloadModels={reloadModels}
                expanded={expanded === p.id}
                onToggle={() => setExpanded((cur) => (cur === p.id ? null : p.id))}
                autoStart={autoConnect && focusProvider === p.id}
                chatgptStatus={chatgptStatus}
                codexInstall={codexInstall}
                codexInstallLog={codexInstallLog}
                providerTick={providerTick}
              />
            ) : p.id === CLAUDE_PROVIDER ? (
              // v5.1: the Claude subscription through the Claude Code CLI — an
              // install plus a terminal sign-in (or a pasted setup-token).
              <ClaudeCard
                key={p.id}
                provider={p}
                settings={settings}
                set={set}
                reloadModels={reloadModels}
                expanded={expanded === p.id}
                onToggle={() => setExpanded((cur) => (cur === p.id ? null : p.id))}
                claudeStatus={claudeStatus}
                claudeInstall={claudeInstall}
                claudeInstallLog={claudeInstallLog}
              />
            ) : (
              <ProviderConnect
                key={p.id}
                provider={p}
                setup={setupFor(p.id)}
                settings={settings}
                set={set}
                reloadModels={reloadModels}
                expanded={expanded === p.id}
                onToggle={() => setExpanded((cur) => (cur === p.id ? null : p.id))}
                autoStart={autoConnect && focusProvider === p.id}
                pulls={pulls}
                onOpenProvider={hasChatGPT || hasClaude ? openProvider : undefined}
              />
            ),
          )}
        </div>
      )}

      <CustomProviderForm settings={settings} set={set} />

      <h3 className="section-title">Tier mapping</h3>
      <div className="hint">
        Agents set to <code className="mono">auto</code> use the model mapped to their recommended
        tier.
      </div>
      {TIERS.map((tier) => (
        <div className="field-block" key={tier}>
          <span className="lbl">
            <span className={`chip chip-${tier}`}>{tier}</span>
          </span>
          <div className="field-ctl">
            <ModelPicker
              value={tierModels[tier] ?? ''}
              models={models}
              allowAuto={false}
              allowDefault={false}
              onChange={(v) => set('tier_models', { ...tierModels, [tier]: v })}
            />
          </div>
        </div>
      ))}
      <div className="row-right">
        <button className="btn btn-xs" onClick={suggest}>
          Suggest
        </button>
      </div>

      <h3 className="section-title">Default model</h3>
      <ModelPicker
        value={String(settings.default_model ?? '')}
        models={models}
        allowAuto={false}
        allowDefault={false}
        onChange={(v) => set('default_model', v)}
      />
      <div className="muted small">
        Agents with model “default” resolve to this. Current:{' '}
        <code className="mono">{String(settings.default_model ?? '—')}</code>
      </div>
    </div>
  )
}
