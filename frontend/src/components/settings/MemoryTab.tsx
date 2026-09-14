import { useCallback, useEffect, useMemo, useState } from 'react'
import { api, errMsg, optional } from '../../api'
import { ProjectMemory, scopeLabel } from '../ProjectMemory'
import { loadJson, saveJson } from '../../storage'
import type { Agent, MemoryScopeInfo } from '../../types'

const SCOPE_KEY = 'agentdesk.memoryScope'

function asScopes(res: unknown): MemoryScopeInfo[] {
  const raw = Array.isArray(res)
    ? res
    : res && typeof res === 'object'
      ? ((res as { scopes?: unknown }).scopes ?? [])
      : []
  if (!Array.isArray(raw)) return []
  const out: MemoryScopeInfo[] = []
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue
    const o = item as { scope?: unknown; label?: unknown; count?: unknown }
    const scope = typeof o.scope === 'string' ? o.scope : ''
    if (!scope) continue
    out.push({
      scope,
      label: typeof o.label === 'string' && o.label ? o.label : scopeLabel(scope),
      count: Number(o.count ?? 0) || 0,
    })
  }
  return out
}

function rank(scope: string): number {
  if (scope === 'global') return 0
  if (scope.startsWith('project:')) return 1
  if (scope.startsWith('agent:')) return 2
  return 3
}

/**
 * Settings ▸ Memory (SPEC-v3 §1): scope selector fed by `/api/memory/scopes`,
 * then the shared memory list (search, pin, edit, delete, add).
 */
export function MemoryTab({
  agents,
  memoryTick = 0,
}: {
  agents: Agent[]
  /** Bumped on every `memory_changed` websocket event. */
  memoryTick?: number
}) {
  const [scopes, setScopes] = useState<MemoryScopeInfo[] | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [scope, setScope] = useState<string>(() => loadJson<string>(SCOPE_KEY, 'global'))

  useEffect(() => saveJson(SCOPE_KEY, scope), [scope])

  const load = useCallback(async () => {
    setErr(null)
    try {
      const res = await optional(api.memoryScopes())
      if (res === null) {
        setUnavailable(true)
        setScopes([])
        return
      }
      setUnavailable(false)
      setScopes(asScopes(res))
    } catch (e) {
      setErr(errMsg(e))
      setScopes((cur) => cur ?? [])
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load, memoryTick])

  const agentName = useMemo(() => {
    const m = new Map<number, string>()
    for (const a of agents) m.set(a.id, a.name)
    return m
  }, [agents])

  const options = useMemo(() => {
    const rows = (scopes ?? []).map((s) => {
      if (s.scope.startsWith('agent:')) {
        const id = Number(s.scope.slice('agent:'.length))
        const name = agentName.get(id)
        if (name) return { ...s, label: `Agent: ${name}` }
      }
      return s
    })
    if (!rows.some((r) => r.scope === 'global')) {
      rows.unshift({ scope: 'global', label: 'Global', count: 0 })
    }
    rows.sort((a, b) => rank(a.scope) - rank(b.scope) || a.label.localeCompare(b.label))
    return [{ scope: '', label: 'All scopes', count: 0 }, ...rows]
  }, [scopes, agentName])

  const current = options.find((o) => o.scope === scope) ?? options[0]
  const total = (scopes ?? []).reduce((n, s) => n + s.count, 0)

  return (
    <div className="tab-body">
      <div className="tab-head">
        <h3 className="section-title">Memory</h3>
        <span className="spacer" />
        <label className="lbl" htmlFor="mem-scope">
          Scope
        </label>
        <select
          id="mem-scope"
          className="select f1-mem-scope"
          value={scope}
          onChange={(e) => setScope(e.target.value)}
        >
          {options.map((o) => (
            <option key={o.scope || 'all'} value={o.scope}>
              {o.label}
              {o.count ? ` (${o.count})` : ''}
            </option>
          ))}
        </select>
      </div>

      <div className="hint">
        Durable facts and preferences. Pinned entries go into an agent&rsquo;s prompt first; agents
        write here with the <code className="mono">remember</code> tool.
        {total ? ` ${total} memor${total === 1 ? 'y' : 'ies'} stored.` : ''}
      </div>

      {unavailable ? (
        <div className="muted small">
          This backend has no <code className="mono">/api/memory/scopes</code> yet — scope counts are
          unavailable.
        </div>
      ) : null}
      {err ? <div className="error small wrap">{err}</div> : null}

      <ProjectMemory
        key={scope}
        scope={scope}
        label={current?.label ?? null}
        title={null}
        showScope={scope === ''}
        tick={memoryTick}
      />
    </div>
  )
}
