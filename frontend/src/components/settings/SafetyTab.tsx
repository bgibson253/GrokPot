import { useCallback, useEffect, useRef, useState } from 'react'
import { api, errMsg, optional } from '../../api'
import { Field, StatusPill, asList } from './fields'
import { asText } from '../../format'
import type { BrowserInstallProgress } from './SettingsModal'
import type { ApprovalMode, BrowserStatus, ChannelInfo, SandboxStatus, Settings } from '../../types'

const MODES: { id: ApprovalMode; label: string; hint: string }[] = [
  { id: 'off', label: 'Off', hint: 'Agents run every tool without asking.' },
  {
    id: 'risky',
    label: 'Risky only',
    hint: 'Shell commands, external messages, flagged keywords and MCP servers marked as requiring approval.',
  },
  { id: 'all', label: 'Everything', hint: 'Every tool call waits for you.' },
]

function num(v: unknown, fallback = 0): number {
  const n = Number(v)
  return Number.isFinite(n) ? n : fallback
}

// ---------------------------------------------------------------------------
// Approvals (SPEC-v2 B3)
// ---------------------------------------------------------------------------

function ApprovalsBlock({
  settings,
  set,
  channels,
}: {
  settings: Settings
  set: (k: string, v: unknown) => void
  channels: ChannelInfo[] | null
}) {
  const mode: ApprovalMode = settings.approval_mode ?? 'risky'
  const keywords = asList(settings.approval_keywords)
  const [draft, setDraft] = useState('')

  const add = (word: string) => {
    const w = word.trim()
    if (!w) return
    if (!keywords.includes(w)) set('approval_keywords', [...keywords, w])
    setDraft('')
  }

  return (
    <>
      <h3 className="section-title">Approval mode</h3>
      <div className="modes">
        {MODES.map((m) => (
          <label key={m.id} className={`mode${mode === m.id ? ' mode-on' : ''}`}>
            <input
              type="radio"
              name="approval_mode"
              checked={mode === m.id}
              onChange={() => set('approval_mode', m.id)}
            />
            <span className="strong">{m.label}</span>
            <span className="muted small">{m.hint}</span>
          </label>
        ))}
      </div>

      <Field label="Timeout (seconds)" hint="After this, the tool returns “[approval timed out]”.">
        <input
          className="input mono"
          type="number"
          min={10}
          value={num(settings.approval_timeout_seconds, 900)}
          onChange={(e) => set('approval_timeout_seconds', Number(e.target.value))}
        />
      </Field>

      <Field label="Notify via" hint="Where the “approve 12 / deny 12” prompt is sent.">
        <select
          className="select"
          value={String(settings.approval_notify_channel ?? 'chat')}
          onChange={(e) => set('approval_notify_channel', e.target.value)}
        >
          <option value="chat">In-app chat</option>
          {(channels ?? []).map((c) => (
            <option key={c.id} value={c.id}>
              {c.label || c.id}
            </option>
          ))}
        </select>
      </Field>

      <h3 className="section-title">Keywords that always need approval</h3>
      <div className="chips-edit">
        {keywords.length === 0 ? <span className="muted small">No keywords.</span> : null}
        {keywords.map((k) => (
          <span className="chip chip-kw" key={k}>
            <code className="mono">{k}</code>
            <button
              className="chip-x"
              aria-label={`Remove ${k}`}
              onClick={() => set('approval_keywords', keywords.filter((x) => x !== k))}
            >
              ×
            </button>
          </span>
        ))}
      </div>
      <div className="row-2">
        <input
          className="input mono"
          placeholder="e.g. rm -rf"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && draft.trim()) {
              e.preventDefault()
              add(draft)
            }
          }}
        />
        <button className="btn btn-xs" disabled={!draft.trim()} onClick={() => add(draft)}>
          Add
        </button>
      </div>
    </>
  )
}

// ---------------------------------------------------------------------------
// Shell sandbox (SPEC-v3 §7)
// ---------------------------------------------------------------------------

function SandboxBlock({
  settings,
  set,
}: {
  settings: Settings
  set: (k: string, v: unknown) => void
}) {
  const [status, setStatus] = useState<SandboxStatus | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const backend = asText(settings.shell_backend) || 'local'

  const load = useCallback(async () => {
    setErr(null)
    try {
      const res = await optional(api.sandboxStatus())
      if (res === null) {
        setUnavailable(true)
        return
      }
      setUnavailable(false)
      setStatus(res)
    } catch (e) {
      setErr(errMsg(e))
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  return (
    <>
      <div className="tab-head">
        <h3 className="section-title">Shell sandbox</h3>
        <span className="spacer" />
        <button className="btn btn-xs" onClick={() => void load()}>
          Re-check
        </button>
      </div>

      <Field
        label="Backend"
        hint="“Docker” runs every shell command in a throwaway container with the workspace mounted at /workspace."
      >
        <select
          className="select"
          value={backend}
          onChange={(e) => set('shell_backend', e.target.value)}
        >
          <option value="local">Local (runs on this machine)</option>
          <option value="docker">Docker (sandboxed)</option>
        </select>
      </Field>

      {backend === 'docker' ? (
        <>
          <Field label="Image" hint="Pulled on first use — any image with a POSIX shell works.">
            <input
              className="input mono"
              value={asText(settings.docker_image)}
              placeholder="python:3.12-slim"
              onChange={(e) => set('docker_image', e.target.value)}
            />
          </Field>
          <Field label="Network" hint="“none” is safest; “bridge” lets sandboxed commands reach the internet.">
            <select
              className="select"
              value={asText(settings.docker_network) || 'none'}
              onChange={(e) => set('docker_network', e.target.value)}
            >
              <option value="none">none (no network)</option>
              <option value="bridge">bridge (network access)</option>
            </select>
          </Field>
        </>
      ) : null}

      <div className="f1-status-line">
        {unavailable ? (
          <span className="muted small">
            This backend does not report <code className="mono">/api/system/sandbox</code> yet — the
            setting is saved but availability is unknown.
          </span>
        ) : err ? (
          <span className="error small wrap">{err}</span>
        ) : !status ? (
          <span className="muted small">Checking Docker…</span>
        ) : (
          <>
            <StatusPill
              kind={status.docker_available ? 'ok' : backend === 'docker' ? 'err' : 'off'}
              title={status.error ?? undefined}
            >
              {status.docker_available ? 'docker available' : 'docker unavailable'}
            </StatusPill>
            <span className="muted small">
              {status.docker_version ? `${status.docker_version} · ` : ''}
              backend {status.backend || backend}
              {status.image ? ` · image ${status.image}` : ''}
            </span>
            {!status.docker_available && status.error ? (
              <span className="error small wrap">{status.error}</span>
            ) : null}
          </>
        )}
      </div>
      {backend === 'docker' && status && !status.docker_available ? (
        <div className="hint">
          Docker is not reachable, so shell commands would fail. Start Docker Desktop, or switch the
          backend back to Local.
        </div>
      ) : null}
    </>
  )
}

// ---------------------------------------------------------------------------
// Browser automation (SPEC-v3 §11)
// ---------------------------------------------------------------------------

const POLL_MS = 3000
const MAX_POLLS = 80 // ~4 minutes, then stop polling and let the user re-check

function BrowserBlock({
  settings,
  set,
  progress = null,
}: {
  settings: Settings
  set: (k: string, v: unknown) => void
  progress?: BrowserInstallProgress | null
}) {
  const [status, setStatus] = useState<BrowserStatus | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [installing, setInstalling] = useState(false)
  const [lines, setLines] = useState<string[]>([])
  const [err, setErr] = useState<string | null>(null)
  const polls = useRef(0)
  /** `undefined` until the first render, so a stale event never starts a poll. */
  const seen = useRef<BrowserInstallProgress | null | undefined>(undefined)

  const pushLine = useCallback((line: string | null | undefined) => {
    const text = (line ?? '').trim()
    if (!text) return
    setLines((cur) => (cur[cur.length - 1] === text ? cur : [...cur, text].slice(-12)))
  }, [])

  const load = useCallback(async () => {
    try {
      const res = await optional(api.browserStatus())
      if (res === null) {
        setUnavailable(true)
        return null
      }
      setUnavailable(false)
      setStatus(res)
      return res
    } catch (e) {
      setErr(errMsg(e))
      return null
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  // Live `browser_install` events when the app shell forwards them; the event that
  // already existed when this tab opened is ignored so it cannot fake an install.
  useEffect(() => {
    if (seen.current === undefined) {
      seen.current = progress ?? null
      return
    }
    if (!progress || seen.current === progress) return
    seen.current = progress
    pushLine(progress.line ?? progress.status)
    const done = progress.status === 'done' || progress.status === 'error'
    setInstalling(!done)
    if (done) void load()
  }, [progress, pushLine, load])

  // Without that plumbing, `browser_install` progress is read by polling the
  // status endpoint while an install runs (SPEC-v3 §11).
  useEffect(() => {
    if (!installing) return
    polls.current = 0
    const id = window.setInterval(() => {
      polls.current += 1
      void load().then((res) => {
        if (!res) {
          setInstalling(false)
          return
        }
        pushLine(res.reason)
        if (res.available) {
          pushLine('Chromium is installed.')
          setInstalling(false)
        } else if (res.installing === false && polls.current > 1) {
          pushLine(res.reason ?? 'Install finished without reporting a browser.')
          setInstalling(false)
        } else if (polls.current >= MAX_POLLS) {
          pushLine('Still installing — press Re-check to see where it got to.')
          setInstalling(false)
        }
      })
    }, POLL_MS)
    return () => window.clearInterval(id)
  }, [installing, load, pushLine])

  const install = async () => {
    setErr(null)
    setLines([])
    pushLine('Starting install…')
    try {
      const res = await optional(api.browserInstall())
      if (res === null) {
        setUnavailable(true)
        pushLine('This backend cannot install the browser (no /api/browser/install).')
        return
      }
      setStatus(res)
      pushLine(res.reason)
      if (res.available) {
        pushLine('Chromium is installed.')
        return
      }
      setInstalling(true)
    } catch (e) {
      setErr(errMsg(e))
    }
  }

  const enabled = settings.browser_enabled !== false
  const headless = settings.browser_headless !== false

  return (
    <>
      <div className="tab-head">
        <h3 className="section-title">Browser automation</h3>
        <span className="spacer" />
        <button className="btn btn-xs" disabled={installing} onClick={() => void load()}>
          Re-check
        </button>
        <button
          className="btn btn-xs btn-primary"
          disabled={installing || unavailable || Boolean(status?.available)}
          onClick={() => void install()}
        >
          {installing ? 'Installing…' : status?.available ? 'Installed' : 'Install'}
        </button>
      </div>

      <div className="f1-status-line">
        {unavailable ? (
          <span className="muted small">
            This backend has no <code className="mono">/api/browser/status</code> yet — browser
            automation is unavailable.
          </span>
        ) : !status ? (
          <span className="muted small">Checking Playwright…</span>
        ) : (
          <>
            <StatusPill kind={status.available ? 'ok' : 'warn'}>
              {status.available ? 'ready' : 'not installed'}
            </StatusPill>
            {status.reason ? <span className="muted small wrap">{status.reason}</span> : null}
          </>
        )}
      </div>
      {err ? <div className="error small wrap">{err}</div> : null}

      {status?.install_cmd && !status.available ? (
        <div className="hint">
          Manual install: <code className="mono wrap">{status.install_cmd}</code>
        </div>
      ) : null}

      {lines.length ? (
        <pre className="f1-log" aria-live="polite">
          {lines.join('\n')}
        </pre>
      ) : null}

      <label className="toggle">
        <input
          type="checkbox"
          checked={enabled}
          onChange={(e) => set('browser_enabled', e.target.checked)}
        />
        Give agents the browser tool
      </label>
      <label className="toggle">
        <input
          type="checkbox"
          checked={headless}
          onChange={(e) => set('browser_headless', e.target.checked)}
        />
        Headless (uncheck to watch the browser work)
      </label>
      <div className="muted small">
        The browser tool goes through the same approval check as other risky tools.
      </div>
    </>
  )
}

// ---------------------------------------------------------------------------
// Budgets (SPEC-v3 §5) + notifications (§8)
// ---------------------------------------------------------------------------

function BudgetBlock({
  settings,
  set,
}: {
  settings: Settings
  set: (k: string, v: unknown) => void
}) {
  const budget = num(settings.monthly_budget_usd, 0)
  return (
    <>
      <h3 className="section-title">Budgets</h3>
      <Field
        label="Monthly budget (USD)"
        hint="Month-to-date spend across every project. 0 turns budget tracking off."
      >
        <input
          className="input mono"
          type="number"
          min={0}
          step="1"
          value={budget}
          onChange={(e) => set('monthly_budget_usd', Number(e.target.value))}
        />
      </Field>
      <Field
        label="When the budget is reached"
        hint="You are warned at 80 % either way."
      >
        <select
          className="select"
          value={asText(settings.budget_action) || 'pause'}
          onChange={(e) => set('budget_action', e.target.value)}
        >
          <option value="pause">Pause every project</option>
          <option value="notify">Notify only</option>
        </select>
      </Field>
      {budget <= 0 ? (
        <div className="muted small">No global budget — projects can still have their own.</div>
      ) : null}
    </>
  )
}

/**
 * Settings ▸ Safety (SPEC-v3 §7): the v2 approval controls plus the shell
 * sandbox, budgets, notifications and browser automation.
 */
export function SafetyTab({
  settings,
  set,
  channels,
  browserInstall = null,
}: {
  settings: Settings
  set: (k: string, v: unknown) => void
  channels: ChannelInfo[] | null
  /** Live `browser_install` progress, when the app shell forwards it. */
  browserInstall?: BrowserInstallProgress | null
}) {
  return (
    <div className="tab-body">
      <ApprovalsBlock settings={settings} set={set} channels={channels} />

      <hr className="f1-rule" />
      <SandboxBlock settings={settings} set={set} />

      <hr className="f1-rule" />
      <BudgetBlock settings={settings} set={set} />

      <hr className="f1-rule" />
      <h3 className="section-title">Notifications</h3>
      <label className="toggle">
        <input
          type="checkbox"
          checked={settings.notifications_enabled !== false}
          onChange={(e) => set('notifications_enabled', e.target.checked)}
        />
        Notify me about approvals, failed tasks, budgets and skill proposals
      </label>
      <div className="muted small">
        Warnings and errors are also sent to your preferred channel when it is not the in-app chat.
      </div>

      <hr className="f1-rule" />
      <BrowserBlock settings={settings} set={set} progress={browserInstall} />
    </div>
  )
}
