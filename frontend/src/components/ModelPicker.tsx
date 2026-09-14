import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, errMsg, quiet } from '../api'
import type {
  ModelInfo,
  ModelsResponse,
  ProviderAccount,
  ProviderConnect,
  ProviderKind,
  ProviderModels,
  ProviderNeeds,
  ProviderStrategy,
  Tier,
} from '../types'

// ---------------------------------------------------------------------------
// Normalisation — accepts the SPEC-v2 A3 payload and the older v1 shape.
// ---------------------------------------------------------------------------

export interface NormalizedProvider {
  id: string
  name: string
  kind: ProviderKind
  configured: boolean
  reachable: boolean | null
  error: string | null
  needs: ProviderNeeds
  signup_url: string | null
  key_url: string | null
  connect: ProviderConnect
  free_tier: boolean
  verified: boolean | null
  verify_error: string | null
  models: ModelInfo[]
  cached_at: string | null
  /**
   * v3.3 (§24) — one entry per subscription, `default` (the legacy single key)
   * first. Empty on backends that do not report accounts yet, which is what the
   * whole UI treats as "one key, no account picking".
   */
  accounts: ProviderAccount[]
  /** How the backend spreads calls over those accounts; null = not reported. */
  strategy: ProviderStrategy | null
}

const LOCAL_PROVIDERS = new Set(['ollama', 'lmstudio'])

/** SPEC-v3 §30 — the provider id of the built-in llama.cpp engine. */
export const BUILTIN_PROVIDER = 'local'

/** SPEC-v3 §34 (v5.0) — the provider that signs in to a ChatGPT subscription. */
export const CHATGPT_PROVIDER = 'chatgpt'

const STRATEGIES: ProviderStrategy[] = ['failover', 'round_robin', 'default']

/** The account id the plain `provider:model` spec means. */
export const DEFAULT_ACCOUNT = 'default'

/** SPEC-v3 §30 — the UI says "this Mac" on a Mac and "this computer" elsewhere. */
export function isMac(): boolean {
  return typeof navigator !== 'undefined' && /mac/i.test(navigator.platform)
}

export function thisMachine(): string {
  return isMac() ? 'Mac' : 'computer'
}

/** The v3.8 provider that runs GGUF models inside GrokPot (SPEC-v3 §30). */
export function isBuiltin(p: Pick<NormalizedProvider, 'id' | 'connect'>): boolean {
  return p.id === BUILTIN_PROVIDER || p.connect === 'builtin'
}

function normalizeAccounts(list: ProviderAccount[] | undefined): ProviderAccount[] {
  if (!Array.isArray(list)) return []
  const out: ProviderAccount[] = []
  const seen = new Set<string>()
  for (const raw of list) {
    const id = typeof raw.id === 'string' ? raw.id.trim() : ''
    if (!id || seen.has(id)) continue
    seen.add(id)
    const isDefault = raw.is_default === true || id === DEFAULT_ACCOUNT
    out.push({
      ...raw,
      id,
      label: raw.label || (isDefault ? 'Default' : id),
      is_default: isDefault,
      configured: raw.configured === true,
      // `enabled` is opt-out: anything but an explicit false counts as on.
      enabled: raw.enabled !== false,
    })
  }
  // The default account always reads first, whatever order the backend sent.
  return out.sort((a, b) => Number(b.is_default) - Number(a.is_default))
}

/**
 * v5.0 (§34.6): "ChatGPT (Codex)" is the card's name, but a button reads
 * "Sign in with ChatGPT" — the Codex part is how, not what.
 */
export function signinName(p: Pick<NormalizedProvider, 'id' | 'name'>): string {
  if (p.id === CHATGPT_PROVIDER) return 'ChatGPT'
  if (p.id === 'claude') return 'Claude'
  return p.name.replace(/\s*\((codex|local|offline)\)\s*$/i, '')
}

export function providerTitle(id: string): string {
  const known: Record<string, string> = {
    anthropic: 'Anthropic',
    openai: 'OpenAI',
    // v5.0 (§34): the ChatGPT subscription, reached through OpenAI's Codex CLI.
    chatgpt: 'ChatGPT (Codex)',
    // v5.1: the Claude subscription, reached through the Claude Code CLI.
    claude: 'Claude (subscription)',
    openrouter: 'OpenRouter',
    // v4.0 (§32.4): one key for 200+ models, OpenAI-compatible.
    vercel: 'Vercel AI Gateway',
    gemini: 'Google Gemini',
    groq: 'Groq',
    xai: 'xAI',
    mistral: 'Mistral',
    deepseek: 'DeepSeek',
    ollama: 'Ollama',
    lmstudio: 'LM Studio',
    local: 'Built-in (llama.cpp)',
    custom: 'Custom',
    mock: 'Mock',
  }
  return known[id] ?? id.replace(/[_-]+/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase())
}

export function normalizeProvider(p: ProviderModels): NormalizedProvider {
  const id = p.id ?? p.provider ?? 'unknown'
  const models: ModelInfo[] = []
  const seen = new Set<string>()
  // v1 backends only exposed a tier map; surface those ids too.
  for (const m of Object.values(p.tiers ?? {})) {
    if (typeof m === 'string' && m && !seen.has(m)) {
      seen.add(m)
      models.push({ id: m, provider: id })
    }
  }
  for (const raw of p.models ?? []) {
    const info: ModelInfo = typeof raw === 'string' ? { id: raw, provider: id } : raw
    if (!info || typeof info.id !== 'string' || !info.id || seen.has(info.id)) continue
    seen.add(info.id)
    models.push({ ...info, provider: info.provider ?? id })
  }
  // v3.8 (§30): the built-in engine is local but needs neither a key nor a URL.
  const builtin = id === BUILTIN_PROVIDER
  // v5.0 (§34): so does the ChatGPT subscription — it signs in, it has no key.
  const signin = id === CHATGPT_PROVIDER || id === 'claude'
  return {
    id,
    name: p.name ?? p.label ?? providerTitle(id),
    kind: p.kind ?? (builtin || LOCAL_PROVIDERS.has(id) ? 'local' : 'cloud'),
    configured: Boolean(p.configured),
    reachable: p.reachable ?? null,
    error: p.error ?? null,
    needs:
      p.needs ?? (builtin || signin ? null : LOCAL_PROVIDERS.has(id) ? 'base_url' : 'api_key'),
    signup_url: p.signup_url ?? null,
    key_url: p.key_url ?? p.signup_url ?? null,
    connect:
      p.connect ??
      (builtin
        ? 'builtin'
        : signin
          ? 'signin'
          : LOCAL_PROVIDERS.has(id)
            ? 'install'
            : id === 'openrouter'
              ? 'oauth'
              : 'paste'),
    free_tier: Boolean(p.free_tier),
    verified: p.verified ?? null,
    verify_error: p.verify_error ?? null,
    models,
    cached_at: p.cached_at ?? null,
    accounts: normalizeAccounts(p.accounts),
    strategy: STRATEGIES.includes(p.strategy as ProviderStrategy)
      ? (p.strategy as ProviderStrategy)
      : null,
  }
}

export function normalizeProviders(models: ModelsResponse | null): NormalizedProvider[] {
  return (models?.providers ?? []).map(normalizeProvider)
}

// ---------------------------------------------------------------------------
// Model specs — `provider[@account]:model` (SPEC-v3 §24)
// ---------------------------------------------------------------------------

export interface ModelSpecParts {
  provider: string
  /** `default` whenever the spec carries no `@account` part. */
  account: string
  model: string
}

/**
 * Split `provider[@account]:model`. The `@account` part sits in the head, before
 * the first colon, so model ids that contain colons (`qwen2.5:7b`) or slashes
 * (`anthropic/claude-3.5-sonnet`) survive untouched.
 */
export function parseModelSpec(spec: string | null | undefined): ModelSpecParts | null {
  if (!spec) return null
  const i = spec.indexOf(':')
  if (i <= 0) return null
  const head = spec.slice(0, i)
  const model = spec.slice(i + 1)
  if (!model) return null
  const at = head.indexOf('@')
  if (at > 0) {
    return { provider: head.slice(0, at), account: head.slice(at + 1) || DEFAULT_ACCOUNT, model }
  }
  return { provider: head, account: DEFAULT_ACCOUNT, model }
}

/** Build a spec. The default account keeps the plain form, so nothing stored changes. */
export function modelSpec(providerId: string, accountId: string, modelId: string): string {
  return accountId && accountId !== DEFAULT_ACCOUNT
    ? `${providerId}@${accountId}:${modelId}`
    : `${providerId}:${modelId}`
}

/** The raw `@account` id of a spec, or null when it targets the default account. */
export function accountFromSpec(spec: string | null | undefined): string | null {
  const parts = parseModelSpec(spec)
  return parts && parts.account !== DEFAULT_ACCOUNT ? parts.account : null
}

/** Accounts worth offering in a picker: a key on file and not switched off. */
export function pickerAccounts(p: NormalizedProvider): ProviderAccount[] {
  return p.accounts.filter((a) => a.configured && a.enabled)
}

/** Human label for the `@account` part of a spec; null for the default account. */
export function accountLabel(
  provider: NormalizedProvider | null | undefined,
  accountId: string | null | undefined,
): string | null {
  if (!accountId || accountId === DEFAULT_ACCOUNT) return null
  const hit = provider?.accounts.find((a) => a.id === accountId)
  return hit?.label || accountId
}

export function findModelInfo(
  providers: NormalizedProvider[],
  spec: string,
): {
  provider: NormalizedProvider
  model: ModelInfo
  account: string
  accountLabel: string | null
} | null {
  const parts = parseModelSpec(spec)
  if (!parts) return null
  const provider = providers.find((p) => p.id === parts.provider)
  if (!provider) return null
  const model = provider.models.find((m) => m.id === parts.model)
  if (!model) return null
  return {
    provider,
    model,
    account: parts.account,
    accountLabel: accountLabel(provider, parts.account),
  }
}

export function fmtContext(n?: number | null): string | null {
  if (typeof n !== 'number' || !Number.isFinite(n) || n <= 0) return null
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(n % 1_000_000 === 0 ? 0 : 1)}M ctx`
  if (n >= 1000) return `${Math.round(n / 1000)}k ctx`
  return `${n} ctx`
}

function fmtPrice(n: number): string {
  if (n === 0) return '0'
  if (n < 0.01) return n.toFixed(4).replace(/0+$/, '')
  if (n < 1) return n.toFixed(3).replace(/0+$/, '')
  return n.toFixed(2).replace(/\.00$/, '')
}

export function fmtPricing(m: ModelInfo): string | null {
  const i = m.input_price_per_m
  const o = m.output_price_per_m
  if (typeof i !== 'number' && typeof o !== 'number') return null
  const parts: string[] = []
  if (typeof i === 'number') parts.push(`$${fmtPrice(i)} in`)
  if (typeof o === 'number') parts.push(`$${fmtPrice(o)} out`)
  return `${parts.join(' / ')} per M`
}

/** One-word reminder of what picking the plain provider spec does (SPEC-v3 §24). */
export function strategyNote(strategy: ProviderStrategy | null): string {
  if (strategy === 'round_robin') return 'round-robin over accounts'
  if (strategy === 'default') return 'this account only'
  return 'fails over to the others'
}

export function modelMeta(m: ModelInfo): string {
  return [fmtContext(m.context_length), fmtPricing(m)].filter(Boolean).join(' · ')
}

export function modelLabel(m: ModelInfo): string {
  return m.label && m.label !== m.id ? m.label : m.id
}

/**
 * "anthropic:claude-x" → a short human label using live catalog data.
 * A spec that names an account ("anthropic@work:claude-x") gains "· Work".
 */
export function describeModelSpec(
  spec: string | null | undefined,
  providers: NormalizedProvider[],
): string {
  if (!spec) return '—'
  const hit = findModelInfo(providers, spec)
  if (hit) {
    const name = modelLabel(hit.model)
    return hit.accountLabel ? `${name} · ${hit.accountLabel}` : name
  }
  const parts = parseModelSpec(spec)
  if (!parts) return spec
  return parts.account === DEFAULT_ACCOUNT ? parts.model : `${parts.model} · ${parts.account}`
}

// ---------------------------------------------------------------------------
// Picker
// ---------------------------------------------------------------------------

type Row =
  | { kind: 'value'; value: string; label: string; meta?: string; favKey?: string; note?: string }
  | { kind: 'setup'; provider: NormalizedProvider }

interface Section {
  key: string
  title: string
  note?: string
  rows: Row[]
  empty?: string
}

export interface ModelPickerProps {
  value: string
  models: ModelsResponse | null
  onChange: (value: string) => void
  disabled?: boolean
  /** Show the "Default (…)" row. */
  allowDefault?: boolean
  /** Show the "Auto (tier …)" row. */
  allowAuto?: boolean
  /** Agent tier, used to describe what Auto resolves to. */
  tier?: Tier | null
  /** Agent's resolved model, shown next to the current value. */
  resolved?: string | null
  /** Open Settings ▸ Models on a provider that still needs configuring. */
  onSetupProvider?: (providerId: string) => void
  /** Called after Refresh or a favourite toggle so the parent reloads /api/models. */
  onModelsChanged?: () => void
  id?: string
  /**
   * Id of the visible caption for this picker. The trigger is a button, which a
   * `<label for>` cannot address, so the caption is joined to the button's own
   * text to build the accessible name.
   */
  labelledBy?: string
  compact?: boolean
}

export function ModelPicker({
  value,
  models,
  onChange,
  disabled,
  allowDefault = true,
  allowAuto = true,
  tier,
  resolved,
  onSetupProvider,
  onModelsChanged,
  id,
  labelledBy,
  compact,
}: ModelPickerProps) {
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [active, setActive] = useState(0)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const wrapRef = useRef<HTMLDivElement | null>(null)
  const inputRef = useRef<HTMLInputElement | null>(null)
  const listRef = useRef<HTMLDivElement | null>(null)

  const providers = useMemo(() => normalizeProviders(models), [models])
  const favorites = useMemo(() => models?.favorites ?? [], [models])
  const tierModels = useMemo(() => models?.tier_models ?? {}, [models])
  const defaultSpec = models?.resolved_default || models?.default_model || null
  const autoSpec = tier ? tierModels[tier] || defaultSpec : defaultSpec

  const close = useCallback(() => {
    setOpen(false)
    setQuery('')
    setErr(null)
  }, [])

  // Click-outside + Escape.
  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) close()
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation()
        close()
      }
    }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey, true)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKey, true)
    }
  }, [open, close])

  useEffect(() => {
    if (open) inputRef.current?.focus()
  }, [open])

  // A save in flight disables the trigger; leaving the popover floating over a
  // dead control (with no way to dismiss it by clicking the trigger) is worse
  // than closing it.
  useEffect(() => {
    if (disabled && open) close()
  }, [disabled, open, close])

  const sections = useMemo<Section[]>(() => {
    const q = query.trim().toLowerCase()
    const matches = (...bits: (string | null | undefined)[]) =>
      !q || bits.some((b) => (b ?? '').toLowerCase().includes(q))

    const out: Section[] = []

    if (allowAuto) {
      const label = tier ? `Auto (tier: ${tier})` : 'Auto (per-agent tier)'
      const note = autoSpec ? `resolves to ${describeModelSpec(autoSpec, providers)}` : 'no tier mapping yet'
      if (matches('auto', label, note)) {
        out.push({
          key: 'auto',
          title: 'Auto',
          rows: [{ kind: 'value', value: 'auto', label, note }],
        })
      }
    }

    if (allowDefault) {
      const note = defaultSpec ? `resolves to ${describeModelSpec(defaultSpec, providers)}` : 'no default set'
      if (matches('default', note)) {
        out.push({
          key: 'default',
          title: 'Default',
          rows: [{ kind: 'value', value: 'default', label: 'Default', note }],
        })
      }
    }

    const favRows: Row[] = []
    for (const spec of favorites) {
      const hit = findModelInfo(providers, spec)
      const label = hit ? modelLabel(hit.model) : spec
      const base = hit ? hit.provider.name : (parseModelSpec(spec)?.provider ?? spec)
      const acct = hit ? hit.accountLabel : accountFromSpec(spec)
      const provName = acct ? `${base} · ${acct}` : base
      if (!matches(spec, label, provName, acct)) continue
      favRows.push({
        kind: 'value',
        value: spec,
        label,
        note: provName,
        meta: hit ? modelMeta(hit.model) : undefined,
        favKey: spec,
      })
    }
    if (favRows.length) out.push({ key: 'favorites', title: '★ Favorites', rows: favRows })

    const configured = providers.filter((p) => p.configured)
    const unconfigured = providers.filter((p) => !p.configured)

    for (const p of configured) {
      const accts = pickerAccounts(p)
      /**
       * One group per subscription once there is more than one (SPEC-v3 §26), and
       * also for a lone non-default account — there the plain `provider:model`
       * spec would point at a default account that has no key.
       */
      const perAccount = accts.length > 1 || (accts.length === 1 && !accts[0].is_default)
      const groups: (ProviderAccount | null)[] = perAccount ? accts : [null]

      for (const acct of groups) {
        const aid = acct?.id ?? DEFAULT_ACCOUNT
        const alabel = acct ? acct.label : null
        const rows: Row[] = []
        for (const m of p.models) {
          if (!matches(m.id, modelLabel(m), p.name, p.id, alabel)) continue
          const spec = modelSpec(p.id, aid, m.id)
          rows.push({
            kind: 'value',
            value: spec,
            label: modelLabel(m),
            meta: modelMeta(m),
            note: modelLabel(m) === m.id ? undefined : m.id,
            favKey: spec,
          })
        }
        if (!rows.length && q) continue
        // v3.8 (§30): the built-in engine starts itself on the first request, so
        // "not running" is never a reason to avoid it. v3.9 (§31): several of
        // its models can be loaded at once — /api/models tags those `loaded`.
        const builtin = isBuiltin(p)
        const loaded = builtin ? p.models.filter((m) => (m.tags ?? []).includes('loaded')).length : 0
        out.push({
          key: `p:${p.id}@${aid}`,
          title: alabel ? `${p.name} · ${alabel}` : p.name,
          note:
            p.reachable === false
              ? builtin
                ? 'engine not ready'
                : p.kind === 'local'
                  ? 'not running'
                  : 'unreachable'
              : p.error
                ? `error: ${p.error}`
                : [
                    p.models.length
                      ? `${p.models.length} model${p.models.length === 1 ? '' : 's'}`
                      : '',
                    builtin && p.models.length ? 'loads on first use' : '',
                    loaded > 0 ? `${loaded} running` : '',
                    acct?.is_default && accts.length > 1 ? strategyNote(p.strategy) : '',
                  ]
                    .filter(Boolean)
                    .join(' · ') || undefined,
          rows,
          empty:
            p.reachable === false && p.kind === 'local' && !builtin
              ? `Not running — start ${p.name.replace(/ \(local\)$/i, '')} and press Refresh.`
              : p.error
                ? p.error
                : builtin
                  ? 'No models downloaded yet — open Settings ▸ Models ▸ Built-in and pick one.'
                  : 'No models discovered yet — try Refresh.',
        })
      }
    }

    const setupRows: Row[] = unconfigured
      .filter((p) => matches(p.name, p.id))
      .map((p) => ({ kind: 'setup', provider: p }))
    if (setupRows.length) {
      out.push({ key: 'setup', title: 'Not connected — one click to add', rows: setupRows })
    }

    return out
  }, [query, allowAuto, allowDefault, tier, autoSpec, defaultSpec, favorites, providers])

  const flat = useMemo(() => sections.flatMap((s) => s.rows), [sections])

  useEffect(() => {
    setActive((i) => (i >= flat.length ? Math.max(0, flat.length - 1) : i))
  }, [flat.length])

  // Keep the active row in view.
  useEffect(() => {
    if (!open) return
    const el = listRef.current?.querySelector<HTMLElement>('[data-active="true"]')
    el?.scrollIntoView({ block: 'nearest' })
  }, [active, open])

  const commit = useCallback(
    (row: Row) => {
      if (row.kind === 'setup') {
        close()
        onSetupProvider?.(row.provider.id)
        return
      }
      close()
      if (row.value !== value) onChange(row.value)
    },
    [close, onChange, onSetupProvider, value],
  )

  const toggleFavorite = useCallback(
    async (spec: string) => {
      setBusy(true)
      setErr(null)
      const next = favorites.includes(spec)
        ? favorites.filter((f) => f !== spec)
        : [...favorites, spec]
      try {
        await api.saveSettings({ model_favorites: next })
        onModelsChanged?.()
      } catch (e) {
        setErr(errMsg(e))
      } finally {
        setBusy(false)
      }
    },
    [favorites, onModelsChanged],
  )

  const refresh = useCallback(async () => {
    setBusy(true)
    setErr(null)
    const res = await quiet(api.refreshModels())
    if (!res) setErr('Refresh is unavailable on this backend.')
    onModelsChanged?.()
    setBusy(false)
  }, [onModelsChanged])

  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault()
      setActive((i) => (flat.length ? (i + 1) % flat.length : 0))
    } else if (e.key === 'ArrowUp') {
      e.preventDefault()
      setActive((i) => (flat.length ? (i - 1 + flat.length) % flat.length : 0))
    } else if (e.key === 'Home') {
      e.preventDefault()
      setActive(0)
    } else if (e.key === 'End') {
      e.preventDefault()
      setActive(Math.max(0, flat.length - 1))
    } else if (e.key === 'Enter') {
      e.preventDefault()
      const row = flat[active]
      if (row) commit(row)
    } else if (e.key === 'Tab') {
      close()
    }
  }

  // ---- trigger label ----
  let triggerLabel: string
  let triggerNote: string | null = null
  if (value === 'auto') {
    triggerLabel = tier ? `Auto · ${tier}` : 'Auto'
    triggerNote = describeModelSpec(resolved ?? autoSpec, providers)
  } else if (value === 'default' || !value) {
    triggerLabel = 'Default'
    triggerNote = describeModelSpec(resolved ?? defaultSpec, providers)
  } else {
    // describeModelSpec appends "· Work" when the spec names an account (§24).
    const hit = findModelInfo(providers, value)
    triggerLabel = describeModelSpec(value, providers)
    triggerNote = hit ? hit.provider.name : parseModelSpec(value)?.provider ?? null
  }

  const noProviders = providers.length === 0

  let rowIndex = -1

  return (
    <div className={`mp${compact ? ' mp-compact' : ''}`} ref={wrapRef}>
      <button
        type="button"
        id={id}
        className="mp-trigger"
        disabled={disabled}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-labelledby={labelledBy && id ? `${labelledBy} ${id}` : undefined}
        onClick={() => (open ? close() : setOpen(true))}
      >
        <span className="mp-trigger-main ellipsis">{triggerLabel}</span>
        {triggerNote ? <span className="mp-trigger-note ellipsis">{triggerNote}</span> : null}
        <span className="mp-caret" aria-hidden="true">
          ▾
        </span>
      </button>

      {open ? (
        <div className="mp-pop" role="dialog">
          <div className="mp-search">
            <input
              ref={inputRef}
              className="input mp-input"
              placeholder="Search models…"
              value={query}
              onChange={(e) => {
                setQuery(e.target.value)
                setActive(0)
              }}
              onKeyDown={onKeyDown}
              aria-label="Search models"
              role="combobox"
              aria-expanded="true"
              aria-controls="mp-list"
            />
            <button
              type="button"
              className="btn btn-xs"
              disabled={busy}
              onClick={() => void refresh()}
              title="Re-discover models from every configured provider"
            >
              {busy ? '…' : 'Refresh'}
            </button>
          </div>

          {err ? <div className="mp-err error small">{err}</div> : null}

          <div className="mp-list" id="mp-list" role="listbox" ref={listRef}>
            {noProviders ? (
              <div className="empty small">
                No providers reported. Open Settings ▸ Models to add an API key.
              </div>
            ) : null}
            {!noProviders && flat.length === 0 ? (
              <div className="empty small">No model matches “{query}”.</div>
            ) : null}

            {sections.map((s) => (
              <div className="mp-group" key={s.key}>
                <div className="mp-group-head">
                  <span>{s.title}</span>
                  {s.note ? <span className="muted small">{s.note}</span> : null}
                </div>
                {s.rows.length === 0 ? (
                  <div className="mp-empty muted small">{s.empty ?? 'nothing here'}</div>
                ) : null}
                {s.rows.map((row) => {
                  rowIndex += 1
                  const i = rowIndex
                  const isActive = i === active
                  if (row.kind === 'setup') {
                    return (
                      <div
                        key={`setup:${row.provider.id}`}
                        className={`mp-row mp-row-setup${isActive ? ' mp-row-active' : ''}`}
                        data-active={isActive}
                        role="option"
                        aria-selected={false}
                        tabIndex={-1}
                        onMouseEnter={() => setActive(i)}
                        onClick={() => commit(row)}
                      >
                        <span className="mp-row-main">
                          {row.provider.connect === 'builtin'
                            ? `Run a model on this ${thisMachine()} (built-in)…`
                            : // v5.0 (§34.6): the subscription, not a key.
                              row.provider.connect === 'signin'
                              ? `Sign in with ${signinName(row.provider)} (uses your subscription)…`
                              : row.provider.connect === 'oauth'
                                ? `Sign in with ${row.provider.name}…`
                                : row.provider.connect === 'install'
                                  ? `Install ${row.provider.name.replace(/ \(local\)$/i, '')}…`
                                  : `Connect ${row.provider.name}…`}
                        </span>
                        <span className="muted small">
                          {row.provider.connect === 'builtin'
                            ? 'free · nothing to install'
                            : row.provider.connect === 'signin'
                              ? 'no API key · one browser sign-in'
                              : row.provider.connect === 'oauth'
                                ? 'no key needed'
                                : row.provider.connect === 'install'
                                  ? `runs on this ${thisMachine()}`
                                  : row.provider.free_tier
                                    ? 'free tier · paste a key'
                                    : 'paste a key'}
                        </span>
                      </div>
                    )
                  }
                  const selected = row.value === value
                  const fav = row.favKey ? favorites.includes(row.favKey) : false
                  return (
                    <div
                      key={`${s.key}|${row.value}`}
                      className={`mp-row${isActive ? ' mp-row-active' : ''}${selected ? ' mp-row-sel' : ''}`}
                      data-active={isActive}
                      role="option"
                      aria-selected={selected}
                      tabIndex={-1}
                      onMouseEnter={() => setActive(i)}
                      onClick={() => commit(row)}
                    >
                      <span className="mp-row-main ellipsis">{row.label}</span>
                      {row.note ? <span className="mp-row-note ellipsis">{row.note}</span> : null}
                      {row.meta ? <span className="mp-row-meta">{row.meta}</span> : null}
                      {row.favKey ? (
                        <button
                          type="button"
                          className={`mp-star${fav ? ' mp-star-on' : ''}`}
                          title={fav ? 'Remove from favourites' : 'Add to favourites'}
                          aria-label={fav ? 'Remove from favourites' : 'Add to favourites'}
                          disabled={busy}
                          onClick={(e) => {
                            e.stopPropagation()
                            void toggleFavorite(row.favKey as string)
                          }}
                        >
                          {fav ? '★' : '☆'}
                        </button>
                      ) : null}
                    </div>
                  )
                })}
              </div>
            ))}
          </div>
        </div>
      ) : null}
    </div>
  )
}
