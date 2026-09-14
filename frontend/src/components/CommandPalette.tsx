import { HOTKEYS, nextPaletteGroup } from '../hotkeys'
import { parseRunQuery, filterRunResults } from '../searchQuery'
import { loadJson, saveJson } from '../storage'
import { RequestError } from './RequestState'
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
} from 'react'
import { api, errMsg } from '../api'
import { SETTINGS_TABS, type SettingsTabId } from '../settings-tabs'
import type { Agent, Project, SearchResult, SearchResultType, Selection } from '../types'

/** Everything the palette can do to the app (SPEC-v3 §6). */
export interface PaletteActions {
  select: (sel: Selection) => void
  openSettings: (tab: SettingsTabId) => void
  newProject: () => void
  pauseAll: () => void
  resumeAll: () => void
  reload: () => void
  /** Select the agent and scroll its console to a trace. */
  openTrace: (agentId: number, traceId: number) => void
  /** Download the current project's Markdown export. */
  exportProject: () => void
  /** Name of the project the export command would act on, or null. */
  exportProjectName: string | null
  pausableCount: number
  resumableCount: number
  /** v4.0 (§32): projects linked to Vercel — one "Deploy … (preview)" command each. */
  deployTargets: { id: number; name: string }[]
  /** v4.0 (§32): queue a preview deploy of that project. */
  deployPreview: (projectId: number) => void
  /** v4.1 (§33): open the Import dialog (Claude Code, Codex, OpenClaw, Hermes, Grok Bot). */
  blocked: () => void
  keyboardHelp: () => void
  importProjects: () => void
}

interface Item {
  key: string
  icon: string
  label: string
  sub?: string | null
  run: () => void
}

interface Group {
  label: string
  items: Item[]
}

const TYPE_LABEL: Record<SearchResultType, string> = {
  agent: 'Agents',
  project: 'Projects',
  trace: 'Transcript',
  message: 'Messages',
  skill: 'Skills',
  memory: 'Memory',
}

const TYPE_ICON: Record<SearchResultType, string> = {
  agent: '◉',
  project: '▦',
  trace: '≡',
  message: '💬',
  skill: '★',
  memory: '🧠',
}

/**
 * Cmd/Ctrl+K palette: full-text search over the backend (SPEC-v3 §6) plus the
 * static commands. `>` at the start of the query shows commands only.
 */
export function CommandPalette({
  open,
  onClose,
  actions, agents, projects,
}: {
  open: boolean
  onClose: () => void
  actions: PaletteActions
  agents: Agent[]
  projects: Project[]
}) {
  const [q, setQ] = useState('')
  const [recent, setRecent] = useState<string[]>(() => readRecentSearches())
  const [searchLimit, setSearchLimit] = useState(200)
  const [results, setResults] = useState<SearchResult[] | null>(null)
  const [searching, setSearching] = useState(false)
  const [searchError, setSearchError] = useState<string | null>(null)
  const [retry, setRetry] = useState(0)
  const [active, setActive] = useState(0)
  const inputRef = useRef<HTMLInputElement | null>(null)
  const listRef = useRef<HTMLDivElement | null>(null)
  const seqRef = useRef(0)

  // A fresh query every time it opens; the focus call also covers the case where
  // the palette is re-opened while the browser kept focus elsewhere.
  useEffect(() => {
    if (!open) return
    setQ('')
    setResults(null)
    setActive(0)
    const previous = document.activeElement as HTMLElement | null
    inputRef.current?.focus()
    return () => { if (previous?.isConnected && document.activeElement === document.body) previous.focus() }
  }, [open])

  const query = q.trim()
  const commandOnly = query.startsWith('>')
  const parsed = useMemo(() => parseRunQuery(query), [query])
  const roster = useMemo(() => ({ agents, projects }), [agents, projects])
  const rosterRef = useRef(roster); rosterRef.current = roster

  useEffect(() => {
    if (!open) return
    if (!query || commandOnly) {
      setResults(null)
      setSearchError(null)
      setSearching(false)
      return
    }
    if (parsed.error) { setSearchError(parsed.error); setResults([]); setSearching(false); return }
    setSearching(true)
    setSearchError(null)
    setResults(null)
    const seq = ++seqRef.current
    const timer = window.setTimeout(() => {
      setSearchError(null)
      const search = async () => {
        let rows: SearchResult[]
        if (!parsed.text && (parsed.kind || parsed.sinceMs || parsed.task || parsed.agent || parsed.project)) {
          const selected = rosterRef.current.agents.filter((agent) => (!parsed.agent || agent.name.toLowerCase().includes(parsed.agent) || String(agent.id) === parsed.agent) && (!parsed.project || rosterRef.current.projects.some((project) => project.id === agent.project_id && (project.name.toLowerCase().includes(parsed.project!) || String(project.id) === parsed.project))))
          rows = []
          // A bounded concurrency batch avoids flooding a busy local backend.
          for (let i = 0; i < selected.length; i += 4) {
            if (seq !== seqRef.current) return []
            const pages = await Promise.all(selected.slice(i, i + 4).map(async (agent) => ({ agent, response: await api.agentTranscript(agent.id, { limit: searchLimit, task_id: parsed.task }) })))
            for (const { agent, response } of pages) for (const trace of response.traces ?? []) rows.push({ type: 'trace', id: trace.id, task_id: trace.task_id, project_id: trace.project_id ?? agent.project_id, agent_id: agent.id, title: `${trace.kind} · ${agent.name}`, snippet: trace.content, created_at: trace.created_at, ...{ kind: trace.kind } })
          }
        } else {
          const res = await api.search(parsed.text || query, { limit: 100, types: parsed.kind || parsed.task ? ['trace'] : undefined })
          rows = Array.isArray(res.results) ? res.results : []
          if (parsed.kind) {
            for (let i = 0; i < rows.length; i += 4) {
              if (seq !== seqRef.current) return []
              await Promise.all(rows.slice(i, i + 4).map(async (row) => {
                if (row.type !== 'trace' || row.agent_id == null) return
                const page = await api.agentTranscript(row.agent_id, { limit: 1, before_id: Number(row.id) + 1 })
                const trace = page.traces.find((trace) => trace.id === Number(row.id))
                if (trace) Object.assign(row, { kind: trace.kind, created_at: trace.created_at, task_id: trace.task_id })
              }))
            }
          }
        }
        return filterRunResults(rows, parsed, rosterRef.current.agents, rosterRef.current.projects)
      }
      void search().then((rows) => { if (seq === seqRef.current) setResults(rows) }).catch((e) => {
        if (seq === seqRef.current) { setSearchError(`Could not search: ${errMsg(e)}`); setResults([]) }
      }).finally(() => { if (seq === seqRef.current) setSearching(false) })
    }, 150)
    return () => { window.clearTimeout(timer); seqRef.current += 1 }
  }, [query, parsed, commandOnly, open, retry, searchLimit])

  const fire = useCallback(
    (fn: () => void) => {
      onClose()
      fn()
    },
    [onClose],
  )

  const commands = useMemo<Item[]>(() => {
    const a = actions
    const out: Item[] = [
      { key: 'cmd:blocked', icon: '!', label: 'Blocked work', run: () => fire(a.blocked) },
      { key: 'cmd:failed-today', icon: '✕', label: 'Failed today', sub: 'kind:error since:24h', run: () => setQ('kind:error since:24h') },
      ...HOTKEYS.map((key) => ({ key: `key:${key.id}`, icon: '⌨', label: key.label, sub: key.keys.join(' / '), run: () => fire(a.keyboardHelp) })),
      { key: 'cmd:new-project', icon: '+', label: 'New project', run: () => fire(a.newProject) },
      // v4.1 (§33): bring projects over from another agent tool.
      {
        key: 'cmd:import',
        icon: '⇲',
        label: 'Import projects…',
        sub: 'Claude Code, Codex, OpenClaw, Hermes, Grok Bot',
        run: () => fire(a.importProjects),
      },
      ...SETTINGS_TABS.map((t) => ({
        key: `cmd:settings:${t.id}`,
        icon: '⚙',
        label: `Open Settings · ${t.label}`,
        run: () => fire(() => a.openSettings(t.id)),
      })),
      {
        key: 'cmd:pause-all',
        icon: '⏸',
        label: 'Pause all agents',
        sub: a.pausableCount ? `${a.pausableCount} running or idle` : 'nothing to pause',
        run: () => fire(a.pauseAll),
      },
      {
        key: 'cmd:resume-all',
        icon: '▶',
        label: 'Resume all agents',
        sub: a.resumableCount ? `${a.resumableCount} paused` : 'nothing paused',
        run: () => fire(a.resumeAll),
      },
      {
        key: 'cmd:reload',
        icon: '⟳',
        label: 'Reload state',
        run: () => fire(a.reload),
      },
    ]
    if (a.exportProjectName) {
      out.push({
        key: 'cmd:export',
        icon: '⤓',
        label: `Export current project (${a.exportProjectName})`,
        sub: 'Markdown',
        run: () => fire(a.exportProject),
      })
    }
    // v4.0 (§32): one preview deploy per project linked to Vercel.
    for (const p of a.deployTargets) {
      out.push({
        key: `cmd:deploy:${p.id}`,
        icon: '▲',
        label: `Deploy ${p.name} (preview)`,
        sub: 'Vercel',
        run: () => fire(() => a.deployPreview(p.id)),
      })
    }
    return out
  }, [actions, fire])

  const groups = useMemo<Group[]>(() => {
    const needle = (commandOnly ? query.slice(1) : query).trim().toLowerCase()
    const matched = needle
      ? commands.filter((c) => c.label.toLowerCase().includes(needle))
      : commands

    const out: Group[] = []
    if (results?.length) {
      const buckets = new Map<string, SearchResult[]>()
      for (const row of results) {
        const label = row.task_id != null ? `Run #${row.task_id}` : TYPE_LABEL[row.type] ?? 'Other'
        buckets.set(label, [...(buckets.get(label) ?? []), row])
      }
      for (const [label, rows] of buckets) out.push({ label, items: rows.map((row, index) => ({
        key: `res:${row.type}:${row.id}:${index}`, icon: TYPE_ICON[row.type] ?? '•', label: row.title || `${row.type} ${row.id}`,
        sub: [agents.find((agent) => agent.id === row.agent_id)?.name, projects.find((project) => project.id === row.project_id)?.name, row.created_at ? new Date(row.created_at).toLocaleString() : '', row.snippet].filter(Boolean).join(' · '),
        run: () => { const next = [query, ...recent.filter((value) => value !== query)].slice(0, 8); setRecent(next); saveJson('agentdesk.runSearches', next); fire(() => openResult(row, actions)) },
      })) })
    }
    if (!query && recent.length) out.push({ label: 'Recent searches', items: recent.map((value) => ({ key: `recent:${value}`, icon: '↶', label: value, run: () => setQ(value) })) })
    if ((!query || commandOnly || !results?.length) && matched.length) {
      out.push({ label: 'Commands', items: matched })
    }
    return out
  }, [results, commands, query, commandOnly, fire, actions, agents, projects, recent])

  const flat = useMemo(() => groups.flatMap((g) => g.items), [groups])

  useEffect(() => {
    setActive((i) => (i >= flat.length ? 0 : i))
  }, [flat.length])

  // Keep the highlighted row visible while arrowing through a long list.
  useEffect(() => {
    if (!open) return
    listRef.current?.querySelector(`[data-idx="${active}"]`)?.scrollIntoView({ block: 'nearest' })
  }, [active, open])

  if (!open) return null

  const onKeyDown = (e: ReactKeyboardEvent) => {
    if (e.key === 'Escape') {
      e.preventDefault()
      e.stopPropagation()
      onClose()
      return
    }
    if (e.key === 'ArrowDown') {
      e.preventDefault()
      if (flat.length) setActive((i) => (i + 1) % flat.length)
      return
    }
    if (e.key === 'ArrowUp') {
      e.preventDefault()
      if (flat.length) setActive((i) => (i - 1 + flat.length) % flat.length)
      return
    }
    if (e.key === 'Tab' && groups.length > 1 && !searchError) {
      const next = nextPaletteGroup(groups.map((group) => group.items.length), active, e.shiftKey)
      // At either end, continue the dialog's normal focus order so Retry and
      // Search more history remain reachable without a mouse.
      if (next != null) {
        e.preventDefault(); e.stopPropagation(); setActive(next); return
      }
    }
    if (e.key === 'Enter') {
      e.preventDefault()
      flat[active]?.run()
    }
  }

  let idx = -1

  return (
    <div
      className="palette-backdrop"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div className="palette" role="dialog" aria-modal="true" aria-label="Command palette" onKeyDown={(e) => {
        if (e.key === 'Escape') { e.preventDefault(); onClose(); return }
        if (e.key !== 'Tab') return
        const controls = Array.from(e.currentTarget.querySelectorAll<HTMLElement>('input, button:not(:disabled), [tabindex="0"]'))
        const target = e.shiftKey ? controls[controls.length - 1] : controls[0]
        if (controls.length === 1 || (e.shiftKey ? e.target === controls[0] : e.target === controls[controls.length - 1])) {
          e.preventDefault()
          target?.focus()
        }
      }}>
        <div className="palette-input">
          <span className="palette-glyph" aria-hidden="true">
            ⌕
          </span>
          <input
            ref={inputRef}
            className="input palette-field"
            placeholder="Search agents, transcripts, skills, memory — or > for commands"
            value={q}
            onChange={(e) => {
              setQ(e.target.value)
              setSearchLimit(200)
              setActive(0)
            }}
            onKeyDown={onKeyDown}
            role="combobox"
            aria-expanded={true}
            aria-controls="palette-results"
            aria-autocomplete="list"
            aria-activedescendant={flat[active] ? `palette-option-${active}` : undefined}
            aria-label="Search or run a command"
          />
          <span className="muted small palette-esc">esc</span>
        </div>

        {searchError && query && !commandOnly ? <RequestError error={searchError} retry={() => setRetry((n) => n + 1)} busy={searching} /> : null}
        <div className="palette-list" ref={listRef} id="palette-results" role="listbox" aria-label="Search results and commands">
          {searching && !flat.length ? <div className="muted small palette-note">Searching…</div> : null}
          {!flat.length && !searching && !searchError ? (
            <div className="muted small palette-note">No matches.</div>
          ) : null}

          {groups.map((g) => (
            <div className="palette-group" key={g.label}>
              <div className="palette-group-label">{g.label}</div>
              {g.items.map((it) => {
                idx += 1
                const here = idx
                return (
                  <div
                    key={it.key}
                    data-idx={here}
                    className={`palette-row${here === active ? ' palette-row-on' : ''}`}
                    id={`palette-option-${here}`}
                    role="option"
                    aria-selected={here === active}
                    tabIndex={-1}
                    onMouseEnter={() => setActive(here)}
                    onClick={() => it.run()}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') it.run()
                    }}
                  >
                    <span className="palette-icon" aria-hidden="true">
                      {it.icon}
                    </span>
                    <span className="palette-label ellipsis">{it.label}</span>
                    {it.sub ? <span className="muted small palette-sub ellipsis">{it.sub}</span> : null}
                  </div>
                )
              })}
            </div>
          ))}
        </div>

        {!commandOnly && query ? <p className="palette-note small">Filters: agent: project: kind: task: since:24h · Use quotes for a phrase. {parsed.text ? 'Up to 100 text matches, then filtered.' : `Latest ${searchLimit} transcript rows per matching agent.`} {!parsed.text && searchLimit < 2000 ? <button className="link" onClick={() => setSearchLimit((n) => Math.min(2000, n + 400))}>Search more history</button> : null}</p> : null}
        <div className="palette-foot muted small">
          ↑↓ to move · Tab through groups, then controls · ↵ to open · <code className="mono">&gt;</code> for commands
        </div>
      </div>
    </div>
  )
}

function readRecentSearches(): string[] {
  const value = loadJson<unknown>('agentdesk.runSearches', [])
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string').slice(0, 8) : []
}

/** Where one search hit takes you (SPEC-v3 §6). */
function openResult(r: SearchResult, a: PaletteActions): void {
  const id = Number(r.id)
  if (r.task_id != null) { a.select({ type: 'task', id: r.task_id, ...(r.type === 'trace' && Number.isFinite(id) ? { traceId: id } : {}) }); return }
  switch (r.type) {
    case 'agent':
      if (Number.isFinite(id)) a.select({ type: 'agent', id })
      break
    case 'project':
      if (Number.isFinite(id)) a.select({ type: 'project', id })
      break
    case 'trace':
    case 'message':
      if (r.agent_id != null && Number.isFinite(id)) a.openTrace(r.agent_id, id)
      else if (r.agent_id != null) a.select({ type: 'agent', id: r.agent_id })
      else if (r.project_id != null) a.select({ type: 'project', id: r.project_id })
      else a.select('overview')
      break
    case 'skill':
      a.openSettings('skills')
      break
    case 'memory':
      a.openSettings('memory')
      break
    default:
      if (r.agent_id != null) a.select({ type: 'agent', id: r.agent_id })
      else if (r.project_id != null) a.select({ type: 'project', id: r.project_id })
      break
  }
}
