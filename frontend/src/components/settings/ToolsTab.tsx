import { ExtensionImportPanel } from './ExtensionImportPanel'
// Settings ▸ Tools (SPEC-v3 §23): a grid of tiles — icon plus title, nothing
// else — with section chips, a group filter, a search box and a detail drawer
// below the grid. The editor, test panel and TOOL.md/icon panels live in
// ToolEditor.tsx / ToolDetail.tsx.

import { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react'
import { api, errMsg, optional, quiet } from '../../api'
import { openExternal } from './ProviderConnect'
import { useContextMenu } from '../ContextMenu'
import { useConfirm } from '../ConfirmDialog'
import { ToolDetail } from './ToolDetail'
import { ToolForm } from './ToolEditor'
import { NewToolTile, ToolTile } from '../ToolTile'
import { asText } from '../../format'
import {
  countOf,
  customToolTitle,
  filterTiles,
  groupLabel,
  normalizeCatalogue,
  normalizeCustomTools,
  tileGroups,
  toolTiles,
  type ToolSectionId,
  type ToolTileItem,
} from '../../tools'
import type { CustomTool, Settings, ToolCatalogueEntry } from '../../types'

const SECTIONS: { id: ToolSectionId; label: string }[] = [
  { id: 'builtin', label: 'Built-in' },
  { id: 'custom', label: 'Custom' },
  { id: 'mcp', label: 'MCP' },
]

/** `<data_dir>/tools`, from the catalogue when it says so, else derived. */
function toolsFolder(root: string | null, settings: Settings): string | null {
  if (root) return root
  const dataDir = asText(settings.data_dir).trim()
  if (!dataDir) return null
  const sep = dataDir.includes('\\') && !dataDir.includes('/') ? '\\' : '/'
  return `${dataDir.replace(/[/\\]+$/, '')}${sep}tools`
}

/** A chip-shaped filter button. */
function FilterChip({
  on,
  onClick,
  children,
  title,
}: {
  on: boolean
  onClick: () => void
  children: ReactNode
  title?: string
}) {
  return (
    <button
      className={`chip f1-chip-btn${on ? ' f1-chip-btn-on' : ''}`}
      aria-pressed={on}
      onClick={onClick}
      title={title}
    >
      {children}
    </button>
  )
}

export function ToolsTab({
  settings,
  set,
  toolsTick = 0,
  onOpenTab,
}: {
  settings: Settings
  set: (k: string, v: unknown) => void
  /** Bumped on every `tools_changed` WS event so the catalogue reloads. */
  toolsTick?: number
  /** Jumps to another settings tab — used by the MCP link. */
  onOpenTab?: (tab: 'mcp') => void
}) {
  const { menu, open: openMenu } = useContextMenu()
  const { dialog, confirm } = useConfirm()
  const [importing, setImporting] = useState(false)
  const [deletedBuiltin, setDeletedBuiltin] = useState<string[]>([])
  const [builtin, setBuiltin] = useState<ToolCatalogueEntry[] | null>(null)
  const [custom, setCustom] = useState<CustomTool[]>([])
  const [catalogueDisabled, setCatalogueDisabled] = useState<string[] | null>(null)
  const [root, setRoot] = useState<string | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [customOnly, setCustomOnly] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  /** Tile key of the open drawer, or `new` for the create form. */
  const [selected, setSelected] = useState<string | null>(null)
  const [section, setSection] = useState<ToolSectionId | 'all'>('all')
  const [group, setGroup] = useState<string>('')
  const [query, setQuery] = useState('')
  /** Local echo of `settings.disabled_tools` while the PUT is in flight. */
  const [override, setOverride] = useState<string[] | null>(null)

  const load = useCallback(async () => {
    setErr(null)
    try {
      const res = await optional(api.tools())
      if (res === null) {
        setUnavailable(true)
        setBuiltin([])
        // The custom-tool endpoints may still be there on a partial backend.
        const only = await optional(api.customTools())
        setCustomOnly(only !== null)
        setCustom(normalizeCustomTools(only))
        return
      }
      setUnavailable(false)
      setCustomOnly(false)
      const cat = normalizeCatalogue(res)
      setBuiltin(cat.builtin)
      setDeletedBuiltin(res.deleted_builtin ?? [])
      setCustom(cat.custom)
      setCatalogueDisabled(cat.disabled)
      setRoot(cat.root)
      setOverride(null)
    } catch (e) {
      setErr(errMsg(e))
      setBuiltin((cur) => cur ?? [])
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load, toolsTick])

  const settingsDisabled = useMemo(
    () => (Array.isArray(settings.disabled_tools) ? settings.disabled_tools : []),
    [settings.disabled_tools],
  )
  const disabled = useMemo(
    () => new Set(override ?? catalogueDisabled ?? settingsDisabled),
    [override, catalogueDisabled, settingsDisabled],
  )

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

  /**
   * SPEC-v3 §21: the global switch writes settings straight away. The modal's
   * copy is kept in step so pressing "Save settings" cannot undo it.
   */
  const applyDisabled = async (next: string[], before: string[]) => {
    setOverride(next)
    set('disabled_tools', next)
    try {
      await api.saveSettings({ disabled_tools: next })
    } catch (e) {
      setOverride(before)
      set('disabled_tools', before)
      throw e
    }
  }

  const toggleGlobal = (name: string, on: boolean) => {
    const before = [...disabled]
    const next = on ? before.filter((n) => n !== name) : [...new Set([...before, name])]
    void guard(async () => {
      await applyDisabled(next, before)
      setNote(`${on ? 'Enabled' : 'Disabled'} ${name} for every agent.`)
    })
  }

  const afterMutation = (msg: string) => {
    setNote(msg)
    setErr(null)
    if (selected === 'new') setSelected(null)
    void load()
  }

  /** A custom tool's own switch; turning it on also lifts a global off-by-name. */
  const toggleCustom = (tool: CustomTool, on: boolean) =>
    void guard(async () => {
      await api.updateCustomTool(tool.slug, { enabled: on })
      if (on && disabled.has(tool.slug)) {
        const before = [...disabled]
        await applyDisabled(
          before.filter((n) => n !== tool.slug),
          before,
        )
      }
      setNote(`${on ? 'Enabled' : 'Disabled'} “${customToolTitle(tool)}”.`)
      await load()
    })

  const remove = (item: ToolTileItem) =>
    void guard(async () => {
      if (item.tool) await api.deleteCustomTool(item.tool.slug)
      else {
        await api.deleteBuiltinTool(item.name)
        set('deleted_builtin_tools', [...new Set([...deletedBuiltin, item.name])])
      }
      setSelected(null)
      setNote(`Deleted “${item.title}”.`)
      await load()
    })

  const confirmRemove = async (item: ToolTileItem) => {
    const result = await confirm({
      title: `Delete “${item.title}”?`,
      body: item.tool ? 'This deletes the tool and its folder. Agents will no longer be able to use it.' : 'This removes the tool from the catalogue and all agents. You can restore it from Deleted built-in tools.',
      confirmLabel: 'Delete',
      danger: true,
    })
    if (result.ok) remove(item)
  }

  const restoreBuiltin = (name: string) => void guard(async () => {
    await api.restoreBuiltinTool(name)
    set('deleted_builtin_tools', deletedBuiltin.filter(n => n !== name))
    await load()
    setNote(`Restored “${name}”.`)
  })

  const rescan = () =>
    void guard(async () => {
      const res = await optional(api.rescanTools())
      if (res === null) {
        setNote('Rescan is unavailable on this backend.')
        return
      }
      setNote(
        `Rescanned: ${countOf(res.added)} added, ${countOf(res.updated)} updated, ${countOf(
          res.removed,
        )} removed.`,
      )
      await load()
    })

  const folder = toolsFolder(root, settings)

  const openFolder = () =>
    void guard(async () => {
      const res = await quiet(api.openToolsFolder())
      if (res?.ok) {
        setNote(`Opened ${res.path ?? folder ?? 'the tools folder'}.`)
        return
      }
      if (res?.error) {
        setErr(res.error)
        return
      }
      // No open endpoint: the Electron bridge can still reveal a file:// path.
      if (folder) {
        const outcome = await openExternal(`file://${folder.startsWith('/') ? '' : '/'}${folder}`)
        if (outcome !== 'failed') {
          setNote(`Opened ${folder}.`)
          return
        }
      }
      setNote('This backend cannot open folders — copy the path and open it yourself.')
    })

  const copyFolder = () => {
    if (!folder) return
    void navigator.clipboard
      ?.writeText(folder)
      .then(() => setNote('Path copied.'))
      .catch(() => setNote('Could not reach the clipboard — select the path and copy it.'))
  }

  // ---- tiles --------------------------------------------------------------

  const tiles = useMemo(() => toolTiles(builtin ?? [], custom), [builtin, custom])
  // Groups of the chosen section only, so section + group can never combine into
  // an empty grid the user has to guess their way out of.
  const groups = useMemo(
    () => tileGroups(section === 'all' ? tiles : tiles.filter((t) => t.section === section)),
    [tiles, section],
  )
  const shown = useMemo(() => filterTiles(tiles, { section, group, query }), [tiles, section, group, query])

  // A group that the section/search filter left empty would strand the picker.
  useEffect(() => {
    if (group && !groups.includes(group)) setGroup('')
  }, [group, groups])

  const isOff = useCallback(
    (item: ToolTileItem) => disabled.has(item.name) || item.tool?.enabled === false,
    [disabled],
  )

  const item = selected && selected !== 'new' ? tiles.find((t) => t.key === selected) : undefined
  const counts = useMemo(() => {
    const out: Record<ToolSectionId, number> = { builtin: 0, custom: 0, mcp: 0 }
    for (const t of tiles) out[t.section] += 1
    return out
  }, [tiles])

  const visibleSections = SECTIONS.filter(
    (s) => (section === 'all' || section === s.id) && (counts[s.id] > 0 || s.id === 'custom'),
  )

  return (
    <div className="tab-body">
      {menu}
      {dialog}
      <div className="tab-head">
        <h3 className="section-title">Tools</h3>
        <button className="btn btn-xs" disabled={busy} onClick={() => void guard(load)}>Refresh counts</button>
        <button className="btn btn-xs" disabled={importing} onClick={() => setImporting(true)}>Browse repositories</button>
        <span className="spacer" />
        <span className="muted small">
          {counts.builtin ? `${counts.builtin} built-in · ` : ''}
          {counts.custom} custom
          {counts.mcp ? ` · ${counts.mcp} MCP` : ''}
        </span>
      </div>
      <div className="hint">
        Everything an agent can call, one tile each. Click a tile for its doc and its switch; switching
        a tool off here removes it from every agent (per-agent switches live on the agent card, Tools ▸
        Edit tools…). Counts show recorded calls across agents, including failed executions.
        Activity before tracking began is not included. Right-click a tool to delete it.
      </div>

      {deletedBuiltin.length ? <details className="inline-form"><summary>Deleted built-in tools ({deletedBuiltin.length})</summary>
        {deletedBuiltin.map(name => <div className="tab-head" key={name}><code>{name}</code><button className="btn btn-xs" disabled={busy} onClick={() => restoreBuiltin(name)}>Restore {name}</button></div>)}
      </details> : null}
      {importing ? (
        <ExtensionImportPanel
          registry
          onCancel={() => setImporting(false)}
          onDone={msg => { setImporting(false); afterMutation(msg) }}
          // The backend already saved it; the modal's draft must carry it too, or
          // pressing "Save settings" would write the old list back over it.
          onMcpInstalled={(server) => {
            const current = Array.isArray(settings.mcp_servers) ? settings.mcp_servers : []
            set('mcp_servers', [...current.filter((s) => s.id !== server.id), server])
          }}
        />
      ) : null}

      {unavailable ? (
        <div className="muted small">
          This backend has no <code className="mono">/api/tools</code> yet — the catalogue is
          unavailable
          {customOnly ? ', but custom tools can still be managed below' : ''}.
        </div>
      ) : null}
      {err ? <div className="error small wrap">{err}</div> : null}
      {note && !err ? <div className="muted small wrap">{note}</div> : null}

      {builtin === null ? <div className="muted small">Loading tools…</div> : null}

      <div className="f1-tile-bar">
        <div className="chip-row">
          <FilterChip on={section === 'all'} onClick={() => setSection('all')}>
            All
            {tiles.length ? <span className="muted">{tiles.length}</span> : null}
          </FilterChip>
          {SECTIONS.map((s) => (
            <FilterChip key={s.id} on={section === s.id} onClick={() => setSection(s.id)}>
              {s.label}
              {counts[s.id] ? <span className="muted">{counts[s.id]}</span> : null}
            </FilterChip>
          ))}
        </div>
        <span className="spacer" />
        <input
          className="input f1-tile-search"
          type="search"
          placeholder="Search tools…"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          aria-label="Search tools"
        />
      </div>

      {groups.length > 1 ? (
        <div className="chip-row f1-tile-groups">
          <FilterChip on={!group} onClick={() => setGroup('')}>
            All groups
          </FilterChip>
          {groups.map((g) => (
            <FilterChip key={g} on={group === g} onClick={() => setGroup(group === g ? '' : g)}>
              {groupLabel(g)}
            </FilterChip>
          ))}
        </div>
      ) : null}

      {visibleSections.map((s) => {
        const rows = shown.filter((t) => t.section === s.id)
        return (
          <div className="f1-tile-sec" key={s.id}>
            <div className="tab-head">
              <h3 className="section-title">{s.label}</h3>
              <span className="muted small">
                {rows.length} tool{rows.length === 1 ? '' : 's'}
                {rows.length !== counts[s.id] ? ` of ${counts[s.id]}` : ''}
              </span>
              <span className="spacer" />
              {s.id === 'mcp' && onOpenTab ? (
                <button className="link-btn" onClick={() => onOpenTab('mcp')}>
                  Manage servers
                </button>
              ) : null}
              {s.id === 'custom' ? (
                <>
                  <button className="btn btn-xs" disabled={busy} onClick={() => void rescan()}>
                    Rescan
                  </button>
                  <button
                    className="btn btn-xs"
                    disabled={busy || !folder}
                    onClick={() => void openFolder()}
                  >
                    Open tools folder
                  </button>
                </>
              ) : null}
            </div>

            {s.id === 'custom' ? (
              <>
                <div className="hint">
                  An HTTP request or a script you own, offered to agents as a tool. Each one is a folder
                  with a <code className="mono">TOOL.md</code> — drop folders in and press Rescan.
                </div>
                {folder ? (
                  <div className="f1-tool-path">
                    <code className="mono small wrap">{folder}</code>
                    <button className="btn btn-xs" onClick={copyFolder} title="Copy the path">
                      Copy
                    </button>
                  </div>
                ) : null}
              </>
            ) : null}

            <div className="f1-tile-grid">
              {rows.map((t) => (
                <ToolTile
                  key={t.key}
                  item={t}
                  showUsage
                  onContextMenu={(event) => openMenu(event, [
                    { label: 'View details', onSelect: () => setSelected(t.key) },
                    '-',
                    t.section !== 'mcp'
                      ? {
                          label: 'Delete…',
                          danger: true,
                          disabled: busy,
                          onSelect: () => { void confirmRemove(t) },
                        }
                      : {
                          label: 'Manage this tool in the MCP tab',
                          disabled: true,
                        },
                  ])}
                  off={isOff(t)}
                  selected={selected === t.key}
                  onOpen={() => setSelected((cur) => (cur === t.key ? null : t.key))}
                />
              ))}
              {s.id === 'custom' ? (
                <NewToolTile
                  selected={selected === 'new'}
                  onOpen={() => setSelected((cur) => (cur === 'new' ? null : 'new'))}
                />
              ) : null}
            </div>
          </div>
        )
      })}

      {builtin !== null && tiles.length > 0 && shown.length === 0 ? (
        <div className="empty small">
          Nothing matches {query.trim() ? `“${query.trim()}”` : 'this filter'}.
        </div>
      ) : null}

      {selected === 'new' ? (
        <div className="f1-tool-drawer">
          <div className="f1-tool-drawer-head">
            <span className="f1-tile-icon f1-tile-icon-lg" aria-hidden="true">
              🧩
            </span>
            <div className="f1-tool-drawer-id">
              <div className="f1-tool-drawer-title">
                <span className="strong">New tool</span>
              </div>
              <span className="muted small">
                An HTTP request or a script; it is written to its own folder as{' '}
                <code className="mono">TOOL.md</code>.
              </span>
            </div>
            <span className="spacer" />
            <button className="btn btn-xs" onClick={() => setSelected(null)} aria-label="Close">
              Close
            </button>
          </div>
          <ToolForm initial={null} onCancel={() => setSelected(null)} onDone={afterMutation} />
        </div>
      ) : null}

      {item ? (
        <ToolDetail
          key={item.key}
          item={item}
          off={isOff(item)}
          globallyOff={disabled.has(item.name)}
          busy={busy}
          onClose={() => setSelected(null)}
          onToggle={(on) =>
            item.tool ? toggleCustom(item.tool, on) : toggleGlobal(item.name, on)
          }
          onDelete={() => remove(item)}
          onSaved={afterMutation}
          onOpenTab={onOpenTab}
        />
      ) : null}
    </div>
  )
}
