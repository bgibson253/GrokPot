import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, errMsg, optional } from '../../api'
import { asText } from '../../format'
import { thisMachine, type NormalizedProvider } from '../ModelPicker'
import { openExternal } from './ProviderConnect'
import { Field, SecretInput, StatusPill } from './fields'
import type { ClaudeStatus, CodexInstallEvent, Settings } from '../../types'

/**
 * v5.1 — the `claude` provider card in Settings ▸ Models: the user's Claude
 * Pro/Max subscription through Anthropic's Claude Code CLI.
 *
 * Anthropic's subscriptions have no API key, and the sanctioned way for another
 * program to run on one is Claude Code (and its Agent SDK), which owns the OAuth
 * sign-in. So this card is the Claude twin of the ChatGPT (Codex) card, with one
 * difference: the sign-in itself happens in a terminal (`claude` → `/login`),
 * or as a pasted long-lived token from `claude setup-token` — GrokPot cannot
 * drive a browser sign-in for it. The card shows the state, installs the CLI,
 * takes the token, and re-checks.
 */

export const CLAUDE_PROVIDER = 'claude'

const DEFAULT_INSTALL = 'npm install -g @anthropic-ai/claude-code'
const DEFAULT_SDK_INSTALL = 'backend/.venv/bin/pip install claude-agent-sdk'
const COPIED_MS = 1500
const ACTIVE_INSTALL = new Set(['running', 'started', 'installing'])
const NO_LINES: string[] = []

function CopyButton({
  text,
  what,
  copied,
  copy,
}: {
  text: string
  what: string
  copied: string | null
  copy: (what: string, text: string) => void
}) {
  return (
    <button className="btn btn-xs" onClick={() => copy(what, text)} title={`Copy ${text}`}>
      {copied === what ? '✓ copied' : 'Copy'}
    </button>
  )
}

function Command({
  text,
  what,
  copied,
  copy,
  note,
}: {
  text: string
  what: string
  copied: string | null
  copy: (what: string, text: string) => void
  note?: string
}) {
  return (
    <div className="cg-cmd">
      <code className="mono ellipsis" title={text}>
        {text}
      </code>
      <CopyButton text={text} what={what} copied={copied} copy={copy} />
      {note ? <span className="muted small">{note}</span> : null}
    </div>
  )
}

export function ClaudeCard({
  provider,
  settings,
  set,
  reloadModels,
  expanded,
  onToggle,
  claudeStatus = null,
  claudeInstall = null,
  claudeInstallLog = NO_LINES,
}: {
  provider: NormalizedProvider
  settings: Settings
  set: (k: string, v: unknown) => void
  reloadModels: () => void
  expanded: boolean
  onToggle: () => void
  claudeStatus?: ClaudeStatus | null
  claudeInstall?: CodexInstallEvent | null
  claudeInstallLog?: string[]
}) {
  const [snapshot, setSnapshot] = useState<ClaudeStatus | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [loadErr, setLoadErr] = useState<string | null>(null)
  const [busy, setBusy] = useState<'recheck' | 'install' | 'test' | 'signin' | 'signout' | null>(null)
  const [signinErr, setSigninErr] = useState<string | null>(null)
  const [code, setCode] = useState('')
  const [sendingCode, setSendingCode] = useState(false)
  const [testOut, setTestOut] = useState<string | null>(null)
  const [installErr, setInstallErr] = useState<string | null>(null)
  const [copied, setCopied] = useState<string | null>(null)
  const copiedTimer = useRef<number | null>(null)
  const machine = thisMachine()

  // The live event wins over the snapshot the card fetched itself.
  const status = claudeStatus ?? snapshot

  const load = useCallback(async () => {
    try {
      const res = await optional(api.claudeStatus())
      if (res === null) {
        setUnavailable(true)
        return
      }
      setUnavailable(false)
      setSnapshot(res)
      setLoadErr(null)
    } catch (e) {
      setLoadErr(errMsg(e))
    }
  }, [])

  useEffect(() => {
    if (expanded) void load()
  }, [expanded, load])
  useEffect(() => {
    void load()
  }, [load])

  // A sign-in landing (or leaving) changes the model list.
  const wasSignedIn = useRef<boolean | null>(null)
  useEffect(() => {
    const now = status?.signed_in ?? null
    if (wasSignedIn.current !== null && now !== null && now !== wasSignedIn.current) reloadModels()
    wasSignedIn.current = now
  }, [status?.signed_in, reloadModels])

  const copy = useCallback((what: string, text: string) => {
    void navigator.clipboard?.writeText(text).catch(() => undefined)
    setCopied(what)
    if (copiedTimer.current) window.clearTimeout(copiedTimer.current)
    copiedTimer.current = window.setTimeout(() => setCopied(null), COPIED_MS)
  }, [])

  const recheck = async () => {
    setBusy('recheck')
    try {
      const res = await api.claudeRecheck()
      setSnapshot(res)
      setLoadErr(null)
      reloadModels()
    } catch (e) {
      setLoadErr(errMsg(e))
    } finally {
      setBusy(null)
    }
  }

  const pending = status?.signing_in?.pending ? status.signing_in : null

  const startSignin = async () => {
    setBusy('signin')
    setSigninErr(null)
    try {
      const res = await api.claudeSignin()
      if (res.mode === 'browser' && res.auth_url) {
        const outcome = await openExternal(res.auth_url)
        if (outcome === 'failed') setSigninErr(`Open this in your browser: ${res.auth_url}`)
      }
      void load()
    } catch (e) {
      setSigninErr(errMsg(e))
    } finally {
      setBusy(null)
    }
  }

  const sendCode = async () => {
    const value = code.trim()
    if (!value || sendingCode) return
    setSendingCode(true)
    setSigninErr(null)
    try {
      const res = await api.claudeSigninCode(value)
      setSnapshot(res)
      setCode('')
      if (res.signed_in) reloadModels()
    } catch (e) {
      setSigninErr(errMsg(e))
    } finally {
      setSendingCode(false)
    }
  }

  const cancelSignin = async () => {
    try {
      await api.claudeCancelSignin()
    } finally {
      void load()
    }
  }

  const signout = async () => {
    setBusy('signout')
    try {
      const res = await api.claudeSignout()
      setSnapshot(res)
      reloadModels()
    } catch (e) {
      setLoadErr(errMsg(e))
    } finally {
      setBusy(null)
    }
  }

  const test = async () => {
    setBusy('test')
    setTestOut('Running… (this starts Claude Code and asks for one word; up to two minutes)')
    try {
      const res = await api.claudeTest()
      setTestOut(JSON.stringify(res, null, 2))
      void load()
    } catch (e) {
      setTestOut(errMsg(e))
    } finally {
      setBusy(null)
    }
  }

  const install = async () => {
    setBusy('install')
    setInstallErr(null)
    try {
      await api.claudeInstall()
    } catch (e) {
      setInstallErr(errMsg(e))
    } finally {
      setBusy(null)
    }
  }

  const installing =
    Boolean(status?.installing) ||
    (claudeInstall != null && ACTIVE_INSTALL.has(String(claudeInstall.status)))
  const installFailed = claudeInstall?.status === 'failed' || claudeInstall?.status === 'error'
  const installed = status ? status.installed : null
  const sdkOk = status?.sdk_installed !== false
  const signedIn = Boolean(status?.signed_in)
  const installCommand = status?.install_command || DEFAULT_INSTALL
  const sdkCommand = status?.sdk_install_command || DEFAULT_SDK_INSTALL
  const modelCount = provider.models.length || status?.models || 0
  const tokenStored = asText(settings.claude_oauth_token) !== ''
  const plan = useMemo(() => {
    const p = (status?.plan ?? '').trim()
    if (!p) return null
    return p.charAt(0).toUpperCase() + p.slice(1)
  }, [status?.plan])

  const pill: { kind: 'ok' | 'warn' | 'err' | 'off'; text: string; title?: string } = unavailable
    ? { kind: 'off', text: 'unavailable', title: 'This backend has no /api/claude' }
    : installing
      ? { kind: 'warn', text: 'installing…' }
      : installed === false
        ? { kind: 'off', text: 'not installed', title: `Claude Code is not on this ${machine}` }
        : !sdkOk
          ? { kind: 'warn', text: 'SDK missing', title: sdkCommand }
          : signedIn
            ? { kind: 'ok', text: plan ?? (status?.method === 'token' ? 'token' : 'signed in'), title: status?.email ?? undefined }
            : status?.error
              ? { kind: 'err', text: 'error', title: status.error }
              : { kind: 'off', text: 'signed out' }

  let action: JSX.Element
  if (unavailable) {
    action = (
      <button className="btn btn-xs" disabled>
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
        Install Claude Code
      </button>
    )
  } else if (!signedIn) {
    action = (
      <button
        className="btn btn-xs btn-primary"
        disabled={busy === 'signin' || pending != null || !sdkOk}
        onClick={(e) => {
          e.stopPropagation()
          if (!expanded) onToggle()
          void startSignin()
        }}
      >
        {pending ? 'Signing in…' : 'Sign in with Claude'}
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

  return (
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
        <span className="strong">{provider.name || 'Claude (subscription)'}</span>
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
              This backend has no Claude sign-in yet (no <code className="mono">/api/claude/status</code>).
              Update GrokPot, or paste an Anthropic API key on the Anthropic card instead.
            </div>
          ) : null}
          {loadErr ? <div className="error small wrap">{loadErr}</div> : null}
          {!status && !unavailable && !loadErr ? (
            <div className="muted small">Reading Claude Code's state…</div>
          ) : null}

          {status && !unavailable ? (
            <>
              {/* ---- 1. Claude Code missing ---- */}
              {installed === false || installing ? (
                <div className="cg-section">
                  <div className="muted small wrap">
                    Sign in with Claude needs Anthropic's Claude Code CLI on this {machine} — it holds
                    the sign-in to your Claude Pro/Max subscription, so there is no API key and no key
                    page.
                  </div>
                  <div className="lm-line">
                    <button className="btn btn-xs btn-primary" disabled={installing} onClick={() => void install()}>
                      {installing ? 'Installing…' : 'Install Claude Code'}
                    </button>
                    <button className="btn btn-xs" disabled={installing || busy === 'recheck'} onClick={() => void recheck()}>
                      Recheck
                    </button>
                    <span className="muted small">{installing ? 'npm is running — this takes a minute.' : ''}</span>
                  </div>
                  <Command text={installCommand} what="cmd" copied={copied} copy={copy} note="or run it yourself in a terminal" />
                  {claudeInstallLog.length ? (
                    <pre className="lm-log cg-log" aria-live="polite">
                      {claudeInstallLog.join('\n')}
                    </pre>
                  ) : null}
                  {installFailed && claudeInstall?.line ? (
                    <div className="error small wrap">The install failed — {claudeInstall.line}</div>
                  ) : null}
                  {installErr ? <div className="error small wrap">{installErr}</div> : null}
                </div>
              ) : null}

              {/* ---- 1b. The Python SDK missing ---- */}
              {installed && !sdkOk ? (
                <div className="cg-section">
                  <div className="muted small wrap">
                    The backend drives Claude Code through Anthropic's Python Agent SDK, which is not
                    installed in GrokPot's environment yet. Run this in the GrokPot folder, then
                    restart GrokPot:
                  </div>
                  <Command text={sdkCommand} what="sdk" copied={copied} copy={copy} note="(bash update-mac.sh does it too)" />
                </div>
              ) : null}

              {/* ---- 2. Signed out ---- */}
              {installed && sdkOk && !signedIn ? (
                <div className="cg-section">
                  <div className="muted small wrap">
                    Anthropic's subscriptions have no API key, so this signs in to your{' '}
                    <b>Claude Pro/Max subscription</b> through Claude Code. Either sign in on this{' '}
                    {machine} in a terminal, or paste a long-lived token — GrokPot never sees the
                    browser sign-in itself.
                  </div>
                  {pending ? (
                    <div className="connect-wait cg-wait">
                      {pending.mode === 'terminal'
                        ? 'A Terminal window opened with `claude auth login` — finish there (it opens your browser); this card updates by itself.'
                        : 'Finish signing in in your browser — it comes back here automatically.'}
                      {pending.auth_url ? (
                        <button className="link-btn" onClick={() => void openExternal(pending.auth_url)}>
                          open the page again
                        </button>
                      ) : null}
                      <button className="link-btn" onClick={() => void cancelSignin()}>
                        Cancel
                      </button>
                    </div>
                  ) : null}
                  {pending && pending.mode === 'browser' ? (
                    <div className="cg-device">
                      <div className="small">
                        {pending.code_sent
                          ? 'Code sent — waiting for Claude Code to confirm…'
                          : 'When the page shows an authentication code, paste it here:'}
                      </div>
                      <div className="cg-code-row">
                        <input
                          className="input mono"
                          placeholder="paste the code from the browser"
                          value={code}
                          autoFocus
                          onChange={(e) => setCode(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') {
                              e.preventDefault()
                              void sendCode()
                            }
                          }}
                        />
                        <button className="btn btn-xs btn-primary" disabled={!code.trim() || sendingCode} onClick={() => void sendCode()}>
                          {sendingCode ? 'Sending…' : 'Submit code'}
                        </button>
                      </div>
                      {pending.output?.length ? (
                        <pre className="lm-log cg-log" title="What Claude Code printed">
                          {pending.output.slice(-4).join('\n')}
                        </pre>
                      ) : null}
                    </div>
                  ) : null}
                  {!pending ? (
                    <div className="lm-line">
                      <button className="btn btn-xs btn-primary" disabled={busy === 'signin'} onClick={() => void startSignin()}>
                        {busy === 'signin' ? 'Starting…' : 'Sign in with Claude'}
                      </button>
                      <span className="muted small">Opens Anthropic's sign-in in your browser.</span>
                    </div>
                  ) : null}
                  {signinErr ? <div className="error small wrap">{signinErr}</div> : null}
                  {status.signing_in?.error && !pending ? (
                    <div className="error small wrap">{status.signing_in.error}</div>
                  ) : null}
                  <div className="cg-section">
                    <div className="small strong">Or do it yourself in a terminal</div>
                    <Command text="claude auth login" what="signin" copied={copied} copy={copy} note="approve in the browser, then Recheck" />
                    <div className="lm-line">
                      <button className="btn btn-xs" disabled={busy === 'recheck'} onClick={() => void recheck()}>
                        {busy === 'recheck' ? 'Checking…' : 'Recheck'}
                      </button>
                    </div>
                  </div>
                  <div className="cg-section">
                    <div className="small strong">Option B — paste a setup token</div>
                    <Command text="claude setup-token" what="token" copied={copied} copy={copy} note="prints a token that lasts a year" />
                    <Field label="Token" hint="Stored in GrokPot's settings; passed to Claude Code as CLAUDE_CODE_OAUTH_TOKEN.">
                      <SecretInput
                        value={asText(settings.claude_oauth_token)}
                        placeholder="sk-ant-oat01-…"
                        onChange={(v) => set('claude_oauth_token', v)}
                      />
                    </Field>
                    <div className="muted small">Save settings, then press Recheck.</div>
                  </div>
                  {status.error ? <div className="error small wrap">{status.error}</div> : null}
                </div>
              ) : null}

              {/* ---- 3. Signed in ---- */}
              {installed && sdkOk && signedIn ? (
                <div className="cg-section">
                  <div className="lm-line">
                    <span className="small">
                      Signed in as <b>{status.email || 'your Claude account'}</b>
                      {status.organization ? ` · ${status.organization}` : ''}
                      {plan ? ` · ${plan}` : ''}
                      {status.method === 'token' ? ' · via setup-token' : ''}
                    </span>
                    <span className="spacer" />
                    <button className="btn btn-xs" disabled={busy === 'recheck'} onClick={() => void recheck()}>
                      Recheck
                    </button>
                    <button className="btn btn-xs" disabled={installing} onClick={() => void install()} title={installCommand}>
                      Update Claude Code
                    </button>
                    {status.method !== 'token' ? (
                      <button className="btn btn-xs" disabled={busy === 'signout'} onClick={() => void signout()}>
                        {busy === 'signout' ? 'Signing out…' : 'Sign out'}
                      </button>
                    ) : null}
                  </div>
                  <div className="muted small wrap">
                    Use <code className="mono">claude:sonnet</code>, <code className="mono">claude:opus</code> or{' '}
                    <code className="mono">claude:haiku</code> anywhere a model is chosen. Agents on these models
                    work through Claude Code inside the project's workspace; its commands and file changes still ask
                    you under the usual approval settings.
                    {status.version ? ` Claude Code ${status.version}.` : ''}
                  </div>
                  {tokenStored ? (
                    <Field label="Setup token" hint="Remove it to fall back to the sign-in on this machine.">
                      <SecretInput
                        value={asText(settings.claude_oauth_token)}
                        onChange={(v) => set('claude_oauth_token', v)}
                      />
                    </Field>
                  ) : null}
                </div>
              ) : null}

              {/* ---- test ---- */}
              {installed ? (
                <div className="cg-section">
                  <div className="lm-line">
                    <button className="btn btn-xs" disabled={busy === 'test'} onClick={() => void test()}>
                      {busy === 'test' ? 'Testing…' : 'Test'}
                    </button>
                    <span className="muted small">
                      Checks the sign-in and runs one tiny turn; shows the raw result below.
                    </span>
                    {testOut ? (
                      <>
                        <span className="spacer" />
                        <CopyButton text={testOut} what="test" copied={copied} copy={copy} />
                      </>
                    ) : null}
                  </div>
                  {testOut ? <pre className="lm-log cg-log">{testOut}</pre> : null}
                </div>
              ) : null}

              {/* ---- advanced ---- */}
              <details className="cg-section">
                <summary className="small muted">Advanced</summary>
                <Field label="Claude Code binary" hint={`Empty = find "claude" on PATH. A path or a full command line.`}>
                  <input
                    className="input mono"
                    value={asText(settings.claude_binary)}
                    placeholder="/opt/homebrew/bin/claude"
                    onChange={(e) => set('claude_binary', e.target.value)}
                  />
                </Field>
                {status.docs_url ? (
                  <button className="link-btn small" onClick={() => void openExternal(status.docs_url)}>
                    Claude Code docs ↗
                  </button>
                ) : null}
              </details>
            </>
          ) : null}
        </div>
      ) : null}
    </div>
  )
}
