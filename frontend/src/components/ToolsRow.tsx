import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, errMsg, optional, quiet } from '../api'
import { effectiveTools, entryKinds, normalizeCatalogue, tileMatches, toolChips, toolTiles } from '../tools'
import { ToolTile } from './ToolTile'
import type { SettingsTarget } from './settings/SettingsModal'
import type { Agent, CustomTool, ToolCatalogueEntry } from '../types'
import type { ToolTileItem } from '../tools'

interface Loaded {
  builtin: ToolCatalogueEntry[]
  custom: CustomTool[]
  /** Globally disabled tool names — dimmed and not switchable per agent. */
  globallyOff: Set<string>
  /** The agent kind the endpoint reports (falls back to the snapshot's). */
  kind: string
}

/**
 * Tools row for an agent card / focus view (SPEC-v3 §21): compact chips for the
 * effective tools plus an "Edit tools…" popover that attaches custom tools and
 * switches built-ins off for this agent, saved through PATCH /api/agents/{id}.
 * v3.2 §23 draws the popover as small tiles so it matches Settings ▸ Tools.
 */
export function ToolsRow({
  agent,
  onChanged,
  onOpenSettings,
}: {
  agent: Agent
  onChanged?: () => void
  onOpenSettings?: (target: SettingsTarget) => void
}) {
  const [open, setOpen] = useState(false)
  const [data, setData] = useState<Loaded | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [picked, setPicked] = useState<string[]>([])
  const [off, setOff] = useState<string[]>([])
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [query, setQuery] = useState('')
  const wrapRef = useRef<HTMLDivElement | null>(null)

  const chips = useMemo(() => toolChips(effectiveTools(agent)), [agent])
  const close = useCallback(() => {
    setOpen(false)
    setErr(null)
  }, [])

  // The card re-renders on every state refresh; the popover reads the agent
  // through a ref so a refresh never discards in-progress checkbox edits.
  const agentRef = useRef(agent)
  agentRef.current = agent

  useEffect(() => {
    if (!open) return
    let live = true
    setErr(null)
    setQuery('')
    const a = agentRef.current
    setPicked(a.custom_tools ?? [])
    setOff(a.disabled_tools ?? [])
    void (async () => {
      // The per-agent endpoint carries the catalogue *and* the effective list;
      // the plain catalogue is the fallback for a partial backend.
      const perAgent = await quiet(api.agentTools(a.id))
      const res = perAgent ?? (await quiet(api.tools()))
      if (!live) return
      if (!res) {
        setUnavailable(true)
        setData(null)
        return
      }
      const cat = normalizeCatalogue(res)
      setUnavailable(false)
      setData({
        builtin: cat.builtin,
        custom: cat.custom,
        globallyOff: new Set(cat.disabled ?? []),
        kind: (typeof perAgent?.kind === 'string' && perAgent.kind) || a.kind,
      })
      // Prefer the lists the endpoint echoes back over the snapshot's copy.
      if (Array.isArray(perAgent?.custom_tools)) setPicked(perAgent.custom_tools)
      if (Array.isArray(perAgent?.disabled_tools)) setOff(perAgent.disabled_tools)
    })()
    return () => {
      live = false
    }
  }, [open])

  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) close()
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation()
        close()
      }
    }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey, true)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKey, true)
    }
  }, [open, close])

  const tiles = useMemo(() => toolTiles(data?.builtin ?? [], data?.custom ?? []), [data])
  /**
   * Custom tiles: the enabled ones, plus any that were switched off after being
   * attached — shown locked so the attachment stays visible rather than being
   * silently kept out of sight (saving keeps it, so re-enabling brings it back).
   */
  const customTiles = tiles.filter(
    (t) => t.section === 'custom' && (t.tool?.enabled !== false || picked.includes(t.name)),
  )
  /**
   * Built-in / MCP tiles: only the tools this agent's kind can reach. A worker
   * never gets the administrator-only tools, so drawing them as "on" would show
   * tools that are not actually connected to the agent. An entry without
   * `kinds` reaches every kind.
   */
  const agentKind = data?.kind ?? agent.kind
  const reaches = (t: ToolTileItem) => {
    const kinds = t.entry ? entryKinds(t.entry) : []
    return kinds.length === 0 || kinds.includes(agentKind)
  }
  const builtinTiles = tiles.filter((t) => t.section === 'builtin' && reaches(t))
  const mcpTiles = tiles.filter((t) => t.section === 'mcp' && reaches(t))
  const enabledCustom = (data?.custom ?? []).filter((t) => t.enabled !== false)

  const save = async () => {
    setBusy(true)
    setErr(null)
    try {
      // Scope-"all" tools apply implicitly and are never stored on the agent.
      const forced = new Set(enabledCustom.filter((t) => t.scope === 'all').map((t) => t.slug))
      const res = await optional(
        api.patchAgent(agent.id, {
          custom_tools: picked.filter((s) => !forced.has(s)),
          disabled_tools: off,
        }),
      )
      if (res === null) {
        setErr('Per-agent tools need a newer backend.')
        return
      }
      setOpen(false)
      onChanged?.()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const manage = onOpenSettings ? (
    <button className="link small" onClick={() => onOpenSettings({ tab: 'tools' })}>
      Manage tools
    </button>
  ) : null

  const pickCustom = (slug: string, on: boolean) =>
    setPicked((cur) => (on ? (cur.includes(slug) ? cur : [...cur, slug]) : cur.filter((x) => x !== slug)))

  const pickBuiltin = (name: string, on: boolean) =>
    setOff((cur) => (on ? cur.filter((x) => x !== name) : cur.includes(name) ? cur : [...cur, name]))

  const match = (rows: ToolTileItem[]) => rows.filter((t) => tileMatches(t, query))

  /** Custom-tool tile: attaches the tool to this agent. */
  const customTile = (t: ToolTileItem) => {
    const tool = t.tool
    if (!tool) return null
    const disabledTool = tool.enabled === false
    const forced = !disabledTool && tool.scope === 'all'
    const locked = forced || disabledTool
    const on = locked ? true : picked.includes(t.name)
    return (
      <ToolTile
        key={t.key}
        item={t}
        small
        off={disabledTool}
        check={{
          checked: on,
          disabled: locked || busy,
          onChange: (v) => pickCustom(t.name, v),
          note: forced
            ? 'applies to all agents'
            : disabledTool
              ? 'attached, but switched off in Settings ▸ Tools'
              : t.description,
        }}
      />
    )
  }

  /** Built-in / MCP tile: switches the tool off for this agent only. */
  const builtinTile = (t: ToolTileItem) => {
    const globallyOff = data?.globallyOff.has(t.name) === true
    const on = !globallyOff && !off.includes(t.name)
    return (
      <ToolTile
        key={t.key}
        item={t}
        small
        off={globallyOff}
        check={{
          checked: on,
          disabled: globallyOff || busy,
          onChange: (v) => pickBuiltin(t.name, v),
          note: globallyOff ? 'switched off for every agent in Settings ▸ Tools' : t.description,
        }}
      />
    )
  }

  const customRows = match(customTiles)
  const builtinRows = match(builtinTiles)
  const mcpRows = match(mcpTiles)

  return (
    <div className="card-skills f1-tools-row" ref={wrapRef}>
      <span className="muted small">Tools</span>
      {chips.length === 0 ? (
        <span className="muted small">Default set —</span>
      ) : (
        <span className="chip-row">
          {chips.map((c) => (
            <span className="chip chip-tool" key={c.key} title={c.title}>
              {c.label}
            </span>
          ))}
        </span>
      )}
      <button className="btn btn-xs" onClick={() => (open ? close() : setOpen(true))}>
        Edit tools…
      </button>
      {chips.length === 0 ? manage : null}

      {open ? (
        <div className="skills-pop f1-tools-pop" role="dialog" aria-label="Tools for this agent">
          <div className="skills-pop-head">
            <span className="strong small">Tools for {agent.name}</span>
            <span className="spacer" />
            {manage}
          </div>
          {data ? (
            <div className="f1-tools-pop-search">
              <input
                className="input f1-tile-search"
                type="search"
                placeholder="Search tools…"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                aria-label="Search tools"
              />
            </div>
          ) : null}
          <div className="skills-pop-body">
            {data === null && !unavailable ? <div className="muted small">Loading tools…</div> : null}
            {unavailable ? (
              <div className="muted small">
                Tools are unavailable on this backend (no <code className="mono">/api/tools</code>).
              </div>
            ) : null}

            {data ? (
              <>
                <div className="f1-tools-pop-sec">Custom tools</div>
                {customRows.length === 0 ? (
                  <div className="muted small">
                    {customTiles.length === 0
                      ? 'No enabled custom tools. Create one in Settings ▸ Tools.'
                      : 'None match.'}
                  </div>
                ) : (
                  <div className="f1-tile-grid f1-tile-grid-sm">{customRows.map(customTile)}</div>
                )}

                <div className="f1-tools-pop-sec">Built-in</div>
                {builtinRows.length === 0 ? (
                  <div className="muted small">
                    {builtinTiles.length === 0 ? 'The catalogue lists no built-in tools.' : 'None match.'}
                  </div>
                ) : (
                  <div className="f1-tile-grid f1-tile-grid-sm">{builtinRows.map(builtinTile)}</div>
                )}

                {mcpTiles.length ? (
                  <>
                    <div className="f1-tools-pop-sec">MCP</div>
                    {mcpRows.length === 0 ? (
                      <div className="muted small">None match.</div>
                    ) : (
                      <div className="f1-tile-grid f1-tile-grid-sm">{mcpRows.map(builtinTile)}</div>
                    )}
                  </>
                ) : null}
              </>
            ) : null}

            {err ? <div className="error small wrap">{err}</div> : null}
          </div>
          <div className="skills-pop-foot">
            <button className="btn btn-xs" onClick={close}>
              Cancel
            </button>
            <button
              className="btn btn-xs btn-primary"
              disabled={busy || unavailable || data === null}
              onClick={() => void save()}
            >
              Save
            </button>
          </div>
        </div>
      ) : null}
    </div>
  )
}
