import { useCallback, useEffect, useState } from 'react'
import { api, errMsg, optional } from '../api'
import { ago } from '../format'
import { splitTags } from '../skills'
import type { Memory } from '../types'

/** SPEC-v3 §1 — debounce for the search box before it hits /api/memory. */
const DEBOUNCE_MS = 250

export function memoryTags(m: { tags?: unknown }): string[] {
  return Array.isArray(m.tags) ? m.tags.map((t) => String(t)).filter(Boolean) : []
}

/** The endpoint is specified as a bare array; a wrapper object is tolerated. */
export function asMemories(res: unknown): Memory[] {
  if (Array.isArray(res)) return res as Memory[]
  if (res && typeof res === 'object') {
    const o = res as { memories?: unknown; items?: unknown }
    if (Array.isArray(o.memories)) return o.memories as Memory[]
    if (Array.isArray(o.items)) return o.items as Memory[]
  }
  return []
}

/** Human label for a raw scope string, e.g. `project:3` → "Project 3". */
export function scopeLabel(scope: string): string {
  if (!scope) return 'All scopes'
  if (scope === 'global') return 'Global'
  const i = scope.indexOf(':')
  if (i <= 0) return scope
  const kind = scope.slice(0, i)
  const id = scope.slice(i + 1)
  const head = kind.charAt(0).toUpperCase() + kind.slice(1)
  return `${head} ${id}`
}

interface Draft {
  key: string
  content: string
  tags: string[]
  pinned: boolean
}

function MemoryForm({
  initial,
  busy,
  submitLabel,
  onCancel,
  onSubmit,
}: {
  initial?: Memory | null
  busy?: boolean
  submitLabel: string
  onCancel: () => void
  onSubmit: (draft: Draft) => void
}) {
  const [key, setKey] = useState(initial?.key ?? '')
  const [content, setContent] = useState(initial?.content ?? '')
  const [tags, setTags] = useState(memoryTags(initial ?? {}).join(', '))
  const [pinned, setPinned] = useState(Boolean(initial?.pinned))

  return (
    <div className="f1-mem-form">
      <div className="row-2">
        <input
          className="input"
          placeholder="Key — short label (optional)"
          value={key}
          onChange={(e) => setKey(e.target.value)}
          aria-label="Memory key"
        />
        <input
          className="input mono"
          placeholder="tags, comma separated"
          value={tags}
          onChange={(e) => setTags(e.target.value)}
          aria-label="Memory tags"
        />
      </div>
      <textarea
        className="input f1-mem-text"
        rows={3}
        placeholder="The fact, preference or lesson to remember — keep it short."
        value={content}
        onChange={(e) => setContent(e.target.value)}
        aria-label="Memory content"
      />
      <div className="row-right">
        <label className="toggle">
          <input type="checkbox" checked={pinned} onChange={(e) => setPinned(e.target.checked)} />
          Pinned
        </label>
        <span className="spacer" />
        <button className="btn btn-xs" onClick={onCancel}>
          Cancel
        </button>
        <button
          className="btn btn-xs btn-primary"
          disabled={busy || !content.trim()}
          onClick={() =>
            onSubmit({ key: key.trim(), content: content.trim(), tags: splitTags(tags), pinned })
          }
        >
          {submitLabel}
        </button>
      </div>
    </div>
  )
}

export interface ProjectMemoryProps {
  /** `global` | `project:<id>` | `agent:<id>`; `''` lists every scope. */
  scope: string
  /** Label used in the heading and the empty state. */
  label?: string | null
  /** Bump to force a reload (e.g. on a `memory_changed` websocket event). */
  tick?: number
  /** Heading text; `null` renders no heading. */
  title?: string | null
  /** Show each row's scope — useful when `scope` is `''`. */
  showScope?: boolean
}

/**
 * Memory list for one scope (SPEC-v3 §1). Reused by Settings ▸ Memory and by the
 * project focus Memory tab; every call degrades to an inline note on a backend
 * that has no `/api/memory` yet.
 */
export function ProjectMemory({
  scope,
  label,
  tick = 0,
  title = 'Memory',
  showScope = false,
}: ProjectMemoryProps) {
  const [rows, setRows] = useState<Memory[] | null>(null)
  const [q, setQ] = useState('')
  const [debounced, setDebounced] = useState('')
  const [err, setErr] = useState<string | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [adding, setAdding] = useState(false)
  const [editing, setEditing] = useState<number | null>(null)
  const [confirming, setConfirming] = useState<number | null>(null)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    const t = window.setTimeout(() => setDebounced(q), DEBOUNCE_MS)
    return () => window.clearTimeout(t)
  }, [q])

  const load = useCallback(async () => {
    setErr(null)
    try {
      const res = await optional(
        api.memories({
          scope: scope || undefined,
          q: debounced.trim() || undefined,
          limit: 200,
        }),
      )
      if (res === null) {
        setUnavailable(true)
        setRows([])
        return
      }
      setUnavailable(false)
      const list = asMemories(res)
      list.sort((a, b) => {
        const p = Number(Boolean(b.pinned)) - Number(Boolean(a.pinned))
        if (p !== 0) return p
        const at = Date.parse(a.updated_at ?? a.created_at ?? '') || 0
        const bt = Date.parse(b.updated_at ?? b.created_at ?? '') || 0
        return bt - at
      })
      setRows(list)
    } catch (e) {
      setErr(errMsg(e))
      setRows((cur) => cur ?? [])
    }
  }, [scope, debounced])

  useEffect(() => {
    void load()
  }, [load, tick])

  // A new scope must not keep the previous scope's open forms.
  useEffect(() => {
    setAdding(false)
    setEditing(null)
    setConfirming(null)
    setNote(null)
  }, [scope])

  const guard = async (fn: () => Promise<void>) => {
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

  const create = (draft: Draft) =>
    void guard(async () => {
      const res = await optional(
        api.createMemory({
          scope: scope || 'global',
          key: draft.key || undefined,
          content: draft.content,
          tags: draft.tags.length ? draft.tags : undefined,
          pinned: draft.pinned,
        }),
      )
      if (res === null) {
        setUnavailable(true)
        setNote('This backend cannot store memories yet.')
        return
      }
      setAdding(false)
      setNote('Added.')
      await load()
    })

  const update = (m: Memory, draft: Draft) =>
    void guard(async () => {
      const res = await optional(
        api.updateMemory(m.id, {
          key: draft.key,
          content: draft.content,
          tags: draft.tags,
          pinned: draft.pinned,
        }),
      )
      if (res === null) {
        setNote('Editing memories needs a newer backend.')
        return
      }
      setEditing(null)
      setNote('Saved.')
      await load()
    })

  const togglePin = (m: Memory) =>
    void guard(async () => {
      const res = await optional(api.updateMemory(m.id, { pinned: !m.pinned }))
      if (res === null) {
        setNote('Pinning needs a newer backend.')
        return
      }
      await load()
    })

  const remove = (m: Memory) =>
    void guard(async () => {
      const res = await optional(api.deleteMemory(m.id))
      if (res === null) {
        setNote('Deleting memories needs a newer backend.')
        return
      }
      setConfirming(null)
      setNote('Deleted.')
      await load()
    })

  const list = rows ?? []
  const heading = title ? `${title}${label ? ` — ${label}` : ''}` : null

  return (
    <div className="f1-mem">
      <div className="tab-head">
        {heading ? <h3 className="section-title">{heading}</h3> : null}
        <span className="spacer" />
        <input
          className="input f1-mem-search"
          placeholder="Search memory…"
          value={q}
          onChange={(e) => setQ(e.target.value)}
          aria-label="Search memory"
        />
        <button
          className="btn btn-xs btn-primary"
          disabled={unavailable}
          onClick={() => {
            setAdding((v) => !v)
            setEditing(null)
          }}
        >
          + Add
        </button>
      </div>

      {unavailable ? (
        <div className="muted small">
          This backend has no <code className="mono">/api/memory</code> yet — memory is unavailable.
        </div>
      ) : null}
      {err ? <div className="error small wrap">{err}</div> : null}
      {note && !err ? <div className="muted small wrap">{note}</div> : null}

      {adding ? (
        <>
          <div className="muted small">
            Saved to <strong>{scope ? (label ?? scopeLabel(scope)) : 'Global'}</strong>.
          </div>
          <MemoryForm
            busy={busy}
            submitLabel="Add memory"
            onCancel={() => setAdding(false)}
            onSubmit={create}
          />
        </>
      ) : null}

      {rows === null ? (
        <div className="muted small">Loading memory…</div>
      ) : list.length === 0 && !unavailable ? (
        <div className="empty small">
          {debounced.trim()
            ? `Nothing matches “${debounced.trim()}”.`
            : `No memories in ${label || scopeLabel(scope)} yet.`}
        </div>
      ) : null}

      <div className="f1-mem-list">
        {list.map((m) => {
          const tags = memoryTags(m)
          const stamp = m.updated_at ?? m.created_at ?? null
          return (
            <div className={`f1-mem-row${m.pinned ? ' f1-mem-row-pin' : ''}`} key={m.id}>
              <div className="f1-mem-head">
                <button
                  className={`f1-mem-star${m.pinned ? ' f1-mem-star-on' : ''}`}
                  title={m.pinned ? 'Unpin' : 'Pin — pinned memories go into prompts first'}
                  aria-label={m.pinned ? 'Unpin memory' : 'Pin memory'}
                  disabled={busy || unavailable}
                  onClick={() => togglePin(m)}
                >
                  {m.pinned ? '★' : '☆'}
                </button>
                {m.key ? <code className="mono strong">{m.key}</code> : null}
                {showScope ? <span className="chip">{scopeLabel(m.scope)}</span> : null}
                <span className="spacer" />
                {m.source ? (
                  <span className="muted small" title="Who wrote this">
                    {m.source}
                  </span>
                ) : null}
                {stamp ? (
                  <span className="muted small" title={stamp}>
                    {ago(stamp)}
                  </span>
                ) : null}
              </div>

              {editing === m.id ? (
                <MemoryForm
                  key={`edit-${m.id}`}
                  initial={m}
                  busy={busy}
                  submitLabel="Save"
                  onCancel={() => setEditing(null)}
                  onSubmit={(draft) => update(m, draft)}
                />
              ) : (
                <>
                  <div className="wrap f1-mem-content">{m.content}</div>
                  {tags.length ? (
                    <div className="chip-row">
                      {tags.map((t) => (
                        <span className="chip chip-tag" key={t}>
                          {t}
                        </span>
                      ))}
                    </div>
                  ) : null}
                  <div className="row-right">
                    {confirming === m.id ? (
                      <>
                        <span className="muted small">Delete this memory?</span>
                        <button className="btn btn-xs" onClick={() => setConfirming(null)}>
                          Cancel
                        </button>
                        <button
                          className="btn btn-xs btn-danger"
                          disabled={busy}
                          onClick={() => remove(m)}
                        >
                          Confirm delete
                        </button>
                      </>
                    ) : (
                      <>
                        <button
                          className="btn btn-xs btn-danger"
                          disabled={busy || unavailable}
                          onClick={() => setConfirming(m.id)}
                        >
                          Delete
                        </button>
                        <button
                          className="btn btn-xs"
                          disabled={unavailable}
                          onClick={() => {
                            setEditing(m.id)
                            setAdding(false)
                          }}
                        >
                          Edit
                        </button>
                      </>
                    )}
                  </div>
                </>
              )}
            </div>
          )
        })}
      </div>
    </div>
  )
}
