import { CloudflareBlock } from './CloudflareBlock'
import { useCallback, useEffect, useRef, useState } from 'react'
import { api, apiToken, errMsg, optional } from '../../api'
import { Field, SecretInput, StatusPill } from './fields'
import { openExternal } from './ProviderConnect'
import { VercelBlock } from './VercelBlock'
import type { DigestProgress } from './SettingsModal'
import { asText, stamp } from '../../format'
import {
  SAMPLE_CHOICES,
  cameraSupported,
  listCameras,
  loadCameraSettings,
  saveCameraSettings,
  type CameraDeviceInfo,
  type CameraSettings,
} from '../../camera'
import type {
  AgentTemplate,
  ChannelInfo,
  DigestInfo,
  GithubStatus,
  ImportHistoryEntry,
  ImportSource,
  Settings,
} from '../../types'

/**
 * Voice & camera: the microphone and "speak replies" switches live in the Concierge
 * composer; the webcam's device and background sampling rate are chosen here. Both
 * are per-machine (device ids are local), so they are kept in this browser, not on
 * the backend.
 */
function CameraBlock() {
  const [camera, setCamera] = useState<CameraSettings>(() => loadCameraSettings())
  const [devices, setDevices] = useState<CameraDeviceInfo[] | null>(null)

  useEffect(() => {
    let live = true
    void listCameras().then((found) => {
      if (live) setDevices(found)
    })
    return () => {
      live = false
    }
  }, [])

  const update = (patch: Partial<CameraSettings>) => {
    const next = { ...camera, ...patch }
    setCamera(next)
    saveCameraSettings(next)
  }
  const known = devices ?? []
  const missing = camera.deviceId && !known.some((d) => d.deviceId === camera.deviceId)

  return (
    <>
      <h3 className="section-title">Voice &amp; camera</h3>
      <div className="muted small">
        The microphone, hands-free Space bar and “Speak typed replies” switches are in the Concierge
        composer. The camera button next to them shows the Concierge what your webcam sees; it only
        runs after you turn it on, and frames are sent with your message, never saved.
      </div>
      <Field
        label="Camera"
        hint={
          !cameraSupported()
            ? 'Camera input is not available in this browser.'
            : known.length === 0
              ? 'No camera detected yet. Names appear after the camera has been allowed once.'
              : 'Which webcam the Concierge composer opens.'
        }
      >
        <select
          className="select"
          value={missing ? '' : camera.deviceId}
          onChange={(e) => update({ deviceId: e.target.value })}
          disabled={!cameraSupported()}
        >
          <option value="">System default</option>
          {known.map((d) => (
            <option key={d.deviceId} value={d.deviceId}>
              {d.label}
            </option>
          ))}
        </select>
      </Field>
      <Field
        label="Background sampling"
        hint="While the camera is on, the composer checks the picture at this rate and attaches the last frame that changed along with the live view when you send. Off sends only the live view."
      >
        <select
          className="select"
          value={String(camera.sampleSeconds)}
          onChange={(e) => update({ sampleSeconds: Number(e.target.value) })}
        >
          {SAMPLE_CHOICES.map((seconds) => (
            <option key={seconds} value={String(seconds)}>
              {seconds === 0 ? 'Off' : `Every ${seconds} s`}
            </option>
          ))}
        </select>
      </Field>
      <div className="muted small">
        Frames only reach a vision-capable Concierge model (Claude, GPT-4o/5, Gemini, a vision Ollama
        model, or a local model with its vision projector); the composer says so when the current
        model cannot see.
      </div>
    </>
  )
}

/** SPEC-v3 §25 — the token page, pre-filled with the scopes GrokPot needs. */
const GITHUB_TOKEN_URL =
  'https://github.com/settings/tokens/new?scopes=repo,read:org,workflow&description=GrokPot'

/** `/api/...` → an absolute URL the system browser (or Electron) can open. */
function absolute(path: string): string {
  try {
    return new URL(path, window.location.href).href
  } catch {
    return path
  }
}

function pad2(n: number): string {
  return String(n).padStart(2, '0')
}

/** `"M H * * *"` → `"HH:MM"`; anything unparseable falls back to 09:00. */
export function cronToTime(cron: string): string {
  const parts = (cron || '').trim().split(/\s+/)
  const m = Number(parts[0])
  const h = Number(parts[1])
  if (!Number.isInteger(m) || !Number.isInteger(h) || h < 0 || h > 23 || m < 0 || m > 59)
    return '09:00'
  return `${pad2(h)}:${pad2(m)}`
}

/** `"HH:MM"` → `"M H * * *"` (daily). */
export function timeToCron(time: string): string {
  const [hRaw, mRaw] = (time || '').split(':')
  const h = Number(hRaw)
  const m = Number(mRaw)
  if (!Number.isInteger(h) || !Number.isInteger(m)) return '0 9 * * *'
  const hh = Math.min(23, Math.max(0, h))
  const mm = Math.min(59, Math.max(0, m))
  return `${mm} ${hh} * * *`
}

function asTemplates(res: unknown): AgentTemplate[] {
  const raw = Array.isArray(res)
    ? res
    : res && typeof res === 'object'
      ? ((res as { templates?: unknown }).templates ?? (res as { items?: unknown }).items ?? [])
      : []
  if (!Array.isArray(raw)) return []
  const out: AgentTemplate[] = []
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue
    const o = item as Partial<AgentTemplate>
    if (typeof o.id !== 'string' || !o.id) continue
    out.push({
      id: o.id,
      name: typeof o.name === 'string' && o.name ? o.name : o.id,
      role: typeof o.role === 'string' ? o.role : '',
      system_prompt: typeof o.system_prompt === 'string' ? o.system_prompt : '',
      recommended_tier: o.recommended_tier ?? 'standard',
      rationale: o.rationale ?? null,
      suggested_skills: Array.isArray(o.suggested_skills)
        ? o.suggested_skills.map((s) => String(s))
        : [],
      tools_note: o.tools_note ?? null,
      builtin: o.builtin === true,
    })
  }
  return out
}

// ---------------------------------------------------------------------------
// Daily digest (SPEC-v3 §13)
// ---------------------------------------------------------------------------

function DigestBlock({
  settings,
  set,
  channels,
  live = null,
}: {
  settings: Settings
  set: (k: string, v: unknown) => void
  channels: ChannelInfo[] | null
  /** Live `digest` websocket event, when the app shell forwards it. */
  live?: DigestProgress | null
}) {
  const [info, setInfo] = useState<DigestInfo | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const res = await optional(api.digest())
      if (res === null) {
        setUnavailable(true)
        return
      }
      setUnavailable(false)
      setInfo(res)
    } catch (e) {
      setErr(errMsg(e))
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  // A `digest` event updates the run times without another round trip.
  useEffect(() => {
    if (!live) return
    setInfo((cur) =>
      cur
        ? {
            ...cur,
            last_run_at: live.last_run_at ?? cur.last_run_at,
            next_run_at: live.next_run_at ?? cur.next_run_at,
          }
        : cur,
    )
  }, [live])

  const enabled = settings.digest_enabled === true
  const cron = asText(settings.digest_cron) || '0 9 * * *'
  const channel = asText(settings.digest_channel) || 'chat'

  const runNow = async () => {
    setBusy(true)
    setErr(null)
    setNote(null)
    try {
      const res = await optional(api.runDigest())
      if (res === null) {
        setUnavailable(true)
        setNote('Running the digest needs a newer backend.')
        return
      }
      setInfo(res)
      setNote('Digest started — it arrives on the channel above when the Administrator finishes.')
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <div className="tab-head">
        <h3 className="section-title">Daily digest</h3>
        <span className="spacer" />
        <button className="btn btn-xs" disabled={busy} onClick={() => void runNow()}>
          {busy ? 'Running…' : 'Run now'}
        </button>
      </div>

      <label className="toggle">
        <input
          type="checkbox"
          checked={enabled}
          onChange={(e) => set('digest_enabled', e.target.checked)}
        />
        Send me a daily digest of every project
      </label>

      <div className="row-2">
        <Field label="Time" hint="Local time on the machine running GrokPot.">
          <input
            className="input mono"
            type="time"
            value={cronToTime(cron)}
            onChange={(e) => set('digest_cron', timeToCron(e.target.value))}
          />
        </Field>
        <Field label="Channel" hint="Where the summary is delivered.">
          <select
            className="select"
            value={channel}
            onChange={(e) => set('digest_channel', e.target.value)}
          >
            <option value="chat">In-app chat</option>
            {(channels ?? []).map((c) => (
              <option key={c.id} value={c.id}>
                {c.label || c.id}
              </option>
            ))}
          </select>
        </Field>
      </div>

      <div className="f1-status-line">
        <span className="muted small">
          Schedule <code className="mono">{cron}</code>
        </span>
        {unavailable ? (
          <span className="muted small">
            This backend has no <code className="mono">/api/digest</code> yet — the setting is saved
            but no job runs.
          </span>
        ) : info ? (
          <>
            <StatusPill kind={info.enabled ? 'ok' : 'off'}>
              {info.enabled ? 'scheduled' : 'off'}
            </StatusPill>
            <span className="muted small">
              {info.last_run_at ? `last ${stamp(info.last_run_at)}` : 'never run'}
              {info.next_run_at ? ` · next ${stamp(info.next_run_at)}` : ''}
            </span>
          </>
        ) : null}
      </div>
      {note && !err ? <div className="muted small wrap">{note}</div> : null}
      {err ? <div className="error small wrap">{err}</div> : null}
    </>
  )
}

// ---------------------------------------------------------------------------
// Agent templates (SPEC-v3 §12)
// ---------------------------------------------------------------------------

function TemplatesBlock() {
  const [rows, setRows] = useState<AgentTemplate[] | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [confirming, setConfirming] = useState<string | null>(null)

  const load = useCallback(async () => {
    setErr(null)
    try {
      const res = await optional(api.templates())
      if (res === null) {
        setUnavailable(true)
        setRows([])
        return
      }
      setUnavailable(false)
      setRows(asTemplates(res))
    } catch (e) {
      setErr(errMsg(e))
      setRows((cur) => cur ?? [])
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const remove = async (t: AgentTemplate) => {
    setBusy(true)
    setErr(null)
    try {
      const res = await optional(api.deleteTemplate(t.id))
      if (res === null) {
        setErr('Deleting templates needs a newer backend.')
        return
      }
      setConfirming(null)
      await load()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const list = rows ?? []

  return (
    <>
      <div className="tab-head">
        <h3 className="section-title">Agent templates</h3>
        <span className="spacer" />
        <button className="btn btn-xs" onClick={() => void load()}>
          Reload
        </button>
      </div>
      <div className="hint">
        Used by “+ Add agent” in a project. Save new ones from that dialog; built-in templates cannot
        be deleted.
      </div>

      {unavailable ? (
        <div className="muted small">
          This backend has no <code className="mono">/api/templates</code> yet — templates are
          unavailable.
        </div>
      ) : null}
      {err ? <div className="error small wrap">{err}</div> : null}
      {rows === null ? <div className="muted small">Loading templates…</div> : null}
      {rows !== null && list.length === 0 && !unavailable ? (
        <div className="empty small">No templates reported.</div>
      ) : null}

      <div className="f1-tpl-list">
        {list.map((t) => (
          <div className="f1-tpl-row" key={t.id}>
            <span className="strong">{t.name}</span>
            <code className="muted small mono">{t.id}</code>
            {t.recommended_tier ? (
              <span className={`chip chip-${t.recommended_tier}`}>{t.recommended_tier}</span>
            ) : null}
            <span className="muted small ellipsis" title={t.role}>
              {t.role || '—'}
            </span>
            <span className="spacer" />
            {t.builtin ? (
              <span className="chip">built-in</span>
            ) : confirming === t.id ? (
              <>
                <button className="btn btn-xs" onClick={() => setConfirming(null)}>
                  Cancel
                </button>
                <button className="btn btn-xs btn-danger" disabled={busy} onClick={() => void remove(t)}>
                  Confirm
                </button>
              </>
            ) : (
              <button
                className="btn btn-xs btn-danger"
                disabled={busy}
                onClick={() => setConfirming(t.id)}
              >
                Delete
              </button>
            )}
          </div>
        ))}
      </div>
    </>
  )
}

// ---------------------------------------------------------------------------
// GitHub (SPEC-v3 §25)
// ---------------------------------------------------------------------------

/** Heuristic: does this look like a pasted PAT rather than a half-typed one? */
function looksLikeToken(v: string): boolean {
  const t = v.trim()
  if (!t || /\s/.test(t)) return false
  return t.startsWith('ghp_') || t.startsWith('github_pat_') || t.length >= 30
}

function GithubBlock({
  settings,
  set,
}: {
  settings: Settings
  set: (k: string, v: unknown) => void
}) {
  const [status, setStatus] = useState<GithubStatus | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [pasting, setPasting] = useState(false)
  const [token, setToken] = useState('')
  const [checking, setChecking] = useState(false)
  const [waiting, setWaiting] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const inputRef = useRef<HTMLInputElement | null>(null)
  const timer = useRef<number | null>(null)

  // The paste debounce must not fire after the tab is closed.
  useEffect(
    () => () => {
      if (timer.current != null) window.clearTimeout(timer.current)
      timer.current = null
    },
    [],
  )

  const load = useCallback(async (quiet = true) => {
    if (!quiet) setChecking(true)
    setErr(null)
    try {
      const res = await optional(api.githubStatus())
      if (res === null) {
        setUnavailable(true)
        setStatus(null)
        return
      }
      setUnavailable(false)
      setStatus(res)
      if (!quiet) {
        setNote(
          res.configured
            ? res.verified === false
              ? null
              : `Verified as @${res.login ?? '—'}.`
            : 'No token stored.',
        )
      }
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setChecking(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const submit = useCallback(async (value: string) => {
    setChecking(true)
    setErr(null)
    setNote(null)
    try {
      const res = await optional(api.githubConnect(value.trim()))
      if (res === null) {
        setUnavailable(true)
        return
      }
      if (res.ok) {
        setStatus({
          configured: true,
          verified: true,
          login: res.login ?? null,
          name: res.name ?? null,
          avatar_url: res.avatar_url ?? null,
        })
        setToken('')
        setPasting(false)
        setWaiting(false)
        setNote(`Connected as @${res.login ?? '—'}.`)
      } else {
        setErr(
          res.error ??
            'GitHub rejected that token. Check that it is complete and has the repo scope.',
        )
      }
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setChecking(false)
    }
  }, [])

  const onTokenChange = (v: string) => {
    setToken(v)
    if (timer.current != null) window.clearTimeout(timer.current)
    if (looksLikeToken(v)) timer.current = window.setTimeout(() => void submit(v), 500)
  }

  const connect = () => {
    setPasting(true)
    setWaiting(true)
    setErr(null)
    setNote(null)
    void openExternal(GITHUB_TOKEN_URL)
    window.setTimeout(() => inputRef.current?.focus(), 50)
  }

  const disconnect = async () => {
    setChecking(true)
    setErr(null)
    setNote(null)
    try {
      const res = await optional(api.githubDisconnect())
      if (res === null) {
        setUnavailable(true)
        return
      }
      setStatus({ configured: false })
      setPasting(false)
      setNote('Token removed. Repositories stay linked but git can no longer authenticate.')
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setChecking(false)
    }
  }

  const connected = status?.configured === true && status.verified !== false

  return (
    <>
      <div className="tab-head">
        <h3 className="section-title">GitHub</h3>
        <span className="spacer" />
        {status?.configured ? (
          <StatusPill kind={status.verified === false ? 'err' : 'ok'}>
            {status.verified === false ? 'rejected' : 'connected'}
          </StatusPill>
        ) : unavailable ? null : (
          <StatusPill kind="off">not connected</StatusPill>
        )}
      </div>

      {unavailable ? (
        <div className="muted small">
          This backend has no <code className="mono">/api/github</code> yet — repositories,
          pull requests and issues need a newer GrokPot.
        </div>
      ) : (
        <>
          <div className="gh-card">
            {connected ? (
              <div className="gh-ident">
                {status?.avatar_url ? (
                  <img className="gh-avatar" src={status.avatar_url} alt="" width={28} height={28} />
                ) : (
                  <span className="gh-avatar gh-avatar-blank" aria-hidden="true">
                    🐙
                  </span>
                )}
                <span className="gh-who">
                  <span className="strong">@{status?.login ?? '—'}</span>
                  {status?.name ? <span className="muted small">{status.name}</span> : null}
                </span>
                <span className="spacer" />
                <button className="btn btn-xs" disabled={checking} onClick={() => void load(false)}>
                  Re-verify
                </button>
                <button
                  className="btn btn-xs btn-danger"
                  disabled={checking}
                  onClick={() => void disconnect()}
                >
                  Disconnect
                </button>
              </div>
            ) : (
              <div className="gh-ident">
                <span className="gh-avatar gh-avatar-blank" aria-hidden="true">
                  🐙
                </span>
                <span className="muted small wrap">
                  A personal access token lets GrokPot clone, pull, push and read issues and pull
                  requests on your behalf.
                </span>
                <span className="spacer" />
                {status?.configured ? (
                  <button
                    className="btn btn-xs btn-danger"
                    disabled={checking}
                    onClick={() => void disconnect()}
                  >
                    Remove
                  </button>
                ) : null}
                <button className="btn btn-xs btn-primary" onClick={connect}>
                  Connect GitHub ↗
                </button>
              </div>
            )}

            {status?.configured && status.verified === false ? (
              <div className="error small wrap">
                {status.error ?? 'GitHub rejected the stored token — connect a new one.'}
              </div>
            ) : null}

            {pasting || (status?.configured && status.verified === false) ? (
              <>
                {waiting ? (
                  <div className="connect-wait">
                    The GitHub token page is open in your browser with the{' '}
                    <code className="mono">repo</code>, <code className="mono">read:org</code> and{' '}
                    <code className="mono">workflow</code> scopes pre-selected. Generate the token,
                    copy it, then paste it below — it is saved and verified automatically.
                  </div>
                ) : null}
                <div className="connect-row">
                  <input
                    ref={inputRef}
                    className="input mono"
                    type="password"
                    autoComplete="off"
                    spellCheck={false}
                    placeholder="Paste token (ghp_… or github_pat_…)"
                    value={token}
                    onChange={(e) => onTokenChange(e.target.value)}
                    onPaste={(e) => {
                      const text = e.clipboardData.getData('text')
                      if (looksLikeToken(text)) {
                        e.preventDefault()
                        setToken(text.trim())
                        void submit(text)
                      }
                    }}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && token.trim()) void submit(token)
                    }}
                    aria-label="GitHub token"
                  />
                  <button
                    className="btn btn-xs"
                    onClick={() => void openExternal(GITHUB_TOKEN_URL)}
                    title={GITHUB_TOKEN_URL}
                  >
                    Open token page ↗
                  </button>
                </div>
              </>
            ) : null}

            {checking ? <div className="muted small">Verifying with GitHub…</div> : null}
          </div>

          <Field
            label="Clone root"
            hint="Where repositories are cloned. Blank keeps each clone inside its project workspace at repo/."
          >
            <input
              className="input mono"
              value={asText(settings.github_clone_root)}
              placeholder="<project workspace>/repo"
              onChange={(e) => set('github_clone_root', e.target.value)}
            />
          </Field>

          {note && !err ? <div className="muted small wrap">{note}</div> : null}
          {err ? <div className="error small wrap">{err}</div> : null}
        </>
      )}
    </>
  )
}

// ---------------------------------------------------------------------------
// Import from other agent tools (SPEC-v3 §33)
// ---------------------------------------------------------------------------

/** How long the block glows after a deep link lands on it. */
const IMPORT_FOCUS_MS = 1800

const SOURCE_LABEL: Record<string, string> = {
  claude_code: 'Claude Code',
  codex: 'Codex',
  openclaw: 'OpenClaw',
  hermes: 'Hermes',
  folder: 'folder',
  describe: 'description',
}

function sourceLabel(id: string, sources: ImportSource[] | null): string {
  return sources?.find((s) => s.id === id)?.name || SOURCE_LABEL[id] || id
}

/**
 * SPEC-v3 §33.5 — Settings ▸ General ▸ **Import**: what was found on this
 * machine, the button that opens the Import dialog, and the markers of past
 * imports (forgetting one only clears the "already imported" badge).
 */
/** The "Copy into GrokPot" limits (§33.2): a copy stops at whichever is hit first. */
function CopyLimits({ settings, set }: { settings: Settings; set: (k: string, v: unknown) => void }) {
  const num = (k: string, fallback: number) => {
    const v = settings[k]
    return typeof v === 'number' && Number.isFinite(v) ? v : fallback
  }
  const field = (key: string, label: string, fallback: number, hint: string) => (
    <Field label={label} hint={hint} htmlFor={`imp-${key}`}>
      <input
        id={`imp-${key}`}
        className="input input-xs mono imp-num"
        type="number"
        min={1}
        value={num(key, fallback)}
        onChange={(e) => set(key, Math.max(1, Math.round(Number(e.target.value) || fallback)))}
      />
    </Field>
  )
  return (
    <details className="imp-limits">
      <summary className="link-btn">Copy limits</summary>
      <div className="muted small wrap">
        Only for “Copy into GrokPot”: the copy skips files over the per-file size and stops at the total
        size or file count, saying which one it hit. “Use the folder in place” never copies and has no limit.
      </div>
      {field('import_copy_max_file_mb', 'Per file (MB)', 100, 'Larger files are skipped and listed in the warnings.')}
      {field('import_copy_max_total_mb', 'Total (MB)', 2048, 'The copy stops here; the rest stays in the source folder.')}
      {field('import_copy_max_files', 'Files', 100000, 'Dependency and version-control folders never count.')}
    </details>
  )
}

function ImportBlock({
  onImport,
  focus = false,
  settings,
  set,
}: {
  onImport?: () => void
  focus?: boolean
  settings?: Settings
  set?: (k: string, v: unknown) => void
}) {
  const [sources, setSources] = useState<ImportSource[] | null>(null)
  const [history, setHistory] = useState<ImportHistoryEntry[] | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState<number | null>(null)
  const [confirming, setConfirming] = useState<number | null>(null)
  const [glow, setGlow] = useState(false)
  const rootRef = useRef<HTMLDivElement | null>(null)

  const load = useCallback(async () => {
    setErr(null)
    try {
      const [src, hist] = await Promise.all([optional(api.importSources()), optional(api.importHistory())])
      if (src === null) {
        setUnavailable(true)
        setSources(null)
        setHistory(null)
        return
      }
      setUnavailable(false)
      setSources(Array.isArray(src) ? src : [])
      setHistory(Array.isArray(hist) ? hist : [])
    } catch (e) {
      setErr(errMsg(e))
      setSources((cur) => cur ?? [])
      setHistory((cur) => cur ?? [])
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  // Deep link: bring the block into view and glow briefly (like the Vercel block).
  useEffect(() => {
    if (!focus) return
    rootRef.current?.scrollIntoView({ block: 'center' })
    setGlow(true)
    const t = window.setTimeout(() => setGlow(false), IMPORT_FOCUS_MS)
    return () => window.clearTimeout(t)
  }, [focus])

  const forget = async (entry: ImportHistoryEntry) => {
    setBusy(entry.project_id)
    setErr(null)
    try {
      const res = await optional(api.forgetImport(entry.project_id))
      if (res === null) {
        setErr('Forgetting an import needs a newer backend.')
        return
      }
      setConfirming(null)
      setHistory((cur) => (cur ?? []).filter((h) => h.project_id !== entry.project_id))
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(null)
    }
  }

  const found = (sources ?? []).filter((s) => s.found && s.id !== 'folder' && s.id !== 'describe')
  const foundLine =
    sources === null
      ? null
      : found.length
        ? `Found on this Mac: ${found
            .map((s) => (typeof s.candidates === 'number' ? `${s.name} (${s.candidates})` : s.name))
            .join(', ')}.`
        : 'None of the known tools was found on this Mac — any folder or a pasted description still works.'
  const rows = (history ?? []).slice().sort((a, b) => (b.imported_at ?? '').localeCompare(a.imported_at ?? ''))

  return (
    <div ref={rootRef} className={`imp-block${glow ? ' imp-focus' : ''}`} data-block="import">
      <div className="tab-head">
        <h3 className="section-title">Import</h3>
        <span className="spacer" />
        {!unavailable && sources ? (
          <StatusPill kind={found.length ? 'ok' : 'off'}>
            {found.length ? `${found.length} tool${found.length === 1 ? '' : 's'} found` : 'nothing found'}
          </StatusPill>
        ) : null}
      </div>
      <div className="hint">
        Bring projects over from Claude Code, Codex, OpenClaw, Hermes or Grok Bot. GrokPot reads their files
        on this machine and rebuilds what you pick — instructions, agents, skills, memory, sessions and
        schedules — without touching the original tool.
      </div>

      {unavailable ? (
        <div className="muted small">
          This backend has no <code className="mono">/api/import</code> yet — importing needs a newer GrokPot.
        </div>
      ) : (
        <>
          <div className="row-right imp-hist-cta">
            <span className="muted small wrap">{foundLine ?? 'Looking for agent tools…'}</span>
            <span className="spacer" />
            <button className="btn btn-xs" onClick={() => void load()}>
              Rescan
            </button>
            <button className="btn btn-xs btn-primary" onClick={() => onImport?.()} disabled={!onImport}>
              Import projects…
            </button>
          </div>
          {settings && set ? <CopyLimits settings={settings} set={set} /> : null}

          {rows.length > 0 ? (
            <>
              <div className="muted small">
                Imported so far — “Forget” only clears the <em>already imported</em> badge; the project stays.
              </div>
              <div className="imp-hist">
                {rows.map((h) => (
                  <div className="imp-hist-row" key={`${h.source}:${h.candidate_id}:${h.project_id}`}>
                    <span className="strong ellipsis" title={h.candidate_id}>
                      {h.name || `Project #${h.project_id}`}
                    </span>
                    <span className="chip chip-tag">{sourceLabel(h.source, sources)}</span>
                    <span className="muted small">{h.imported_at ? stamp(h.imported_at) : ''}</span>
                    <span className="imp-hist-actions">
                      {confirming === h.project_id ? (
                        <>
                          <button className="btn btn-xs" onClick={() => setConfirming(null)}>
                            Cancel
                          </button>
                          <button
                            className="btn btn-xs btn-danger"
                            disabled={busy === h.project_id}
                            onClick={() => void forget(h)}
                          >
                            Confirm
                          </button>
                        </>
                      ) : (
                        <button
                          className="btn btn-xs"
                          disabled={busy != null}
                          onClick={() => setConfirming(h.project_id)}
                        >
                          Forget
                        </button>
                      )}
                    </span>
                  </div>
                ))}
              </div>
            </>
          ) : null}
        </>
      )}
      {err ? <div className="error small wrap">{err}</div> : null}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Backup (SPEC-v3 §9)
// ---------------------------------------------------------------------------

function BackupBlock() {
  const [workspaces, setWorkspaces] = useState(false)
  const [note, setNote] = useState<string | null>(null)
  const url = absolute(api.backupUrl(workspaces))

  const download = async () => {
    setNote(null)
    const outcome = await openExternal(url)
    setNote(
      outcome === 'failed'
        ? 'Could not open your browser — copy the address below into it.'
        : 'The download was opened in your browser.',
    )
  }

  return (
    <>
      <h3 className="section-title">Backup</h3>
      <div className="hint">
        A zip of the data directory: database, settings and skills. Downloads run in your browser, not
        inside the app.
      </div>
      <label className="toggle">
        <input
          type="checkbox"
          checked={workspaces}
          onChange={(e) => setWorkspaces(e.target.checked)}
        />
        Include project workspaces (can be large)
      </label>
      <div className="row-right">
        <a className="open-link small" href={url} target="_blank" rel="noopener noreferrer">
          {api.backupUrl(workspaces)}
        </a>
        <span className="spacer" />
        <button className="btn btn-xs btn-primary" onClick={() => void download()}>
          Download backup
        </button>
      </div>
      {note ? <div className="muted small wrap">{note}</div> : null}
      {apiToken() ? (
        <div className="muted small">
          An API token is set — if the download is refused, open GrokPot on the same machine
          (loopback needs no token).
        </div>
      ) : null}
    </>
  )
}

// ---------------------------------------------------------------------------

export function GeneralTab({
  settings,
  set,
  channels = null,
  digest = null,
  focus = null,
  onImport,
}: {
  settings: Settings
  set: (k: string, v: unknown) => void
  channels?: ChannelInfo[] | null
  /** Live `digest` run times (SPEC-v3 §13). */
  digest?: DigestProgress | null
  /** v4.0 (§32): a block to scroll to and highlight — `vercel` from the Deploy tab, `import` (v4.1). */
  focus?: string | null
  /** v4.1 (§33): opens the Import dialog (the shell owns it, above the settings modal). */
  onImport?: () => void
}) {
  return (
    <div className="tab-body">
      <GithubBlock settings={settings} set={set} />

      <hr className="f1-rule" />
      {/* v4.0 (§32): deploy what the agents build — next to GitHub, same shape. */}
      <VercelBlock focus={focus === 'vercel'} />
      <CloudflareBlock focus={focus === 'cloudflare'} />

      <hr className="f1-rule" />
      {/* v4.1 (§33): bring projects over from other agent tools. */}
      <ImportBlock onImport={onImport} focus={focus === 'import'} settings={settings} set={set} />

      <hr className="f1-rule" />
      <h3 className="section-title">Workspace</h3>
      <Field
        label="Workspace root"
        hint="Each project gets a subdirectory here; file tools are confined to it."
      >
        <input
          className="input mono"
          value={String(settings.workspace_root ?? '')}
          placeholder="~/.agentdesk/workspaces"
          onChange={(e) => set('workspace_root', e.target.value)}
        />
      </Field>

      <hr className="f1-rule" />
      <DigestBlock settings={settings} set={set} channels={channels} live={digest} />

      <hr className="f1-rule" />
      <CameraBlock />

      <hr className="f1-rule" />
      <h3 className="section-title">Remote access</h3>
      <Field
        label="API token"
        hint="Required for every /api and /ws call when GrokPot is bound to a non-loopback host (--host 0.0.0.0). On localhost it is ignored. Saving stores it in this browser too."
      >
        <SecretInput value={asText(settings.api_token)} onChange={(v) => set('api_token', v)} />
      </Field>
      <div className="muted small">
        {apiToken()
          ? 'This browser is sending a bearer token with every request.'
          : 'This browser is not sending a token.'}
      </div>

      <hr className="f1-rule" />
      <BackupBlock />

      <hr className="f1-rule" />
      <TemplatesBlock />
    </div>
  )
}
