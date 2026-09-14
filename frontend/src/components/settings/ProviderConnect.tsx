import { useCallback, useEffect, useRef, useState } from 'react'
import { api, errMsg, optional, quiet } from '../../api'
import { asText } from '../../format'
import { DEFAULT_ACCOUNT, thisMachine, type NormalizedProvider } from '../ModelPicker'
import { StatusPill } from './fields'
import { KeyExpiry, clearKeyExpiry } from './KeyExpiry'
import type {
  ConnectResult,
  FoundKey,
  OllamaPull,
  ProviderAccount,
  ProviderSetup,
  ProviderStrategy,
  Settings,
} from '../../types'

declare global {
  interface Window {
    agentdesk?: { isElectron?: boolean; openExternal?: (url: string) => Promise<boolean> }
  }
}

/**
 * Open a URL in the user's default browser. Tries, in order: the Electron bridge,
 * the backend (which runs `open <url>` on the Mac), then a plain window.open.
 */
export type OpenOutcome = 'bridge' | 'backend' | 'window' | 'failed'

export async function openExternal(url: string | null | undefined): Promise<OpenOutcome> {
  if (!url) return 'failed'
  const bridge = window.agentdesk?.openExternal
  if (typeof bridge === 'function') {
    try {
      if (await bridge(url)) return 'bridge'
    } catch {
      /* fall through */
    }
  }
  try {
    const res = await api.openUrl(url)
    if (res?.ok) return 'backend'
  } catch {
    /* fall through */
  }
  try {
    const w = window.open(url, '_blank', 'noopener,noreferrer')
    if (w) return 'window'
  } catch {
    /* ignore */
  }
  return 'failed'
}

/** Heuristic: does this look like a pasted API key rather than a half-typed one? */
function looksLikeKey(v: string): boolean {
  const t = v.trim()
  return t.length >= 16 && !/\s/.test(t)
}

/**
 * Stricter than `looksLikeKey`, for a field that is *not* a key field: a long
 * single token with digits is a pasted secret, "MarketingTeam" is a name.
 */
function looksLikePastedKey(v: string): boolean {
  const t = v.trim()
  return looksLikeKey(t) && t.length >= 32 && /\d/.test(t) && /^[A-Za-z0-9_\-.:]+$/.test(t)
}

export function strip(name: string): string {
  return name.replace(/\s*\((local|offline)\)\s*$/i, '')
}

/** Turn a raw provider error into something a person can act on. */
function friendly(label: string, raw: string | null | undefined): string {
  const t = (raw || '').toLowerCase()
  if (/401|authentication|invalid api key|incorrect api key|unauthorized/.test(t))
    return `${label} rejected that key. Make sure you copied the whole key (no spaces) and that it has not been revoked.`
  if (/402|insufficient|quota|billing|credit/.test(t))
    return `${label} accepted the key but the account has no credit or quota. Add billing on the provider page, then press Connect again.`
  if (/403|permission/.test(t)) return `${label} says this key is not allowed to use the model. Check the key's permissions or project.`
  if (/429|rate/.test(t)) return `${label} is rate-limiting right now — the key is saved; try again in a minute.`
  if (/connect|timeout|timed out|network|dns|unreachable|all connection attempts/.test(t))
    return `Could not reach ${label}. Check your internet connection (or the base URL) and try again.`
  return raw || 'The key was saved but the test failed.'
}

/**
 * v5.0 §34.5 — where a key GrokPot found on this machine comes from, in words.
 * The backend sends `{source, masked, env?, label?}`; only the masked value is
 * ever rendered.
 */
export function foundKeySource(k: FoundKey): string {
  if (k.label) return k.label
  const src = (k.source || '').trim()
  if (k.env && /^(env|environment|shell)$/i.test(src || 'env')) return `${k.env} in your shell`
  if (/auth\.json$/i.test(src) || /^codex(_auth)?$/i.test(src)) return '~/.codex/auth.json'
  if (/^(env|environment|shell)$/i.test(src)) return 'an environment variable in your shell'
  return src || 'this machine'
}

type Phase =
  | { kind: 'idle' }
  | { kind: 'waiting' } // key page opened, waiting for a paste / sign-in
  | { kind: 'checking' }
  | { kind: 'ok'; result: ConnectResult }
  | { kind: 'error'; message: string }

export function ProviderConnect({
  provider,
  setup,
  settings,
  set,
  reloadModels,
  expanded,
  onToggle,
  pulls,
  autoStart = false,
  onOpenProvider,
}: {
  provider: NormalizedProvider
  setup: ProviderSetup | undefined
  settings: Settings
  set: (k: string, v: unknown) => void
  reloadModels: () => void
  expanded: boolean
  onToggle: () => void
  pulls: Record<string, OllamaPull>
  autoStart?: boolean
  /**
   * v5.0 (§34.6): open another provider's card — the OpenAI card's "use your
   * ChatGPT subscription instead" link. Absent when there is no such card.
   */
  onOpenProvider?: (id: string) => void
}) {
  const isLocal = provider.kind === 'local' || provider.needs === 'base_url'
  const connectKind = setup?.connect ?? provider.connect
  const keyUrl = setup?.key_url ?? provider.key_url ?? provider.signup_url
  // Rejected when the default key was rejected, or when every configured account was.
  const configuredAccounts = (provider.accounts ?? []).filter((a) => a.configured && a.enabled !== false)
  const rejected =
    provider.verified === false ||
    (configuredAccounts.length > 0 && configuredAccounts.every((a) => a.verified === false))
  const connected = provider.configured && provider.reachable !== false && !provider.error && !rejected
  const hasModels = provider.models.length > 0
  const [phase, setPhase] = useState<Phase>({ kind: 'idle' })
  const [key, setKey] = useState('')
  const [showSteps, setShowSteps] = useState(false)
  const [replace, setReplace] = useState(false)
  const [opened, setOpened] = useState<null | { outcome: OpenOutcome; url: string }>(null)
  /** v5.0 §34.5: masked keys already on this machine. null = not asked, or no endpoint. */
  const [found, setFound] = useState<FoundKey[] | null>(null)
  const inputRef = useRef<HTMLInputElement | null>(null)
  const timer = useRef<number | null>(null)
  const baseKey = `${provider.id}_base_url`
  const baseUrlDraft = asText(settings[baseKey])
  const label = strip(provider.name)

  // The key-paste debounce must not fire (and setState) after the tab is closed.
  useEffect(
    () => () => {
      if (timer.current != null) window.clearTimeout(timer.current)
      timer.current = null
    },
    [],
  )

  // A sign-in / pull that completes elsewhere shows up through /api/models.
  useEffect(() => {
    if (phase.kind === 'waiting' && connected && hasModels) {
      setPhase({
        kind: 'ok',
        result: { provider: provider.id, configured: true, ok: true, models_count: provider.models.length },
      })
    }
  }, [connected, hasModels, phase.kind, provider.id, provider.models.length])

  const submit = useCallback(
    async (value: string) => {
      setPhase({ kind: 'checking' })
      try {
        const res = await api.connectProvider(provider.id, { api_key: value.trim() })
        if (res.configured) clearKeyExpiry(provider.id)
        if (res.ok) {
          setPhase({ kind: 'ok', result: res })
          setKey('')
          setReplace(false)
          // Keep the draft in sync so a later "Save settings" cannot clear it.
          set(setup?.key_field ?? `${provider.id}_api_key`, '***')
        } else {
          setPhase({ kind: 'error', message: friendly(label, res.error) })
        }
      } catch (e) {
        setPhase({ kind: 'error', message: errMsg(e) })
      }
      reloadModels()
    },
    [provider.id, reloadModels, set, setup?.key_field, label],
  )

  /**
   * v5.0 §34.5: store a key the backend found on this machine. It goes through
   * the normal connect path (verify → save), so the feedback is the same as a
   * pasted key — and the key itself never reaches the browser.
   */
  const applyFoundKey = useCallback(
    async (source: string) => {
      setPhase({ kind: 'checking' })
      try {
        const res = await optional(api.useFoundKey(provider.id, source))
        if (!res) {
          setPhase({ kind: 'error', message: 'This backend cannot reuse a key it found yet.' })
          return
        }
        if (res.configured) clearKeyExpiry(provider.id)
        if (res.ok) {
          setPhase({ kind: 'ok', result: res })
          setKey('')
          setReplace(false)
          set(setup?.key_field ?? `${provider.id}_api_key`, '***')
        } else {
          setPhase({ kind: 'error', message: friendly(label, res.error) })
        }
      } catch (e) {
        setPhase({ kind: 'error', message: errMsg(e) })
      }
      reloadModels()
    },
    [provider.id, reloadModels, set, setup?.key_field, label],
  )

  /**
   * Keyed cloud providers only (§34.5): a base-URL provider has no key to find,
   * and neither has one that signs in.
   */
  const keyed = !isLocal && provider.needs !== null && provider.id !== 'mock'

  // Asked once, the first time the card opens — never on a collapsed card, so a
  // Models tab full of providers does not go looking through the machine.
  const askedFound = useRef(false)
  useEffect(() => {
    if (!expanded || !keyed || askedFound.current) return
    askedFound.current = true
    let live = true
    void optional(api.foundKeys(provider.id))
      .then((res) => {
        if (live && res?.length) setFound(res.filter((k) => k && typeof k.masked === 'string'))
      })
      .catch(() => undefined)
    return () => {
      live = false
    }
  }, [expanded, keyed, provider.id])

  const onKeyChange = (v: string) => {
    setKey(v)
    if (timer.current) window.clearTimeout(timer.current)
    if (looksLikeKey(v)) {
      timer.current = window.setTimeout(() => void submit(v), 500)
    }
  }

  const pasteFromClipboard = async () => {
    try {
      const text = await navigator.clipboard.readText()
      if (text && looksLikeKey(text)) {
        setKey(text.trim())
        void submit(text)
      } else {
        setPhase({ kind: 'error', message: 'Clipboard does not contain a key — copy it from the provider page first.' })
      }
    } catch {
      setPhase({ kind: 'error', message: 'Clipboard access was blocked — paste into the field instead.' })
      inputRef.current?.focus()
    }
  }

  const open = (url: string | null | undefined) => {
    if (!url) return
    setOpened({ outcome: 'window', url })
    void openExternal(url).then((outcome) => setOpened({ outcome, url }))
  }

  const startConnect = () => {
    if (!expanded) onToggle()
    open(keyUrl)
    setPhase({ kind: 'waiting' })
    setReplace(true)
    window.setTimeout(() => inputRef.current?.focus(), 50)
  }

  const startOauth = async () => {
    if (!expanded) onToggle()
    setPhase({ kind: 'waiting' })
    const res = await quiet(api.openrouterOauthStart())
    if (res?.url) open(res.url)
    else {
      // Older backend: fall back to the key page.
      open(keyUrl)
      setReplace(true)
    }
  }

  const detect = async () => {
    setPhase({ kind: 'checking' })
    try {
      const res = await api.connectProvider(provider.id, {
        base_url: baseUrlDraft || undefined,
      })
      if (res.ok) setPhase({ kind: 'ok', result: res })
      else if (res.configured && res.models_count === 0)
        setPhase({ kind: 'error', message: `${label} is running but has no models yet — download one below.` })
      else setPhase({ kind: 'error', message: res.error || `${label} is not running.` })
    } catch (e) {
      setPhase({ kind: 'error', message: errMsg(e) })
    }
    reloadModels()
  }

  const pull = (model: string) => {
    void quiet(api.ollamaPull(model))
  }

  // Deep link from the model picker's "Set up X…" row: start the flow immediately.
  const started = useRef(false)
  useEffect(() => {
    if (!autoStart || started.current || (connected && hasModels)) return
    started.current = true
    if (connectKind === 'oauth') void startOauth()
    else if (connectKind === 'install') {
      if (!provider.reachable) open(keyUrl)
      setPhase({ kind: 'waiting' })
    } else startConnect()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoStart])

  // ---- header action -------------------------------------------------------
  let action: JSX.Element
  if (connected && hasModels) {
    action = (
      <button
        className="btn btn-xs"
        onClick={(e) => {
          e.stopPropagation()
          if (!expanded) onToggle()
          setReplace(true)
          window.setTimeout(() => inputRef.current?.focus(), 50)
        }}
      >
        {isLocal ? 'Manage' : 'Replace key'}
      </button>
    )
  } else if (connectKind === 'oauth') {
    action = (
      <button
        className="btn btn-xs btn-primary"
        onClick={(e) => {
          e.stopPropagation()
          void startOauth()
        }}
      >
        Sign in with {label}
      </button>
    )
  } else if (connectKind === 'install') {
    action = (
      <button
        className="btn btn-xs btn-primary"
        onClick={(e) => {
          e.stopPropagation()
          if (provider.reachable) {
            if (!expanded) onToggle()
          } else {
            open(keyUrl)
            if (!expanded) onToggle()
            setPhase({ kind: 'waiting' })
          }
        }}
      >
        {provider.reachable ? 'Add a model' : `Install ${label}`}
      </button>
    )
  } else {
    action = (
      <button
        className="btn btn-xs btn-primary"
        onClick={(e) => {
          e.stopPropagation()
          startConnect()
        }}
      >
        Connect
      </button>
    )
  }

  const pill = !provider.configured
    ? { kind: 'off' as const, text: 'not connected' }
    : rejected
      ? { kind: 'err' as const, text: 'key rejected' }
    : provider.reachable === false
      ? { kind: 'warn' as const, text: isLocal ? 'not running' : 'unreachable' }
      : provider.error
        ? { kind: 'err' as const, text: 'error' }
        : { kind: 'ok' as const, text: 'connected' }

  const pullList = provider.id === 'ollama' ? Object.values(pulls) : []

  /**
   * Extra subscriptions only make sense for keyed cloud providers, and only on a
   * backend that reports accounts at all (§24 — older ones send nothing, and then
   * there is exactly one key and nothing to choose between).
   */
  const showAccounts =
    !isLocal &&
    provider.id !== 'mock' &&
    (provider.accounts.length > 1 || provider.accounts.some((a) => a.configured))

  return (
    <div className={`prov-card${expanded ? ' prov-card-open' : ''}`} data-provider={provider.id}>
      <div
        className="prov-head"
        role="button"
        tabIndex={0}
        onClick={onToggle}
        onKeyDown={(e) => {
          if (e.target !== e.currentTarget) return
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault()
            onToggle()
          }
        }}
        aria-expanded={expanded}
      >
        <span className="strong">{provider.name}</span>
        <StatusPill kind={pill.kind} title={provider.error ?? undefined}>
          {pill.text}
        </StatusPill>
        {provider.free_tier || setup?.free_tier ? <span className="chip chip-local">free tier</span> : null}
        {/* v5.1: how this provider bills — so the choice between a key and a subscription is visible. */}
        <span className="chip" title={isLocal ? 'Runs on this machine; nothing is billed.' : 'Billed per token by the provider, on the API key you paste.'}>
          {isLocal ? 'free · local' : 'pay per token'}
        </span>
        <span className="muted small">
          {hasModels ? `${provider.models.length} model${provider.models.length === 1 ? '' : 's'}` : ''}
        </span>
        <span className="spacer" />
        {action}
        <span className="muted" aria-hidden="true">
          {expanded ? '▾' : '▸'}
        </span>
      </div>

      {expanded ? (
        <div className="prov-body">
          {/* ---- cloud: paste-and-go ---- */}
          {!isLocal ? (
            <>
              {/* v5.0 §34.5: the OpenAI card says what OpenAI actually offers. */}
              {provider.id === 'anthropic' && onOpenProvider ? (
                <div className="muted small wrap cg-openai-line">
                  Pay per token with an API key below, or{' '}
                  <button className="link-btn cg-openai-link" onClick={() => onOpenProvider('claude')}>
                    use your Claude Pro/Max subscription instead
                  </button>
                  .
                </div>
              ) : null}
              {provider.id === 'openai' ? (
                <div className="muted small wrap cg-openai-line">
                  OpenAI doesn't offer OAuth for API keys — paste one below
                  {onOpenProvider ? (
                    <>
                      , or{' '}
                      <button className="link-btn cg-openai-link" onClick={() => onOpenProvider('chatgpt')}>
                        use your ChatGPT subscription instead
                      </button>
                      .
                    </>
                  ) : (
                    '.'
                  )}
                </div>
              ) : null}

              {phase.kind === 'waiting' ? (
                <div className="connect-wait">
                  {connectKind === 'oauth' ? (
                    <>
                      Finish signing in in your browser — the key comes back here automatically.
                      <button className="link-btn" onClick={() => setReplace(true)}>
                        or paste a key instead
                      </button>
                    </>
                  ) : (
                    <>
                      The {label} key page is open in your browser. Sign in, create a key, copy it,
                      then paste it below — it is saved and tested automatically.
                    </>
                  )}
                </div>
              ) : null}

              {!connected || replace ? (
                <div className="connect-row">
                  <input
                    ref={inputRef}
                    className="input mono"
                    type="password"
                    autoComplete="off"
                    spellCheck={false}
                    placeholder={setup?.key_hint ? `Paste key (${setup.key_hint})` : 'Paste API key'}
                    value={key}
                    onChange={(e) => onKeyChange(e.target.value)}
                    onPaste={(e) => {
                      const text = e.clipboardData.getData('text')
                      if (looksLikeKey(text)) {
                        e.preventDefault()
                        setKey(text.trim())
                        void submit(text)
                      }
                    }}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && key.trim()) void submit(key)
                    }}
                  />
                  <button className="btn btn-xs" onClick={() => void pasteFromClipboard()} title="Read the key from the clipboard">
                    Paste
                  </button>
                  <button className="btn btn-xs" onClick={() => open(keyUrl)} title={keyUrl ?? undefined}>
                    Open key page ↗
                  </button>
                </div>
              ) : null}

              {provider.configured ? <KeyExpiry
                provider={provider.id}
                label={label}
                expiresAt={provider.accounts.find(a => a.is_default || a.id === DEFAULT_ACCOUNT)?.key_expires_at}
              /> : null}

              {/* ---- v5.0 §34.5: a key that is already on this machine ---- */}
              {found?.length ? (
                <FoundKeys
                  found={found}
                  label={label}
                  busy={phase.kind === 'checking'}
                  onUse={applyFoundKey}
                />
              ) : null}
            </>
          ) : (
            /* ---- local: install / detect / pull ---- */
            <>
              <div className="connect-row">
                <input
                  className="input mono"
                  value={baseUrlDraft}
                  placeholder={provider.id === 'ollama' ? 'http://localhost:11434' : 'http://localhost:1234/v1'}
                  onChange={(e) => set(baseKey, e.target.value)}
                  aria-label={`${label} base URL`}
                />
                <button className="btn btn-xs" onClick={() => void detect()}>
                  Detect
                </button>
                <button className="btn btn-xs" onClick={() => open(keyUrl)}>
                  Download {label} ↗
                </button>
              </div>
              {provider.reachable === false ? (
                <div className="hint">
                  {label} is not running. Install it from the download page, open it once, then
                  press Detect.
                </div>
              ) : null}
              {provider.id === 'ollama' && provider.reachable ? (
                <div className="pull-block">
                  <div className="muted small">
                    {hasModels ? 'Download another model:' : 'No models yet — download one to get started:'}
                  </div>
                  <div className="chip-row">
                    {(setup?.recommended_models ?? ['llama3.2', 'qwen2.5:7b', 'gemma3', 'phi4-mini']).map((m) => {
                      const st = pulls[m]
                      const have = provider.models.some((x) => x.id === m || x.id.startsWith(m + ':'))
                      return (
                        <button
                          key={m}
                          className={`btn btn-xs${have ? ' btn-ghost' : ''}`}
                          disabled={have || st?.status === 'pulling'}
                          onClick={() => pull(m)}
                          title={have ? 'already installed' : `ollama pull ${m}`}
                        >
                          {have ? `✓ ${m}` : st?.status === 'pulling' ? `${m} ${Math.round((st.progress ?? 0) * 100)}%` : `↓ ${m}`}
                        </button>
                      )
                    })}
                    <PullCustom onPull={pull} />
                  </div>
                  {pullList
                    .filter((p) => p.status === 'error')
                    .map((p) => (
                      <div key={p.model} className="error small">
                        {p.model}: {p.error}
                      </div>
                    ))}
                </div>
              ) : null}
            </>
          )}

          {/* ---- where the key page is, as a real link that works everywhere ---- */}
          {keyUrl ? (
            <div className="open-line small">
              {opened ? (
                opened.outcome === 'failed' ? (
                  <span className="error">Could not open your browser automatically — </span>
                ) : (
                  <span className="muted">Opened in your browser — if nothing appeared, </span>
                )
              ) : (
                <span className="muted">Key page: </span>
              )}
              <a href={keyUrl} target="_blank" rel="noopener noreferrer" className="open-link">
                {opened ? 'click this link' : keyUrl.replace(/^https?:\/\//, '')}
              </a>
              {opened ? <span className="muted"> ({keyUrl.replace(/^https?:\/\//, '')})</span> : null}
              <button
                className="link-btn"
                title="Copy the address"
                onClick={() => {
                  void navigator.clipboard?.writeText(keyUrl).catch(() => undefined)
                }}
              >
                copy
              </button>
            </div>
          ) : null}

          {/* ---- status line ---- */}
          {phase.kind === 'checking' ? <div className="muted small">Checking…</div> : null}
          {phase.kind === 'ok' ? (
            <div className="ok small">
              ✓ Connected — {phase.result.models_count} model{phase.result.models_count === 1 ? '' : 's'} available
              {phase.result.latency_ms != null ? ` · ${phase.result.latency_ms} ms` : ''}
            </div>
          ) : null}
          {phase.kind === 'error' ? <div className="error small wrap">{phase.message}</div> : null}
          {phase.kind === 'idle' && provider.configured && (rejected || provider.error) ? (
            <div className="error small wrap">{friendly(label, provider.verify_error || provider.error)}</div>
          ) : null}

          {/* ---- v3.3 §24: one row per subscription ---- */}
          {showAccounts ? (
            <AccountsBlock
              provider={provider}
              label={label}
              keyHint={setup?.key_hint ?? null}
              set={set}
              reloadModels={reloadModels}
            />
          ) : null}

          {setup?.notes ? <div className="hint">{setup.notes}</div> : null}
          {setup?.steps?.length ? (
            <div className="steps-toggle">
              <button className="link-btn" onClick={() => setShowSteps((s) => !s)}>
                {showSteps ? 'Hide steps' : 'Show step-by-step'}
              </button>
              {showSteps ? (
                <ol className="setup-steps">
                  {setup.steps.map((s, i) => (
                    <li key={i}>{s}</li>
                  ))}
                </ol>
              ) : null}
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  )
}

// ---------------------------------------------------------------------------
// v5.0 §34.5 — keys already on this machine
// ---------------------------------------------------------------------------

/**
 * The masked keys `GET /api/providers/{id}/found-keys` reported, each with where
 * it came from and a *Use* button that stores it through the normal connect path.
 * Only `masked` is ever rendered — the value itself never leaves the backend.
 */
export function FoundKeys({
  found,
  label,
  busy,
  onUse,
}: {
  found: FoundKey[]
  /** Provider display name, already stripped of "(local)". */
  label: string
  busy: boolean
  onUse: (source: string) => Promise<void>
}) {
  return (
    <div className="cg-found">
      <div className="cg-found-head">
        <span className="lbl">Use a key from this {thisMachine()}</span>
        <span className="muted small">
          {found.length} found · only the last few characters are shown
        </span>
      </div>
      <ul className="cg-found-list">
        {found.map((k, i) => (
          <li key={`${k.source}:${i}`} className="cg-found-row">
            <code className="mono cg-found-key ellipsis">{k.masked}</code>
            <span className="muted small ellipsis cg-found-src">{foundKeySource(k)}</span>
            <span className="spacer" />
            <button
              className="btn btn-xs"
              disabled={busy}
              onClick={() => void onUse(k.source)}
              title="Save and test this key"
            >
              Use
            </button>
          </li>
        ))}
      </ul>
      <div className="muted small wrap">
        GrokPot found these where {label} tools keep them. The key stays on the backend — it is
        verified and saved exactly like one you paste.
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// v3.3 §24 — accounts (several subscriptions per provider)
// ---------------------------------------------------------------------------

const STRATEGY_OPTIONS: { value: ProviderStrategy; label: string; help: string }[] = [
  {
    value: 'failover',
    label: 'Failover on rate limits / no credit',
    help: 'Starts on the default account and retries on the next enabled one when the provider reports a rate limit, a quota or no credit.',
  },
  {
    value: 'round_robin',
    label: 'Round-robin',
    help: 'Spreads calls evenly over every enabled account. A model that names an account still uses that one.',
  },
  {
    value: 'default',
    label: 'Default account only',
    help: 'Never switches. Extra subscriptions are used only by models picked as “Provider · Label”.',
  },
]

type Msg = { kind: 'ok' | 'err' | 'note'; text: string } | null

function accountPill(a: ProviderAccount): { kind: 'ok' | 'warn' | 'err' | 'off'; text: string } {
  if (!a.configured) return { kind: 'off', text: 'no key' }
  if (!a.enabled) return { kind: 'off', text: 'disabled' }
  if (a.verified === false) return { kind: 'err', text: 'key rejected' }
  if (a.verified === true) return { kind: 'ok', text: 'verified' }
  return { kind: 'warn', text: 'untested' }
}

/** Account ids are `[a-z0-9-]{1,32}`, unique per provider and never `default`. */
export function slugForAccount(label: string, taken: Set<string>): string {
  const base =
    label
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, '-')
      .replace(/^-+|-+$/g, '')
      .slice(0, 32)
      .replace(/-+$/, '') || 'account'
  let slug = base === DEFAULT_ACCOUNT ? 'account' : base
  let n = 2
  while (taken.has(slug)) {
    const suffix = `-${n++}`
    slug = `${base.slice(0, 32 - suffix.length)}${suffix}`
  }
  return slug
}

function AccountsBlock({
  provider,
  label,
  keyHint,
  set,
  reloadModels,
}: {
  provider: NormalizedProvider
  /** Provider display name, already stripped of "(local)". */
  label: string
  keyHint: string | null
  set: (k: string, v: unknown) => void
  reloadModels: () => void
}) {
  const [adding, setAdding] = useState(false)
  const [banner, setBanner] = useState<Msg>(null)
  const [stratBusy, setStratBusy] = useState(false)
  const [stratErr, setStratErr] = useState<string | null>(null)
  const accounts = provider.accounts
  const strategy = provider.strategy ?? 'failover'
  const isOpenRouter = provider.id === 'openrouter'

  /**
   * Every change lands in `settings.provider_accounts` on the backend, so pull the
   * (redacted) settings back into the modal's draft: pressing Save later must not
   * post a list captured before the change and undo it. Stored keys read back as
   * "***" and `update_settings` matches them by provider + id.
   */
  const changed = useCallback(async () => {
    const fresh = await quiet(api.settings())
    if (fresh) {
      if (fresh.provider_accounts !== undefined) set('provider_accounts', fresh.provider_accounts)
      if (fresh.provider_strategy !== undefined) set('provider_strategy', fresh.provider_strategy)
    }
    reloadModels()
  }, [reloadModels, set])

  const pickStrategy = async (value: ProviderStrategy) => {
    setStratBusy(true)
    setStratErr(null)
    try {
      const res = await optional(api.setProviderStrategy(provider.id, value))
      if (!res) setStratErr('Choosing a strategy needs a newer backend.')
      else await changed()
    } catch (e) {
      setStratErr(errMsg(e))
    } finally {
      setStratBusy(false)
    }
  }

  const taken = new Set<string>([DEFAULT_ACCOUNT, ...accounts.map((a) => a.id)])
  const help = STRATEGY_OPTIONS.find((o) => o.value === strategy)?.help ?? ''
  const usable = accounts.filter((a) => a.configured && a.enabled).length

  return (
    <div className="f1-acc">
      <div className="f1-acc-head">
        <span className="lbl">Accounts</span>
        <span className="muted small">
          {accounts.length} subscription{accounts.length === 1 ? '' : 's'}
          {usable > 1 ? ` · ${usable} in use` : ''}
        </span>
      </div>

      <ul className="f1-acc-list">
        {accounts.map((a) => (
          <AccountRow
            key={a.id}
            provider={provider}
            providerLabel={label}
            account={a}
            isOpenRouter={isOpenRouter}
            onChanged={changed}
            report={setBanner}
          />
        ))}
      </ul>

      {banner ? (
        <div className={`small wrap ${banner.kind === 'err' ? 'error' : banner.kind === 'ok' ? 'ok' : 'muted'}`}>
          {banner.text}
        </div>
      ) : null}

      {adding ? (
        <AddAccount
          provider={provider}
          providerLabel={label}
          keyHint={keyHint}
          taken={taken}
          count={accounts.length}
          isOpenRouter={isOpenRouter}
          onChanged={changed}
          onClose={() => setAdding(false)}
        />
      ) : (
        <button
          className="btn btn-xs"
          onClick={() => {
            setBanner(null)
            setAdding(true)
          }}
        >
          + Add another subscription
        </button>
      )}

      {accounts.length > 1 ? (
        <div className="f1-acc-strategy">
          <label className="lbl" htmlFor={`f1-strat-${provider.id}`}>
            Strategy
          </label>
          <select
            id={`f1-strat-${provider.id}`}
            className="select"
            value={strategy}
            disabled={stratBusy}
            onChange={(e) => void pickStrategy(e.target.value as ProviderStrategy)}
          >
            {STRATEGY_OPTIONS.map((o) => (
              <option key={o.value} value={o.value}>
                {o.label}
              </option>
            ))}
          </select>
          <div className="muted small wrap f1-acc-help">{stratErr ?? help}</div>
        </div>
      ) : null}
    </div>
  )
}

function AccountRow({
  provider,
  providerLabel,
  account,
  isOpenRouter,
  onChanged,
  report,
}: {
  provider: NormalizedProvider
  providerLabel: string
  account: ProviderAccount
  isOpenRouter: boolean
  onChanged: () => Promise<void>
  report: (m: Msg) => void
}) {
  const [busy, setBusy] = useState(false)
  const [confirming, setConfirming] = useState(false)
  const [msg, setMsg] = useState<Msg>(null)
  const isDefault = account.is_default || account.id === DEFAULT_ACCOUNT
  const pill = accountPill(account)

  const test = async () => {
    setBusy(true)
    setMsg(null)
    try {
      const res = await optional(api.testProviderAccount(provider.id, account.id))
      if (!res) setMsg({ kind: 'err', text: 'Testing one account needs a newer backend.' })
      else if (res.ok)
        setMsg({ kind: 'ok', text: `✓ works${res.latency_ms != null ? ` · ${res.latency_ms} ms` : ''}` })
      else setMsg({ kind: 'err', text: friendly(providerLabel, res.error) })
      if (res) await onChanged()
    } catch (e) {
      setMsg({ kind: 'err', text: errMsg(e) })
    } finally {
      setBusy(false)
    }
  }

  const toggle = async () => {
    setBusy(true)
    setMsg(null)
    try {
      const res = await optional(api.updateProviderAccount(provider.id, account.id, { enabled: !account.enabled }))
      if (!res) setMsg({ kind: 'err', text: 'Switching an account off needs a newer backend.' })
      else await onChanged()
    } catch (e) {
      setMsg({ kind: 'err', text: errMsg(e) })
    } finally {
      setBusy(false)
    }
  }

  const remove = async () => {
    setBusy(true)
    setMsg(null)
    try {
      const res = await optional(api.deleteProviderAccount(provider.id, account.id))
      if (!res) {
        setMsg({ kind: 'err', text: 'Removing an account needs a newer backend.' })
        return
      }
      const n = res.rewritten ?? 0
      clearKeyExpiry(provider.id, account.id)
      // The row disappears with the next /api/models, so this note belongs upstairs.
      report({
        kind: 'note',
        text:
          n > 0
            ? `Removed “${account.label}” — ${n} model setting${n === 1 ? '' : 's'} now point at the default account.`
            : `Removed “${account.label}”.`,
      })
      setConfirming(false)
      await onChanged()
    } catch (e) {
      setMsg({ kind: 'err', text: errMsg(e) })
    } finally {
      setBusy(false)
    }
  }

  const signIn = async () => {
    setBusy(true)
    setMsg(null)
    const res = await quiet(api.openrouterOauthStartFor(account.id))
    setBusy(false)
    if (res?.url) {
      void openExternal(res.url)
      setMsg({ kind: 'note', text: 'Finish signing in in your browser — the key lands in this account.' })
    } else {
      setMsg({ kind: 'err', text: 'Signing in for one account needs a newer backend.' })
    }
  }

  return (
    <li className={`f1-acc-row${account.enabled ? '' : ' f1-acc-row-off'}`}>
      <div className="f1-acc-main">
        <span className="strong ellipsis f1-acc-name" title={`id: ${account.id}`}>
          {account.label}
        </span>
        <code className="mono small f1-acc-key ellipsis">
          {account.masked_key || (account.configured ? 'stored' : '—')}
        </code>
        <StatusPill kind={pill.kind} title={account.verify_error ?? undefined}>
          {pill.text}
        </StatusPill>
        <span className="spacer" />
        <button className="btn btn-xs" disabled={busy || !account.configured} onClick={() => void test()}>
          Test
        </button>
        {isOpenRouter && !isDefault ? (
          <button className="btn btn-xs" disabled={busy} onClick={() => void signIn()} title="Re-authorise this account">
            Sign in
          </button>
        ) : null}
        {isDefault ? null : (
          <button className="btn btn-xs" disabled={busy} onClick={() => void toggle()}>
            {account.enabled ? 'Disable' : 'Enable'}
          </button>
        )}
        {isDefault ? (
          <span className="muted small" title="This is the provider's own key — replace it above.">
            provider key
          </span>
        ) : confirming ? (
          <>
            <button className="btn btn-xs btn-danger" disabled={busy} onClick={() => void remove()}>
              Really remove
            </button>
            <button className="btn btn-xs" disabled={busy} onClick={() => setConfirming(false)}>
              Keep
            </button>
          </>
        ) : (
          <button className="btn btn-xs btn-danger" disabled={busy} onClick={() => setConfirming(true)}>
            Remove
          </button>
        )}
      </div>
      {!isDefault && account.configured ? <KeyExpiry
        provider={provider.id}
        account={account.id}
        label={`${providerLabel} ${account.label}`}
        expiresAt={account.key_expires_at}
      /> : null}
      {confirming && !isDefault ? (
        <div className="muted small wrap">
          Models set to “{providerLabel} · {account.label}” move back to the default account.
        </div>
      ) : null}
      {msg ? (
        <div className={`small wrap ${msg.kind === 'err' ? 'error' : msg.kind === 'ok' ? 'ok' : 'muted'}`}>
          {msg.text}
        </div>
      ) : null}
    </li>
  )
}

function AddAccount({
  provider,
  providerLabel,
  keyHint,
  taken,
  count,
  isOpenRouter,
  onChanged,
  onClose,
}: {
  provider: NormalizedProvider
  providerLabel: string
  keyHint: string | null
  taken: Set<string>
  count: number
  isOpenRouter: boolean
  onChanged: () => Promise<void>
  onClose: () => void
}) {
  const [name, setName] = useState('')
  const [key, setKey] = useState('')
  const [phase, setPhase] = useState<
    { kind: 'idle' } | { kind: 'checking' } | { kind: 'ok' | 'error' | 'waiting'; message: string }
  >({ kind: 'idle' })
  const timer = useRef<number | null>(null)
  const inputRef = useRef<HTMLInputElement | null>(null)
  const fallback = `Account ${count + 1}`

  useEffect(
    () => () => {
      if (timer.current != null) window.clearTimeout(timer.current)
      timer.current = null
    },
    [],
  )

  const submit = async (value: string) => {
    const label = name.trim() || fallback
    setPhase({ kind: 'checking' })
    try {
      const res = await optional(
        api.addProviderAccount(provider.id, {
          id: slugForAccount(label, taken),
          label,
          api_key: value.trim(),
        }),
      )
      if (!res) {
        setPhase({ kind: 'error', message: 'Extra subscriptions need a newer backend.' })
        return
      }
      // The account exists either way — a failed ping only means it is unverified.
      await onChanged()
      if (res.ok) {
        setKey('')
        setName('')
        setPhase({
          kind: 'ok',
          message: `✓ ${res.account.label || label} added${
            res.models_count != null ? ` — ${res.models_count} models` : ''
          }`,
        })
      } else {
        setPhase({ kind: 'error', message: friendly(providerLabel, res.error) })
      }
    } catch (e) {
      setPhase({ kind: 'error', message: errMsg(e) })
    }
  }

  const onKeyChange = (v: string) => {
    setKey(v)
    if (timer.current != null) window.clearTimeout(timer.current)
    if (looksLikeKey(v)) timer.current = window.setTimeout(() => void submit(v), 500)
  }

  const pasteFromClipboard = async () => {
    try {
      const text = await navigator.clipboard.readText()
      if (text && looksLikeKey(text)) {
        setKey(text.trim())
        await submit(text)
      } else {
        setPhase({ kind: 'error', message: 'Clipboard does not contain a key — copy it from the provider page first.' })
      }
    } catch {
      setPhase({ kind: 'error', message: 'Clipboard access was blocked — paste into the field instead.' })
      inputRef.current?.focus()
    }
  }

  /**
   * OpenRouter's callback stores the key into whichever account the start call
   * named, so the account has to exist first. An empty-key create is refused by
   * some backends — the flow still works there once the callback lands.
   */
  const signIn = async () => {
    const label = name.trim() || fallback
    const slug = slugForAccount(label, taken)
    setPhase({ kind: 'checking' })
    const created = await quiet(api.addProviderAccount(provider.id, { id: slug, label, api_key: '' }))
    const started = await quiet(api.openrouterOauthStartFor(slug))
    await onChanged()
    if (started?.url) {
      void openExternal(started.url)
      setPhase({
        kind: 'waiting',
        message: `Finish signing in in your browser — the key lands in “${label}”.`,
      })
    } else {
      setPhase({
        kind: 'error',
        message: created
          ? 'Signing in for a second account needs a newer backend — paste a key for it instead.'
          : 'Extra subscriptions need a newer backend.',
      })
    }
  }

  return (
    <div className="f1-acc-add">
      <div className="f1-acc-add-row">
        <input
          className="input f1-acc-add-name"
          autoFocus
          placeholder="Name (e.g. Work)"
          title={`Left empty this subscription is called “${fallback}”.`}
          value={name}
          onChange={(e) => setName(e.target.value)}
          onPaste={(e) => {
            // A key pasted into the name box goes where it belongs, in the clear
            // for no longer than it takes to read the clipboard.
            const text = e.clipboardData.getData('text')
            if (looksLikePastedKey(text)) {
              e.preventDefault()
              setKey(text.trim())
              void submit(text)
            }
          }}
          aria-label={`Name for the new ${providerLabel} subscription`}
        />
        <input
          ref={inputRef}
          className="input mono"
          type="password"
          autoComplete="off"
          spellCheck={false}
          placeholder={keyHint ? `Paste key (${keyHint})` : 'Paste API key'}
          value={key}
          onChange={(e) => onKeyChange(e.target.value)}
          onPaste={(e) => {
            const text = e.clipboardData.getData('text')
            if (looksLikeKey(text)) {
              e.preventDefault()
              setKey(text.trim())
              void submit(text)
            }
          }}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && key.trim()) void submit(key)
          }}
          aria-label={`API key for the new ${providerLabel} subscription`}
        />
        <button className="btn btn-xs" onClick={() => void pasteFromClipboard()} title="Read the key from the clipboard">
          Paste
        </button>
        <button className="btn btn-xs" onClick={onClose}>
          {phase.kind === 'ok' ? 'Done' : 'Cancel'}
        </button>
      </div>
      {isOpenRouter ? (
        <button className="link-btn" onClick={() => void signIn()}>
          Sign in with OpenRouter for this account
        </button>
      ) : null}
      <div className="muted small wrap">
        A second key on the same provider — a work subscription, a spare account, another team's
        credits. Paste it and it is saved and tested straight away.
      </div>
      {phase.kind === 'checking' ? <div className="muted small">Checking…</div> : null}
      {phase.kind === 'ok' ? <div className="ok small wrap">{phase.message}</div> : null}
      {phase.kind === 'waiting' ? <div className="connect-wait">{phase.message}</div> : null}
      {phase.kind === 'error' ? <div className="error small wrap">{phase.message}</div> : null}
    </div>
  )
}

function PullCustom({ onPull }: { onPull: (m: string) => void }) {
  const [v, setV] = useState('')
  return (
    <span className="pull-custom">
      <input
        className="input mono input-xs"
        placeholder="other model…"
        value={v}
        onChange={(e) => setV(e.target.value)}
        onKeyDown={(e) => {
          if (e.target !== e.currentTarget) return
          if (e.key === 'Enter' && v.trim()) {
            onPull(v.trim())
            setV('')
          }
        }}
      />
    </span>
  )
}
