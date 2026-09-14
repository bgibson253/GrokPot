// Shared tool helpers (SPEC-v3 §18–§23). The catalogue endpoints are new in
// v3.1 and the `TOOL.md` fields in v3.2, so every reader here tolerates a
// missing field instead of assuming the backend already sends it.

import { api } from './api'
import type {
  Agent,
  AgentToolsResponse,
  CustomTool,
  EffectiveTool,
  OperateAction,
  OperateHelp,
  ToolCatalogue,
  ToolCatalogueEntry,
  ToolDoc,
  ToolIconValue,
  ToolKind,
  ToolParamType,
  ToolParameterProperty,
  ToolParameterSchema,
} from './types'
import { TOOL_GROUPS } from './types'

/** Human labels for the `group` values of SPEC-v3 §18. */
const GROUP_LABELS: Record<string, string> = {
  web: 'Web',
  files: 'Files',
  shell: 'Shell',
  agents: 'Agents',
  planning: 'Planning',
  skills: 'Skills',
  memory: 'Memory',
  vision: 'Vision',
  browser: 'Browser',
  messaging: 'Messaging',
  control: 'Control',
  mcp: 'MCP',
  custom: 'Custom',
}

export function groupLabel(group: string | null | undefined): string {
  const g = (group ?? '').trim()
  if (!g) return 'Other'
  return GROUP_LABELS[g] ?? g.replace(/^\w/, (c) => c.toUpperCase())
}

/** Short label for a kind chip — "administrator" is too wide for a row. */
export function kindLabel(kind: string): string {
  return kind === 'administrator' ? 'admin' : kind
}

/** The starter examples seeded by SPEC-v3 §19, for backends that do not flag them. */
const STARTER_SLUGS = new Set(['weather', 'hn-search', 'echo'])

export function isStarter(tool: CustomTool): boolean {
  return tool.starter === true || tool.seeded === true || STARTER_SLUGS.has(tool.slug)
}

/** Rescan results may be counts or the names themselves. */
export function countOf(v: unknown): number {
  if (Array.isArray(v)) return v.length
  const n = Number(v)
  return Number.isFinite(n) ? n : 0
}

function asStringList(v: unknown): string[] {
  return Array.isArray(v) ? v.map((x) => String(x)).filter(Boolean) : []
}

// ---------------------------------------------------------------------------
// Catalogue
// ---------------------------------------------------------------------------

export interface NormalizedCatalogue {
  builtin: ToolCatalogueEntry[]
  custom: CustomTool[]
  /** Globally disabled names, or `null` when the payload does not report them. */
  disabled: string[] | null
  /** `<data_dir>/tools`, when the backend reports it. */
  root: string | null
}

export function normalizeCatalogue(res: AgentToolsResponse | null | undefined): NormalizedCatalogue {
  // `GET /api/tools` is flat (a plain `ToolCatalogue` is assignable here);
  // `GET /api/agents/{id}/tools` wraps the same shape under `catalogue`.
  // Reading only the top level made the per-agent popover see an empty
  // catalogue and draw no tiles at all.
  const nested = res?.catalogue
  const src: ToolCatalogue | null | undefined =
    nested && typeof nested === 'object' && !Array.isArray(nested) ? nested : res
  const builtin = Array.isArray(src?.builtin)
    ? src.builtin.filter((t): t is ToolCatalogueEntry => Boolean(t) && typeof t.name === 'string')
    : []
  return {
    builtin,
    custom: normalizeCustomTools(src?.custom),
    // `null` (not `[]`) so a payload without the field falls back to settings.
    disabled: Array.isArray(src?.disabled) ? asStringList(src.disabled) : null,
    root: src?.tools_root ?? src?.root ?? res?.tools_root ?? res?.root ?? null,
  }
}

/** `GET /api/tools/custom` is specified as a bare array; a wrapper is tolerated. */
export function normalizeCustomTools(res: unknown): CustomTool[] {
  const raw = Array.isArray(res)
    ? res
    : res && typeof res === 'object'
      ? ((res as { custom?: unknown }).custom ??
        (res as { tools?: unknown }).tools ??
        (res as { items?: unknown }).items ??
        [])
      : []
  if (!Array.isArray(raw)) return []
  const out: CustomTool[] = []
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue
    const o = item as Partial<CustomTool>
    const slug = typeof o.slug === 'string' ? o.slug : ''
    if (!slug) continue
    out.push({
      ...o,
      slug,
      name: typeof o.name === 'string' && o.name ? o.name : slug,
      kind: o.kind === 'script' ? 'script' : 'http',
    })
  }
  return out
}

/** Entries of one group, MCP tools excluded (they get their own section). */
export function groupEntries(entries: ToolCatalogueEntry[]): { group: string; rows: ToolCatalogueEntry[] }[] {
  const byGroup = new Map<string, ToolCatalogueEntry[]>()
  for (const e of entries) {
    const g = (e.group ?? '').trim() || 'other'
    const list = byGroup.get(g)
    if (list) list.push(e)
    else byGroup.set(g, [e])
  }
  const known = TOOL_GROUPS.filter((g) => byGroup.has(g))
  const extra = [...byGroup.keys()].filter((g) => !(TOOL_GROUPS as string[]).includes(g)).sort()
  return [...known, ...extra].map((group) => ({
    group,
    rows: (byGroup.get(group) ?? []).slice().sort((a, b) => a.name.localeCompare(b.name)),
  }))
}

/** MCP catalogue entries, bucketed by the server they came from. */
export function groupByServer(entries: ToolCatalogueEntry[]): { server: string; rows: ToolCatalogueEntry[] }[] {
  const byServer = new Map<string, ToolCatalogueEntry[]>()
  for (const e of entries) {
    const id = (e.server_id ?? '').trim() || serverFromName(e.name) || 'mcp'
    const list = byServer.get(id)
    if (list) list.push(e)
    else byServer.set(id, [e])
  }
  return [...byServer.entries()]
    .sort((a, b) => a[0].localeCompare(b[0]))
    .map(([server, rows]) => ({ server, rows: rows.slice().sort((a, b) => a.name.localeCompare(b.name)) }))
}

/** `mcp__<server>__<tool>` — the naming MCP tools reach agents under. */
function serverFromName(name: string): string | null {
  const m = /^mcp__([^_]+(?:_[^_]+)*)__/.exec(name)
  return m ? m[1] : null
}

export function isMcp(entry: ToolCatalogueEntry): boolean {
  return entry.source === 'mcp' || entry.name.startsWith('mcp__')
}

// ---------------------------------------------------------------------------
// Effective tools (agent card row)
// ---------------------------------------------------------------------------

export function effectiveTools(agent: Agent): EffectiveTool[] {
  return Array.isArray(agent.effective_tools) ? agent.effective_tools : []
}

/**
 * Chips for the agent row: one per tool the agent actually has, named
 * ("read_file", "web_search", "weather") rather than counted per group
 * ("files ×3"), ordered by group then name so related tools sit together.
 * The group and source go in the hover title.
 */
export function toolChips(list: EffectiveTool[]): { key: string; label: string; title: string }[] {
  const byGroup = new Map<string, EffectiveTool[]>()
  for (const t of list) {
    // A malformed entry must not take the whole agent card down.
    if (!t || typeof t.name !== 'string' || !t.name) continue
    const g = (typeof t.group === 'string' ? t.group : '').trim() || (t.source === 'mcp' ? 'mcp' : 'other')
    const rows = byGroup.get(g)
    if (rows) rows.push(t)
    else byGroup.set(g, [t])
  }
  const known = TOOL_GROUPS.filter((g) => byGroup.has(g))
  const extra = [...byGroup.keys()].filter((g) => !(TOOL_GROUPS as string[]).includes(g)).sort()
  const out: { key: string; label: string; title: string }[] = []
  const seen = new Set<string>()
  for (const group of [...known, ...extra]) {
    const rows = (byGroup.get(group) ?? []).slice().sort((a, b) => a.name.localeCompare(b.name))
    for (const t of rows) {
      const key = `${group}:${t.name}`
      if (seen.has(key)) continue
      seen.add(key)
      const src = (t.source ?? '').trim()
      out.push({
        key,
        // MCP tools reach agents as `mcp__<server>__<tool>`; the chip shows the
        // tool part so a row of them is readable, the title keeps the full name.
        label: t.name.startsWith('mcp__') ? t.name.replace(/^mcp__.*?__/, '') : t.name,
        title: src && src !== group ? `${t.name} — ${group} (${src})` : `${t.name} — ${group}`,
      })
    }
  }
  return out
}

// ---------------------------------------------------------------------------
// Parameter schema ⇄ editor rows
// ---------------------------------------------------------------------------

export interface ParamRow {
  name: string
  type: ToolParamType
  required: boolean
  description: string
}

export function paramType(prop: ToolParameterProperty | null | undefined): ToolParamType {
  const t = (prop?.type ?? 'string').toString()
  return t === 'number' || t === 'integer' || t === 'boolean' ? t : 'string'
}

export function rowsFromSchema(schema: ToolParameterSchema | null | undefined): ParamRow[] {
  const props = schema?.properties
  if (!props || typeof props !== 'object') return []
  const required = new Set(asStringList(schema?.required))
  return Object.entries(props).map(([name, prop]) => ({
    name,
    type: paramType(prop),
    required: required.has(name),
    description: typeof prop?.description === 'string' ? prop.description : '',
  }))
}

export function schemaFromRows(rows: ParamRow[]): ToolParameterSchema {
  const properties: Record<string, ToolParameterProperty> = {}
  const required: string[] = []
  for (const row of rows) {
    const name = row.name.trim()
    if (!name) continue
    const prop: ToolParameterProperty = { type: row.type }
    if (row.description.trim()) prop.description = row.description.trim()
    properties[name] = prop
    if (row.required) required.push(name)
  }
  const schema: ToolParameterSchema = { type: 'object', properties }
  if (required.length) schema.required = required
  return schema
}

/** A plausible `arguments` object, used when `/…/example` is unavailable. */
export function exampleArgs(schema: ToolParameterSchema | null | undefined): Record<string, unknown> {
  const out: Record<string, unknown> = {}
  for (const row of rowsFromSchema(schema)) {
    out[row.name] =
      row.type === 'boolean' ? true : row.type === 'string' ? `${row.name}…` : row.type === 'integer' ? 1 : 1.0
  }
  return out
}

/** Pull the arguments object out of `{arguments: {...}}` or a bare object. */
export function exampleFromResponse(res: unknown): Record<string, unknown> | null {
  if (!res || typeof res !== 'object') return null
  const wrapped = (res as { arguments?: unknown }).arguments
  if (wrapped && typeof wrapped === 'object' && !Array.isArray(wrapped)) {
    return wrapped as Record<string, unknown>
  }
  if (Array.isArray(res)) return null
  return res as Record<string, unknown>
}

/** JSON text → an arguments object, or an error message. */
export function parseArgs(text: string): { args: Record<string, unknown> } | { error: string } {
  const t = text.trim()
  if (!t) return { args: {} }
  let parsed: unknown
  try {
    parsed = JSON.parse(t) as unknown
  } catch (e) {
    return { error: e instanceof Error ? e.message : 'Invalid JSON' }
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return { error: 'Arguments must be a JSON object.' }
  }
  return { args: parsed as Record<string, unknown> }
}

/** Body text → a JSON value when it parses as one, otherwise the raw string. */
export function parseBody(text: string): string | Record<string, unknown> | null {
  const t = text.trim()
  if (!t) return null
  if (!/^[[{]/.test(t)) return text
  try {
    const parsed: unknown = JSON.parse(t)
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      return parsed as Record<string, unknown>
    }
  } catch {
    /* a half-written JSON body is still a valid raw body */
  }
  return text
}

export function bodyToText(body: string | Record<string, unknown> | null | undefined): string {
  if (body == null) return ''
  if (typeof body === 'string') return body
  try {
    return JSON.stringify(body, null, 2)
  } catch {
    return ''
  }
}

export function commandToText(command: string | string[] | null | undefined): string {
  if (Array.isArray(command)) return command.join(' ')
  return typeof command === 'string' ? command : ''
}

// ---------------------------------------------------------------------------
// Key/value editor rows (headers, query, env)
// ---------------------------------------------------------------------------

export interface KvRow {
  key: string
  value: string
}

export function kvFromRecord(rec: Record<string, string> | null | undefined): KvRow[] {
  if (!rec || typeof rec !== 'object') return []
  return Object.entries(rec).map(([key, value]) => ({ key, value: String(value ?? '') }))
}

export function kvToRecord(rows: KvRow[]): Record<string, string> {
  const out: Record<string, string> = {}
  for (const row of rows) {
    const k = row.key.trim()
    if (k) out[k] = row.value
  }
  return out
}

// ---------------------------------------------------------------------------
// operate_agentdesk help (SPEC-v3 §20)
// ---------------------------------------------------------------------------

function asAction(value: unknown, fallbackName?: string, area?: string | null): OperateAction | null {
  if (typeof value === 'string') {
    // Either "action" (from a list) or "description" (from a {action: text} map).
    return fallbackName
      ? { action: fallbackName, description: value, area: area ?? null }
      : { action: value, area: area ?? null }
  }
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return fallbackName ? { action: fallbackName, area: area ?? null } : null
  }
  const o = value as Partial<OperateAction> & Record<string, unknown>
  const action = typeof o.action === 'string' && o.action ? o.action : (fallbackName ?? '')
  if (!action) return null
  return {
    action,
    area: typeof o.area === 'string' ? o.area : (area ?? null),
    description: typeof o.description === 'string' ? o.description : null,
    params: (o.params ?? null) as OperateAction['params'],
    destructive: o.destructive === true,
  }
}

function fromCollection(value: unknown, area: string | null): OperateAction[] {
  if (Array.isArray(value)) {
    return value.map((v, i) => asAction(v, undefined, area) ?? { action: `#${i}`, area }).filter((a) => a.action)
  }
  if (value && typeof value === 'object') {
    return Object.entries(value as Record<string, unknown>)
      .map(([name, v]) => asAction(v, name, area))
      .filter((a): a is OperateAction => a !== null)
  }
  return []
}

/**
 * Flattens whatever `operate_agentdesk` help the backend returns into rows:
 * `{actions: [...]}`, `{actions: {name: …}}`, `{areas: {area: [...]}}`, or a
 * bare `{area: [...]}` map.
 */
export function normalizeOperateActions(help: OperateHelp | null | undefined): OperateAction[] {
  if (!help) return []
  const destructive = new Set(asStringList(help.destructive))
  const out: OperateAction[] = []
  const seen = new Set<string>()
  const push = (rows: OperateAction[]) => {
    for (const row of rows) {
      const key = `${row.area ?? ''}:${row.action}`
      if (seen.has(key)) continue
      seen.add(key)
      out.push(destructive.has(row.action) ? { ...row, destructive: true } : row)
    }
  }

  if (help.actions !== undefined) push(fromCollection(help.actions, null))
  if (help.areas && typeof help.areas === 'object') {
    for (const [area, value] of Object.entries(help.areas)) push(fromCollection(value, area))
  }
  if (out.length === 0) {
    for (const [area, value] of Object.entries(help)) {
      if (area === 'actions' || area === 'areas' || area === 'description' || area === 'destructive') continue
      if (Array.isArray(value) || (value && typeof value === 'object')) push(fromCollection(value, area))
    }
  }
  return out
}

/** One line describing an action's parameters. */
export function operateParamsText(params: OperateAction['params']): string {
  if (!params) return ''
  if (typeof params === 'string') return params
  if (Array.isArray(params)) return params.map((p) => String(p)).join(', ')
  return Object.entries(params)
    .map(([k, v]) => (typeof v === 'string' && v ? `${k}: ${v}` : k))
    .join(', ')
}

/** Group flattened actions by area, keeping first-seen order. */
export function byArea(actions: OperateAction[]): { area: string; rows: OperateAction[] }[] {
  const map = new Map<string, OperateAction[]>()
  for (const a of actions) {
    const area = (a.area ?? '').trim() || 'actions'
    const rows = map.get(area)
    if (rows) rows.push(a)
    else map.set(area, [a])
  }
  return [...map.entries()].map(([area, rows]) => ({ area, rows }))
}

/** Kinds a custom tool is offered to, with the SPEC-v3 §19 default applied. */
export function toolKinds(tool: { kinds?: string[] | null }): ToolKind[] {
  const raw = asStringList(tool.kinds)
  const kinds = raw.filter((k): k is ToolKind =>
    k === 'worker' || k === 'administrator' || k === 'concierge',
  )
  return kinds.length ? kinds : ['worker', 'administrator']
}

/** Which kinds a catalogue entry reaches. An empty list means "every kind". */
export function entryKinds(entry: ToolCatalogueEntry): string[] {
  return asStringList(entry.kinds)
}

// ---------------------------------------------------------------------------
// v3.2 (§22–§23) — titles, icons and the tile model
//
// A backend without §22 sends no `title`/`icon`/`doc`, so everything below has
// a fallback: the group's emoji for the icon, a prettified name for the title.
// ---------------------------------------------------------------------------

/** Fallback icon per group — one emoji each, so a tile always draws something. */
const GROUP_ICONS: Record<string, string> = {
  web: '🌐',
  files: '📄',
  shell: '⌨️',
  agents: '🤝',
  planning: '🗂',
  skills: '🎓',
  memory: '🧠',
  vision: '👁',
  browser: '🧭',
  messaging: '💬',
  control: '🎛',
  mcp: '🔌',
  custom: '🧩',
}

/** The emoji a group falls back to (`🧰` for a group this build does not know). */
export function groupIcon(group: string | null | undefined): string {
  return GROUP_ICONS[(group ?? '').trim()] ?? '🧰'
}

/** `web_search` → "Web search"; `mcp__files__read_file` → "Read file". */
export function prettyToolName(name: string): string {
  const raw = (name ?? '').trim()
  if (!raw) return ''
  const bare = raw.startsWith('mcp__') ? raw.split('__').slice(2).join(' ') || raw : raw
  const words = bare.replace(/[_-]+/g, ' ').replace(/\s+/g, ' ').trim()
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : raw
}

/** Display name of a catalogue entry (§22 `title`, else a prettified name). */
export function entryTitle(entry: ToolCatalogueEntry): string {
  const title = (entry.title ?? '').trim()
  return title || prettyToolName(entry.name)
}

/** Display name of a custom tool: `title`, else its human name, else the slug. */
export function customToolTitle(tool: CustomTool): string {
  const title = (tool.title ?? '').trim()
  if (title) return title
  const name = (tool.name ?? '').trim()
  return name || prettyToolName(tool.slug)
}

/** An icon resolved for rendering: exactly one of `emoji` / `url` is set. */
export interface ResolvedToolIcon {
  emoji: string | null
  url: string | null
}

const ICON_FILE_RE = /\.(png|svg|jpe?g|webp|gif)$/i

/**
 * `{emoji}` / `{url}` per §22, tolerating the raw front-matter spelling: a bare
 * emoji, or a file name in the tool's folder (served by `…/icon`). Falls back to
 * the group's emoji so a tile is never blank.
 */
export function resolveToolIcon(src: {
  icon?: ToolIconValue
  group?: string | null
  slug?: string | null
}): ResolvedToolIcon {
  const raw = src.icon
  let emoji = ''
  let url = ''
  if (raw && typeof raw === 'object') {
    url = (raw.url ?? '').trim()
    emoji = (raw.emoji ?? '').trim()
  } else if (typeof raw === 'string') {
    const value = raw.trim()
    if (/^(https?:)?\/\//i.test(value) || value.startsWith('/') || value.startsWith('data:')) {
      url = value
    } else if (ICON_FILE_RE.test(value)) {
      // A file name only means something next to the tool's own folder.
      url = src.slug ? api.toolIconUrl(src.slug) : ''
    } else {
      emoji = value
    }
  }
  if (url) return { emoji: null, url }
  if (emoji) return { emoji, url: null }
  return { emoji: groupIcon(src.group), url: null }
}

/** Which of the three tile sections a tool belongs to (§23). */
export type ToolSectionId = 'builtin' | 'custom' | 'mcp'

/** Everything a tile needs, whatever the tool's source. */
export interface ToolTileItem {
  /** Stable key and selection id — unique across the three sections. */
  key: string
  /** The name agents call it by; the slug for a custom tool. */
  name: string
  title: string
  icon: ResolvedToolIcon
  group: string
  section: ToolSectionId
  description: string
  /** §23: the tiny dot — this tool goes through the approval gate. */
  needsApproval: boolean
  /** Set for built-in / plug-in / MCP tools. */
  entry: ToolCatalogueEntry | null
  /** Set for custom tools. */
  tool: CustomTool | null
  serverId: string | null
}

function entryTile(entry: ToolCatalogueEntry): ToolTileItem {
  const mcp = isMcp(entry)
  const group = (entry.group ?? '').trim() || (mcp ? 'mcp' : 'other')
  return {
    key: `${mcp ? 'mcp' : 'builtin'}:${entry.name}`,
    name: entry.name,
    title: entryTitle(entry),
    icon: resolveToolIcon({ icon: entry.icon, group }),
    group,
    section: mcp ? 'mcp' : 'builtin',
    description: (entry.description ?? '').trim(),
    needsApproval: entry.safe === false,
    entry,
    tool: null,
    serverId: entry.server_id ?? null,
  }
}

function customTile(tool: CustomTool): ToolTileItem {
  return {
    key: `custom:${tool.slug}`,
    name: tool.slug,
    title: customToolTitle(tool),
    icon: resolveToolIcon({ icon: tool.icon, group: 'custom', slug: tool.slug }),
    group: 'custom',
    section: 'custom',
    description: (tool.description ?? '').trim(),
    needsApproval: tool.requires_approval === true,
    entry: null,
    tool,
    serverId: null,
  }
}

/**
 * Tiles for the whole catalogue, in the order they are drawn: built-ins by
 * group, custom tools by name, MCP tools by server.
 */
export function toolTiles(
  builtin: ToolCatalogueEntry[],
  custom: CustomTool[],
): ToolTileItem[] {
  const plain = groupEntries(builtin.filter((e) => !isMcp(e))).flatMap((g) => g.rows)
  const mcp = groupByServer(builtin.filter((e) => isMcp(e))).flatMap((s) => s.rows)
  const customSorted = custom
    .slice()
    .sort((a, b) => customToolTitle(a).localeCompare(customToolTitle(b)))
  return [...plain.map(entryTile), ...customSorted.map(customTile), ...mcp.map(entryTile)]
}

/** Groups actually present, in the §18 display order (extras appended). */
export function tileGroups(items: ToolTileItem[]): string[] {
  const present = new Set(items.map((i) => i.group))
  const known = TOOL_GROUPS.filter((g) => present.has(g))
  const extra = [...present].filter((g) => !(TOOL_GROUPS as string[]).includes(g)).sort()
  return [...known, ...extra]
}

/** Name / title / description search, case-insensitive (§23). */
export function tileMatches(item: ToolTileItem, query: string): boolean {
  const q = query.trim().toLowerCase()
  if (!q) return true
  return (
    item.name.toLowerCase().includes(q) ||
    item.title.toLowerCase().includes(q) ||
    item.description.toLowerCase().includes(q)
  )
}

export function filterTiles(
  items: ToolTileItem[],
  filter: { section?: ToolSectionId | 'all'; group?: string | null; query?: string },
): ToolTileItem[] {
  const section = filter.section ?? 'all'
  const group = (filter.group ?? '').trim()
  const query = filter.query ?? ''
  return items.filter(
    (i) =>
      (section === 'all' || i.section === section) &&
      (!group || i.group === group) &&
      tileMatches(i, query),
  )
}

/** The markdown body of a `/doc` payload, whichever field the backend uses. */
export function docMarkdown(doc: ToolDoc | null | undefined): string {
  if (!doc) return ''
  const raw = doc.markdown ?? doc.doc ?? doc.body ?? ''
  return typeof raw === 'string' ? raw : ''
}
