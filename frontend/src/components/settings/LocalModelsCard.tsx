import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode, type Ref } from 'react'
import { api, errMsg, optional, quiet } from '../../api'
import { asText } from '../../format'
import { useConfirm } from '../ConfirmDialog'
import { thisMachine, type NormalizedProvider } from '../ModelPicker'
import { openExternal } from './ProviderConnect'
import { Field, StatusPill } from './fields'
import type {
  EngineInstall,
  LocalCatalogEntry,
  LocalDownload,
  LocalDownloadRequest,
  LocalHardware,
  LocalModel,
  LocalPool,
  LocalServer,
  LocalStatus,
  LocalTestResult,
  ProviderSetup,
  Settings,
} from '../../types'

/**
 * SPEC-v3 §30.6 (v3.8) + §31.6 (v3.9) — the `local` provider card in
 * Settings ▸ Models.
 *
 * GrokPot runs GGUF models itself: this card installs `llama-server`,
 * downloads models from the catalog (or any Hugging Face repo / URL / file on
 * disk), loads and unloads models and binds the `local_*` settings. Since v3.9
 * each loaded model is its own `llama-server` instance on its own port, kept
 * within a memory budget — *Running now* lists them with the budget bar. Live
 * progress arrives through the `engine_install` / `model_download` /
 * `local_server` / `local_pool` events the app shell forwards; the snapshot
 * behind everything is `GET /api/local`, re-read (debounced) on every state
 * transition.
 */

const RELEASES_URL = 'https://github.com/ggml-org/llama.cpp/releases'
const RELOAD_DEBOUNCE_MS = 300

const GB = 1024 ** 3
const MB = 1024 ** 2

/** Above this share of the budget the memory bar turns amber (§31.6). */
const POOL_WARN_PCT = 85

/** The pool's soft cap when `local_max_servers` is 0 (§31.1). */
const DEFAULT_MAX_SERVERS = 8

const ACTIVE_INSTALL = new Set(['resolving', 'downloading', 'extracting'])
const ACTIVE_DOWNLOAD = new Set(['queued', 'downloading'])

/** Stable empty log — a fresh `[]` per render would re-run the log effect. */
const NO_LINES: string[] = []

const OS_LABEL: Record<string, string> = {
  macos: 'macOS',
  darwin: 'macOS',
  linux: 'Linux',
  windows: 'Windows',
  win32: 'Windows',
}

const SOURCE_LABEL: Record<string, string> = {
  download: 'downloaded by GrokPot',
  path: 'found on your PATH',
  setting: 'from your setting',
}

// ---------------------------------------------------------------------------
// Formatting
// ---------------------------------------------------------------------------

export function fmtBytes(n: number | null | undefined): string {
  if (typeof n !== 'number' || !Number.isFinite(n) || n < 0) return '—'
  if (n >= GB) return `${(n / GB).toFixed(n >= 10 * GB ? 0 : 1)} GB`
  if (n >= MB) return `${Math.round(n / MB)} MB`
  if (n >= 1024) return `${Math.round(n / 1024)} KB`
  return `${Math.round(n)} B`
}

/** "5.2 GB" — one decimal, for budgets and estimates that are compared with each other. */
function fmtGb(bytes: number): string {
  return `${(bytes / GB).toFixed(1)} GB`
}

function num(v: unknown): number | null {
  return typeof v === 'number' && Number.isFinite(v) ? v : null
}

function fmtSpeed(bps: number | null | undefined): string | null {
  if (typeof bps !== 'number' || !Number.isFinite(bps) || bps <= 0) return null
  if (bps >= MB) return `${(bps / MB).toFixed(1)} MB/s`
  if (bps >= 1024) return `${Math.round(bps / 1024)} KB/s`
  return `${Math.round(bps)} B/s`
}

function fmtEta(sec: number | null | undefined): string | null {
  if (typeof sec !== 'number' || !Number.isFinite(sec) || sec < 0) return null
  const s = Math.round(sec)
  if (s < 60) return `${s} s left`
  const m = Math.round(s / 60)
  if (m < 60) return `${m} min left`
  return `${Math.floor(m / 60)} h ${m % 60} min left`
}

/**
 * 0–100 from the byte counts when both are known; otherwise from `progress`,
 * which the backend reports as a fraction (like `ollama_pull`).
 */
export function percent(p: {
  progress?: number | null
  downloaded_bytes?: number | null
  total_bytes?: number | null
}): number | null {
  const done = p.downloaded_bytes
  const total = p.total_bytes
  if (typeof done === 'number' && typeof total === 'number' && total > 0) {
    return Math.max(0, Math.min(100, (done / total) * 100))
  }
  const raw = p.progress
  if (typeof raw !== 'number' || !Number.isFinite(raw)) return null
  return Math.max(0, Math.min(100, raw <= 1 ? raw * 100 : raw))
}

export function hardwareLine(h: LocalHardware): string {
  const os = h.os ? (OS_LABEL[h.os.toLowerCase()] ?? h.os) : null
  const gpu =
    h.gpu === 'metal'
      ? 'Metal'
      : h.gpu === 'cuda'
        ? h.gpu_name
          ? `CUDA (${h.gpu_name})`
          : 'CUDA'
        : h.gpu === 'none'
          ? 'CPU only'
          : null
  const head = [os, h.arch, typeof h.ram_gb === 'number' ? `${h.ram_gb} GB` : null, gpu]
    .filter(Boolean)
    .join(' · ')
  const tail =
    typeof h.recommended_max_gb === 'number' && h.recommended_max_gb > 0
      ? ` — models up to ~${h.recommended_max_gb} GB run well`
      : ''
  return head + tail
}

/** The model id a catalog file gets on disk: the GGUF stem. */
function stem(file: string): string {
  return file.replace(/\.gguf$/i, '')
}

function truncate(s: string, n: number): string {
  const t = s.replace(/\s+/g, ' ').trim()
  return t.length > n ? `${t.slice(0, n - 1)}…` : t
}

function startedAt(d: LocalDownload): number {
  const t = Date.parse(d.started_at ?? '')
  return Number.isFinite(t) ? t : 0
}

function newest(list: LocalDownload[]): LocalDownload | null {
  if (!list.length) return null
  return [...list].sort((a, b) => startedAt(b) - startedAt(a))[0]
}

/** A numeric `local_*` draft value, or the backend's effective value. */
function settingNum(settings: Settings, key: string, fallback: number | undefined): number | '' {
  const v = settings[key]
  if (v === '') return ''
  if (v == null) return fallback ?? ''
  const n = Number(v)
  return Number.isFinite(n) ? n : (fallback ?? '')
}

// ---------------------------------------------------------------------------
// The pool (v3.9 §31)
// ---------------------------------------------------------------------------

/** The memory budget as the card draws it — everything in bytes, plus the share. */
export interface PoolView {
  budget: number
  usage: number
  /** `budget - usage`, never below 0. */
  free: number
  /** 0–100 (can exceed 100 when the backend over-admits). */
  pct: number
  maxServers: number | null
  ramGb: number | null
}

/**
 * Bytes win over the rounded `_gb` fields; a pool without a usable budget
 * (an older backend, or RAM unknown *and* no budget set) draws no bar.
 */
export function poolView(pool: LocalPool | null | undefined): PoolView | null {
  if (!pool) return null
  const budgetGb = num(pool.budget_gb)
  const usageGb = num(pool.usage_gb)
  const budget = num(pool.budget_bytes) ?? (budgetGb == null ? null : budgetGb * GB)
  const usage = num(pool.usage_bytes) ?? (usageGb == null ? 0 : usageGb * GB)
  if (budget == null || budget <= 0) return null
  return {
    budget,
    usage: Math.max(0, usage),
    free: Math.max(0, budget - usage),
    pct: Math.max(0, (usage / budget) * 100),
    maxServers: num(pool.max_servers),
    ramGb: num(pool.ram_gb),
  }
}

export interface LoadHint {
  /** The Load button's title. */
  text: string
  /** The model does not fit next to what is loaded — something gets unloaded first. */
  over: boolean
}

/**
 * §31.6: a model that does not fit the remaining budget still loads — the pool
 * evicts the least recently used idle instance — so the outlook is a hint on
 * the button, never a refusal.
 */
export function loadHint(estimate: number | null, pool: PoolView | null, loaded: boolean): LoadHint {
  if (estimate == null || estimate <= 0 || !pool) {
    return { text: 'Start a server with this model', over: false }
  }
  const need = fmtGb(estimate)
  if (estimate > pool.budget) {
    return {
      text: `needs ${need} — more than the ${fmtGb(pool.budget)} memory budget (raise it under Advanced)`,
      over: true,
    }
  }
  if (!loaded && estimate > pool.free) {
    return {
      text: `needs ${need}, ${fmtGb(pool.free)} free — a loaded model will be unloaded first`,
      over: true,
    }
  }
  return {
    text: loaded ? `Loaded — takes about ${need}` : `Start a server with this model (needs ${need}, ${fmtGb(pool.free)} free)`,
    over: false,
  }
}

/** The instance's memory estimate: the live figure, else the model's. */
function estimateOf(server: LocalServer | undefined, model: LocalModel | undefined): number | null {
  const live = num(server?.memory_bytes)
  if (live != null && live > 0) return live
  const est = num(model?.memory_estimate_bytes)
  return est != null && est > 0 ? est : null
}

function startTs(s: LocalServer): number {
  const t = Date.parse(s.started_at ?? '')
  return Number.isFinite(t) ? t : Number.MAX_SAFE_INTEGER
}

// ---------------------------------------------------------------------------
// Small pieces
// ---------------------------------------------------------------------------

function ProgressBar({ pct, text }: { pct: number | null; text?: string | null }) {
  return (
    <div className="lm-progress-row">
      <div
        className={`lm-progress${pct == null ? ' lm-progress-indeterminate' : ''}`}
        role="progressbar"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={pct == null ? undefined : Math.round(pct)}
      >
        <div className="lm-progress-fill" style={pct == null ? undefined : { width: `${pct}%` }} />
      </div>
      {text ? <span className="lm-progress-text">{text}</span> : null}
    </div>
  )
}

function FitBadge({
  fit,
  ramGb,
  minRamGb,
}: {
  fit: string | null | undefined
  ramGb: number | null | undefined
  minRamGb?: number | null
}) {
  if (!fit || fit === 'unknown') return <span />
  const ram = typeof ramGb === 'number' ? `${ramGb} GB` : null
  const text =
    fit === 'fits'
      ? 'fits'
      : fit === 'tight'
        ? ram
          ? `tight on ${ram}`
          : 'tight'
        : ram
          ? `too big for ${ram}`
          : 'too big'
  const title =
    typeof minRamGb === 'number'
      ? `Needs about ${minRamGb} GB of RAM${ram ? ` — this ${thisMachine()} has ${ram}` : ''}`
      : undefined
  return (
    <span className={`lm-fit fit-${fit}`} title={title}>
      {text}
    </span>
  )
}

function Section({
  title,
  note,
  children,
  anchor,
}: {
  title: string
  note?: string | null
  children: ReactNode
  anchor?: Ref<HTMLDivElement>
}) {
  return (
    <div className="lm-section" ref={anchor}>
      <div className="lm-section-head">
        <span>{title}</span>
        {note ? <span className="muted small lm-section-note">{note}</span> : null}
      </div>
      {children}
    </div>
  )
}

function downloadText(d: LocalDownload): string {
  const pct = percent(d)
  return [
    pct == null ? null : `${Math.round(pct)}%`,
    fmtSpeed(d.speed_bps),
    fmtEta(d.eta_seconds),
    typeof d.total_bytes === 'number' && d.total_bytes > 0
      ? `${fmtBytes(d.downloaded_bytes ?? 0)} / ${fmtBytes(d.total_bytes)}`
      : null,
  ]
    .filter(Boolean)
    .join(' · ')
}

/** The bar + Cancel shown under a catalog row or a custom download. */
function DownloadProgress({
  download,
  onCancel,
}: {
  download: LocalDownload
  onCancel: (id: string) => Promise<void>
}) {
  const [busy, setBusy] = useState(false)
  const queued = download.status === 'queued'
  return (
    <div className="lm-row-progress">
      <ProgressBar pct={queued ? null : percent(download)} text={queued ? 'queued' : downloadText(download)} />
      <button
        className="btn btn-xs"
        disabled={busy}
        onClick={() => {
          setBusy(true)
          void onCancel(download.id).finally(() => setBusy(false))
        }}
      >
        Cancel
      </button>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Running now (v3.9 §31.6)
// ---------------------------------------------------------------------------

/** `usage / budget GB`, amber above 85 %. */
function PoolBar({ pool, loaded }: { pool: PoolView; loaded: number }) {
  const warn = pool.pct > POOL_WARN_PCT
  const title = [
    `${fmtGb(pool.usage)} of the ${fmtGb(pool.budget)} memory budget in use — ${fmtGb(pool.free)} free`,
    pool.maxServers ? `up to ${pool.maxServers} models at once` : null,
    pool.ramGb ? `${pool.ramGb} GB RAM` : null,
  ]
    .filter(Boolean)
    .join(' · ')
  return (
    <div className={`lm-pool${warn ? ' lm-pool-warn' : ''}`} title={title}>
      <div
        className="lm-pool-bar"
        role="progressbar"
        aria-label="Memory budget in use"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.round(Math.min(100, pool.pct))}
      >
        <div className="lm-pool-fill" style={{ width: `${Math.min(100, pool.pct)}%` }} />
      </div>
      <span className="lm-pool-text">
        {(pool.usage / GB).toFixed(1)} / {(pool.budget / GB).toFixed(1)} GB
      </span>
      <span className="muted small">
        {loaded ? `${loaded} loaded` : 'nothing loaded'}
        {pool.maxServers ? ` · up to ${pool.maxServers} at once` : ''}
      </span>
    </div>
  )
}

/**
 * The output of one instance (`model`) or, without one, of the most recently
 * used. Every throttled output line re-reads, so an open log follows a start.
 */
function LogView({ model, live }: { model?: string; live: string[] }) {
  const [lines, setLines] = useState<string[] | null>(null)
  useEffect(() => {
    let alive = true
    void quiet(api.localServerLog(100, model)).then((res) => {
      if (alive && res) setLines(res.lines)
    })
    return () => {
      alive = false
    }
  }, [model, live])
  return (
    <pre className="lm-log" aria-live="polite">
      {(lines ?? live).join('\n') || 'No output yet.'}
    </pre>
  )
}

/** One llama-server instance: name + port | status | Keep loaded · Log · Stop. */
function InstanceRow({
  server,
  name,
  pinned,
  lastLine,
  liveLog,
  disabled,
  onPin,
  onStop,
}: {
  server: LocalServer
  /** The catalog name when known, the model id otherwise. */
  name: string
  pinned: boolean
  /** The newest output line of this instance — shown while it starts. */
  lastLine: string | null
  liveLog: string[]
  /** "Stop all" is running. */
  disabled: boolean
  onPin: (modelId: string, pinned: boolean) => Promise<void>
  onStop: (modelId: string) => Promise<void>
}) {
  const [busy, setBusy] = useState<'pin' | 'stop' | null>(null)
  const [showLog, setShowLog] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const model = server.model ?? ''
  const status = server.status
  const requests = num(server.active_requests) ?? 0
  const memory = num(server.memory_bytes)
  const meta = [
    name !== model ? model : null,
    server.port ? `port ${server.port}` : null,
    memory != null && memory > 0 ? `~${fmtGb(memory)}` : null,
  ]
    .filter(Boolean)
    .join(' · ')

  const run = async (kind: 'pin' | 'stop', fn: () => Promise<void>) => {
    setBusy(kind)
    setErr(null)
    try {
      await fn()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(null)
    }
  }

  return (
    <div className={`lm-instance lm-instance-${status}`} data-model={model}>
      <div className="lm-row-main">
        <span className="lm-row-name">
          <span className="strong ellipsis" title={server.base_url ?? undefined}>
            {name}
          </span>
          {pinned ? (
            <span className="chip chip-local" title="Keep loaded: never stopped on idle or to make room">
              pinned
            </span>
          ) : null}
          {server.restart_needed ? (
            <span className="chip chip-warn" title="Settings changed — the next request restarts it">
              restart needed
            </span>
          ) : null}
        </span>
        <span className="muted small ellipsis">{meta}</span>
      </div>
      <div className="lm-instance-status">
        {status === 'running' ? (
          <StatusPill kind="ok">running</StatusPill>
        ) : status === 'starting' ? (
          <StatusPill kind="warn">starting</StatusPill>
        ) : status === 'error' ? (
          <StatusPill kind="err" title={server.error ?? undefined}>
            error
          </StatusPill>
        ) : (
          <StatusPill kind="off">{status}</StatusPill>
        )}
        {requests > 0 ? (
          <span className="chip chip-running" title="Chat calls in flight on this instance">
            {requests} request{requests === 1 ? '' : 's'}
          </span>
        ) : null}
      </div>
      <div className="lm-row-action">
        <label
          className="toggle"
          title="Exempt from idle stop and from being unloaded to make room; starts with GrokPot"
        >
          <input
            type="checkbox"
            checked={pinned}
            disabled={disabled || busy != null}
            onChange={(e) => {
              const on = e.target.checked
              void run('pin', () => onPin(model, on))
            }}
          />
          Keep loaded
        </label>
        <button
          className="btn btn-xs"
          aria-expanded={showLog}
          onClick={() => setShowLog((v) => !v)}
          title="The last 100 lines this llama-server printed"
        >
          {showLog ? 'Hide log' : 'Log'}
        </button>
        <button
          className="btn btn-xs"
          disabled={disabled || busy != null}
          onClick={() => void run('stop', () => onStop(model))}
          title={status === 'error' ? 'Clear this failed start' : 'Unload this model'}
        >
          {busy === 'stop' ? 'Stopping…' : 'Stop'}
        </button>
      </div>
      {status === 'starting' && lastLine ? (
        <div className="lm-instance-detail lm-lastline mono muted small ellipsis" title={lastLine}>
          {lastLine}
        </div>
      ) : null}
      {status === 'error' && server.error ? (
        <div className="lm-instance-detail error small wrap">{server.error}</div>
      ) : null}
      {showLog ? (
        <div className="lm-instance-detail">
          <LogView model={model} live={liveLog} />
        </div>
      ) : null}
      {err ? <div className="lm-instance-detail error small wrap">{err}</div> : null}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Library row
// ---------------------------------------------------------------------------

function CatalogRow({
  entry,
  model,
  download,
  loaded,
  loading,
  loadTitle,
  ramGb,
  serverBusy,
  onDownload,
  onCancel,
  onLoad,
}: {
  entry: LocalCatalogEntry
  /** The file on disk, when this entry is downloaded. */
  model: LocalModel | null
  /** The newest download of this entry — active, failed or just finished. */
  download: LocalDownload | null
  loaded: boolean
  loading: boolean
  /** The Load button's title — the memory outlook (§31.6). */
  loadTitle: string
  ramGb: number | null | undefined
  serverBusy: boolean
  onDownload: (entry: LocalCatalogEntry) => Promise<void>
  onCancel: (id: string) => Promise<void>
  onLoad: (modelId: string) => Promise<void>
}) {
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const active = download != null && ACTIVE_DOWNLOAD.has(download.status) ? download : null
  const failed = download != null && download.status === 'error' && !model ? download : null
  const meta = [entry.params, entry.size_label ?? fmtBytes(entry.size_bytes), entry.family]
    .filter(Boolean)
    .join(' · ')
  const tags = entry.tags ?? []
  const modelId = model?.id ?? stem(entry.file)
  const rowErr = err ?? (failed ? failed.error || 'The download failed.' : null)

  const run = async (fn: () => Promise<void>) => {
    setBusy(true)
    setErr(null)
    try {
      await fn()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className={`lm-row${model ? ' lm-row-have' : ''}`} data-catalog={entry.id}>
      <div className="lm-row-main">
        <span className="lm-row-name">
          <span className="strong ellipsis" title={entry.notes ?? undefined}>
            {entry.name}
          </span>
          {entry.recommended ? <span className="chip chip-local">recommended</span> : null}
        </span>
        <span className="muted small ellipsis" title={`${entry.repo} · ${entry.file}`}>
          {meta}
        </span>
      </div>
      <div className="lm-row-chips">
        {tags.map((t) => (
          <span key={t} className="chip chip-tag">
            {t}
          </span>
        ))}
      </div>
      <FitBadge fit={entry.fit ?? model?.fit} ramGb={ramGb} minRamGb={entry.min_ram_gb} />
      <div className="lm-row-action">
        {model ? (
          <>
            <span className="ok small" title={model.path}>
              ✓ downloaded
            </span>
            {loaded ? (
              <span className="chip chip-running">loaded</span>
            ) : loading ? (
              <span className="chip chip-queued">loading…</span>
            ) : (
              <button
                className="btn btn-xs"
                disabled={busy || serverBusy}
                onClick={() => void run(() => onLoad(modelId))}
                title={loadTitle}
              >
                Load
              </button>
            )}
          </>
        ) : active ? null : (
          <button
            className="btn btn-xs btn-primary"
            disabled={busy}
            onClick={() => void run(() => onDownload(entry))}
            title={`${entry.repo} · ${entry.file}`}
          >
            {busy ? 'Starting…' : failed ? 'Retry' : 'Download'}
          </button>
        )}
      </div>
      {active ? <DownloadProgress download={active} onCancel={onCancel} /> : null}
      {rowErr ? (
        <div className="lm-row-err error small wrap">
          {rowErr}
          {entry.hf_url ? (
            <button className="link-btn" onClick={() => void openExternal(entry.hf_url)}>
              open repo ↗
            </button>
          ) : null}
        </div>
      ) : null}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Downloaded row
// ---------------------------------------------------------------------------

function ModelRow({
  model,
  loaded,
  loading,
  failed,
  pinned,
  estimate,
  hint,
  ramGb,
  serverBusy,
  onLoad,
  onUnload,
  onPin,
  onDelete,
}: {
  model: LocalModel
  loaded: boolean
  loading: boolean
  /** Its instance exists but could not start — Load tries again. */
  failed: boolean
  pinned: boolean
  /** Bytes this model takes when loaded (file + KV cache), when the backend says. */
  estimate: number | null
  /** The Load button's title — the memory outlook (§31.6). */
  hint: LoadHint
  ramGb: number | null | undefined
  /** "Stop all" is running. */
  serverBusy: boolean
  onLoad: (modelId: string) => Promise<void>
  /** v3.9: unloads this model only — the other instances keep running. */
  onUnload: (modelId: string) => Promise<void>
  onPin: (modelId: string, pinned: boolean) => Promise<void>
  onDelete: (model: LocalModel) => Promise<void>
}) {
  const [busy, setBusy] = useState(false)
  const [testing, setTesting] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [test, setTest] = useState<LocalTestResult | null>(null)
  const name = model.name || model.id
  const meta = [
    name !== model.id ? model.id : null,
    model.size_label ?? fmtBytes(model.size_bytes),
    model.params,
    model.quant,
    model.vision ? 'vision' : null,
  ]
    .filter(Boolean)
    .join(' · ')
  const tags = (model.tags ?? []).filter((t) => t !== 'loaded' && t !== 'local' && t !== 'pinned')

  const run = async (fn: () => Promise<void>) => {
    setBusy(true)
    setErr(null)
    try {
      await fn()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const runTest = async () => {
    setTesting(true)
    setTest(null)
    setErr(null)
    try {
      setTest(await api.testLocalModel(model.id))
    } catch (e) {
      setTest({ ok: false, error: errMsg(e) })
    } finally {
      setTesting(false)
    }
  }

  return (
    <div className="lm-row" data-model={model.id}>
      <div className="lm-row-main">
        <span className="strong ellipsis" title={model.path}>
          {name}
        </span>
        <span className="muted small ellipsis">{meta}</span>
      </div>
      <div className="lm-row-chips">
        {loaded ? <span className="chip chip-running">loaded</span> : null}
        {loading ? <span className="chip chip-queued">loading…</span> : null}
        {failed ? <span className="chip chip-failed">failed to load</span> : null}
        {pinned ? (
          <span className="chip chip-local" title="Keep loaded: starts with GrokPot, never stopped on idle">
            pinned
          </span>
        ) : null}
        {estimate != null ? (
          <span
            className={`chip chip-tag${hint.over ? ' lm-mem-over' : ''}`}
            title={hint.over ? hint.text : 'Estimated RAM when loaded: file + KV cache'}
          >
            ~{fmtGb(estimate)}
          </span>
        ) : null}
        {tags.map((t) => (
          <span key={t} className="chip chip-tag">
            {t}
          </span>
        ))}
      </div>
      <FitBadge fit={model.fit} ramGb={ramGb} />
      <div className="lm-row-action">
        <label
          className="toggle"
          title={
            loaded || loading
              ? 'Exempt from idle stop and from being unloaded to make room; starts with GrokPot'
              : 'Start it with GrokPot and keep it loaded — press Load to start it now'
          }
        >
          <input
            type="checkbox"
            checked={pinned}
            disabled={busy || serverBusy}
            onChange={(e) => {
              const on = e.target.checked
              void run(() => onPin(model.id, on))
            }}
          />
          Keep loaded
        </label>
        {loaded || loading ? (
          <button
            className="btn btn-xs"
            disabled={busy || serverBusy}
            onClick={() => void run(() => onUnload(model.id))}
            title="Stop this model's server — the others keep running"
          >
            Unload
          </button>
        ) : (
          <button
            className="btn btn-xs"
            disabled={busy || serverBusy}
            onClick={() => void run(() => onLoad(model.id))}
            title={failed ? `Try again — ${hint.text}` : hint.text}
          >
            Load
          </button>
        )}
        <button
          className="btn btn-xs"
          disabled={testing}
          onClick={() => void runTest()}
          title="Send one short prompt through this model (loads it if needed)"
        >
          {testing ? 'Testing…' : 'Test'}
        </button>
        <button className="btn btn-xs btn-danger" disabled={busy} onClick={() => void run(() => onDelete(model))}>
          Delete
        </button>
      </div>
      {test ? (
        test.ok ? (
          <div className="lm-row-err ok small wrap">
            ✓ works{typeof test.latency_ms === 'number' ? ` · ${Math.round(test.latency_ms)} ms` : ''}
            {test.reply ? ` · “${truncate(test.reply, 90)}”` : ''}
          </div>
        ) : (
          <div className="lm-row-err error small wrap">{test.error || 'The test failed.'}</div>
        )
      ) : null}
      {err ? <div className="lm-row-err error small wrap">{err}</div> : null}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Custom download + import
// ---------------------------------------------------------------------------

function CustomDownload({ onStarted }: { onStarted: () => void }) {
  const [repo, setRepo] = useState('')
  const [file, setFile] = useState('')
  const [url, setUrl] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [ok, setOk] = useState<string | null>(null)
  const ready = Boolean(url.trim()) || Boolean(repo.trim() && file.trim())

  const submit = async () => {
    if (!ready) return
    setBusy(true)
    setErr(null)
    setOk(null)
    const body: LocalDownloadRequest = url.trim()
      ? { url: url.trim() }
      : { repo: repo.trim(), file: file.trim() }
    try {
      const d = await api.downloadLocalModel(body)
      setOk(`Downloading ${d.file || d.model_id || 'the file'}…`)
      setRepo('')
      setFile('')
      setUrl('')
      onStarted()
      // The row below shows the live progress; this line only bridges the first event.
      window.setTimeout(() => setOk(null), 4000)
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="lm-form">
      <div className="lm-two">
        <input
          className="input mono"
          placeholder="repo — bartowski/Qwen2.5-7B-Instruct-GGUF"
          value={repo}
          onChange={(e) => setRepo(e.target.value)}
          aria-label="Hugging Face repository"
        />
        <input
          className="input mono"
          placeholder="file — Qwen2.5-7B-Instruct-Q4_K_M.gguf"
          value={file}
          onChange={(e) => setFile(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') void submit()
          }}
          aria-label="GGUF file name"
        />
      </div>
      <div className="connect-row">
        <input
          className="input mono"
          placeholder="…or a full URL to a .gguf"
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') void submit()
          }}
          aria-label="Direct download URL"
        />
        <button className="btn btn-xs btn-primary" disabled={!ready || busy} onClick={() => void submit()}>
          Download
        </button>
      </div>
      <div className="muted small wrap">
        Any GGUF on Hugging Face: the repo and the exact file name, or paste the file's URL.
      </div>
      {ok ? <div className="ok small wrap">{ok}</div> : null}
      {err ? <div className="error small wrap">{err}</div> : null}
    </div>
  )
}

function ImportForm({ onImported }: { onImported: () => void }) {
  const [path, setPath] = useState('')
  const [busy, setBusy] = useState<'link' | 'copy' | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [ok, setOk] = useState<string | null>(null)

  const submit = async (mode: 'link' | 'copy') => {
    const p = path.trim()
    if (!p) return
    setBusy(mode)
    setErr(null)
    setOk(null)
    try {
      const m = await api.importLocalModel(p, mode)
      setOk(`✓ Added ${m.name || m.id}${mode === 'link' ? ' (linked)' : ' (copied)'}`)
      setPath('')
      onImported()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(null)
    }
  }

  return (
    <div className="lm-form">
      <div className="connect-row">
        <input
          className="input mono"
          placeholder="/path/to/model.gguf"
          value={path}
          onChange={(e) => setPath(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') void submit('link')
          }}
          aria-label="Path to a GGUF file on this machine"
        />
        <button className="btn btn-xs" disabled={!path.trim() || busy != null} onClick={() => void submit('link')}>
          {busy === 'link' ? 'Linking…' : 'Link'}
        </button>
        <button className="btn btn-xs" disabled={!path.trim() || busy != null} onClick={() => void submit('copy')}>
          {busy === 'copy' ? 'Copying…' : 'Copy'}
        </button>
      </div>
      <div className="muted small wrap">
        Link keeps the file where it is (a 20 GB model is not duplicated); Copy puts a copy in the
        models folder.
      </div>
      {ok ? <div className="ok small wrap">{ok}</div> : null}
      {err ? <div className="error small wrap">{err}</div> : null}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Advanced settings
// ---------------------------------------------------------------------------

function NumSetting({
  label,
  keyName,
  settings,
  set,
  fallback,
  hint,
  min = 0,
  step = 1,
}: {
  label: string
  keyName: string
  settings: Settings
  set: (k: string, v: unknown) => void
  fallback: number | undefined
  hint?: string
  min?: number
  step?: number
}) {
  const id = `lm-${keyName}`
  return (
    <Field label={label} hint={hint} htmlFor={id}>
      <input
        id={id}
        className="input mono"
        type="number"
        min={min}
        step={step}
        value={settingNum(settings, keyName, fallback)}
        onChange={(e) => set(keyName, e.target.value === '' ? '' : Number(e.target.value))}
      />
    </Field>
  )
}

function TextSetting({
  label,
  keyName,
  settings,
  set,
  placeholder,
  hint,
}: {
  label: string
  keyName: string
  settings: Settings
  set: (k: string, v: unknown) => void
  placeholder?: string | null
  hint?: ReactNode
}) {
  const id = `lm-${keyName}`
  return (
    <Field label={label} hint={hint} htmlFor={id}>
      <input
        id={id}
        className="input mono"
        value={asText(settings[keyName])}
        placeholder={placeholder ?? undefined}
        spellCheck={false}
        onChange={(e) => set(keyName, e.target.value)}
      />
    </Field>
  )
}

// ---------------------------------------------------------------------------
// The card
// ---------------------------------------------------------------------------

export interface LocalModelsCardProps {
  provider: NormalizedProvider
  setup?: ProviderSetup
  settings: Settings
  set: (k: string, v: unknown) => void
  reloadModels: () => void
  expanded: boolean
  onToggle: () => void
  /** Deep link from the picker / banner: install the engine if needed and open. */
  autoStart?: boolean
  /** Live events from `useAppState` (SPEC-v3 §30.4). */
  engineInstall: EngineInstall | null
  downloads: Record<string, LocalDownload>
  /** The last `local_server` event — since v3.9 about one instance, not a summary. */
  localServer: LocalServer | null
  /** Output lines of every instance, oldest first. */
  localServerLog: string[]
  /** v3.9 (§31): the pool — instances by model id, the last `local_pool` event, logs by model. */
  localServers: Record<string, LocalServer>
  localPool: LocalPool | null
  localServerLogs: Record<string, string[]>
  /** Bumped on `provider_connected` — an install or a finished download. */
  providerTick?: number
}

export function LocalModelsCard({
  provider,
  setup,
  settings,
  set,
  reloadModels,
  expanded,
  onToggle,
  autoStart = false,
  engineInstall,
  downloads,
  localServer,
  localServerLog,
  localServers,
  localPool,
  localServerLogs,
  providerTick = 0,
}: LocalModelsCardProps) {
  const [local, setLocal] = useState<LocalStatus | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [loadErr, setLoadErr] = useState<string | null>(null)
  const [catalogFallback, setCatalogFallback] = useState<LocalCatalogEntry[] | null>(null)
  const [engineErr, setEngineErr] = useState<string | null>(null)
  const [showUrl, setShowUrl] = useState(false)
  const [installUrl, setInstallUrl] = useState('')
  /** "Stop all" in flight — every Load/Unload/Stop waits for it. */
  const [serverBusy, setServerBusy] = useState(false)
  const [serverErr, setServerErr] = useState<string | null>(null)
  /** The summary log (no instance to attach it to — a failed start on an older backend). */
  const [showLog, setShowLog] = useState(false)
  /**
   * A pin the user just toggled, shown until the pin call and the re-read
   * that follows it settle — so the checkbox never flips back meanwhile.
   */
  const [pinDraft, setPinDraft] = useState<Record<string, boolean>>({})
  const libraryRef = useRef<HTMLDivElement | null>(null)
  const { dialog, confirm } = useConfirm()
  const machine = thisMachine()

  // ---- snapshot ------------------------------------------------------------

  const load = useCallback(async () => {
    try {
      const res = await optional(api.localStatus())
      if (res === null) {
        setUnavailable(true)
        return
      }
      setUnavailable(false)
      setLoadErr(null)
      setLocal(res)
      if (!res.catalog) {
        const cat = await quiet(api.localCatalog())
        if (cat) setCatalogFallback(cat)
      }
    } catch (e) {
      setLoadErr(errMsg(e))
    }
  }, [])

  // One coalescing timer: a burst of events costs one GET /api/local.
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

  // The header needs the engine state even while collapsed: read once on mount.
  useEffect(() => {
    void load()
  }, [load])

  /**
   * Progress events come twice a second; only a *transition* (a download that
   * appears, finishes or fails, the engine install ending, the server changing
   * state) is worth a re-read. Between re-reads the rows move on the payloads.
   */
  const downloadsSig = useMemo(
    () =>
      Object.values(downloads)
        .map((d) => `${d.id}:${d.status}`)
        .sort()
        .join('|'),
    [downloads],
  )
  const engineSig = engineInstall
    ? `${engineInstall.status}:${engineInstall.version ?? ''}:${engineInstall.error ?? ''}`
    : ''
  const serverSig = localServer
    ? `${localServer.status}:${localServer.model ?? ''}:${localServer.restart_needed ? 1 : 0}:${localServer.error ?? ''}`
    : ''
  // v3.9 (§31): the pool's own transitions — a start/stop, a pin, a budget change.
  const poolSig = localPool
    ? `${localPool.usage_bytes ?? ''}:${localPool.budget_bytes ?? ''}:${(localPool.running ?? []).join(',')}:${(
        localPool.pinned ?? []
      ).join(',')}`
    : ''
  const instancesSig = useMemo(
    () =>
      Object.values(localServers)
        .map((s) => `${s.model ?? ''}:${s.status}:${s.pinned ? 1 : 0}:${s.restart_needed ? 1 : 0}`)
        .sort()
        .join('|'),
    [localServers],
  )

  useEffect(() => {
    if (expanded) scheduleLoad()
  }, [expanded, downloadsSig, engineSig, providerTick, scheduleLoad])

  // The pool feeds the header pill and the Downloaded chips, so its transitions
  // re-read even while the card is collapsed. The first run is the mount,
  // which the read above already covers.
  const poolSeen = useRef(false)
  useEffect(() => {
    if (!poolSeen.current) {
      poolSeen.current = true
      return
    }
    scheduleLoad()
  }, [serverSig, poolSig, instancesSig, scheduleLoad])

  // ---- derived -------------------------------------------------------------

  const engine = local?.engine ?? null
  const hardware = local?.hardware ?? null
  /** The backend's summary of the pool (the v3.8 `server` shape, kept for older UIs). */
  const summary: LocalServer | null = local?.server ?? null
  const models = useMemo(() => local?.models ?? [], [local])
  const catalog = useMemo(() => local?.catalog ?? catalogFallback ?? [], [local, catalogFallback])
  const wsInstalling = engineInstall != null && ACTIVE_INSTALL.has(engineInstall.status)
  const installing = Boolean(engine?.installing) || wsInstalling
  const install: EngineInstall | null = engineInstall ?? engine?.install ?? null
  const engineInstalled: boolean | null = engine ? engine.installed : provider.configured ? true : null
  /** The automatic pick failed (no asset, a 404, a broken zip…). */
  const engineProblem =
    engine?.error ?? (install?.status === 'error' ? install.error || 'The install failed.' : null)
  /** …and nothing else has provided a binary since — the URL fallback is due. */
  const pickFailed = Boolean(engineProblem) && !installing && !engine?.installed
  const modelCount = local ? models.length : provider.models.length
  // The draft wins over the snapshot: the toggle must follow what was just clicked.
  const autoStartOn =
    typeof settings.local_auto_start === 'boolean'
      ? settings.local_auto_start
      : local?.settings?.auto_start !== false

  /**
   * §31.6: one row per instance — the snapshot's `servers` (or, on a v3.8
   * backend, its single `server`) under the live events, which win field by
   * field. A `stopped` event has already dropped its key; the snapshot follows
   * on the next re-read.
   */
  const instances = useMemo(() => {
    const byId: Record<string, LocalServer> = {}
    const fromSnapshot =
      local?.servers ?? (summary?.model && summary.status !== 'stopped' ? [summary] : [])
    for (const s of fromSnapshot) if (s.model) byId[s.model] = s
    for (const [model, s] of Object.entries(localServers)) byId[model] = { ...byId[model], ...s }
    const list = Object.values(byId)
      .filter((s) => s.status !== 'stopped')
      .sort((a, b) => startTs(a) - startTs(b))
    return { byId, list }
  }, [local, summary, localServers])
  const running = useMemo(() => instances.list.filter((s) => s.status === 'running'), [instances])
  const starting = useMemo(() => instances.list.filter((s) => s.status === 'starting'), [instances])
  const failed = useMemo(() => instances.list.filter((s) => s.status === 'error'), [instances])

  const modelById = useMemo(() => new Map(models.map((m) => [m.id, m])), [models])
  const nameOf = useCallback(
    (modelId: string): string => modelById.get(modelId)?.name || modelId,
    [modelById],
  )

  /**
   * Pinned = the draft (just clicked), else the snapshot (re-read after every
   * pin), else the live event for an instance the snapshot has not seen yet.
   */
  const pinnedOf = useCallback(
    (modelId: string): boolean => {
      const draft = pinDraft[modelId]
      if (typeof draft === 'boolean') return draft
      const m = modelById.get(modelId)
      const snap = local?.servers?.find((s) => s.model === modelId)
      if (typeof m?.pinned === 'boolean' || typeof snap?.pinned === 'boolean') {
        return Boolean(m?.pinned) || Boolean(snap?.pinned)
      }
      return Boolean(localServers[modelId]?.pinned)
    },
    [pinDraft, modelById, local, localServers],
  )

  /** The live pool over the snapshot's; null on a backend without one. */
  const pool = useMemo(() => poolView(localPool ?? local?.pool), [localPool, local])
  /** How many instances the pool admits (0 = auto ⇒ the budget decides, capped at 8). */
  const maxAtOnce = pool?.maxServers || local?.settings?.max_servers || DEFAULT_MAX_SERVERS
  const hintFor = useCallback(
    (m: LocalModel): LoadHint => {
      const inst = instances.byId[m.id]
      const active = inst != null && (inst.status === 'running' || inst.status === 'starting')
      return loadHint(estimateOf(inst, m), pool, active)
    },
    [instances, pool],
  )

  const lastLineOf = (modelId: string): string | null => {
    const lines = localServerLogs[modelId]
    return lines?.length ? lines[lines.length - 1] : null
  }

  const idleMinutes = (() => {
    const draft = settings.local_idle_stop_minutes
    if (typeof draft === 'number' && Number.isFinite(draft)) return draft
    return local?.settings?.idle_stop_minutes ?? summary?.idle_stop_minutes ?? 30
  })()
  const idleSentence =
    idleMinutes > 0
      ? `Models start on first use and stop after ${idleMinutes} idle minute${idleMinutes === 1 ? '' : 's'}; pinned models stay loaded and start with GrokPot.`
      : 'Models start on first use and stay loaded until you stop them; pinned models also start with GrokPot.'

  /** Snapshot downloads with the live ones on top, by id. */
  const allDownloads = useMemo(() => {
    const out: Record<string, LocalDownload> = {}
    for (const d of local?.downloads ?? []) if (d.id) out[d.id] = d
    for (const [id, d] of Object.entries(downloads)) out[id] = d
    return out
  }, [local, downloads])

  const downloadFor = useCallback(
    (entry: LocalCatalogEntry): LocalDownload | null =>
      newest(
        Object.values(allDownloads).filter(
          (d) => d.catalog_id === entry.id || (d.repo === entry.repo && d.file === entry.file),
        ),
      ) ??
      entry.downloading ??
      null,
    [allDownloads],
  )

  /** Downloads that belong to no catalog row: custom repo/file and URL ones. */
  const customDownloads = useMemo(() => {
    const ids = new Set(catalog.map((c) => c.id))
    return Object.values(allDownloads)
      .filter((d) => !d.catalog_id || !ids.has(d.catalog_id))
      .sort((a, b) => startedAt(b) - startedAt(a))
  }, [allDownloads, catalog])

  // ---- actions -------------------------------------------------------------

  const installEngine = useCallback(async (url?: string) => {
    setEngineErr(null)
    try {
      const res = await api.installLocalEngine(url ? { url } : {})
      setLocal((cur) => (cur ? { ...cur, engine: res } : cur))
    } catch (e) {
      setEngineErr(errMsg(e))
    }
  }, [])

  const removeEngine = async () => {
    const { ok } = await confirm({
      title: 'Remove the downloaded llama-server?',
      body: 'Your models stay on disk. Set up downloads the engine again whenever you want it back.',
      confirmLabel: 'Remove',
    })
    if (!ok) return
    setEngineErr(null)
    try {
      const res = await api.removeLocalEngine()
      setLocal((cur) => (cur ? { ...cur, engine: res } : cur))
      reloadModels()
    } catch (e) {
      setEngineErr(errMsg(e))
    }
  }

  const startDownload = useCallback(
    async (entry: LocalCatalogEntry) => {
      await api.downloadLocalModel({ catalog_id: entry.id })
      scheduleLoad(100)
    },
    [scheduleLoad],
  )

  const cancelDownload = useCallback(
    async (id: string) => {
      await quiet(api.cancelLocalDownload(id))
      scheduleLoad(100)
    },
    [scheduleLoad],
  )

  // The per-model actions throw so the row that asked can show the reason next
  // to its button. Loading a second model no longer unloads the first (§31).
  const startServer = useCallback(
    async (modelId: string) => {
      await api.startLocalServer(modelId)
      scheduleLoad(100)
      reloadModels()
    },
    [scheduleLoad, reloadModels],
  )

  const stopServer = useCallback(
    async (modelId: string) => {
      await api.stopLocalServer(modelId)
      scheduleLoad(100)
      reloadModels()
    },
    [scheduleLoad, reloadModels],
  )

  const stopAll = useCallback(async () => {
    setServerBusy(true)
    setServerErr(null)
    try {
      await api.stopLocalServer()
      scheduleLoad(100)
      reloadModels()
    } catch (e) {
      setServerErr(errMsg(e))
    } finally {
      setServerBusy(false)
    }
  }, [scheduleLoad, reloadModels])

  /** Keep loaded — the same call for a running instance and a model on disk. */
  const pinModel = useCallback(
    async (modelId: string, on: boolean) => {
      setPinDraft((cur) => ({ ...cur, [modelId]: on }))
      try {
        await api.pinLocalModel(modelId, on)
        await load()
      } finally {
        setPinDraft((cur) => {
          if (!(modelId in cur)) return cur
          const next = { ...cur }
          delete next[modelId]
          return next
        })
      }
    },
    [load],
  )

  const deleteModel = useCallback(
    async (m: LocalModel) => {
      const inst = instances.byId[m.id]
      const inUse = inst != null && inst.status !== 'stopped'
      const size = m.size_label ?? fmtBytes(m.size_bytes)
      const { ok } = await confirm({
        title: `Delete ${m.name || m.id} (${size}) from disk?`,
        body: inUse
          ? 'This model is loaded right now — its server is stopped first, then the file is removed. Downloading it again is the only way back.'
          : 'The file (and its vision projector, if any) is removed. Downloading it again is the only way back.',
        confirmLabel: inUse ? 'Stop and delete' : 'Delete',
      })
      if (!ok) return
      await api.deleteLocalModel(m.id, inUse)
      await load()
      reloadModels()
    },
    [confirm, load, instances, reloadModels],
  )

  const afterChange = useCallback(() => {
    scheduleLoad(100)
    reloadModels()
  }, [scheduleLoad, reloadModels])

  const expandTo = (section: 'library' | null) => {
    if (!expanded) onToggle()
    if (section === 'library') {
      window.setTimeout(() => libraryRef.current?.scrollIntoView({ block: 'nearest' }), 50)
    }
  }

  /** Header "Set up": open the card and fetch the engine when it is missing. */
  const setUp = async () => {
    expandTo(null)
    let status = local
    if (!status) {
      status = await quiet(api.localStatus())
      if (status) setLocal(status)
    }
    if (status && !status.engine.installed && !status.engine.installing) await installEngine()
  }

  // Deep link from the picker's "Run a model on this Mac…" row / the banner:
  // install the engine if needed and show the library. Runs once, after the
  // first snapshot says whether there is anything to install.
  const started = useRef(false)
  useEffect(() => {
    if (!autoStart || started.current || !local) return
    started.current = true
    if (!expanded) onToggle()
    if (!local.engine.installed && !local.engine.installing) void installEngine()
  }, [autoStart, local, expanded, onToggle, installEngine])

  // ---- header --------------------------------------------------------------

  // §31.6: `starting …` while any instance starts, `running N models` for two
  // or more, `running <model>` for one, then an instance's (or the summary's)
  // start error, then the engine states of v3.8.
  const names = (list: LocalServer[]) => list.map((s) => nameOf(s.model ?? '')).join(', ')
  const startError = failed[0]?.error ?? (summary?.status === 'error' ? summary.error : null) ?? null
  const pill: { kind: 'ok' | 'warn' | 'err' | 'off'; text: string; title?: string } = starting.length
    ? {
        kind: 'warn',
        text: 'starting …',
        title: `Loading ${names(starting)}${running.length ? ` · ${running.length} running` : ''}`,
      }
    : running.length >= 2
      ? { kind: 'ok', text: `running ${running.length} models`, title: names(running) }
      : running.length === 1
        ? { kind: 'ok', text: `running ${nameOf(running[0].model ?? '')}`, title: running[0].model ?? undefined }
        : failed.length || summary?.status === 'error'
          ? { kind: 'err', text: 'error', title: startError ?? undefined }
          : installing
            ? { kind: 'warn', text: 'installing engine' }
            : engineProblem && !engineInstalled
              ? { kind: 'err', text: 'error', title: engineProblem }
              : engineInstalled
                ? { kind: 'ok', text: 'ready' }
                : { kind: 'off', text: 'not set up' }

  let action: JSX.Element
  if (unavailable) {
    action = (
      <button className="btn btn-xs" disabled title="This backend has no /api/local">
        Unavailable
      </button>
    )
  } else if (installing) {
    action = (
      <button className="btn btn-xs" disabled>
        Installing…
      </button>
    )
  } else if (engineInstalled === false || (engineInstalled === null && !provider.configured)) {
    action = (
      <button
        className="btn btn-xs btn-primary"
        onClick={(e) => {
          e.stopPropagation()
          void setUp()
        }}
      >
        Set up
      </button>
    )
  } else if (modelCount === 0) {
    action = (
      <button
        className="btn btn-xs btn-primary"
        onClick={(e) => {
          e.stopPropagation()
          expandTo('library')
        }}
      >
        Add a model
      </button>
    )
  } else {
    action = (
      <button
        className="btn btn-xs"
        onClick={(e) => {
          e.stopPropagation()
          expandTo(null)
        }}
      >
        Manage
      </button>
    )
  }

  // ---- engine block --------------------------------------------------------

  const installPct = install ? percent(install) : null
  const installText = install
    ? install.status === 'resolving'
      ? 'Finding the latest release…'
      : install.status === 'extracting'
        ? 'Extracting…'
        : install.status === 'downloading'
          ? [
              typeof install.total_bytes === 'number' && install.total_bytes > 0
                ? `${fmtBytes(install.downloaded_bytes ?? 0)} / ${fmtBytes(install.total_bytes)}`
                : fmtBytes(install.downloaded_bytes),
              installPct == null ? null : `${Math.round(installPct)}%`,
            ]
              .filter(Boolean)
              .join(' · ')
          : install.status
    : ''

  const urlFallback = (
    <div className="lm-form">
      <div className="connect-row">
        <input
          className="input mono"
          placeholder={`${RELEASES_URL}/download/<tag>/llama-<build>-bin-<platform>.zip`}
          value={installUrl}
          onChange={(e) => setInstallUrl(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && installUrl.trim()) void installEngine(installUrl.trim())
          }}
          aria-label="llama.cpp release asset URL"
        />
        <button
          className="btn btn-xs"
          disabled={!installUrl.trim() || installing}
          onClick={() => void installEngine(installUrl.trim())}
        >
          Install from URL
        </button>
        <button
          className="btn btn-xs"
          onClick={() => void openExternal(setup?.key_url ?? provider.key_url ?? RELEASES_URL)}
        >
          Releases ↗
        </button>
      </div>
      <div className="muted small wrap">
        Paste the URL of a release zip for this {machine} (a CUDA or Vulkan build, or a newer tag) —
        GrokPot downloads and unpacks it exactly like the automatic pick.
      </div>
    </div>
  )

  // ---- body ----------------------------------------------------------------

  return (
    <>
      <div className={`prov-card lm-card${expanded ? ' prov-card-open' : ''}`} data-provider={provider.id}>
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
          <span className="strong">Built-in (llama.cpp)</span>
          <StatusPill kind={pill.kind} title={pill.title}>
            {pill.text}
          </StatusPill>
          <span className="chip chip-local">free</span>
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
                This backend has no built-in engine yet (no <code className="mono">/api/local</code>).
                Update GrokPot, or use Ollama / LM Studio for local models.
              </div>
            ) : null}
            {loadErr ? <div className="error small wrap">{loadErr}</div> : null}
            {!local && !unavailable && !loadErr ? (
              <div className="muted small">Reading the engine state…</div>
            ) : null}

            {hardware ? (
              <div
                className="muted small lm-hardware"
                title={hardware.cpu_count ? `${hardware.cpu_count} CPU cores` : undefined}
              >
                {hardwareLine(hardware)}
              </div>
            ) : null}

            {local ? (
              <>
                {/* ---- Engine ---- */}
                <Section title="Engine">
                  {engine?.installed && !installing ? (
                    <div className="lm-line">
                      <span className="small">
                        llama-server {engine.version ? <b>{engine.version}</b> : null}
                        {engine.source ? ` · ${SOURCE_LABEL[engine.source] ?? engine.source}` : ''}
                      </span>
                      {engine.binary ? (
                        <code className="mono muted ellipsis lm-binary" title={engine.binary}>
                          {engine.binary}
                        </code>
                      ) : null}
                      <span className="spacer" />
                      <button
                        className="btn btn-xs"
                        onClick={() => void installEngine()}
                        title={
                          engine.source === 'download'
                            ? 'Download the latest release again'
                            : 'Download the prebuilt release next to this one'
                        }
                      >
                        {engine.source === 'download' ? 'Reinstall' : 'Download latest'}
                      </button>
                      {engine.source === 'download' ? (
                        <button className="btn btn-xs btn-danger" onClick={() => void removeEngine()}>
                          Remove
                        </button>
                      ) : null}
                    </div>
                  ) : installing ? (
                    <ProgressBar pct={install?.status === 'downloading' ? installPct : null} text={installText} />
                  ) : (
                    <div className="lm-line">
                      <span className="muted small wrap">
                        Not installed — one download{engine?.asset ? ` (${engine.asset})` : ''}, nothing
                        else to set up.
                      </span>
                      <span className="spacer" />
                      <button className="btn btn-xs btn-primary" onClick={() => void installEngine()}>
                        Install
                      </button>
                    </div>
                  )}
                  {engineErr ? <div className="error small wrap">{engineErr}</div> : null}
                  {pickFailed && engineProblem !== engineErr ? (
                    <div className="error small wrap">{engineProblem}</div>
                  ) : null}
                  {pickFailed || showUrl ? (
                    urlFallback
                  ) : (
                    <button className="link-btn lm-link-left" onClick={() => setShowUrl(true)}>
                      Install a different build (paste a release URL)
                    </button>
                  )}
                  <div className="lm-stack">
                    <TextSetting
                      label="Use a llama-server I already have"
                      keyName="local_server_binary"
                      settings={settings}
                      set={set}
                      placeholder="/opt/homebrew/bin/llama-server"
                      hint={
                        <>
                          A path or a full command line — Homebrew's{' '}
                          <code className="mono">brew install llama.cpp</code> puts one on your PATH, which
                          is picked up on its own. Takes effect after Save settings.
                        </>
                      }
                    />
                  </div>
                </Section>

                {/* ---- Library ---- */}
                <Section
                  title="Library"
                  note={catalog.length ? `${catalog.length} picks · Q4_K_M unless noted` : null}
                  anchor={libraryRef}
                >
                  {!engine?.installed && !installing ? (
                    <div className="muted small">
                      Models can be downloaded now; running them needs the engine above.
                    </div>
                  ) : null}
                  {catalog.length ? (
                    <div className="lm-catalog">
                      {catalog.map((entry) => {
                        const model =
                          models.find((m) => m.catalog_id === entry.id) ??
                          models.find((m) => m.file === entry.file) ??
                          null
                        const inst = model ? instances.byId[model.id] : undefined
                        return (
                          <CatalogRow
                            key={entry.id}
                            entry={entry}
                            model={model}
                            download={downloadFor(entry)}
                            loaded={inst?.status === 'running'}
                            loading={inst?.status === 'starting'}
                            loadTitle={model ? hintFor(model).text : 'Start a server with this model'}
                            ramGb={hardware?.ram_gb}
                            serverBusy={serverBusy}
                            onDownload={startDownload}
                            onCancel={cancelDownload}
                            onLoad={startServer}
                          />
                        )
                      })}
                    </div>
                  ) : (
                    <div className="muted small">
                      No catalog on this backend — use Custom download or Import.
                    </div>
                  )}
                </Section>

                {/* ---- Custom download ---- */}
                <Section title="Custom download">
                  <CustomDownload onStarted={() => scheduleLoad(100)} />
                  {customDownloads.length ? (
                    <div className="lm-catalog">
                      {customDownloads.map((d) => (
                        <div className="lm-row" key={d.id}>
                          <div className="lm-row-main">
                            <span className="strong ellipsis" title={d.url ?? undefined}>
                              {d.file || d.model_id || d.url || d.id}
                            </span>
                            <span className="muted small ellipsis">{d.repo || d.url || ''}</span>
                          </div>
                          <div className="lm-row-chips">
                            <span
                              className={`chip ${
                                d.status === 'done'
                                  ? 'chip-done'
                                  : d.status === 'error'
                                    ? 'chip-failed'
                                    : d.status === 'cancelled'
                                      ? 'chip-cancelled'
                                      : 'chip-queued'
                              }`}
                            >
                              {d.status}
                            </span>
                          </div>
                          {ACTIVE_DOWNLOAD.has(d.status) ? (
                            <DownloadProgress download={d} onCancel={cancelDownload} />
                          ) : null}
                          {d.status === 'error' && d.error ? (
                            <div className="lm-row-err error small wrap">{d.error}</div>
                          ) : null}
                        </div>
                      ))}
                    </div>
                  ) : null}
                </Section>

                {/* ---- Import ---- */}
                <Section title="Import from disk">
                  <ImportForm onImported={afterChange} />
                </Section>

                {/* ---- Downloaded ---- */}
                <Section
                  title="Downloaded"
                  note={
                    models.length
                      ? `${models.length} model${models.length === 1 ? '' : 's'}${
                          local.models_dir ? ` in ${local.models_dir}` : ''
                        }`
                      : null
                  }
                >
                  {models.length ? (
                    <div className="lm-catalog">
                      {models.map((m) => {
                        const inst = instances.byId[m.id]
                        return (
                          <ModelRow
                            key={m.id}
                            model={m}
                            loaded={inst?.status === 'running'}
                            loading={inst?.status === 'starting'}
                            failed={inst?.status === 'error'}
                            pinned={pinnedOf(m.id)}
                            estimate={estimateOf(inst, m)}
                            hint={hintFor(m)}
                            ramGb={hardware?.ram_gb}
                            serverBusy={serverBusy}
                            onLoad={startServer}
                            onUnload={stopServer}
                            onPin={pinModel}
                            onDelete={deleteModel}
                          />
                        )
                      })}
                    </div>
                  ) : (
                    <div className="muted small">
                      Nothing on disk yet — pick one from the library above; the first request loads it.
                    </div>
                  )}
                </Section>

                {/* ---- Running now (§31.6) ---- */}
                <Section
                  title="Running now"
                  note={instances.list.length ? `${instances.list.length} loaded · up to ${maxAtOnce} at once` : null}
                >
                  {pool ? <PoolBar pool={pool} loaded={running.length + starting.length} /> : null}
                  {instances.list.length ? (
                    <div className="lm-instances">
                      {instances.list.map((s) => {
                        const model = s.model ?? ''
                        return (
                          <InstanceRow
                            key={model}
                            server={s}
                            name={nameOf(model)}
                            pinned={pinnedOf(model)}
                            lastLine={lastLineOf(model)}
                            liveLog={localServerLogs[model] ?? NO_LINES}
                            disabled={serverBusy}
                            onPin={pinModel}
                            onStop={stopServer}
                          />
                        )
                      })}
                    </div>
                  ) : (
                    <>
                      <div className="lm-line">
                        <StatusPill kind={summary?.status === 'error' ? 'err' : 'off'}>
                          {summary?.status === 'error' ? 'error' : 'idle'}
                        </StatusPill>
                        <span className="muted small">
                          {autoStartOn
                            ? 'Nothing loaded — agents start models on first use, or press Load.'
                            : 'Nothing loaded — auto-start is off; press Load on a model.'}
                        </span>
                      </div>
                      {summary?.status === 'error' && summary.error ? (
                        <div className="error small wrap">
                          {summary.model ? `Could not start ${nameOf(summary.model)}: ` : ''}
                          {summary.error}
                        </div>
                      ) : null}
                      {summary?.status === 'error' || localServerLog.length || showLog ? (
                        <button className="link-btn lm-link-left" onClick={() => setShowLog((v) => !v)}>
                          {showLog ? 'Hide log' : 'Show log'}
                        </button>
                      ) : null}
                      {showLog ? <LogView live={localServerLog} /> : null}
                    </>
                  )}
                  <div className="lm-instance-foot">
                    {instances.list.length >= 2 ? (
                      <button
                        className="btn btn-xs"
                        disabled={serverBusy}
                        onClick={() => void stopAll()}
                        title="Unload every model"
                      >
                        {serverBusy ? 'Stopping…' : 'Stop all'}
                      </button>
                    ) : null}
                    <span className="muted small wrap">{idleSentence}</span>
                  </div>
                  {serverErr ? <div className="error small wrap">{serverErr}</div> : null}
                </Section>

                {/* ---- Advanced ---- */}
                <details className="lm-advanced">
                  <summary>Advanced</summary>
                  <div className="muted small wrap">
                    Saved with Save settings. A loaded model picks the new values up on its next request.
                  </div>
                  <NumSetting
                    label="Max models loaded at once"
                    keyName="local_max_servers"
                    settings={settings}
                    set={set}
                    fallback={local.settings?.max_servers ?? 0}
                    hint={`0 = as many as fit the memory budget (up to ${DEFAULT_MAX_SERVERS}). Each loaded model is its own llama-server.`}
                  />
                  <NumSetting
                    label="Memory budget (GB)"
                    keyName="local_memory_budget_gb"
                    settings={settings}
                    set={set}
                    fallback={local.settings?.memory_budget_gb ?? 0}
                    step={0.5}
                    hint={`0 = 70 % of RAM${
                      typeof hardware?.ram_gb === 'number' && hardware.ram_gb > 0
                        ? ` (about ${Math.round(hardware.ram_gb * 0.7)} GB here)`
                        : ''
                    }. Loaded models share it; the least recently used idle one is unloaded to make room.`}
                  />
                  <NumSetting
                    label="Context (tokens)"
                    keyName="local_context"
                    settings={settings}
                    set={set}
                    fallback={local.settings?.context ?? 8192}
                    hint="Per request. Each server reserves context × parallel."
                    min={256}
                  />
                  <NumSetting
                    label="GPU layers"
                    keyName="local_gpu_layers"
                    settings={settings}
                    set={set}
                    fallback={local.settings?.gpu_layers ?? 99}
                    hint="99 offloads everything to the GPU; 0 runs on the CPU."
                  />
                  <NumSetting
                    label="Threads"
                    keyName="local_threads"
                    settings={settings}
                    set={set}
                    fallback={local.settings?.threads ?? 0}
                    hint="0 lets llama.cpp choose."
                  />
                  <NumSetting
                    label="Parallel requests"
                    keyName="local_parallel"
                    settings={settings}
                    set={set}
                    fallback={local.settings?.parallel ?? 1}
                    hint="Agents that share one model at once. Each slot costs a full context."
                    min={1}
                  />
                  <NumSetting
                    label="Stop after idle (min)"
                    keyName="local_idle_stop_minutes"
                    settings={settings}
                    set={set}
                    fallback={local.settings?.idle_stop_minutes ?? 30}
                    hint="Per model; pinned ones are exempt. 0 keeps them loaded until you stop them."
                  />
                  <NumSetting
                    label="First port"
                    keyName="local_port"
                    settings={settings}
                    set={set}
                    fallback={local.settings?.port ?? 11435}
                    hint="Each loaded model takes the next free port."
                    min={1}
                  />
                  <TextSetting
                    label="Extra arguments"
                    keyName="local_extra_args"
                    settings={settings}
                    set={set}
                    placeholder={local.settings?.extra_args || '--flash-attn'}
                    hint="Appended to every llama-server command line."
                  />
                  <TextSetting
                    label="Engine folder"
                    keyName="local_engine_dir"
                    settings={settings}
                    set={set}
                    placeholder={local.engine_dir ?? ''}
                    hint="Where the downloaded llama-server lives. Empty = the default shown."
                  />
                  <TextSetting
                    label="Models folder"
                    keyName="local_models_dir"
                    settings={settings}
                    set={set}
                    placeholder={local.models_dir ?? ''}
                    hint="Where downloads and imports go. Empty = the default shown."
                  />
                  <label className="toggle">
                    <input
                      type="checkbox"
                      checked={autoStartOn}
                      onChange={(e) => set('local_auto_start', e.target.checked)}
                    />
                    Start models on their own when an agent uses them
                  </label>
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
