import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { api, errMsg, optional } from '../api'
import { openExternal } from './settings/ProviderConnect'
import { useConfirm, type ConfirmRequest, type ConfirmResult } from './ConfirmDialog'
import { ago, stamp } from '../format'
import type { SettingsTarget } from './settings/SettingsModal'
import type {
  DeploymentRow,
  Project,
  ProjectVercel,
  VercelDomain,
  VercelEnvVar,
  VercelProjectSummary,
  VercelStatus,
} from '../types'

/** How long a burst of `deployment` events is coalesced before the tab re-reads. */
const RE_READ_MS = 300

/** How many build-log lines the expander shows (the hook keeps 200, the API 200). */
const LOG_VIEW_CAP = 400

/** Vercel's own guide for the DNS records an unverified domain needs. */
const DNS_DOCS_URL = 'https://vercel.com/docs/domains/working-with-domains/add-a-domain'

/** Framework slugs Vercel understands, for the link form's suggestions. */
const FRAMEWORKS = [
  'nextjs',
  'vite',
  'astro',
  'remix',
  'sveltekit',
  'nuxt',
  'create-react-app',
  'gatsby',
  'vue',
  'angular',
  'hugo',
  'eleventy',
  'docusaurus',
  'static',
]

const ENV_TARGETS = ['production', 'preview', 'development'] as const

type Confirm = (request: ConfirmRequest) => Promise<ConfirmResult>

// ---------------------------------------------------------------------------
// Helpers shared with the header chip (ProjectFocus) — exported on purpose.
// ---------------------------------------------------------------------------

/** `https://my-app.vercel.app/x` / `my-app.vercel.app` → `my-app.vercel.app`. */
export function hostOf(url?: string | null): string {
  if (!url) return ''
  return url
    .trim()
    .replace(/^[a-z]+:\/\//i, '')
    .replace(/[/?#].*$/, '')
}

/** Vercel hands out bare hosts; the browser wants a scheme. */
export function withScheme(url?: string | null): string | null {
  const t = (url ?? '').trim()
  if (!t) return null
  return /^[a-z]+:\/\//i.test(t) ? t : `https://${t}`
}

/** QUEUED / INITIALIZING / BUILDING — a deployment still on its way. */
export function isActiveState(state?: string | null): boolean {
  return state === 'QUEUED' || state === 'INITIALIZING' || state === 'BUILDING'
}

/** Class suffix for the state dot / pill; anything unknown renders neutral. */
export function stateClass(state?: string | null): string {
  const s = (state ?? '').toUpperCase()
  return ['QUEUED', 'INITIALIZING', 'BUILDING', 'READY', 'ERROR', 'CANCELED'].includes(s)
    ? s
    : 'UNKNOWN'
}

/** The newest live row for a project, or null. */
export function latestFor(
  live: Record<number, DeploymentRow>,
  projectId: number,
): DeploymentRow | null {
  let best: DeploymentRow | null = null
  for (const d of Object.values(live)) {
    if (d.project_id !== projectId) continue
    if (!best || d.id > best.id) best = d
  }
  return best
}

function fmtDuration(seconds?: number | null): string {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) return ''
  const s = Math.round(seconds)
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  const rest = s % 60
  if (m < 60) return rest ? `${m}m ${rest}s` : `${m}m`
  const h = Math.floor(m / 60)
  return `${h}h ${m % 60}m`
}

/** What the backend will call the Vercel project — display only, it slugifies itself. */
function slugify(name: string): string {
  return name
    .toLowerCase()
    .replace(/[^a-z0-9-]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 100)
}

/** Newest first: by creation time when both rows carry one, else by local id. */
function newestFirst(a: DeploymentRow, b: DeploymentRow): number {
  const ta = a.created_at ? Date.parse(a.created_at) : NaN
  const tb = b.created_at ? Date.parse(b.created_at) : NaN
  if (Number.isFinite(ta) && Number.isFinite(tb) && ta !== tb) return tb - ta
  return b.id - a.id
}

/**
 * The REST read returns the last 200 lines; the socket has streamed some of the
 * same lines since the tab (or the app) started listening. Find where the live
 * stream starts inside the fetched log and splice, so nothing repeats and
 * nothing before the reload is lost. No overlap → append.
 */
export function mergeLog(seed: string[], live: string[]): string[] {
  if (live.length === 0) return seed
  if (seed.length === 0) return live
  const first = live[0]
  for (let i = 0; i < seed.length; i++) {
    if (seed[i] !== first) continue
    const span = Math.min(seed.length - i, live.length)
    let ok = true
    for (let k = 1; k < span; k++) {
      if (seed[i + k] !== live[k]) {
        ok = false
        break
      }
    }
    if (ok) return seed.slice(0, i).concat(live)
  }
  return seed.concat(live)
}

/** Where "Open on Vercel" goes: the project page when the scope is known. */
function vercelProjectUrl(
  status: VercelStatus | null,
  pv: ProjectVercel | null,
  fallback: DeploymentRow | null,
): string {
  const scope = (status?.team_slug || status?.username || '').trim()
  const name = (pv?.vercel_project_name ?? '').trim()
  if (scope && name) return `https://vercel.com/${scope}/${name}`
  if (fallback?.inspector_url) return fallback.inspector_url
  return 'https://vercel.com/dashboard'
}

async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    return false
  }
}

// ---------------------------------------------------------------------------
// Small pieces
// ---------------------------------------------------------------------------

function ListHead({
  title,
  count,
  busy,
  onRefresh,
  children,
}: {
  title: string
  count: number | null
  busy: boolean
  onRefresh: () => void
  children?: ReactNode
}) {
  return (
    <div className="tab-head">
      <h3 className="section-title">{title}</h3>
      {count != null ? <span className="muted small">{count}</span> : null}
      <span className="spacer" />
      {children}
      <button
        className="btn btn-xs btn-ghost"
        disabled={busy}
        onClick={onRefresh}
        title={`Reload ${title.toLowerCase()}`}
        aria-label={`Reload ${title.toLowerCase()}`}
      >
        {busy ? '…' : '↻'}
      </button>
    </div>
  )
}

export function StatePill({ state }: { state?: string | null }) {
  const cls = stateClass(state)
  return (
    <span className={`dep-state dep-state-${cls}`} title={state ?? ''}>
      <span className="dep-dot" aria-hidden="true" />
      {(state ?? 'unknown').toLowerCase()}
    </span>
  )
}

/**
 * Build-log expander: seeds from `GET /api/deployments/{id}` once, then follows
 * the `deployment_log` lines the hook keeps for this deployment.
 */
function DeploymentLogs({ row, live }: { row: DeploymentRow; live: string[] }) {
  const [seed, setSeed] = useState<string[] | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const boxRef = useRef<HTMLPreElement | null>(null)

  useEffect(() => {
    let alive = true
    void optional(api.deployment(row.id))
      .then((res) => {
        if (!alive) return
        setSeed((res?.events ?? []).map((e) => e.text))
      })
      .catch((e: unknown) => {
        if (alive) setErr(errMsg(e))
      })
    return () => {
      alive = false
    }
  }, [row.id])

  const lines = useMemo(() => mergeLog(seed ?? [], live).slice(-LOG_VIEW_CAP), [seed, live])

  // Follow the tail while the build streams.
  useEffect(() => {
    const el = boxRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [lines.length])

  return (
    <div className="dep-logs">
      {err ? <div className="error small wrap">{err}</div> : null}
      {seed === null && live.length === 0 ? (
        <div className="muted small">Loading build log…</div>
      ) : lines.length === 0 ? (
        <div className="muted small">
          {isActiveState(row.state) ? 'Waiting for the first build lines…' : 'Vercel kept no build log for this deployment.'}
        </div>
      ) : (
        <pre ref={boxRef} className="dep-log">
          {lines.join('\n')}
        </pre>
      )}
      {row.inspector_url ? (
        <button className="link small" onClick={() => void openExternal(row.inspector_url)}>
          Full log on Vercel ↗
        </button>
      ) : null}
    </div>
  )
}

function DeploymentItem({
  row,
  live,
  isCurrentProduction,
  busy,
  onCancel,
  onPromote,
  onRollback,
}: {
  row: DeploymentRow
  live: string[]
  isCurrentProduction: boolean
  busy: boolean
  onCancel: (row: DeploymentRow) => void
  onPromote: (row: DeploymentRow) => void
  onRollback: (row: DeploymentRow) => void
}) {
  const [open, setOpen] = useState(false)
  const active = isActiveState(row.state)
  const url = withScheme(row.url)
  const who = row.triggered_by
    ? row.triggered_by.agent_name ?? (row.triggered_by.agent_id != null ? `agent #${row.triggered_by.agent_id}` : 'you')
    : null
  const duration = fmtDuration(row.duration_seconds)
  const production = row.target === 'production'

  return (
    <div className={`dep-row${active ? ' dep-row-active' : ''}`}>
      <StatePill state={row.state} />
      <span className="dep-target">
        <span className={`chip dep-target-${production ? 'production' : 'preview'}`}>{row.target}</span>
        {isCurrentProduction ? (
          <span className="chip chip-done" title="What the production URL serves right now">
            live
          </span>
        ) : null}
        {row.source === 'git' ? (
          <span className="chip chip-tag mono" title={row.sha ?? undefined}>
            {row.ref ? `git · ${row.ref}` : 'git'}
          </span>
        ) : row.source === 'files' ? (
          <span className="chip chip-tag">folder</span>
        ) : null}
      </span>
      <span className="dep-url">
        {url ? (
          <button className="link mono ellipsis" onClick={() => void openExternal(url)} title={url}>
            {hostOf(url)}
          </button>
        ) : (
          <span className="muted small">no URL yet</span>
        )}
      </span>
      <span className="dep-who muted small" title={stamp(row.created_at)}>
        {who ? `by ${who} · ` : ''}
        {row.created_at ? ago(row.created_at) : ''}
        {duration ? ` · ${duration}` : ''}
      </span>
      <span className="dep-actions">
        <button
          className={`btn btn-xs${open ? ' btn-active' : ''}`}
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
        >
          Logs
        </button>
        {active ? (
          <button className="btn btn-xs btn-danger" disabled={busy} onClick={() => onCancel(row)}>
            Cancel
          </button>
        ) : null}
        {row.state === 'READY' && !production ? (
          <button
            className="btn btn-xs"
            disabled={busy}
            onClick={() => onPromote(row)}
            title="Serve this preview at the production URL"
          >
            Promote to production
          </button>
        ) : null}
        {row.state === 'READY' && production && !isCurrentProduction ? (
          <button
            className="btn btn-xs"
            disabled={busy}
            onClick={() => onRollback(row)}
            title="Serve this older build at the production URL again"
          >
            Roll back to this
          </button>
        ) : null}
      </span>
      {row.error ? <div className="dep-row-err error small wrap">{row.error}</div> : null}
      {open ? (
        <div className="dep-row-logs">
          <DeploymentLogs row={row} live={live} />
        </div>
      ) : null}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Link form (connected, not linked)
// ---------------------------------------------------------------------------

function LinkForm({
  project,
  pv,
  onLinked,
}: {
  project: Project
  pv: ProjectVercel
  onLinked: (res: ProjectVercel) => void
}) {
  const [mode, setMode] = useState<'create' | 'pick'>('create')
  const [name, setName] = useState(project.name)
  const [root, setRoot] = useState(pv.deploy_root ?? '')
  const [framework, setFramework] = useState(pv.framework ?? '')
  const [query, setQuery] = useState('')
  const [results, setResults] = useState<VercelProjectSummary[] | null>(null)
  const [searching, setSearching] = useState(false)
  const [searchErr, setSearchErr] = useState<string | null>(null)
  const [picked, setPicked] = useState<VercelProjectSummary | null>(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  // The picker: debounced while typing, immediate on open.
  useEffect(() => {
    if (mode !== 'pick') return
    let live = true
    const q = query.trim()
    const timer = window.setTimeout(() => {
      setSearching(true)
      setSearchErr(null)
      void optional(api.vercelProjects(q))
        .then((res) => {
          if (!live) return
          setResults(res ?? [])
          if (res === null) setSearchErr('This backend cannot list your Vercel projects yet.')
        })
        .catch((e: unknown) => {
          if (live) setSearchErr(errMsg(e))
        })
        .finally(() => {
          if (live) setSearching(false)
        })
    }, q ? 350 : 0)
    return () => {
      live = false
      window.clearTimeout(timer)
    }
  }, [mode, query])

  const git = pv.git?.repo ? pv.git : null
  const viaGit = git !== null && pv.deploy_source !== 'files'
  const slug = slugify(name.trim() || project.name)
  const detectedRoot = pv.deploy_root ?? ''

  const pickedMatchesRepo =
    picked?.link?.repo && git
      ? (picked.link.org ?? '').toLowerCase() === (git.org ?? '').toLowerCase() &&
        (picked.link.repo ?? '').toLowerCase() === (git.repo ?? '').toLowerCase()
      : false

  const submit = async () => {
    if (mode === 'pick' && !picked) {
      setErr('Pick a Vercel project first.')
      return
    }
    setBusy(true)
    setErr(null)
    try {
      const rootValue = root.trim()
      const body = {
        ...(mode === 'create'
          ? { create: true, ...(name.trim() && name.trim() !== project.name ? { name: name.trim() } : {}) }
          : { vercel_project: picked?.id ?? '' }),
        ...(rootValue && rootValue !== detectedRoot ? { deploy_root: rootValue } : {}),
        ...(framework.trim() ? { framework: framework.trim() } : {}),
      }
      const res = await optional(api.linkVercel(project.id, body))
      if (res === null) {
        setErr('Linking to Vercel needs a newer backend.')
        return
      }
      if (res.error && !res.linked) {
        setErr(res.error)
        return
      }
      onLinked(res)
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const list = results ?? []

  return (
    <div className="card dep-link">
      <div className="repo-card-head">
        <span aria-hidden="true">▲</span>
        <span className="strong">Link to Vercel</span>
        <span className="spacer" />
        {pv.framework ? (
          <span className="chip chip-tag" title="Detected from the workspace">
            {pv.framework}
          </span>
        ) : null}
      </div>

      <div className="tabs" role="tablist">
        <button
          role="tab"
          aria-selected={mode === 'create'}
          className={`tab${mode === 'create' ? ' tab-on' : ''}`}
          onClick={() => setMode('create')}
        >
          Create “{slug || project.name}”
        </button>
        <button
          role="tab"
          aria-selected={mode === 'pick'}
          className={`tab${mode === 'pick' ? ' tab-on' : ''}`}
          onClick={() => setMode('pick')}
        >
          Link an existing project
        </button>
      </div>

      {mode === 'create' ? (
        <>
          <div className="field-block">
            <label className="lbl" htmlFor="dep-name">
              Vercel project
            </label>
            <div className="field-ctl">
              <input
                id="dep-name"
                className="input mono"
                value={name}
                spellCheck={false}
                placeholder={project.name}
                onChange={(e) => setName(e.target.value)}
              />
            </div>
          </div>
          <div className="muted small wrap">
            {viaGit ? (
              <>
                Creates <code className="mono">{slug}</code> connected to{' '}
                <code className="mono">
                  github.com/{git.org}/{git.repo}
                </code>{' '}
                — deploys from git{git.branch ? ` (${git.branch})` : ''}.
              </>
            ) : (
              <>
                Creates <code className="mono">{slug}</code> — deploys the folder{' '}
                <code className="mono">{root.trim() || detectedRoot || 'workspace'}</code>.
              </>
            )}{' '}
            A name that is taken gets a -2 / -3 suffix.
          </div>
        </>
      ) : (
        <>
          <div className="tab-head">
            <h3 className="section-title">Your Vercel projects</h3>
            <span className="spacer" />
            <input
              className="input input-xs repo-search"
              placeholder="Search…"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              aria-label="Search your Vercel projects"
            />
          </div>
          {searchErr ? <div className="error small wrap">{searchErr}</div> : null}
          {results === null && !searchErr ? <div className="muted small">Loading projects…</div> : null}
          {results !== null && list.length === 0 && !searchErr ? (
            <div className="empty small">
              {query.trim() ? 'Nothing matched that search.' : 'Vercel returned no projects for this scope.'}
            </div>
          ) : null}
          <div className="repo-pick-list">
            {list.map((r) => (
              <div
                key={r.id}
                className={`repo-pick-row${picked?.id === r.id ? ' repo-pick-on' : ''}`}
                role="button"
                tabIndex={0}
                onClick={() => {
                  setPicked(r)
                  setErr(null)
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault()
                    setPicked(r)
                    setErr(null)
                  }
                }}
              >
                <span className="repo-pick-main">
                  <span className="strong mono">{r.name}</span>
                  {r.framework ? <span className="chip chip-tag">{r.framework}</span> : null}
                  {r.link?.repo ? (
                    <span className="chip mono" title="Connected repository">
                      {r.link.org ? `${r.link.org}/` : ''}
                      {r.link.repo}
                    </span>
                  ) : null}
                  <span className="spacer" />
                  {r.updated_at ? <span className="muted small">{ago(r.updated_at)}</span> : null}
                  {r.production_url ? (
                    <button
                      className="btn btn-xs btn-ghost"
                      title={withScheme(r.production_url) ?? undefined}
                      onClick={(e) => {
                        e.stopPropagation()
                        void openExternal(withScheme(r.production_url))
                      }}
                    >
                      ↗
                    </button>
                  ) : null}
                </span>
              </div>
            ))}
          </div>
          {searching ? <div className="muted small">Searching…</div> : null}
          {picked ? (
            <div className="muted small wrap">
              Links to <code className="mono">{picked.name}</code>
              {picked.link?.repo ? (
                <>
                  , connected to{' '}
                  <code className="mono">
                    github.com/{picked.link.org}/{picked.link.repo}
                  </code>
                  {pickedMatchesRepo
                    ? ' — deploys from git.'
                    : git
                      ? ` — that is not this project’s repository, so it deploys the folder ${root.trim() || detectedRoot || 'workspace'}.`
                      : ` — deploys the folder ${root.trim() || detectedRoot || 'workspace'}.`}
                </>
              ) : (
                <> — deploys the folder <code className="mono">{root.trim() || detectedRoot || 'workspace'}</code>.</>
              )}
            </div>
          ) : null}
        </>
      )}

      <div className="field-block">
        <label className="lbl" htmlFor="dep-root">
          Deploy root
        </label>
        <div className="field-ctl">
          <input
            id="dep-root"
            className="input mono"
            value={root}
            spellCheck={false}
            placeholder={detectedRoot || '<workspace>'}
            onChange={(e) => setRoot(e.target.value)}
          />
        </div>
        <div className="muted small">
          Auto-detected: the repo clone when there is one, else the workspace. Only the files here are
          uploaded for folder deploys.
        </div>
      </div>
      <div className="field-block">
        <label className="lbl" htmlFor="dep-framework">
          Framework
        </label>
        <div className="field-ctl">
          <input
            id="dep-framework"
            className="input mono"
            list="dep-frameworks"
            value={framework}
            spellCheck={false}
            placeholder={pv.framework ? `detected: ${pv.framework}` : 'auto-detect on Vercel'}
            onChange={(e) => setFramework(e.target.value)}
          />
          <datalist id="dep-frameworks">
            {FRAMEWORKS.map((f) => (
              <option key={f} value={f} />
            ))}
          </datalist>
        </div>
        <div className="muted small">
          {pv.framework
            ? `Detected ${pv.framework} from the workspace; change it only if Vercel builds the wrong thing.`
            : 'Nothing recognisable in the workspace yet — Vercel auto-detects at build time.'}
        </div>
      </div>

      {err ? <div className="error small wrap">{err}</div> : null}

      <div className="row-right">
        <button
          className="btn btn-xs btn-primary"
          disabled={busy || (mode === 'pick' && !picked)}
          onClick={() => void submit()}
        >
          {busy ? (mode === 'create' ? 'Creating…' : 'Linking…') : mode === 'create' ? 'Create & link' : 'Link'}
        </button>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Environment variables
// ---------------------------------------------------------------------------

function EnvSection({ projectId, confirm }: { projectId: number; confirm: Confirm }) {
  const [rows, setRows] = useState<VercelEnvVar[] | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [adding, setAdding] = useState(false)
  const [key, setKey] = useState('')
  const [value, setValue] = useState('')
  const [targets, setTargets] = useState<string[]>([...ENV_TARGETS])

  const load = useCallback(async () => {
    setBusy(true)
    setErr(null)
    try {
      const res = await optional(api.vercelEnv(projectId))
      setRows(res ?? [])
      if (res === null) setErr('This backend cannot read environment variables yet.')
    } catch (e) {
      setErr(errMsg(e))
      setRows((cur) => cur ?? [])
    } finally {
      setBusy(false)
    }
  }, [projectId])

  useEffect(() => {
    void load()
  }, [load])

  const add = async () => {
    const k = key.trim()
    if (!k) {
      setErr('Give the variable a name.')
      return
    }
    if (!targets.length) {
      setErr('Pick at least one target.')
      return
    }
    setBusy(true)
    setErr(null)
    try {
      const res = await optional(api.setVercelEnv(projectId, k, value, targets))
      if (res === null) {
        setErr('Setting environment variables needs a newer backend.')
        return
      }
      setRows(res)
      setKey('')
      setValue('')
      setAdding(false)
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const remove = async (v: VercelEnvVar) => {
    const res = await confirm({
      title: `Remove ${v.key}?`,
      body: `Deployments after this one build without it${v.target?.length ? ` on ${v.target.join(', ')}` : ''}. Running deployments are not touched.`,
      confirmLabel: 'Remove',
    })
    if (!res.ok) return
    setBusy(true)
    setErr(null)
    try {
      const out = await optional(api.removeVercelEnv(projectId, v.id))
      if (out === null) {
        setErr('Removing environment variables needs a newer backend.')
        return
      }
      setRows(out)
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const toggleTarget = (t: string) =>
    setTargets((cur) => (cur.includes(t) ? cur.filter((x) => x !== t) : [...cur, t]))

  const list = rows ?? []

  return (
    <>
      <ListHead title="Environment variables" count={rows?.length ?? null} busy={busy} onRefresh={() => void load()}>
        <button className="btn btn-xs" onClick={() => setAdding((v) => !v)} aria-expanded={adding}>
          {adding ? 'Close' : '+ Add'}
        </button>
      </ListHead>
      <div className="muted small">Values are never shown here — Vercel stores them encrypted.</div>
      {err ? <div className="error small wrap">{err}</div> : null}

      {adding ? (
        <div className="card dep-env-form">
          <div className="dep-env-fields">
            <input
              className="input mono"
              placeholder="KEY"
              value={key}
              spellCheck={false}
              autoComplete="off"
              onChange={(e) => setKey(e.target.value)}
              aria-label="Variable name"
            />
            <input
              className="input mono"
              type="password"
              placeholder="value"
              value={value}
              autoComplete="off"
              onChange={(e) => setValue(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && key.trim()) void add()
              }}
              aria-label="Variable value"
            />
          </div>
          <div className="dep-env-targets">
            {ENV_TARGETS.map((t) => (
              <label className="toggle" key={t}>
                <input type="checkbox" checked={targets.includes(t)} onChange={() => toggleTarget(t)} />
                {t}
              </label>
            ))}
            <span className="spacer" />
            <button className="btn btn-xs btn-primary" disabled={busy || !key.trim()} onClick={() => void add()}>
              {busy ? '…' : 'Save variable'}
            </button>
          </div>
          <div className="muted small">
            An existing key with the same targets is replaced.
          </div>
        </div>
      ) : null}

      {rows === null && !err ? (
        <div className="muted small">Loading…</div>
      ) : list.length === 0 ? (
        <div className="empty small">No environment variables on this Vercel project.</div>
      ) : (
        <div className="repo-list">
          {list.map((v) => (
            <div className="dep-env-row" key={v.id}>
              <span className="strong mono ellipsis" title={v.key}>
                {v.key}
              </span>
              <span className="dep-env-targets-cell">
                {(v.target ?? []).map((t) => (
                  <span className="chip chip-tag" key={t}>
                    {t}
                  </span>
                ))}
              </span>
              <span className="muted small">{v.type ?? ''}</span>
              <span className="muted small" title={stamp(v.updated_at)}>
                {v.updated_at ? ago(v.updated_at) : ''}
              </span>
              <span className="dep-actions">
                <button className="btn btn-xs btn-danger" disabled={busy} onClick={() => void remove(v)}>
                  Remove
                </button>
              </span>
            </div>
          ))}
        </div>
      )}
    </>
  )
}

// ---------------------------------------------------------------------------
// Domains
// ---------------------------------------------------------------------------

function DomainsSection({ projectId }: { projectId: number }) {
  const [rows, setRows] = useState<VercelDomain[] | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [name, setName] = useState('')

  const load = useCallback(async () => {
    setBusy(true)
    setErr(null)
    try {
      const res = await optional(api.vercelDomains(projectId))
      setRows(res ?? [])
      if (res === null) setErr('This backend cannot read domains yet.')
    } catch (e) {
      setErr(errMsg(e))
      setRows((cur) => cur ?? [])
    } finally {
      setBusy(false)
    }
  }, [projectId])

  useEffect(() => {
    void load()
  }, [load])

  const add = async () => {
    const n = hostOf(name)
    if (!n || !n.includes('.')) {
      setErr('Enter a domain such as app.example.com.')
      return
    }
    setBusy(true)
    setErr(null)
    try {
      const res = await optional(api.addVercelDomain(projectId, n))
      if (res === null) {
        setErr('Adding domains needs a newer backend.')
        return
      }
      setRows(res)
      setName('')
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const list = rows ?? []
  const unverified = list.some((d) => d.verified === false)

  return (
    <>
      <ListHead title="Domains" count={rows?.length ?? null} busy={busy} onRefresh={() => void load()} />
      {err ? <div className="error small wrap">{err}</div> : null}

      {rows === null && !err ? (
        <div className="muted small">Loading…</div>
      ) : list.length === 0 ? (
        <div className="empty small">Only the default .vercel.app host so far.</div>
      ) : (
        <div className="repo-list">
          {list.map((d) => (
            <div className="dep-domain-row" key={d.name}>
              <button
                className="link mono ellipsis"
                onClick={() => void openExternal(withScheme(d.name))}
                title={withScheme(d.name) ?? undefined}
              >
                {d.name}
              </button>
              <span className={`chip ${d.verified === false ? 'chip-warn' : d.verified ? 'chip-done' : ''}`}>
                {d.verified === false ? 'unverified' : d.verified ? 'verified' : 'pending'}
              </span>
              <span className="muted small ellipsis" title={d.redirect ?? undefined}>
                {d.redirect ? `→ ${d.redirect}` : ''}
              </span>
            </div>
          ))}
        </div>
      )}

      {unverified ? (
        <div className="hint">
          An unverified domain needs its DNS records pointed at Vercel before it serves anything —{' '}
          <button className="link small" onClick={() => void openExternal(DNS_DOCS_URL)}>
            DNS instructions ↗
          </button>
        </div>
      ) : null}

      <div className="connect-row dep-domain-form">
        <input
          className="input mono"
          placeholder="app.example.com"
          value={name}
          spellCheck={false}
          autoComplete="off"
          onChange={(e) => setName(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && name.trim()) void add()
          }}
          aria-label="Domain to add"
        />
        <button className="btn btn-xs" disabled={busy || !name.trim()} onClick={() => void add()}>
          Add domain
        </button>
      </div>
    </>
  )
}

// ---------------------------------------------------------------------------
// The tab
// ---------------------------------------------------------------------------

/**
 * SPEC-v3 §32.5 — the project's **Deploy** tab. Three states: Vercel not
 * connected (a CTA into Settings), connected but unlinked (the link form), and
 * linked (header, deploy buttons, deployments with live state and logs,
 * environment variables, domains). Nothing polls: `deployment` events for
 * this project trigger one coalesced re-read.
 */
export function DeployTab({
  project,
  vercel,
  liveDeployments,
  deploymentLogs,
  onChanged,
  onOpenSettings,
}: {
  project: Project
  /** `null` = the Vercel endpoints are unavailable (older backend). */
  vercel: VercelStatus | null
  /** Every `deployment` event's row by id, from `useAppState`. */
  liveDeployments: Record<number, DeploymentRow>
  /** Streamed build-log lines by deployment id, from `useAppState`. */
  deploymentLogs: Record<number, string[]>
  onChanged: () => void
  onOpenSettings?: (target: SettingsTarget) => void
}) {
  const projectId = project.id
  const { dialog, confirm } = useConfirm()
  const [pv, setPv] = useState<ProjectVercel | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [loaded, setLoaded] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [rows, setRows] = useState<DeploymentRow[] | null>(null)
  const [rowsErr, setRowsErr] = useState<string | null>(null)
  const [rowsBusy, setRowsBusy] = useState(false)

  const loadInfo = useCallback(async () => {
    try {
      const res = await optional(api.projectVercel(projectId))
      if (res === null) {
        setUnavailable(true)
        setPv(null)
      } else {
        setUnavailable(false)
        setPv(res)
      }
      setErr(null)
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setLoaded(true)
    }
  }, [projectId])

  const loadRows = useCallback(async () => {
    setRowsBusy(true)
    try {
      const res = await optional(api.projectDeployments(projectId, 20))
      setRows(res ?? [])
      setRowsErr(res === null ? 'This backend cannot list deployments yet.' : null)
    } catch (e) {
      setRowsErr(errMsg(e))
      setRows((cur) => cur ?? [])
    } finally {
      setRowsBusy(false)
    }
  }, [projectId])

  useEffect(() => {
    void loadInfo()
  }, [loadInfo])

  const linked = pv ? pv.linked : Boolean(project.vercel_project_id)
  const connected = pv ? pv.connected : vercel?.configured === true && vercel.verified !== false

  useEffect(() => {
    if (linked && connected) void loadRows()
  }, [linked, connected, loadRows])

  // Live rows for this project. The signature only changes when one of *this*
  // project's deployments moves, and a burst of events becomes one re-read.
  // What was already known at mount is covered by the first read above.
  const mine = useMemo(
    () => Object.values(liveDeployments).filter((d) => d.project_id === projectId),
    [liveDeployments, projectId],
  )
  const liveSig = mine.map((d) => `${d.id}:${d.state}:${d.url ?? ''}`).join('|')
  const seenSig = useRef(liveSig)
  useEffect(() => {
    if (!linked || liveSig === seenSig.current) return
    seenSig.current = liveSig
    const timer = window.setTimeout(() => {
      void loadRows()
      void loadInfo()
    }, RE_READ_MS)
    return () => window.clearTimeout(timer)
  }, [liveSig, linked, loadRows, loadInfo])

  const merged = useMemo(() => {
    const byId = new Map<number, DeploymentRow>()
    for (const r of rows ?? []) byId.set(r.id, r)
    for (const d of mine) {
      const prev = byId.get(d.id)
      byId.set(d.id, prev ? { ...prev, ...d } : d)
    }
    return [...byId.values()].sort(newestFirst)
  }, [rows, mine])

  const latest = merged[0] ?? pv?.last_deployment ?? null
  const building = merged.some((r) => isActiveState(r.state))
  const currentProdId = pv?.production_deployment?.id ?? null
  const productionUrl = withScheme(pv?.vercel_url ?? project.vercel_url)

  const run = async (label: string, fn: () => Promise<DeploymentRow | null>, done?: string) => {
    setBusy(label)
    setErr(null)
    setNote(null)
    try {
      const row = await fn()
      if (row === null) {
        setErr(`${label} needs a newer backend.`)
        return
      }
      setRows((cur) => [row, ...(cur ?? []).filter((r) => r.id !== row.id)])
      if (done) setNote(done)
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(null)
    }
  }

  const deploy = async (production: boolean) => {
    if (production) {
      const res = await confirm({
        title: productionUrl
          ? `Ship ${project.name} to production at ${hostOf(productionUrl)}?`
          : `Ship ${project.name} to production?`,
        body: productionUrl
          ? 'The production URL switches to the new build as soon as it is ready. Previous builds stay listed for a roll back.'
          : 'Its production URL appears here once the first build is ready.',
        danger: false,
        confirmLabel: 'Deploy to production',
      })
      if (!res.ok) return
    }
    await run(
      production ? 'Deploying to production' : 'Deploying a preview',
      () => optional(api.deployProject(projectId, { production })),
      production ? 'Production deploy queued — watch the list below.' : 'Preview deploy queued — watch the list below.',
    )
  }

  const cancel = (row: DeploymentRow) =>
    void run('Cancelling', () => optional(api.cancelDeployment(row.id)), 'Cancel requested.')

  const promote = async (row: DeploymentRow) => {
    const res = await confirm({
      title: `Promote this preview to production?`,
      body: `${hostOf(row.url) || `deployment #${row.id}`} becomes what ${
        productionUrl ? hostOf(productionUrl) : 'the production URL'
      } serves.`,
      danger: false,
      confirmLabel: 'Promote',
    })
    if (!res.ok) return
    await run('Promoting', () => optional(api.promoteDeployment(row.id)), 'Promoted.')
    void loadInfo()
  }

  const rollback = async (row: DeploymentRow) => {
    const res = await confirm({
      title: `Roll back ${project.name} to this deployment?`,
      body: `${hostOf(row.url) || `deployment #${row.id}`}${
        row.created_at ? ` (${ago(row.created_at)})` : ''
      } becomes what ${productionUrl ? hostOf(productionUrl) : 'the production URL'} serves. Nothing is rebuilt.`,
      confirmLabel: 'Roll back',
    })
    if (!res.ok) return
    await run('Rolling back', () => optional(api.rollbackDeployment(row.id)), 'Rolled back.')
    void loadInfo()
  }

  const unlink = async () => {
    const res = await confirm({
      title: `Unlink ${pv?.vercel_project_name ?? project.name} from Vercel?`,
      body: 'Nothing on Vercel is deleted — the project just forgets which Vercel project it deploys to.',
      confirmLabel: 'Unlink',
    })
    if (!res.ok) return
    setBusy('unlink')
    setErr(null)
    setNote(null)
    try {
      const out = await optional(api.unlinkVercel(projectId))
      if (out === null) {
        setErr('Unlinking needs a newer backend.')
        return
      }
      setPv(out)
      setRows(null)
      setNote('Unlinked.')
      onChanged()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(null)
    }
  }

  const copyUrl = async () => {
    if (!productionUrl) return
    setNote((await copyText(productionUrl)) ? 'Copied the production URL.' : 'Could not reach the clipboard.')
  }

  const connectSettings = () => onOpenSettings?.({ tab: 'general', focus: 'vercel' })

  // ---- unavailable ---------------------------------------------------------

  if (unavailable) {
    return (
      <div className="empty">
        This backend has no <code className="mono">/api/projects/…/vercel</code> yet — deploying to
        Vercel needs a newer GrokPot.
      </div>
    )
  }

  if (!loaded && !pv) {
    return <div className="empty">Loading…</div>
  }

  // ---- state 1: Vercel not connected -----------------------------------------

  if (!connected) {
    return (
      <div className="repo-tab">
        <div className="card dep-cta">
          <div className="repo-card-head">
            <span aria-hidden="true">▲</span>
            <span className="strong">Deploy this project to Vercel</span>
          </div>
          <div className="muted small wrap">
            One pasted token links projects to Vercel and ships previews or production builds — from
            this tab, from the Administrator, or from any agent with the{' '}
            <code className="mono">vercel</code> tool. Projects with a GitHub repo deploy from git;
            anything else uploads the workspace folder.
          </div>
          {linked ? (
            <div className="muted small wrap">
              This project is already linked to{' '}
              <code className="mono">{pv?.vercel_project_name ?? project.vercel_project_name ?? 'a Vercel project'}</code>
              ; reconnect to deploy again.
            </div>
          ) : null}
          {pv?.error ? <div className="error small wrap">{pv.error}</div> : null}
          <div className="row-right">
            <button
              className="btn btn-xs btn-primary"
              disabled={!onOpenSettings}
              onClick={connectSettings}
              title={onOpenSettings ? undefined : 'Settings ▸ General ▸ Vercel'}
            >
              Connect Vercel
            </button>
          </div>
        </div>
        {err ? <div className="error small wrap">{err}</div> : null}
        {dialog}
      </div>
    )
  }

  // ---- state 2: connected, not linked ----------------------------------------

  if (!linked || !pv) {
    return (
      <div className="repo-tab">
        {pv ? (
          <LinkForm
            key={projectId}
            project={project}
            pv={pv}
            onLinked={(res) => {
              setPv(res)
              setNote(`Linked to ${res.vercel_project_name ?? 'Vercel'}.`)
              onChanged()
            }}
          />
        ) : (
          <div className="empty">Loading…</div>
        )}
        {note && !err ? <div className="muted small wrap">{note}</div> : null}
        {err ? <div className="error small wrap">{err}</div> : null}
        {dialog}
      </div>
    )
  }

  // ---- state 3: linked --------------------------------------------------------

  const source = pv.deploy_source ?? (pv.git?.repo ? 'git' : 'files')
  const dashboard = vercelProjectUrl(vercel, pv, latest)

  return (
    <div className="repo-tab">
      <div className="card repo-card dep-card">
        <div className="repo-card-head">
          <span aria-hidden="true">▲</span>
          <span className="strong mono">{pv.vercel_project_name ?? project.vercel_project_name ?? '—'}</span>
          {pv.framework ? <span className="chip chip-tag">{pv.framework}</span> : null}
          {source === 'git' && pv.git?.repo ? (
            <span className="chip mono" title="Deploys from git">
              git · {pv.git.org ? `${pv.git.org}/` : ''}
              {pv.git.repo}
              {pv.git.branch ? `@${pv.git.branch}` : ''}
            </span>
          ) : (
            <span className="chip" title={pv.deploy_root ?? undefined}>
              folder upload
            </span>
          )}
          {latest ? <StatePill state={latest.state} /> : null}
          <span className="spacer" />
          <button className="btn btn-xs" onClick={() => void openExternal(dashboard)} title={dashboard}>
            Open on Vercel ↗
          </button>
          <button
            className="btn btn-xs btn-ghost"
            disabled={rowsBusy}
            onClick={() => {
              void loadInfo()
              void loadRows()
            }}
            title="Re-read"
          >
            ↻
          </button>
        </div>

        <div className="dep-url-line">
          <span className="muted small">production</span>
          {productionUrl ? (
            <>
              <button className="link mono ellipsis" onClick={() => void openExternal(productionUrl)} title={productionUrl}>
                {hostOf(productionUrl)}
              </button>
              <button className="btn btn-xs btn-ghost" onClick={() => void copyUrl()} title="Copy the production URL">
                copy
              </button>
            </>
          ) : (
            <span className="muted small">no production deployment yet</span>
          )}
        </div>
        {pv.deploy_root ? (
          <div className="muted small mono ellipsis" title={pv.deploy_root}>
            {pv.deploy_root}
          </div>
        ) : null}
        {pv.error ? <div className="error small wrap">{pv.error}</div> : null}

        <div className="repo-card-foot">
          <button
            className="btn btn-xs"
            disabled={busy !== null || building}
            onClick={() => void deploy(false)}
            title="Build and publish a preview URL"
          >
            {busy === 'Deploying a preview' ? '…' : 'Deploy preview'}
          </button>
          <button
            className="btn btn-xs btn-primary"
            disabled={busy !== null || building}
            onClick={() => void deploy(true)}
            title="Build and switch the production URL to it"
          >
            {busy === 'Deploying to production' ? '…' : 'Deploy to production'}
          </button>
          {building ? (
            <span className="muted small">
              <span className="spinner" /> a deployment is building — cancel it to start another
            </span>
          ) : null}
          <span className="spacer" />
          <button className="btn btn-xs btn-danger" disabled={busy !== null} onClick={() => void unlink()}>
            Unlink
          </button>
        </div>
      </div>

      {note && !err ? <div className="muted small wrap">{note}</div> : null}
      {err ? <div className="error small wrap">{err}</div> : null}

      <ListHead
        title="Deployments"
        count={rows === null ? null : merged.length}
        busy={rowsBusy}
        onRefresh={() => void loadRows()}
      />
      {rowsErr ? <div className="error small wrap">{rowsErr}</div> : null}
      {rows === null && merged.length === 0 ? (
        <div className="muted small">Loading…</div>
      ) : merged.length === 0 ? (
        <div className="empty small">No deployments yet — “Deploy preview” publishes the first one.</div>
      ) : (
        <div className="dep-list">
          {merged.map((r) => (
            <DeploymentItem
              key={r.id}
              row={r}
              live={deploymentLogs[r.id] ?? []}
              isCurrentProduction={currentProdId != null && r.id === currentProdId}
              busy={busy !== null}
              onCancel={cancel}
              onPromote={(row) => void promote(row)}
              onRollback={(row) => void rollback(row)}
            />
          ))}
        </div>
      )}

      <EnvSection key={`env-${projectId}`} projectId={projectId} confirm={confirm} />
      <DomainsSection key={`dom-${projectId}`} projectId={projectId} />

      {dialog}
    </div>
  )
}
