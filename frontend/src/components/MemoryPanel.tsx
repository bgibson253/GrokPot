import { useCallback, useEffect, useRef, useState } from 'react'
import { api, errMsg, optional } from '../api'
import { ago } from '../format'
import type { Memory } from '../types'

/**
 * Durable memory for one or more readable scopes (SPEC-v3 §1): a collapsed
 * "Memory · N" row that expands into a pin / edit / delete / add list.
 *
 * The whole panel disappears when the backend has no `/api/memory` yet.
 */
export function MemoryPanel({
  scope,
  readScopes,
  tick = 0,
  label = 'Memory',
}: {
  /** Scope used when the user adds a memory from this panel. */
  scope: string
  /** Scopes shown and counted. Defaults to only `scope`. */
  readScopes?: string[]
  /** `memoryTick` — bumped by every `memory_changed` event. */
  tick?: number
  label?: string
}) {
  const [open, setOpen] = useState(false)
  const [items, setItems] = useState<Memory[] | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [editing, setEditing] = useState<number | null>(null)
  const [draftKey, setDraftKey] = useState('')
  const [draftContent, setDraftContent] = useState('')
  const [adding, setAdding] = useState(false)

  // Guards against a slow answer for a scope we have already left.
  const reqRef = useRef(0)
  const visibleScopes = readScopes?.length ? readScopes : [scope]
  const visibleScopesKey = visibleScopes.join('\u0000')

  const load = useCallback(async () => {
    const seq = ++reqRef.current
    try {
      const results = await Promise.all(
        visibleScopesKey.split('\u0000').map((visibleScope) =>
          optional(api.memories({ scope: visibleScope, limit: 200 })),
        ),
      )
      if (seq !== reqRef.current) return
      if (results.every((res) => res === null)) {
        setUnavailable(true)
        setItems([])
        return
      }
      setUnavailable(false)
      const unique = new Map<number, Memory>()
      for (const res of results) {
        if (!Array.isArray(res)) continue
        for (const item of res) unique.set(item.id, item)
      }
      setItems([...unique.values()])
    } catch (e) {
      if (seq !== reqRef.current) return
      setErr(errMsg(e))
      setItems((cur) => cur ?? [])
    }
  }, [visibleScopesKey])

  useEffect(() => {
    void load()
  }, [load, tick])

  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true)
    setErr(null)
    try {
      await fn()
      await load()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const startEdit = (m: Memory) => {
    setAdding(false)
    setEditing(m.id)
    setDraftKey(m.key ?? '')
    setDraftContent(m.content)
  }

  const startAdd = () => {
    setEditing(null)
    setDraftKey('')
    setDraftContent('')
    setAdding(true)
    setOpen(true)
  }

  const cancelEdit = () => {
    setEditing(null)
    setAdding(false)
    setDraftKey('')
    setDraftContent('')
  }

  // Nothing to show and no endpoint: stay out of the way entirely.
  if (unavailable) return null

  const list = items ?? []
  const pinnedFirst = list
    .slice()
    .sort((a, b) => Number(Boolean(b.pinned)) - Number(Boolean(a.pinned)))

  return (
    <div className="mem">
      <div className="mem-head">
        <button
          className="mem-toggle"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          title={open ? 'Hide memory' : 'Show memory'}
        >
          <span className="mem-twisty" aria-hidden="true">
            {open ? '▾' : '▸'}
          </span>
          <span className="muted small">{label}</span>
          <span className="mem-count">{items === null ? '…' : list.length}</span>
        </button>
        <span className="spacer" />
        <button className="btn btn-xs" onClick={startAdd} disabled={busy}>
          + Add
        </button>
      </div>

      {open ? (
        <div className="mem-body">
          {visibleScopes.length > 1 ? (
            <div className="muted small">
              Includes global, project, and agent-specific memories available to this agent.
            </div>
          ) : null}
          {adding ? (
            <div className="mem-form">
              <input
                className="input"
                placeholder="Label (optional)"
                value={draftKey}
                onChange={(e) => setDraftKey(e.target.value)}
              />
              <textarea
                className="input"
                rows={2}
                placeholder="What should be remembered?"
                value={draftContent}
                onChange={(e) => setDraftContent(e.target.value)}
              />
              <div className="row-right">
                <button className="btn btn-xs" onClick={cancelEdit}>
                  Cancel
                </button>
                <button
                  className="btn btn-xs btn-primary"
                  disabled={busy || !draftContent.trim()}
                  onClick={() =>
                    void run(async () => {
                      await api.createMemory({
                        scope,
                        key: draftKey.trim() || undefined,
                        content: draftContent.trim(),
                      })
                      cancelEdit()
                    })
                  }
                >
                  Save
                </button>
              </div>
            </div>
          ) : null}

          {items === null ? <div className="muted small">Loading…</div> : null}
          {items !== null && list.length === 0 && !adding ? (
            <div className="muted small">
              Nothing remembered yet. Agents add facts with the <code className="mono">remember</code>{' '}
              tool.
            </div>
          ) : null}

          {pinnedFirst.map((m) =>
            editing === m.id ? (
              <div className="mem-form" key={m.id}>
                <input
                  className="input"
                  placeholder="Label (optional)"
                  value={draftKey}
                  onChange={(e) => setDraftKey(e.target.value)}
                />
                <textarea
                  className="input"
                  rows={2}
                  value={draftContent}
                  onChange={(e) => setDraftContent(e.target.value)}
                />
                <div className="row-right">
                  <button className="btn btn-xs" onClick={cancelEdit}>
                    Cancel
                  </button>
                  <button
                    className="btn btn-xs btn-primary"
                    disabled={busy || !draftContent.trim()}
                    onClick={() =>
                      void run(async () => {
                        await api.updateMemory(m.id, {
                          key: draftKey.trim(),
                          content: draftContent.trim(),
                        })
                        cancelEdit()
                      })
                    }
                  >
                    Save
                  </button>
                </div>
              </div>
            ) : (
              <div className={`mem-row${m.pinned ? ' mem-row-pin' : ''}`} key={m.id}>
                <button
                  className={`mem-pin${m.pinned ? ' mem-pin-on' : ''}`}
                  title={m.pinned ? 'Unpin' : 'Pin — keeps it in the prompt'}
                  aria-label={m.pinned ? 'Unpin' : 'Pin'}
                  disabled={busy}
                  onClick={() => void run(() => api.updateMemory(m.id, { pinned: !m.pinned }))}
                >
                  📌
                </button>
                <div className="mem-text">
                  {m.key ? <span className="strong small">{m.key}: </span> : null}
                  <span className="small wrap">{m.content}</span>
                  <div className="mem-meta muted small">
                    {visibleScopes.length > 1 ? <span>{m.scope}</span> : null}
                    {visibleScopes.length > 1 && m.source ? <span> · </span> : null}
                    {m.source ? <span>{m.source}</span> : null}
                    {m.tags?.length ? <span> · {m.tags.join(', ')}</span> : null}
                    {m.updated_at ? <span> · {ago(m.updated_at)}</span> : null}
                  </div>
                </div>
                <button className="btn btn-xs" disabled={busy} onClick={() => startEdit(m)}>
                  Edit
                </button>
                <button
                  className="btn btn-xs btn-danger"
                  disabled={busy}
                  title="Forget this"
                  onClick={() => void run(() => api.deleteMemory(m.id))}
                >
                  ✕
                </button>
              </div>
            ),
          )}

          {err ? <div className="error small wrap">{err}</div> : null}
        </div>
      ) : null}
    </div>
  )
}
