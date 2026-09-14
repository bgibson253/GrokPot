import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, errMsg, optional, quiet } from '../../api'
import { asText } from '../../format'
import { useConfirm } from '../ConfirmDialog'
import { modelLabel, thisMachine, type NormalizedProvider } from '../ModelPicker'
import { openExternal, type OpenOutcome } from './ProviderConnect'
import { Field, StatusPill } from './fields'
import type {
  ChatGPTSignin,
  ChatGPTStatus,
  CodexInstallEvent,
  ModelInfo,
  ProviderSetup,
  Settings,
} from '../../types'

/**
 * SPEC-v3 §34.6 (v5.0) — the `chatgpt` provider card in Settings ▸ Models.
 *
 * OpenAI has no OAuth that mints an API key for another app, so this card does
 * the one thing OpenAI *does* support: it signs in to the user's ChatGPT
 * subscription through OpenAI's own Codex CLI (`codex app-server`). One button,
 * one browser approval, no key pasted anywhere — the credentials stay in Codex's
 * store, GrokPot never reads them.
 *
 * Three body states, in the order a new user meets them: Codex missing (install
 * it, streaming npm's output), signed out (sign in, in the browser or with a
 * device code), signed in (the account, its models, sign out / restart). The
 * snapshot behind everything is `GET /api/chatgpt/status`, with the live
 * `chatgpt_status` event merged over it; `codex_install` lines stream into the
 * log box while npm runs.
 */

const DEFAULT_INSTALL_COMMAND = 'npm install -g @openai/codex'
const RELOAD_DEBOUNCE_MS = 300

/** How long "✓ copied" stays next to a Copy button. */
const COPIED_MS = 1500

/** `codex_install` statuses that mean npm is still running. */
const ACTIVE_INSTALL = new Set(['running', 'started', 'installing'])

/** §34.1: the reasoning-effort values Codex documents; anything else is free text. */
const EFFORTS = ['minimal', 'low', 'medium', 'high']

const EFFORT_OTHER = '__other'

/** Stable empty log — a fresh `[]` per render would re-run the effects that read it. */
const NO_LINES: string[] = []

/** The behaviour note of §34.6, verbatim. */
const BEHAVIOUR_NOTE =
  'Agents on these models can use GrokPot tools to manage projects, plans, agents and memory, ' +
  "with the same tool permissions and approval settings as other models. Codex also provides " +
  "shell and file tools with access controlled by the settings below."

function plan(status: ChatGPTStatus | null): string | null {
  const p = (status?.plan ?? '').trim()
  if (!p) return null
  // "pro" → "Pro", "chatgpt_plus" → "Plus", anything unknown is shown as sent.
  const clean = p.replace(/^chatgpt[_-]?/i, '').replace(/[_-]+/g, ' ')
  return clean ? clean.charAt(0).toUpperCase() + clean.slice(1) : null
}

/** A Copy button that says so for a moment. Cleans its timer up on unmount. */
function useCopy(): { copied: string | null; copy: (what: string, text: string) => void } {
  const [copied, setCopied] = useState<string | null>(null)
  const timer = useRef<number | null>(null)
  useEffect(
    () => () => {
      if (timer.current != null) window.clearTimeout(timer.current)
      timer.current = null
    },
    [],
  )
  const copy = useCallback((what: string, text: string) => {
    void navigator.clipboard
      ?.writeText(text)
      .then(() => {
        setCopied(what)
        if (timer.current != null) window.clearTimeout(timer.current)
        timer.current = window.setTimeout(() => {
          timer.current = null
          setCopied(null)
        }, COPIED_MS)
      })
      .catch(() => undefined)
  }, [])
  return { copied, copy }
}

function CopyButton({
  text,
  what,
  label = 'Copy',
  copied,
  copy,
}: {
  text: string
  /** Identifies this button in the shared "copied" flag. */
  what: string
  label?: string
  copied: string | null
  copy: (what: string, text: string) => void
}) {
  return (
    <button className="btn btn-xs" onClick={() => copy(what, text)} title={`Copy ${text}`}>
      {copied === what ? '✓ copied' : label}
    </button>
  )
}

/** The verification URL as a real link, plus a copy button — a browser may be elsewhere. */
function UrlLine({
  url,
  copied,
  copy,
  what,
}: {
  url: string
  copied: string | null
  copy: (what: string, text: string) => void
  what: string
}) {
  return (
    <div className="open-line small">
      <a href={url} target="_blank" rel="noopener noreferrer" className="open-link">
        {url.replace(/^https?:\/\//, '')}
      </a>
      <CopyButton text={url} what={what} label="copy" copied={copied} copy={copy} />
    </div>
  )
}

export interface ChatGPTCardProps {
  provider: NormalizedProvider
  setup?: ProviderSetup
  settings: Settings
  set: (k: string, v: unknown) => void
  reloadModels: () => void
  expanded: boolean
  onToggle: () => void
  /** Deep link from the picker / banner: open the card and start signing in. */
  autoStart?: boolean
  /** Live `chatgpt_status` from `useAppState`, merged over the snapshot (§34.4). */
  chatgptStatus: ChatGPTStatus | null
  /** The last `codex_install` event. */
  codexInstall: CodexInstallEvent | null
  /** Codex install output, oldest first. */
  codexInstallLog: string[]
  /** Bumped on `provider_connected` — a sign-in or an install landed. */
  providerTick?: number
}

export function ChatGPTCard({
  provider,
  setup,
  settings,
  set,
  reloadModels,
  expanded,
  onToggle,
  autoStart = false,
  chatgptStatus,
  codexInstall,
  codexInstallLog = NO_LINES,
  providerTick = 0,
}: ChatGPTCardProps) {
  const [snapshot, setSnapshot] = useState<ChatGPTStatus | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [loadErr, setLoadErr] = useState<string | null>(null)
  const [installErr, setInstallErr] = useState<string | null>(null)
  const [signinErr, setSigninErr] = useState<string | null>(null)
  const [accountErr, setAccountErr] = useState<string | null>(null)
  const [busy, setBusy] = useState<'install' | 'signin' | 'device' | 'cancel' | 'signout' | 'restart' | null>(
    null,
  )
  /** The sign-in this card started — kept until the status reports one (or none). */
  const [signin, setSignin] = useState<ChatGPTSignin | null>(null)
  const [opened, setOpened] = useState<OpenOutcome | null>(null)
  const [modelList, setModelList] = useState<ModelInfo[] | null>(null)
  const [effortOther, setEffortOther] = useState(false)
  const { dialog, confirm } = useConfirm()
  const { copied, copy } = useCopy()
  const machine = thisMachine()

  // ---- snapshot ------------------------------------------------------------

  const statusRevision = useRef(0)
  const acceptStatus = useCallback((res: ChatGPTStatus) => {
    setSnapshot(res)
    setSignin(res.signing_in ?? null)
  }, [])

  const load = useCallback(async () => {
    const revision = ++statusRevision.current
    try {
      const res = await optional(api.chatgptStatus())
      if (revision !== statusRevision.current) return
      if (res === null) {
        setUnavailable(true)
        return
      }
      setUnavailable(false)
      setLoadErr(null)
      acceptStatus(res)
    } catch (e) {
      if (revision === statusRevision.current) setLoadErr(errMsg(e))
    }
  }, [acceptStatus])

  // HTTP replies and live events update one snapshot. An old websocket event
  // must not permanently override a newer recheck or a successful sign-out.
  useEffect(() => {
    if (!chatgptStatus) return
    ++statusRevision.current
    acceptStatus(chatgptStatus)
  }, [chatgptStatus, acceptStatus])

  useEffect(() => {
    const onFocus = () => { void load() }
    window.addEventListener('focus', onFocus)
    return () => window.removeEventListener('focus', onFocus)
  }, [load])

  // One coalescing timer: a burst of events costs one GET /api/chatgpt/status.
  const reloadTimer = useRef<number | null>(null)
  const scheduleLoad = useCallback(
    (delay = RELOAD_DEBOUNCE_MS) => {
      if (reloadTimer.current != null) return
      reloadTimer.current = window.setTimeout(() => {
        reloadTimer.current = null
        void load()
      }, delay)
    },
    [load],
  )
  useEffect(
    () => () => {
      if (reloadTimer.current != null) window.clearTimeout(reloadTimer.current)
      reloadTimer.current = null
    },
    [],
  )

  // The header pill needs the state even while collapsed: read once on mount.
  useEffect(() => {
    void load()
  }, [load])

  /**
   * The live event *is* the state, so only a transition is worth a re-read: the
   * install ending, the account changing, a sign-in starting or finishing.
   */
  const liveSig = chatgptStatus
    ? [
        chatgptStatus.installed ? 1 : 0,
        chatgptStatus.signed_in ? 1 : 0,
        chatgptStatus.installing ? 1 : 0,
        chatgptStatus.signing_in?.login_id ?? '',
        chatgptStatus.email ?? '',
        chatgptStatus.plan ?? '',
        chatgptStatus.models ?? '',
        chatgptStatus.error ?? '',
      ].join(':')
    : ''
  const installSig = codexInstall ? `${codexInstall.status}` : ''

  // The first run is the mount read above; after that every transition — and
  // every `provider_connected` tick — re-reads, collapsed card included, because
  // the header pill is drawn from this.
  const seen = useRef(false)
  useEffect(() => {
    if (!seen.current) {
      seen.current = true
      return
    }
    scheduleLoad()
  }, [liveSig, installSig, providerTick, scheduleLoad])

  useEffect(() => {
    if (expanded) scheduleLoad()
  }, [expanded, scheduleLoad])

  // ---- derived -------------------------------------------------------------

  const status = snapshot

  const installed = status?.installed ?? (provider.configured ? true : null)
  const signedIn = Boolean(status?.signed_in)
  const installing =
    Boolean(status?.installing) ||
    (codexInstall != null && ACTIVE_INSTALL.has(codexInstall.status)) ||
    busy === 'install'
  const installCommand = status?.install_command || DEFAULT_INSTALL_COMMAND
  const planLabel = plan(status)
  /** A sign-in in flight: what the backend reports, else the one this card started. */
  const pending: ChatGPTSignin | null = signedIn ? null : (status?.signing_in ?? signin)
  const pendingLoginId = pending?.login_id
  useEffect(() => {
    if (!pendingLoginId) return
    const timer = window.setInterval(() => { void load() }, 2000)
    return () => window.clearInterval(timer)
  }, [pendingLoginId, load])
  const models = useMemo(
    () => (modelList && modelList.length ? modelList : provider.models),
    [modelList, provider.models],
  )
  const modelCount = models.length || status?.models || 0
  const defaultModel = status?.default_model ?? null
  const installLines = codexInstallLog.length
    ? codexInstallLog
    : codexInstall?.line
      ? [codexInstall.line]
      : NO_LINES
  const installFailed = codexInstall?.status === 'error' && !installing

  /** The draft wins over the snapshot, so the toggle follows what was clicked. */
  const networkOn =
    typeof settings.codex_network_access === 'boolean'
      ? settings.codex_network_access
      : Boolean(status?.network_access)
  const effort = asText(settings.codex_effort)
  const effortIsOther = effortOther || (effort !== '' && !EFFORTS.includes(effort))

  // A sign-in that lands (here or in another window) clears the waiting state and
  // brings the models in — /api/models only lists them once Codex has an account.
  const wasSignedIn = useRef<boolean | null>(null)
  useEffect(() => {
    const before = wasSignedIn.current
    wasSignedIn.current = signedIn
    if (signedIn) {
      setSignin(null)
      setOpened(null)
      setSigninErr(null)
      if (before === false) {
        reloadModels()
        void quiet(api.chatgptModels()).then((res) => {
          if (res) setModelList(res)
        })
      }
    }
  }, [signedIn, reloadModels])

  // The card's own model list: `/api/chatgpt/models` is the authority (it names
  // the default), `/api/models` the fallback on an older backend.
  useEffect(() => {
    if (!expanded || !signedIn) return
    let live = true
    void quiet(api.chatgptModels()).then((res) => {
      if (live && res) setModelList(res)
    })
    return () => {
      live = false
    }
  }, [expanded, signedIn, providerTick])

  // ---- actions -------------------------------------------------------------

  const install = useCallback(async () => {
    setInstallErr(null)
    setBusy('install')
    try {
      const res = await api.chatgptInstall()
      if (!res.started) setInstallErr('Codex is already being installed.')
    } catch (e) {
      setInstallErr(errMsg(e))
    } finally {
      setBusy(null)
      scheduleLoad(100)
    }
  }, [scheduleLoad])

  const startSignin = useCallback(
    /** `replaces` is the login this one supersedes — switching to a device code. */
    async (device: boolean, replaces?: string | null) => {
      setSigninErr(null)
      setOpened(null)
      setBusy(device ? 'device' : 'signin')
      try {
        if (replaces) await quiet(api.chatgptCancelSignin(replaces))
        const res = await api.chatgptSignin(device)
        ++statusRevision.current
        setSignin(res)
        setSnapshot((prev) => prev ? { ...prev, signing_in: res, error: null } : prev)
        if (!device && res.auth_url) {
          setOpened('window')
          const outcome = await openExternal(res.auth_url)
          setOpened(outcome)
        }
      } catch (e) {
        setSigninErr(errMsg(e))
      } finally {
        setBusy(null)
        scheduleLoad(100)
      }
    },
    [scheduleLoad],
  )

  const cancelSignin = useCallback(async () => {
    const loginId = pending?.login_id
    setBusy('cancel')
    try {
      if (loginId) await quiet(api.chatgptCancelSignin(loginId))
      ++statusRevision.current
      setSignin(null)
      setSnapshot((prev) => prev ? { ...prev, signing_in: null } : prev)
      setOpened(null)
    } finally {
      setBusy(null)
      scheduleLoad(100)
    }
  }, [pending, scheduleLoad])

  const signOut = async () => {
    const { ok } = await confirm({
      title: 'Sign out of ChatGPT?',
      body: 'Agents on these models stop working until you sign in again. Nothing else changes — the sign-in lives in Codex, so `codex` on the command line signs out too.',
      confirmLabel: 'Sign out',
    })
    if (!ok) return
    setAccountErr(null)
    setBusy('signout')
    try {
      const res = await api.chatgptSignout()
      ++statusRevision.current
      acceptStatus(res)
      setModelList(null)
      reloadModels()
    } catch (e) {
      setAccountErr(errMsg(e))
    } finally {
      setBusy(null)
      scheduleLoad(100)
    }
  }

  const restart = async () => {
    setAccountErr(null)
    setBusy('restart')
    try {
      const res = await api.chatgptRestart()
      ++statusRevision.current
      acceptStatus(res)
      reloadModels()
    } catch (e) {
      setAccountErr(errMsg(e))
    } finally {
      setBusy(null)
      scheduleLoad(100)
    }
  }

  const recheck = () => {
    setInstallErr(null)
    void load()
    reloadModels()
  }

  // Deep link from the picker's "Sign in with ChatGPT…" row / the banner: open
  // the card and start the flow once the first snapshot says what is possible.
  const started = useRef(false)
  useEffect(() => {
    if (!autoStart || started.current || !status) return
    started.current = true
    if (!expanded) onToggle()
    if (status.installed && !status.signed_in && !status.signing_in) void startSignin(false)
    else if (!status.installed && !status.installing) void install()
  }, [autoStart, status, expanded, onToggle, startSignin, install])

  // ---- header --------------------------------------------------------------

  const pill: { kind: 'ok' | 'warn' | 'err' | 'off'; text: string; title?: string } = unavailable
    ? { kind: 'off', text: 'unavailable', title: 'This backend has no /api/chatgpt' }
    : installing
      ? { kind: 'warn', text: 'installing…' }
      : installed === false
        ? { kind: 'off', text: 'not installed', title: `Codex is not on this ${machine}` }
        : signedIn
          ? { kind: 'ok', text: planLabel ?? 'signed in', title: status?.email ?? undefined }
          : pending
            ? { kind: 'warn', text: 'signing in' }
            : status?.error
              ? { kind: 'err', text: 'error', title: status.error }
              : { kind: 'off', text: 'signed out' }

  let action: JSX.Element
  if (unavailable) {
    action = (
      <button className="btn btn-xs" disabled title="This backend has no /api/chatgpt">
        Unavailable
      </button>
    )
  } else if (installing) {
    action = (
      <button className="btn btn-xs" disabled>
        Installing…
      </button>
    )
  } else if (installed === false) {
    action = (
      <button
        className="btn btn-xs btn-primary"
        onClick={(e) => {
          e.stopPropagation()
          if (!expanded) onToggle()
          void install()
        }}
      >
        Install Codex
      </button>
    )
  } else if (!signedIn) {
    action = (
      <button
        className="btn btn-xs btn-primary"
        disabled={busy !== null || pending != null}
        onClick={(e) => {
          e.stopPropagation()
          if (!expanded) onToggle()
          void startSignin(false)
        }}
      >
        Sign in with ChatGPT
      </button>
    )
  } else {
    action = (
      <button
        className="btn btn-xs"
        onClick={(e) => {
          e.stopPropagation()
          if (!expanded) onToggle()
        }}
      >
        Manage
      </button>
    )
  }

  // ---- body ----------------------------------------------------------------

  return (
    <>
      <div className={`prov-card cg-card${expanded ? ' prov-card-open' : ''}`} data-provider={provider.id}>
        <div
          className="prov-head"
          role="button"
          tabIndex={0}
          onClick={onToggle}
          onKeyDown={(e) => {
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault()
              onToggle()
            }
          }}
          aria-expanded={expanded}
        >
          <span className="strong">{provider.name || 'ChatGPT (Codex)'}</span>
          <StatusPill kind={pill.kind} title={pill.title}>
            {pill.text}
          </StatusPill>
          <span className="chip cg-chip-sub">subscription</span>
          <span className="muted small">
            {modelCount ? `${modelCount} model${modelCount === 1 ? '' : 's'}` : ''}
          </span>
          <span className="spacer" />
          {action}
          <span className="muted" aria-hidden="true">
            {expanded ? '▾' : '▸'}
          </span>
        </div>

        {expanded ? (
          <div className="prov-body">
            {unavailable ? (
              <div className="hint">
                This backend has no ChatGPT sign-in yet (no{' '}
                <code className="mono">/api/chatgpt/status</code>). Update GrokPot, or paste an
                OpenAI API key on the OpenAI card instead.
              </div>
            ) : null}
            {loadErr ? <div className="error small wrap">{loadErr}</div> : null}
            {!status && !unavailable && !loadErr ? (
              <div className="muted small">Reading Codex's state…</div>
            ) : null}

            {status && !unavailable ? (
              <>
                {/* ---- 1. Codex missing (§34.6) ---- */}
                {installed === false || installing ? (
                  <div className="cg-section">
                    <div className="muted small wrap">
                      {installed === false ? (
                        <>
                          Sign in with ChatGPT needs OpenAI's Codex CLI on this {machine} — GrokPot
                          drives it to sign in to your ChatGPT subscription, so there is no API key
                          and no key page.
                        </>
                      ) : (
                        <>Installing Codex over the one on this {machine} — your sign-in is untouched.</>
                      )}
                    </div>
                    <div className="lm-line">
                      <button
                        className="btn btn-xs btn-primary"
                        disabled={installing}
                        onClick={() => void install()}
                      >
                        {installing ? 'Installing…' : installed === false ? 'Install Codex' : 'Update Codex'}
                      </button>
                      <button className="btn btn-xs" disabled={installing} onClick={recheck}>
                        Recheck
                      </button>
                      <span className="muted small">
                        {installing ? 'npm is running — this takes a minute.' : ''}
                      </span>
                    </div>
                    <div className="cg-cmd">
                      <code className="mono ellipsis" title={installCommand}>
                        {installCommand}
                      </code>
                      <CopyButton
                        text={installCommand}
                        what="cmd"
                        copied={copied}
                        copy={copy}
                      />
                      <span className="muted small">or run it yourself in a terminal</span>
                    </div>
                    {installLines.length ? (
                      <pre className="lm-log cg-log" aria-live="polite">
                        {installLines.join('\n')}
                      </pre>
                    ) : null}
                    {installFailed && codexInstall?.line ? (
                      <div className="error small wrap">The install failed — {codexInstall.line}</div>
                    ) : null}
                    {installErr ? <div className="error small wrap">{installErr}</div> : null}
                    {status.error && !installErr ? (
                      <div className="error small wrap">{status.error}</div>
                    ) : null}
                    {status.app_server === false && status.installed ? (
                      <div className="hint">
                        The Codex on this {machine}
                        {status.version ? ` (${status.version})` : ''} is too old to be embedded —
                        run the command above to update it, then press Recheck.
                      </div>
                    ) : null}
                  </div>
                ) : null}

                {/* ---- 2. Signed out (§34.6) ---- */}
                {installed !== false && !installing && !signedIn ? (
                  <div className="cg-section">
                    <div className="muted small wrap">
                      OpenAI has no OAuth that hands out API keys, so this signs in to your{' '}
                      <b>ChatGPT Plus/Pro/Business subscription</b> through OpenAI's Codex. The
                      sign-in stays in Codex's own store — GrokPot never sees a key.
                    </div>
                    {pending ? (
                      <>
                        {pending.user_code ? (
                          <div className="cg-device">
                            <div className="muted small">
                              Enter this code on the OpenAI page — it signs this {machine} in.
                            </div>
                            <div className="cg-code-row">
                              <code className="cg-code">{pending.user_code}</code>
                              <CopyButton
                                text={pending.user_code}
                                what="code"
                                copied={copied}
                                copy={copy}
                              />
                            </div>
                            {pending.verification_url ? (
                              <UrlLine
                                url={pending.verification_url}
                                what="verify"
                                copied={copied}
                                copy={copy}
                              />
                            ) : null}
                          </div>
                        ) : (
                          <div className="connect-wait cg-wait">
                            Finish signing in in your browser — it comes back here automatically.
                            <button
                              className="link-btn"
                              disabled={busy === 'cancel'}
                              onClick={() => void cancelSignin()}
                            >
                              Cancel
                            </button>
                            <button
                              className="link-btn"
                              disabled={busy === 'device'}
                              onClick={() => void startSignin(true, pending.login_id)}
                            >
                              or use a device code instead
                            </button>
                          </div>
                        )}
                        {pending.user_code ? (
                          <div className="lm-line">
                            <button
                              className="btn btn-xs"
                              disabled={busy === 'cancel'}
                              onClick={() => void cancelSignin()}
                            >
                              Cancel
                            </button>
                            <span className="muted small">
                              It comes back here automatically once you approve.
                            </span>
                          </div>
                        ) : null}
                        {!pending.user_code && pending.auth_url ? (
                          <div className="open-line small">
                            {opened === 'failed' ? (
                              <span className="error">
                                Could not open your browser automatically —{' '}
                              </span>
                            ) : (
                              <span className="muted">Opened in your browser — if nothing appeared, </span>
                            )}
                            <a
                              href={pending.auth_url}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="open-link"
                            >
                              click this link
                            </a>
                            <CopyButton
                              text={pending.auth_url}
                              what="auth"
                              label="copy"
                              copied={copied}
                              copy={copy}
                            />
                          </div>
                        ) : null}
                      </>
                    ) : (
                      <div className="lm-line">
                        <button
                          className="btn btn-xs btn-primary"
                          disabled={busy === 'signin'}
                          onClick={() => void startSignin(false)}
                        >
                          {busy === 'signin' ? 'Opening your browser…' : 'Sign in with ChatGPT'}
                        </button>
                        <button
                          className="btn btn-xs"
                          disabled={busy === 'device'}
                          onClick={() => void startSignin(true)}
                        >
                          Use a device code
                        </button>
                        <span className="muted small">
                          {status.version ? `Codex ${status.version}` : 'Codex found'}
                          {status.binary ? ' · ' : ''}
                          {status.binary ? (
                            <code className="mono muted ellipsis cg-binary" title={status.binary}>
                              {status.binary}
                            </code>
                          ) : null}
                        </span>
                      </div>
                    )}
                    {signinErr ? <div className="error small wrap">{signinErr}</div> : null}
                    {status.error && !signinErr ? (
                      <div className="error small wrap">{status.error}</div>
                    ) : null}
                  </div>
                ) : null}

                {/* ---- 3. Signed in (§34.6) ---- */}
                {signedIn ? (
                  <div className="cg-section">
                    <div className="lm-line">
                      <span className="small">
                        Signed in as <b>{status.email || 'your ChatGPT account'}</b>
                        {planLabel ? ` · ${planLabel}` : ''}
                        {status.rate_limits?.primary
                          ? ` · ${Math.round(status.rate_limits.primary.used_percent)}% of the 5h window used`
                          : ''}
                        {status.rate_limits?.secondary
                          ? `, ${Math.round(status.rate_limits.secondary.used_percent)}% of the week`
                          : ''}
                      </span>
                      <span className="spacer" />
                      <button className="btn btn-xs" disabled={busy === 'restart'} onClick={() => void restart()}>
                        {busy === 'restart' ? 'Restarting…' : 'Restart Codex'}
                      </button>
                      <button
                        className="btn btn-xs"
                        disabled={installing}
                        onClick={() => void install()}
                        title={installCommand}
                      >
                        Update Codex
                      </button>
                      <button
                        className="btn btn-xs btn-danger"
                        disabled={busy === 'signout'}
                        onClick={() => void signOut()}
                      >
                        {busy === 'signout' ? 'Signing out…' : 'Sign out'}
                      </button>
                    </div>
                    <div className="muted small wrap">
                      {status.version ? `Codex ${status.version}` : 'Codex'}
                      {status.auth_mode ? ` · ${status.auth_mode}` : ''}
                      {status.binary ? ` · ${status.binary}` : ''}
                    </div>
                    {models.length ? (
                      <ul className="cg-models">
                        {models.map((m) => (
                          <li key={m.id} className="cg-model">
                            <span className="strong ellipsis">{modelLabel(m)}</span>
                            {modelLabel(m) === m.id ? null : (
                              <code className="mono muted ellipsis">{m.id}</code>
                            )}
                            {m.id === defaultModel ? (
                              <span className="chip cg-default">default</span>
                            ) : null}
                          </li>
                        ))}
                      </ul>
                    ) : (
                      <div className="muted small wrap">
                        Codex reported no models yet — press Restart Codex, or update it with{' '}
                        <code className="mono">{installCommand}</code>.
                      </div>
                    )}
                    <div className="hint cg-note">{BEHAVIOUR_NOTE}</div>
                    {accountErr ? <div className="error small wrap">{accountErr}</div> : null}
                    {status.error && !accountErr ? (
                      <div className="error small wrap">{status.error}</div>
                    ) : null}
                  </div>
                ) : null}

                {/* ---- Advanced (§34.6) ---- */}
                <details className="lm-advanced">
                  <summary>Advanced</summary>
                  <div className="muted small wrap">
                    Saved with Save settings. Codex picks the new values up on the next turn.
                  </div>
                  <label className="toggle">
                    <input
                      type="checkbox"
                      checked={Boolean(settings.codex_workspace_only)}
                      onChange={(e) => set('codex_workspace_only', e.target.checked)}
                    />
                    Restrict Codex file writes to the project workspace
                  </label>
                  <div className="muted small wrap">
                    Off by default. With network access on, Codex can use files and commands
                    allowed by your operating system. Approval settings still apply.
                  </div>
                  <label className="toggle">
                    <input
                      type="checkbox"
                      checked={networkOn}
                      onChange={(e) => set('codex_network_access', e.target.checked)}
                    />
                    Let Codex reach the network during a turn
                  </label>
                  <div className="muted small wrap">
                    On by default; existing saved choices are preserved. Turning this off also
                    confines file writes to the project workspace because network blocking requires
                    the Codex sandbox.
                  </div>
                  <div className="lm-stack">
                    <Field
                      label="Reasoning effort"
                      htmlFor="cg-effort"
                      hint="How hard the model thinks before answering. Default leaves it to the model."
                    >
                      <div className="cg-effort">
                        <select
                          id="cg-effort"
                          className="select"
                          value={effortIsOther ? EFFORT_OTHER : effort}
                          onChange={(e) => {
                            const v = e.target.value
                            if (v === EFFORT_OTHER) {
                              setEffortOther(true)
                              return
                            }
                            setEffortOther(false)
                            set('codex_effort', v)
                          }}
                        >
                          <option value="">default (the model decides)</option>
                          {EFFORTS.map((v) => (
                            <option key={v} value={v}>
                              {v}
                            </option>
                          ))}
                          <option value={EFFORT_OTHER}>something else…</option>
                        </select>
                        {effortIsOther ? (
                          <input
                            className="input mono"
                            value={effort}
                            placeholder="an effort this Codex build supports"
                            spellCheck={false}
                            aria-label="Reasoning effort"
                            onChange={(e) => set('codex_effort', e.target.value)}
                          />
                        ) : null}
                      </div>
                    </Field>
                    <Field
                      label="Codex command"
                      htmlFor="cg-binary"
                      hint={
                        <>
                          A path or a full command line — empty finds <code className="mono">codex</code>{' '}
                          on your PATH or in the ChatGPT/Codex desktop app. Takes effect after Save settings.
                        </>
                      }
                    >
                      <input
                        id="cg-binary"
                        className="input mono"
                        value={asText(settings.codex_binary)}
                        placeholder={status.binary || '/opt/homebrew/bin/codex'}
                        spellCheck={false}
                        onChange={(e) => set('codex_binary', e.target.value)}
                      />
                    </Field>
                  </div>
                </details>
              </>
            ) : null}

            {setup?.notes ? <div className="hint">{setup.notes}</div> : null}
          </div>
        ) : null}
      </div>
      {dialog}
    </>
  )
}
