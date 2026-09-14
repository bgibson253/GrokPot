import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, errMsg, optional, quiet } from '../api'
import { TierChip } from './StatusLight'
import { ago, stamp } from '../format'
import type {
  ImportCandidate,
  ImportCounts,
  ImportDescribeResult,
  ImportJob,
  ImportManifest,
  ImportOptions,
  ImportProgress,
  ImportScanResult,
  ImportSource,
  ImportWorkspaceStats,
} from '../types'

/** SPEC-v3 §33.5 — the cards, in this order; anything else the backend reports goes after. */
const ORDER = ['claude_code', 'codex', 'openclaw', 'hermes', 'describe', 'folder']

const ICON: Record<string, string> = {
  claude_code: '🟠',
  codex: '⬛',
  openclaw: '🦞',
  hermes: '🪽',
  describe: '🤖',
  folder: '📁',
}

/** Display names the UI spec uses; the backend's own `name` wins for the tools. */
const LABEL: Record<string, string> = {
  claude_code: 'Claude Code',
  codex: 'Codex',
  openclaw: 'OpenClaw',
  hermes: 'Hermes',
  describe: 'Grok Bot',
  folder: 'Any folder',
}

/** Fallback blurbs for a backend that sends none. */
const BLURB: Record<string, string> = {
  claude_code:
    'Projects from ~/.claude.json with their CLAUDE.md, subagents, skills, memory, sessions and MCP servers.',
  codex: 'Projects from ~/.codex/config.toml and its rollouts: AGENTS.md, skills, memories and sessions.',
  openclaw:
    'One project per OpenClaw agent: SOUL.md and IDENTITY.md become the lead; skills, memory, sessions and cron jobs come along.',
  hermes:
    'The Hermes home and every profile: SOUL.md becomes the lead; skills, memories, sessions and cron jobs come along.',
  describe:
    'Grok Bot keeps everything in xAI’s cloud with no export — paste a description and the Administrator rebuilds the team.',
  folder:
    'Any project folder: AGENTS.md, CLAUDE.md, SOUL.md or README.md becomes the goal; skills, memory and .mcp.json come along.',
}

/** How often the job endpoint is polled while an import runs (the socket is the fast path). */
const POLL_MS = 2000

/** Consecutive failed polls before the dialog stops waiting for a job it cannot see. */
const LOST_POLLS = 5

/** Sessions listed in the preview before "and N more". */
const PREVIEW_SESSIONS = 20

const NO_JOBS: Record<string, ImportProgress> = {}

type Step = 'sources' | 'pick' | 'options' | 'running' | 'result' | 'describe' | 'described'

const COUNT_CHIPS: { key: keyof ImportCounts; one: string; many: string }[] = [
  { key: 'sessions', one: 'session', many: 'sessions' },
  { key: 'agents', one: 'agent', many: 'agents' },
  { key: 'skills', one: 'skill', many: 'skills' },
  { key: 'memories', one: 'memory', many: 'memories' },
  { key: 'cron', one: 'schedule', many: 'schedules' },
  { key: 'mcp', one: 'MCP server', many: 'MCP servers' },
]

/** "3 sessions · 2 agents …" — only the non-zero counts, as chip labels. */
function countChips(counts?: ImportCounts | null): string[] {
  if (!counts) return []
  return COUNT_CHIPS.flatMap(({ key, one, many }) => {
    const n = counts[key]
    return typeof n === 'number' && n > 0 ? [`${n} ${n === 1 ? one : many}`] : []
  })
}

function iconOf(id: string): string {
  return ICON[id] ?? '📦'
}

function labelOf(src: ImportSource): string {
  // The spec names these two cards itself; the tools keep whatever the backend says.
  if (src.id === 'describe' || src.id === 'folder') return LABEL[src.id]
  return src.name || LABEL[src.id] || src.id
}

/** What one candidate of this source is, for "12 projects" / "2 agents". */
function noun(source: string, n: number): string {
  const one = source === 'openclaw' ? 'agent' : source === 'hermes' ? 'profile' : 'project'
  return `${n} ${one}${n === 1 ? '' : 's'}`
}

/** SPEC-v3 §33.2 — `link` for the coding tools and folders, `copy` for the assistants. */
function defaultWorkspace(source: string): 'link' | 'copy' {
  return source === 'openclaw' || source === 'hermes' ? 'copy' : 'link'
}

function fmtBytes(n?: number | null): string {
  if (typeof n !== 'number' || !Number.isFinite(n) || n < 0) return ''
  if (n >= 1_073_741_824) return `${(n / 1_073_741_824).toFixed(1)} GB`
  if (n >= 1_048_576) return `${(n / 1_048_576).toFixed(n >= 104_857_600 ? 0 : 1)} MB`
  if (n >= 1024) return `${Math.round(n / 1024)} kB`
  return `${n} B`
}

function fmtChars(n?: number | null): string {
  if (typeof n !== 'number' || !Number.isFinite(n) || n <= 0) return ''
  return n >= 1000 ? `${(n / 1000).toFixed(1)}k chars` : `${n} chars`
}

/** Every card the dialog shows: the backend's list plus the two that need no home. */
function normalizeSources(list: ImportSource[]): ImportSource[] {
  const out = list.filter((s) => s && typeof s.id === 'string' && s.id)
  if (!out.some((s) => s.id === 'folder')) out.push({ id: 'folder', name: 'Any folder', found: true })
  if (!out.some((s) => s.id === 'describe')) out.push({ id: 'describe', name: 'Grok Bot', found: true })
  const rank = (id: string) => {
    const i = ORDER.indexOf(id)
    return i === -1 ? ORDER.length : i
  }
  return out.slice().sort((a, b) => rank(a.id) - rank(b.id))
}

// ---------------------------------------------------------------------------

function Steps({ items, current }: { items: string[]; current: number }) {
  return (
    <div className="imp-steps" aria-label="Steps">
      {items.map((label, i) => {
        const n = i + 1
        const cls = n < current ? ' imp-step-done' : n === current ? ' imp-step-on' : ''
        return (
          <span className={`imp-step${cls}`} key={label} aria-current={n === current ? 'step' : undefined}>
            <span className="imp-step-n" aria-hidden="true">
              {n < current ? '✓' : n}
            </span>
            {label}
          </span>
        )
      })}
    </div>
  )
}

interface PreviewState {
  candidate: ImportCandidate
  manifest: ImportManifest | null
  loading: boolean
  err: string | null
}

/** SPEC-v3 §33.5 step 2 — the manifest, next to the list. */
function PreviewPanel({
  preview,
  onClose,
  onOpenProject,
}: {
  preview: PreviewState
  onClose: () => void
  onOpenProject: (id: number) => void
}) {
  const m = preview.manifest
  const sessions = m?.sessions ?? []
  const shown = sessions.slice(0, PREVIEW_SESSIONS)
  const marker = m?.already_imported ?? null
  return (
    <aside className="imp-preview" aria-label={`Preview of ${preview.candidate.name}`}>
      <div className="imp-preview-head">
        <span className="strong ellipsis" title={preview.candidate.name}>
          {m?.name ?? preview.candidate.name}
        </span>
        <span className="spacer" />
        <button className="btn btn-xs btn-ghost" onClick={onClose} aria-label="Close preview" title="Close preview">
          ×
        </button>
      </div>

      {preview.loading ? <div className="muted small">Reading…</div> : null}
      {preview.err ? <div className="error small wrap">{preview.err}</div> : null}

      {m ? (
        <div className="imp-preview-body">
          {m.path ? (
            <div className="mono muted small ellipsis" title={m.path}>
              {m.path}
            </div>
          ) : null}
          {marker ? (
            <div className="imp-preview-note">
              <span className="chip chip-warn">already imported</span>
              <span className="muted small">{marker.imported_at ? stamp(marker.imported_at) : ''}</span>
              <button className="link small" onClick={() => onOpenProject(marker.project_id)}>
                Open that project
              </button>
            </div>
          ) : null}

          {m.goal ? (
            <div className="imp-preview-section">
              <div className="imp-preview-label">Goal</div>
              <div className="small wrap clamp-3">{m.goal}</div>
              {fmtChars(m.instructions_chars) ? (
                <div className="muted small">{fmtChars(m.instructions_chars)} of instructions become the lead’s prompt.</div>
              ) : null}
            </div>
          ) : null}

          <div className="imp-preview-section">
            <div className="imp-preview-label">Agents</div>
            {(m.agents ?? []).length === 0 ? (
              <div className="muted small">A lead is created from the instructions.</div>
            ) : (
              <div className="imp-preview-list">
                {(m.agents ?? []).map((a, i) => (
                  <div className="imp-preview-row" key={`${a.name}-${i}`} title={a.source_file ?? undefined}>
                    <span className="strong ellipsis">{a.name}</span>
                    {a.role ? (
                      <>
                        <span className="muted">·</span>
                        <span className="muted small ellipsis">{a.role}</span>
                      </>
                    ) : null}
                    <TierChip tier={a.tier} />
                  </div>
                ))}
              </div>
            )}
          </div>

          {(m.skills ?? []).length > 0 ? (
            <div className="imp-preview-section">
              <div className="imp-preview-label">Skills</div>
              <div className="imp-chips">
                {(m.skills ?? []).map((s) => (
                  <span className="chip chip-skill" key={s.slug} title={s.path ?? undefined}>
                    {s.name || s.slug}
                  </span>
                ))}
              </div>
            </div>
          ) : null}

          {typeof m.memories === 'number' && m.memories > 0 ? (
            <div className="imp-preview-section">
              <div className="imp-preview-label">Memory</div>
              <div className="small">
                {m.memories} {m.memories === 1 ? 'memory' : 'memories'}
              </div>
            </div>
          ) : null}

          {sessions.length > 0 ? (
            <div className="imp-preview-section">
              <div className="imp-preview-label">Sessions · {sessions.length}</div>
              <div className="imp-preview-list">
                {shown.map((s) => (
                  <div className="imp-preview-row" key={s.id}>
                    <span className="ellipsis" title={s.title ?? s.id}>
                      {s.title || s.id}
                    </span>
                    {typeof s.messages === 'number' ? (
                      <span className="muted small imp-nowrap">
                        {s.messages} msg{s.messages === 1 ? '' : 's'}
                      </span>
                    ) : null}
                    {s.updated_at ? <span className="muted small imp-nowrap">{ago(s.updated_at)}</span> : null}
                  </div>
                ))}
                {sessions.length > shown.length ? (
                  <div className="muted small">and {sessions.length - shown.length} more</div>
                ) : null}
              </div>
            </div>
          ) : null}

          {(m.cron ?? []).length > 0 ? (
            <div className="imp-preview-section">
              <div className="imp-preview-label">Schedules</div>
              <div className="imp-preview-list">
                {(m.cron ?? []).map((c, i) => (
                  <div className="imp-preview-row imp-preview-row-wrap" key={`${c.name ?? 'job'}-${i}`}>
                    <span className="strong ellipsis">{c.name || 'schedule'}</span>
                    {c.schedule ? <code className="mono muted">{c.schedule}</code> : null}
                    {c.prompt ? <span className="muted small wrap clamp-2 imp-full">{c.prompt}</span> : null}
                  </div>
                ))}
              </div>
              <div className="muted small">Each one is created switched off and waits for your approval.</div>
            </div>
          ) : null}

          {(m.mcp ?? []).length > 0 ? (
            <div className="imp-preview-section">
              <div className="imp-preview-label">MCP servers</div>
              <div className="imp-chips">
                {(m.mcp ?? []).map((s) => (
                  <span className="chip" key={s.id}>
                    {s.id}
                    {s.transport ? <span className="muted"> · {s.transport}</span> : null}
                  </span>
                ))}
              </div>
            </div>
          ) : null}

          {m.workspace && (m.workspace.files != null || m.workspace.bytes != null) ? (
            <div className="imp-preview-section">
              <div className="imp-preview-label">Workspace</div>
              <div className="muted small">
                {m.workspace.files != null ? `${m.workspace.files} file${m.workspace.files === 1 ? '' : 's'}` : ''}
                {m.workspace.files != null && fmtBytes(m.workspace.bytes) ? ' · ' : ''}
                {fmtBytes(m.workspace.bytes)}
              </div>
            </div>
          ) : null}

          {(m.warnings ?? []).length > 0 ? (
            <div className="imp-preview-section">
              <div className="imp-preview-label">Warnings</div>
              <ul className="imp-warnings">
                {(m.warnings ?? []).map((w, i) => (
                  <li className="error small wrap" key={i}>
                    {w}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </div>
      ) : null}
    </aside>
  )
}

// ---------------------------------------------------------------------------

/**
 * SPEC-v3 §33.5 — import projects from Claude Code, Codex, OpenClaw, Hermes,
 * any folder, or a pasted description (Grok Bot). Three steps: pick a source,
 * pick candidates (with a manifest preview), choose options and run. The
 * dialog fetches for itself; the app shell only hands it the live
 * `import_progress` events and a way to open the projects it created.
 */
export function ImportDialog({
  open,
  onClose,
  onOpenProject,
  initialSource = null,
  importJobs = NO_JOBS,
}: {
  open: boolean
  onClose: () => void
  /** Select a project the import (or a previous one) created. */
  onOpenProject: (id: number) => void
  /** A source id to start on: scans it straight away, or opens the describe form. */
  initialSource?: string | null
  /** `useAppState().importJobs` — the last `import_progress` event per job id. */
  importJobs?: Record<string, ImportProgress>
}) {
  const [step, setStep] = useState<Step>('sources')

  // Step 1
  const [sources, setSources] = useState<ImportSource[] | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [sourcesErr, setSourcesErr] = useState<string | null>(null)
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const [pathOpen, setPathOpen] = useState<Record<string, boolean>>({})
  const [scanning, setScanning] = useState<string | null>(null)
  const [scanErr, setScanErr] = useState<string | null>(null)

  // Step 2
  const [source, setSource] = useState<ImportSource | null>(null)
  const [scanPath, setScanPath] = useState<string | null>(null)
  const [scan, setScan] = useState<ImportScanResult | null>(null)
  const [selected, setSelected] = useState<Set<string>>(() => new Set())
  const [search, setSearch] = useState('')
  const [preview, setPreview] = useState<PreviewState | null>(null)

  // Step 3
  const [workspace, setWorkspace] = useState<'link' | 'copy'>('link')
  const [sessionsDraft, setSessionsDraft] = useState('20')
  const [memory, setMemory] = useState(true)
  const [skills, setSkills] = useState(true)
  const [cron, setCron] = useState(true)
  const [mcp, setMcp] = useState(true)
  const [personal, setPersonal] = useState(false)
  const [runErr, setRunErr] = useState<string | null>(null)
  const [starting, setStarting] = useState(false)
  const [jobId, setJobId] = useState<string | null>(null)
  const [job, setJob] = useState<ImportJob | null>(null)
  const [lostPolls, setLostPolls] = useState(0)

  // Describe
  const [text, setText] = useState('')
  const [name, setName] = useState('')
  const [describing, setDescribing] = useState(false)
  const [describeErr, setDescribeErr] = useState<string | null>(null)
  const [described, setDescribed] = useState<ImportDescribeResult | null>(null)

  const dialogRef = useRef<HTMLDivElement | null>(null)
  const previewSeq = useRef(0)
  const autoStarted = useRef(false)

  const loadSources = useCallback(async () => {
    setSourcesErr(null)
    try {
      const res = await optional(api.importSources())
      if (res === null) {
        setUnavailable(true)
        setSources(null)
        return
      }
      setUnavailable(false)
      setSources(normalizeSources(Array.isArray(res) ? res : []))
    } catch (e) {
      setSourcesErr(errMsg(e))
      setSources((cur) => cur ?? normalizeSources([]))
    }
  }, [])

  /** Back to a clean step 1 — "Import more" and a re-open both land here. */
  const reset = useCallback(() => {
    setStep('sources')
    setSource(null)
    setScanPath(null)
    setScan(null)
    setSelected(new Set())
    setSearch('')
    setPreview(null)
    setScanErr(null)
    setRunErr(null)
    setStarting(false)
    setJobId(null)
    setJob(null)
    setLostPolls(0)
    setDescribing(false)
    setDescribeErr(null)
    setDescribed(null)
    setText('')
    setName('')
    setSources(null)
    void loadSources()
  }, [loadSources])

  useEffect(() => {
    if (!open) {
      autoStarted.current = false
      return
    }
    reset()
    dialogRef.current?.focus()
  }, [open, reset])

  const scanSource = useCallback(async (src: ImportSource, path?: string) => {
    const p = path?.trim() || undefined
    setScanning(src.id)
    setScanErr(null)
    try {
      const res = await optional(api.importScan(src.id, p))
      if (res === null) {
        setUnavailable(true)
        return
      }
      const candidates = Array.isArray(res.candidates) ? res.candidates : []
      // A home override is saved server-side; the card reflects the answer too.
      if (src.id !== 'folder') {
        setSources((cur) =>
          cur
            ? cur.map((s) =>
                s.id === src.id
                  ? { ...s, found: res.found, home: res.home ?? p ?? s.home, candidates: candidates.length }
                  : s,
              )
            : cur,
        )
      }
      if (!res.found) {
        setScanErr(
          `${labelOf(src)} was not found at ${res.home ?? p ?? 'its default home'}${
            (res.warnings ?? []).length ? ` — ${(res.warnings ?? []).join('; ')}` : ''
          }.`,
        )
        return
      }
      setSource(src)
      setScanPath(p ?? null)
      setScan({ ...res, candidates })
      setSelected(new Set(candidates.length === 1 ? [candidates[0].id] : []))
      setSearch('')
      setPreview(null)
      setWorkspace(defaultWorkspace(src.id))
      setPersonal(false)
      setStep('pick')
    } catch (e) {
      setScanErr(errMsg(e))
    } finally {
      setScanning(null)
    }
  }, [])

  // `initialSource` (Settings block, palette) skips the first click.
  useEffect(() => {
    if (!open || !sources || !initialSource || autoStarted.current) return
    autoStarted.current = true
    const src = sources.find((s) => s.id === initialSource)
    if (!src) return
    if (src.id === 'describe') setStep('describe')
    else if (src.id === 'folder') setPathOpen((cur) => ({ ...cur, folder: true }))
    else if (src.found) void scanSource(src)
  }, [open, sources, initialSource, scanSource])

  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      // The side panel goes first; a second Escape closes the dialog.
      if (preview) {
        setPreview(null)
        return
      }
      onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, onClose, preview])

  const openPreview = useCallback(
    (c: ImportCandidate) => {
      if (!source) return
      const seq = ++previewSeq.current
      setPreview({ candidate: c, manifest: null, loading: true, err: null })
      void optional(api.importPreview(source.id, c.id, scanPath ?? undefined))
        .then((m) => {
          if (seq !== previewSeq.current) return
          if (m === null) {
            setPreview({ candidate: c, manifest: null, loading: false, err: 'This backend cannot preview imports.' })
            return
          }
          setPreview({ candidate: c, manifest: m, loading: false, err: null })
        })
        .catch((e: unknown) => {
          if (seq !== previewSeq.current) return
          setPreview({ candidate: c, manifest: null, loading: false, err: errMsg(e) })
        })
    },
    [source, scanPath],
  )

  const candidates = useMemo(() => scan?.candidates ?? [], [scan])
  const visible = useMemo(() => {
    const q = search.trim().toLowerCase()
    if (!q) return candidates
    return candidates.filter(
      (c) => c.name.toLowerCase().includes(q) || (c.path ?? '').toLowerCase().includes(q),
    )
  }, [candidates, search])

  const toggle = (id: string) =>
    setSelected((cur) => {
      const next = new Set(cur)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  const selectAll = () => setSelected(new Set(visible.map((c) => c.id)))
  const selectNone = () => setSelected(new Set())

  const chosen = useMemo(() => candidates.filter((c) => selected.has(c.id)), [candidates, selected])
  const personalAllowed = source?.id === 'claude_code' || source?.id === 'codex'

  /**
   * Pre-flight for "Copy into GrokPot": the manifests of the chosen candidates
   * (at most the first 12) say how big each folder is and whether a copy would run
   * into the `import_copy_max_*` limits — better to say so here than to stop
   * half-way through a copy.
   */
  const [sizes, setSizes] = useState<Record<string, ImportWorkspaceStats | null>>({})
  useEffect(() => {
    if (step !== 'options' || !source || workspace !== 'copy') return
    const missing = chosen.filter((c) => !(c.id in sizes)).slice(0, 12)
    if (!missing.length) return
    let live = true
    for (const c of missing) {
      void optional(api.importPreview(source.id, c.id, scanPath ?? undefined))
        .then((m) => {
          if (!live) return
          setSizes((cur) => ({ ...cur, [c.id]: m?.workspace ?? null }))
        })
        .catch(() => {
          if (live) setSizes((cur) => ({ ...cur, [c.id]: null }))
        })
    }
    return () => {
      live = false
    }
  }, [step, source, workspace, chosen, sizes, scanPath])
  const oversized = useMemo(
    () => chosen.filter((c) => sizes[c.id]?.exceeds_copy_limits),
    [chosen, sizes],
  )
  const limits = useMemo(() => {
    for (const c of chosen) {
      const l = sizes[c.id]?.limits
      if (l) return l
    }
    return null
  }, [chosen, sizes])
  const examplePath = chosen.find((c) => c.path)?.path ?? scanPath ?? 'the original folder'

  const run = async () => {
    if (!source || chosen.length === 0) return
    const n = Math.max(0, Math.floor(Number(sessionsDraft) || 0))
    const options: ImportOptions = {
      workspace,
      sessions: n,
      memory,
      skills,
      cron,
      mcp,
      personal: personalAllowed ? personal : false,
    }
    setStarting(true)
    setRunErr(null)
    try {
      const res = await optional(
        api.importRun({
          source: source.id,
          candidate_ids: chosen.map((c) => c.id),
          options,
          ...(scanPath ? { path: scanPath } : {}),
        }),
      )
      if (res === null) {
        setRunErr('This backend has no import support yet.')
        return
      }
      const id = typeof res.job_id === 'string' ? res.job_id : String(res.job_id ?? '')
      if (!id) {
        setRunErr('The backend started the import but returned no job id — check the bell for its result.')
        return
      }
      setJob(null)
      setLostPolls(0)
      setJobId(id)
      setStep('running')
    } catch (e) {
      setRunErr(errMsg(e))
    } finally {
      setStarting(false)
    }
  }

  // Poll the job while it runs: the socket is faster, but an event can be
  // missed (a reconnect mid-import), and the result list only lives here.
  useEffect(() => {
    if (step !== 'running' || !jobId) return
    let live = true
    const tick = async () => {
      const res = await quiet(api.importJob(jobId))
      if (!live) return
      if (res) {
        setJob(res)
        setLostPolls(0)
      } else {
        setLostPolls((n) => n + 1)
      }
    }
    void tick()
    const timer = window.setInterval(() => void tick(), POLL_MS)
    return () => {
      live = false
      window.clearInterval(timer)
    }
  }, [step, jobId])

  const live = jobId ? (importJobs[jobId] ?? null) : null
  const finalStatus = job?.status === 'done' || job?.status === 'error' ? job.status : null

  useEffect(() => {
    if (step !== 'running' || !jobId) return
    if (finalStatus) {
      setStep('result')
      return
    }
    // The socket says it is over but the poll has not caught up: fetch now.
    if (live && (live.status === 'done' || live.status === 'error')) {
      void quiet(api.importJob(jobId)).then((res) => {
        if (res) setJob(res)
      })
    }
  }, [step, jobId, finalStatus, live])

  const describe = async () => {
    const t = text.trim()
    if (!t) return
    setDescribing(true)
    setDescribeErr(null)
    try {
      const res = await optional(api.importDescribe(t, name.trim() || undefined))
      if (res === null) {
        setDescribeErr('This backend has no import support yet.')
        return
      }
      setDescribed(res)
      setStep('described')
    } catch (e) {
      setDescribeErr(errMsg(e))
    } finally {
      setDescribing(false)
    }
  }

  if (!open) return null

  // ---- render helpers ------------------------------------------------------

  const inDescribe = step === 'describe' || step === 'described'
  const stepItems = inDescribe ? ['Source', 'Describe'] : ['Source', 'Pick', 'Import']
  // One past the last item once everything is done, so every step reads as ✓
  // (a failed import keeps the last step lit instead).
  const stepNo: Record<Step, number> = {
    sources: 1,
    pick: 2,
    options: 3,
    running: 3,
    result: job?.status === 'error' ? 3 : 4,
    describe: 2,
    described: 3,
  }

  const heading =
    source && !inDescribe && step !== 'sources'
      ? `Import projects · ${labelOf(source)}`
      : inDescribe
        ? 'Import projects · describe'
        : 'Import projects'

  const progress: ImportProgress | ImportJob | null = live ?? job
  const done = typeof progress?.done === 'number' ? progress.done : null
  const total = typeof progress?.total === 'number' && progress.total > 0 ? progress.total : null
  const pct = done != null && total != null ? Math.max(0, Math.min(100, Math.round((done / total) * 100))) : null

  const renderSources = () => (
    <>
      <div className="muted small wrap">
        GrokPot reads the tools’ own files on this machine and rebuilds what you pick as projects — nothing in
        the source tool changes.
      </div>
      {unavailable ? (
        <div className="hint">
          This backend has no import support yet — update GrokPot to bring projects over from Claude Code,
          Codex, OpenClaw or Hermes.
        </div>
      ) : sources === null ? (
        <div className="muted small">Looking for agent tools on this machine…</div>
      ) : (
        <div className="imp-sources">
          {sources.map((src) => {
            const kind = src.id === 'describe' ? 'describe' : src.id === 'folder' ? 'folder' : 'tool'
            const busy = scanning === src.id
            const clickable = kind === 'describe' || (kind === 'tool' && src.found)
            const draft = drafts[src.id] ?? ''
            const showPath = kind === 'folder' || pathOpen[src.id] === true
            const activate = () => {
              if (busy || scanning) return
              if (kind === 'describe') setStep('describe')
              else if (clickable) void scanSource(src)
            }
            const status =
              kind === 'describe'
                ? 'Paste a description'
                : kind === 'folder'
                  ? 'Type a path to scan'
                  : src.found
                    ? [
                        'Found',
                        typeof src.candidates === 'number' ? noun(src.id, src.candidates) : null,
                        src.home || null,
                      ]
                        .filter(Boolean)
                        .join(' · ')
                    : 'Not found on this Mac'
            return (
              <div
                key={src.id}
                className={`imp-card${clickable ? ' imp-card-click' : ''}${busy ? ' imp-card-busy' : ''}`}
                role={clickable ? 'button' : undefined}
                tabIndex={clickable ? 0 : undefined}
                onClick={clickable ? activate : undefined}
                onKeyDown={
                  clickable
                    ? (e) => {
                        if (e.key === 'Enter' || e.key === ' ') {
                          e.preventDefault()
                          activate()
                        }
                      }
                    : undefined
                }
              >
                <div className="imp-card-head">
                  <span className="imp-card-icon" aria-hidden="true">
                    {iconOf(src.id)}
                  </span>
                  <span className="strong ellipsis">{labelOf(src)}</span>
                  <span className="spacer" />
                  {busy ? (
                    <span className="spinner" />
                  ) : kind === 'tool' ? (
                    <span className={`chip${src.found ? ' chip-done' : ''}`}>{src.found ? 'found' : 'not found'}</span>
                  ) : null}
                </div>
                <div className={`small imp-card-status${kind === 'tool' && !src.found ? ' muted' : ''}`}>
                  {status}
                  {kind === 'tool' && !src.found && src.note ? (
                    <span className="muted"> · {src.note}</span>
                  ) : null}
                </div>
                <div className="muted small wrap clamp-3 imp-card-blurb">{src.blurb || BLURB[src.id] || ''}</div>
                {kind === 'tool' && !showPath ? (
                  <div className="imp-card-foot">
                    <button
                      className="link small"
                      onClick={(e) => {
                        e.stopPropagation()
                        setPathOpen((cur) => ({ ...cur, [src.id]: true }))
                      }}
                    >
                      Set path…
                    </button>
                  </div>
                ) : null}
                {showPath ? (
                  <div
                    className="imp-path"
                    onClick={(e) => e.stopPropagation()}
                    onKeyDown={(e) => e.stopPropagation()}
                  >
                    <input
                      className="input input-xs mono imp-path-input"
                      placeholder={kind === 'folder' ? '/path/to/project' : `Path to the ${labelOf(src)} home`}
                      value={draft}
                      spellCheck={false}
                      autoFocus={kind !== 'folder'}
                      onChange={(e) => setDrafts((cur) => ({ ...cur, [src.id]: e.target.value }))}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' && draft.trim() && !scanning) void scanSource(src, draft)
                      }}
                      aria-label={kind === 'folder' ? 'Folder to import' : `${labelOf(src)} home`}
                    />
                    <button
                      className="btn btn-xs"
                      disabled={!draft.trim() || Boolean(scanning)}
                      onClick={() => void scanSource(src, draft)}
                    >
                      Scan
                    </button>
                  </div>
                ) : null}
              </div>
            )
          })}
        </div>
      )}
      {sourcesErr ? <div className="error small wrap">{sourcesErr}</div> : null}
      {scanErr ? <div className="error small wrap">{scanErr}</div> : null}
    </>
  )

  const renderPick = () => (
    <div className={`imp-pick${preview ? ' imp-pick-split' : ''}`}>
      <div className="imp-list-col">
        <div className="imp-pick-head">
          <span className="muted small imp-nowrap">
            {candidates.length === 0
              ? 'Nothing to import'
              : `${selected.size} of ${noun(source?.id ?? '', candidates.length)} selected`}
          </span>
          {scan?.home ? (
            <span className="mono muted small ellipsis" title={scan.home}>
              {scan.home}
            </span>
          ) : null}
          <span className="spacer" />
          <input
            className="input input-xs imp-search"
            placeholder="Search…"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            aria-label="Filter candidates"
          />
          <button className="link small" onClick={selectAll} disabled={visible.length === 0}>
            Select all
          </button>
          <button className="link small" onClick={selectNone} disabled={selected.size === 0}>
            none
          </button>
        </div>

        {candidates.length === 0 ? (
          <div className="empty small">
            {source ? labelOf(source) : 'The source'} was found, but nothing importable turned up
            {scan?.home ? ` under ${scan.home}` : ''}.
          </div>
        ) : visible.length === 0 ? (
          <div className="empty small">Nothing matched that search.</div>
        ) : null}

        <div className="imp-list">
          {visible.map((c) => {
            const on = selected.has(c.id)
            const chips = countChips(c.counts)
            const marker = c.already_imported
            return (
              <div
                className={`imp-row${on ? ' imp-row-on' : ''}${preview?.candidate.id === c.id ? ' imp-row-preview' : ''}`}
                key={c.id}
              >
                <input
                  type="checkbox"
                  className="imp-row-check"
                  checked={on}
                  onChange={() => toggle(c.id)}
                  aria-label={`Import ${c.name}`}
                />
                <div className="imp-row-main">
                  <div className="imp-row-title">
                    <button className="imp-row-name strong ellipsis" onClick={() => toggle(c.id)} title={c.name}>
                      {c.name}
                    </button>
                    {c.kind && c.kind !== 'project' ? <span className="chip chip-tag">{c.kind}</span> : null}
                    {marker ? (
                      <button
                        className="chip chip-warn imp-badge"
                        onClick={() => onOpenProject(marker.project_id)}
                        title={`Imported ${marker.imported_at ? stamp(marker.imported_at) : 'before'}${
                          marker.name ? ` as “${marker.name}”` : ''
                        } — open that project. Importing again makes a new one.`}
                      >
                        already imported ↗
                      </button>
                    ) : null}
                  </div>
                  {c.path ? (
                    <div className="mono muted small ellipsis" title={c.path}>
                      {c.path}
                    </div>
                  ) : null}
                  {c.note ? <div className="muted small ellipsis">{c.note}</div> : null}
                </div>
                <div className="imp-row-chips">
                  {chips.map((label) => (
                    <span className="chip" key={label}>
                      {label}
                    </span>
                  ))}
                </div>
                <span className="muted small imp-row-when" title={c.updated_at ? stamp(c.updated_at) : undefined}>
                  {ago(c.updated_at)}
                </span>
                <button
                  className={`btn btn-xs${preview?.candidate.id === c.id ? ' btn-active' : ''}`}
                  onClick={() => openPreview(c)}
                >
                  Preview
                </button>
              </div>
            )
          })}
        </div>

        {(scan?.warnings ?? []).length > 0 ? (
          <details className="imp-details">
            <summary className="muted small">
              {scan?.warnings?.length} warning{scan?.warnings?.length === 1 ? '' : 's'} while scanning
            </summary>
            <ul className="imp-warnings">
              {(scan?.warnings ?? []).map((w, i) => (
                <li className="error small wrap" key={i}>
                  {w}
                </li>
              ))}
            </ul>
          </details>
        ) : null}
      </div>

      {preview ? (
        <PreviewPanel preview={preview} onClose={() => setPreview(null)} onOpenProject={onOpenProject} />
      ) : null}
    </div>
  )

  const renderOptions = () => (
    <div className="imp-opts">
      <div className="muted small wrap">
        {chosen.length === 1
          ? `Importing “${chosen[0].name}”`
          : `Importing ${chosen.length} ${source ? noun(source.id, chosen.length).replace(/^\d+ /, '') : 'items'}`}{' '}
        from {source ? labelOf(source) : 'the source'}. Each one becomes a GrokPot project with a lead, a plan and
        whatever you tick below.
      </div>

      <fieldset className="imp-fieldset">
        <legend className="lbl">Workspace</legend>
        <label className="imp-radio">
          <input type="radio" name="imp-workspace" checked={workspace === 'link'} onChange={() => setWorkspace('link')} />
          Use the folder in place
        </label>
        <label className="imp-radio">
          <input type="radio" name="imp-workspace" checked={workspace === 'copy'} onChange={() => setWorkspace('copy')} />
          Copy into GrokPot
        </label>
        <div className="muted small wrap">
          {workspace === 'link' ? (
            <>
              In place means GrokPot’s agents work directly in <code className="mono">{examplePath}</code> —
              nothing is copied, and checkpoints, history and the file tools act on that folder.
            </>
          ) : (
            <>
              Copies everything in <code className="mono">{examplePath}</code> into a fresh GrokPot workspace
              except dependency and version-control folders (node_modules, .git, .venv…) and files over the
              per-file limit
              {limits?.file_bytes ? ` (${fmtBytes(limits.file_bytes)})` : ''}; the original is never touched.
              {limits?.total_bytes ? ` The copy stops at ${fmtBytes(limits.total_bytes)} in total` : ''}
              {limits?.files ? ` or ${limits.files.toLocaleString()} files` : ''}
              {limits ? ' — both limits live in Settings → General → Import.' : ''}
            </>
          )}
        </div>
        {workspace === 'copy' && oversized.length ? (
          <div className="imp-oversized wrap">
            <b>Too big to copy whole:</b>{' '}
            {oversized
              .map((c) => {
                const w = sizes[c.id]
                const bits = [
                  w?.files != null ? `${w.files.toLocaleString()}${w.capped ? '+' : ''} files` : '',
                  w?.bytes != null ? fmtBytes(w.bytes) : '',
                  w?.large_files ? `${w.large_files.toLocaleString()} over the per-file limit` : '',
                ].filter(Boolean)
                return `${c.name} (${bits.join(' · ')})`
              })
              .join('; ')}
            . The copy would stop at the limit — choose <b>Use the folder in place</b> (no copy, no limit), or
            raise the limits under Settings → General → Import first.
          </div>
        ) : null}
      </fieldset>

      <div className="imp-sessions">
        <label className="lbl" htmlFor="imp-sessions">
          Sessions to import
        </label>
        <input
          id="imp-sessions"
          className="input input-xs mono imp-num"
          type="number"
          min={0}
          step={1}
          value={sessionsDraft}
          onChange={(e) => setSessionsDraft(e.target.value)}
        />
        <span className="muted small">0 = none; full transcripts are always saved as files</span>
      </div>

      <div className="imp-checks">
        <label className="toggle">
          <input type="checkbox" checked={memory} onChange={(e) => setMemory(e.target.checked)} />
          Memory
        </label>
        <label className="toggle">
          <input type="checkbox" checked={skills} onChange={(e) => setSkills(e.target.checked)} />
          Skills
        </label>
        <label className="toggle">
          <input type="checkbox" checked={cron} onChange={(e) => setCron(e.target.checked)} />
          Schedules
          <span className="chip chip-warn">each needs your approval</span>
        </label>
        <label className="toggle">
          <input type="checkbox" checked={mcp} onChange={(e) => setMcp(e.target.checked)} />
          MCP servers
          <span className="chip chip-tag">added switched off</span>
        </label>
        {personalAllowed ? (
          <label className="toggle">
            <input type="checkbox" checked={personal} onChange={(e) => setPersonal(e.target.checked)} />
            Personal
            <span className="muted">
              {source?.id === 'codex' ? '~/.codex skills' : '~/.claude skills and subagents'}
            </span>
          </label>
        ) : null}
      </div>

      {runErr ? <div className="error small wrap">{runErr}</div> : null}
    </div>
  )

  const renderRunning = () => (
    <div className="imp-run">
      <div className="strong">
        Importing {chosen.length === 1 ? `“${chosen[0].name}”` : `${chosen.length} projects`}
        {source ? ` from ${labelOf(source)}` : ''}…
      </div>
      <div className="lm-progress-row">
        <div
          className={`lm-progress${pct == null ? ' lm-progress-indeterminate' : ''}`}
          role="progressbar"
          aria-valuemin={0}
          aria-valuemax={total ?? undefined}
          aria-valuenow={done ?? undefined}
        >
          <div className="lm-progress-fill" style={pct == null ? undefined : { width: `${pct}%` }} />
        </div>
        <span className="lm-progress-text">{done != null && total != null ? `${done}/${total}` : '…'}</span>
      </div>
      <div className="muted small wrap">
        {progress?.step || 'Starting'}
        {progress?.message ? ` — ${progress.message}` : ''}
      </div>
      {lostPolls >= LOST_POLLS ? (
        <div className="error small wrap">
          Lost track of this import job — the backend may have restarted. The bell shows its result if it
          finished.
        </div>
      ) : (
        <div className="muted small">You can close this dialog; the import keeps running and the bell reports the result.</div>
      )}
    </div>
  )

  const renderResult = () => {
    const projects = job?.projects ?? []
    const warnings = job?.warnings ?? []
    const failed = job?.status === 'error'
    return (
      <div className="imp-result">
        <div className="strong">
          {failed
            ? 'The import stopped with an error'
            : `Imported ${projects.length} project${projects.length === 1 ? '' : 's'}${
                source ? ` from ${labelOf(source)}` : ''
              }`}
        </div>
        {job?.error ? <div className="error small wrap">{job.error}</div> : null}
        {projects.length > 0 ? (
          <div className="imp-result-list">
            {projects.map((p) => (
              <div className="imp-result-row" key={p.id}>
                <span className="strong ellipsis" title={p.name}>
                  {p.name}
                </span>
                {p.candidate_id ? (
                  <span className="mono muted small ellipsis" title={p.candidate_id}>
                    {p.candidate_id}
                  </span>
                ) : null}
                <span className="spacer" />
                <button className="btn btn-xs btn-primary" onClick={() => onOpenProject(p.id)}>
                  Open
                </button>
              </div>
            ))}
          </div>
        ) : !failed ? (
          <div className="muted small">No projects were created.</div>
        ) : null}
        {warnings.length > 0 ? (
          <details className="imp-details" open={projects.length === 0}>
            <summary className="muted small">
              {warnings.length} warning{warnings.length === 1 ? '' : 's'}
            </summary>
            <ul className="imp-warnings">
              {warnings.map((w, i) => (
                <li className="error small wrap" key={i}>
                  {w}
                </li>
              ))}
            </ul>
          </details>
        ) : null}
        {!failed && projects.length > 0 ? (
          <div className="muted small wrap">
            Schedules were created switched off and wait for your approval in the bell; MCP servers were added
            switched off in Settings ▸ MCP.
          </div>
        ) : null}
      </div>
    )
  }

  const renderDescribe = () => (
    <div className="imp-describe">
      <div className="muted small wrap">
        Grok Bot (and any tool without an export) has nothing on disk to read. Describe the setup instead — the
        Administrator plans the agents, their skills and routines, and asks for your approval before any
        schedule runs.
      </div>
      <label className="lbl" htmlFor="imp-desc-text">
        Description
      </label>
      <textarea
        id="imp-desc-text"
        className="input imp-textarea"
        rows={10}
        placeholder="Paste each bot's name, what it does, its routines and connected tools — or the chat where you set it up"
        value={text}
        onChange={(e) => setText(e.target.value)}
        autoFocus
      />
      <div className="imp-describe-name">
        <label className="lbl" htmlFor="imp-desc-name">
          Project name
        </label>
        <input
          id="imp-desc-name"
          className="input"
          placeholder="optional — the Administrator picks one otherwise"
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
      </div>
      {describeErr ? <div className="error small wrap">{describeErr}</div> : null}
    </div>
  )

  const renderDescribed = () => (
    <div className="imp-result">
      <div className="strong">Project created — the Administrator has planned it.</div>
      <div className="muted small wrap">
        The Plan tab has the plan and the agents it created; any routines it scheduled wait for your
        approval in the bell.
      </div>
      {described ? (
        <div className="imp-result-list">
          <div className="imp-result-row">
            <span className="strong ellipsis">{described.name || name.trim() || `Project #${described.project_id}`}</span>
            <span className="spacer" />
            <button className="btn btn-xs btn-primary" onClick={() => onOpenProject(described.project_id)}>
              Open
            </button>
          </div>
        </div>
      ) : null}
    </div>
  )

  const body =
    step === 'sources'
      ? renderSources()
      : step === 'pick'
        ? renderPick()
        : step === 'options'
          ? renderOptions()
          : step === 'running'
            ? renderRunning()
            : step === 'result'
              ? renderResult()
              : step === 'describe'
                ? renderDescribe()
                : renderDescribed()

  const foot = (() => {
    switch (step) {
      case 'sources':
        return (
          <button className="btn btn-xs" onClick={onClose}>
            Cancel
          </button>
        )
      case 'pick':
        return (
          <>
            <button className="btn btn-xs" onClick={() => setStep('sources')}>
              ← Back
            </button>
            <button
              className="btn btn-xs btn-primary"
              disabled={selected.size === 0}
              onClick={() => {
                setRunErr(null)
                setStep('options')
              }}
            >
              Next{selected.size ? ` (${selected.size})` : ''} →
            </button>
          </>
        )
      case 'options':
        return (
          <>
            <button className="btn btn-xs" onClick={() => setStep('pick')} disabled={starting}>
              ← Back
            </button>
            <button
              className="btn btn-xs btn-primary"
              disabled={starting || chosen.length === 0}
              onClick={() => void run()}
            >
              {starting ? 'Starting…' : `Import ${chosen.length} project${chosen.length === 1 ? '' : 's'}`}
            </button>
          </>
        )
      case 'running':
        return (
          <button className="btn btn-xs" onClick={onClose}>
            Close
          </button>
        )
      case 'result':
        return (
          <>
            {job?.status === 'error' ? (
              <button className="btn btn-xs" onClick={() => setStep('options')}>
                ← Back
              </button>
            ) : null}
            <button className="btn btn-xs" onClick={reset}>
              Import more
            </button>
            <button className="btn btn-xs btn-primary" onClick={onClose}>
              Done
            </button>
          </>
        )
      case 'describe':
        return (
          <>
            <button className="btn btn-xs" onClick={() => setStep('sources')} disabled={describing}>
              ← Back
            </button>
            <button
              className="btn btn-xs btn-primary"
              disabled={describing || !text.trim()}
              onClick={() => void describe()}
            >
              {describing ? 'Planning… (this can take a minute)' : 'Rebuild with the Administrator'}
            </button>
          </>
        )
      case 'described':
        return (
          <>
            <button className="btn btn-xs" onClick={reset}>
              Import more
            </button>
            <button className="btn btn-xs btn-primary" onClick={onClose}>
              Done
            </button>
          </>
        )
      default:
        return null
    }
  })()

  return (
    <div
      className="modal-backdrop"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div
        ref={dialogRef}
        className="modal imp-modal"
        role="dialog"
        aria-modal="true"
        aria-label="Import projects"
        tabIndex={-1}
      >
        <div className="modal-head">
          <h2 className="ellipsis">{heading}</h2>
          {!unavailable ? <Steps items={stepItems} current={stepNo[step]} /> : null}
          <button className="btn btn-xs" onClick={onClose}>
            Close
          </button>
        </div>
        <div className="modal-body imp-body">{body}</div>
        <div className="modal-foot">
          <span className="muted small ellipsis">
            {step === 'pick' && source?.id !== 'folder' && !preview ? 'Preview shows what each one would create.' : ''}
          </span>
          <span className="spacer" />
          {foot}
        </div>
      </div>
    </div>
  )
}
