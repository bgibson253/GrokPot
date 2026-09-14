// The tile detail drawer (SPEC-v3 §23): one tool at a time — its doc, its
// switch, and for custom tools the editor, the raw TOOL.md, the icon and the
// test panel. Everything here degrades to a note when the endpoint is missing.

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, errMsg, optional, quiet } from '../../api'
import { Field, StatusPill } from './fields'
import { ToolForm, TestPanel } from './ToolEditor'
import { ToolIconView } from '../ToolTile'
import { renderMarkdown } from '../../markdown'
import { ago } from '../../format'
import {
  byArea,
  countOf,
  docMarkdown,
  entryKinds,
  groupLabel,
  isStarter,
  kindLabel,
  normalizeOperateActions,
  operateParamsText,
  resolveToolIcon,
  rowsFromSchema,
  toolKinds,
  type ToolTileItem,
} from '../../tools'
import type { CustomTool, OperateAction } from '../../types'

/** The tool the Administrator runs GrokPot with (SPEC-v3 §20). */
export const OPERATE = 'operate_agentdesk'

type DetailTab = 'about' | 'actions' | 'edit' | 'markdown' | 'icon' | 'test'

// ---------------------------------------------------------------------------
// About — the rendered TOOL.md (§22)
// ---------------------------------------------------------------------------

function AboutPanel({ item }: { item: ToolTileItem }) {
  // A backend with §22 inlines the body in the catalogue; otherwise fetch the doc.
  const inline = ((item.tool?.body ?? item.entry?.doc) ?? '').trim()
  const [remote, setRemote] = useState('')
  const [loading, setLoading] = useState(!inline)

  useEffect(() => {
    if (inline) {
      setLoading(false)
      return
    }
    let live = true
    setLoading(true)
    void quiet(api.toolDoc(item.name)).then((res) => {
      if (!live) return
      setRemote(docMarkdown(res).trim())
      setLoading(false)
    })
    return () => {
      live = false
    }
  }, [item.name, inline])

  const markdown = inline || remote
  const html = useMemo(() => (markdown ? renderMarkdown(markdown) : ''), [markdown])

  return (
    <div className="f1-tool-about">
      {item.description ? <div className="muted small wrap">{item.description}</div> : null}
      {loading ? <div className="muted small">Loading the doc…</div> : null}
      {html ? <div className="markdown" dangerouslySetInnerHTML={{ __html: html }} /> : null}
      {!loading && !html ? (
        <div className="muted small wrap">
          {item.description
            ? 'No TOOL.md for this tool yet — the description above is all it documents.'
            : 'No documentation and no description yet.'}
          {item.tool ? ' Write one in the Markdown tab.' : ''}
        </div>
      ) : null}
    </div>
  )
}

// ---------------------------------------------------------------------------
// operate_agentdesk action catalogue (§20)
// ---------------------------------------------------------------------------

function OperateCatalogue() {
  const [actions, setActions] = useState<OperateAction[] | null>(null)
  const [unavailable, setUnavailable] = useState(false)

  useEffect(() => {
    let live = true
    void quiet(api.operateHelp()).then((help) => {
      if (!live) return
      const rows = normalizeOperateActions(help)
      if (!rows.length) setUnavailable(true)
      setActions(rows)
    })
    return () => {
      live = false
    }
  }, [])

  if (actions === null) return <div className="muted small">Loading the action catalogue…</div>
  if (unavailable) {
    return (
      <div className="muted small">
        This backend does not publish the action catalogue yet — the tool description an agent sees
        lists every action.
      </div>
    )
  }

  return (
    <div className="f1-tool-ops">
      {byArea(actions).map(({ area, rows }) => (
        <div className="f1-tool-op-area" key={area}>
          <div className="muted small strong">{area}</div>
          {rows.map((a) => {
            const params = operateParamsText(a.params)
            return (
              <div className="f1-tool-op" key={`${area}:${a.action}`}>
                <code className="mono f1-tool-op-name">{a.action}</code>
                {a.destructive ? (
                  <span className="chip chip-warn" title="Goes through the approval gate">
                    approval
                  </span>
                ) : null}
                {params ? <code className="muted small mono wrap">{params}</code> : null}
                {a.description ? <span className="muted small wrap">{a.description}</span> : null}
              </div>
            )
          })}
        </div>
      ))}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Raw TOOL.md editor (§22 — PUT /api/tools/custom/{slug}/markdown)
// ---------------------------------------------------------------------------

function MarkdownPanel({ tool, onSaved }: { tool: CustomTool; onSaved: (msg: string) => void }) {
  const [text, setText] = useState<string | null>(null)
  const [loaded, setLoaded] = useState('')
  const [unavailable, setUnavailable] = useState(false)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  useEffect(() => {
    let live = true
    setErr(null)
    void (async () => {
      try {
        const res = await optional(api.toolMarkdown(tool.slug))
        if (!live) return
        if (res === null) {
          setUnavailable(true)
          return
        }
        setText(res)
        setLoaded(res)
      } catch (e) {
        if (live) setErr(errMsg(e))
      }
    })()
    return () => {
      live = false
    }
  }, [tool.slug])

  const save = async () => {
    if (text === null) return
    setBusy(true)
    setErr(null)
    try {
      const res = await optional(api.saveToolMarkdown(tool.slug, text))
      if (res === null) {
        setUnavailable(true)
        return
      }
      setLoaded(text)
      onSaved('Saved TOOL.md.')
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  if (unavailable) {
    return (
      <div className="muted small wrap">
        This backend does not serve <code className="mono">TOOL.md</code> yet — edit the tool with the
        form instead.
      </div>
    )
  }

  return (
    <div className="f1-tool-md">
      <div className="tab-head">
        <span className="lbl">
          <code className="mono">TOOL.md</code>
        </span>
        <span className="spacer" />
        {tool.markdown_path ? (
          <code className="muted small mono ellipsis" title={tool.markdown_path}>
            {tool.markdown_path}
          </code>
        ) : null}
      </div>
      <div className="hint">
        YAML front-matter plus the body. Saving re-parses the file and reloads the tool, so a bad
        front-matter is refused here rather than at call time.
      </div>
      {text === null ? (
        <div className="muted small">Loading the file…</div>
      ) : (
        <textarea
          className="input mono f1-tool-mdbox"
          rows={18}
          value={text}
          spellCheck={false}
          onChange={(e) => setText(e.target.value)}
          aria-label="TOOL.md"
        />
      )}
      {err ? <div className="error small wrap">{err}</div> : null}
      <div className="row-right">
        <button
          className="btn btn-xs"
          disabled={text === null || text === loaded}
          onClick={() => setText(loaded)}
        >
          Revert
        </button>
        <button
          className="btn btn-xs btn-primary"
          disabled={busy || text === null || text === loaded}
          onClick={() => void save()}
        >
          {busy ? 'Saving…' : 'Save TOOL.md'}
        </button>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Icon (§22 — emoji in the front-matter, or an uploaded image)
// ---------------------------------------------------------------------------

function IconPanel({ tool, onSaved }: { tool: CustomTool; onSaved: (msg: string) => void }) {
  const current = resolveToolIcon({ icon: tool.icon, group: 'custom', slug: tool.slug })
  const [emoji, setEmoji] = useState(current.url ? '' : (current.emoji ?? ''))
  const [file, setFile] = useState<File | null>(null)
  const [bust, setBust] = useState(0)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const fileRef = useRef<HTMLInputElement | null>(null)

  // Same URL after an upload: a counter forces the preview to refetch.
  const preview = useMemo(() => {
    if (!current.url) return current
    const sep = current.url.includes('?') ? '&' : '?'
    return { emoji: null, url: bust ? `${current.url}${sep}v=${bust}` : current.url }
  }, [current, bust])

  const saveEmoji = async () => {
    setBusy(true)
    setErr(null)
    try {
      await api.updateCustomTool(tool.slug, { icon: emoji.trim() })
      onSaved(emoji.trim() ? 'Icon set.' : 'Icon cleared.')
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const upload = async () => {
    if (!file) return
    setBusy(true)
    setErr(null)
    try {
      const res = await optional(api.uploadToolIcon(tool.slug, file))
      if (res === null) {
        setErr('Icon uploads need a newer backend.')
        return
      }
      setFile(null)
      if (fileRef.current) fileRef.current.value = ''
      setBust((n) => n + 1)
      onSaved('Icon uploaded.')
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="f1-tool-icon-panel">
      <div className="f1-tool-icon-preview">
        <ToolIconView icon={preview} alt={`${tool.name} icon`} className="f1-tile-icon-lg" />
        <span className="muted small">
          {current.url ? 'Uploaded image' : current.emoji ? 'Emoji' : 'Group default'}
        </span>
      </div>

      <Field label="Emoji" hint="One emoji, straight into the TOOL.md front-matter. Empty clears it.">
        <div className="f1-tool-icon-row">
          <input
            className="input f1-tool-emoji"
            placeholder="🌤"
            value={emoji}
            maxLength={8}
            onChange={(e) => setEmoji(e.target.value)}
            aria-label="Icon emoji"
          />
          <button className="btn btn-xs" disabled={busy} onClick={() => void saveEmoji()}>
            Save emoji
          </button>
        </div>
      </Field>

      <Field label="Image" hint="png, svg, jpg or webp, up to 1 MB — saved next to the TOOL.md.">
        <div className="f1-tool-icon-row">
          <input
            ref={fileRef}
            className="input"
            type="file"
            accept="image/png,image/svg+xml,image/jpeg,image/webp"
            onChange={(e) => setFile(e.target.files?.[0] ?? null)}
            aria-label="Icon image"
          />
          <button className="btn btn-xs" disabled={busy || !file} onClick={() => void upload()}>
            Upload
          </button>
        </div>
      </Field>

      {err ? <div className="error small wrap">{err}</div> : null}
    </div>
  )
}

// ---------------------------------------------------------------------------
// The drawer
// ---------------------------------------------------------------------------

export function ToolDetail({
  item,
  off,
  globallyOff,
  busy,
  onClose,
  onToggle,
  onDelete,
  onSaved,
  onOpenTab,
}: {
  item: ToolTileItem
  /** Dimmed on the tile: globally off, or a disabled custom tool. */
  off: boolean
  /** In `settings.disabled_tools` — off by name, for every agent. */
  globallyOff: boolean
  busy: boolean
  onClose: () => void
  onToggle: (on: boolean) => void
  onDelete: () => void
  onSaved: (msg: string) => void
  onOpenTab?: (tab: 'mcp') => void
}) {
  const tool = item.tool
  const entry = item.entry
  const [tab, setTab] = useState<DetailTab>('about')
  const [confirming, setConfirming] = useState(false)
  const ref = useRef<HTMLDivElement | null>(null)

  // Escape closes the drawer, not the whole Settings modal (capture + stop).
  const close = useCallback(() => {
    setConfirming(false)
    onClose()
  }, [onClose])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      e.stopPropagation()
      close()
    }
    document.addEventListener('keydown', onKey, true)
    return () => document.removeEventListener('keydown', onKey, true)
  }, [close])

  useEffect(() => {
    // Optional call: not every embedder implements scrollIntoView, and a missing
    // scroll must not take the tab down with it.
    ref.current?.scrollIntoView?.({ block: 'nearest' })
  }, [])

  const kinds = tool ? toolKinds(tool) : entry ? entryKinds(entry) : []
  const risky = tool ? tool.requires_approval === true : entry?.safe === false
  const source = item.section === 'mcp' ? 'mcp' : (entry?.source ?? (tool ? 'custom' : 'builtin'))
  const params = tool ? rowsFromSchema(tool.parameters) : []
  const isOperate = item.name === OPERATE

  const tabs: { id: DetailTab; label: string }[] = [
    { id: 'about', label: 'About' },
    ...(isOperate ? [{ id: 'actions' as DetailTab, label: 'Actions' }] : []),
    ...(tool
      ? [
          { id: 'edit' as DetailTab, label: 'Edit' },
          { id: 'markdown' as DetailTab, label: 'Markdown' },
          { id: 'icon' as DetailTab, label: 'Icon' },
          { id: 'test' as DetailTab, label: 'Test' },
        ]
      : []),
  ]

  return (
    <div className="f1-tool-drawer" ref={ref} role="region" aria-label={`${item.title} details`}>
      <div className="f1-tool-drawer-head">
        <ToolIconView icon={item.icon} alt={item.title} className="f1-tile-icon-lg" />
        <div className="f1-tool-drawer-id">
          <div className="f1-tool-drawer-title">
            <span className="strong">{item.title}</span>
            <code className="muted small mono">{item.name}</code>
          </div>
          <div className="chip-row">
            {tool ? <span className="chip">{tool.kind}</span> : null}
            <span className="chip chip-tag">{groupLabel(item.group)}</span>
            {kinds.length === 0 ? (
              <span className="chip" title="Offered to every agent kind">
                all kinds
              </span>
            ) : (
              kinds.map((k) => (
                <span className={`chip f1-chip-kind f1-chip-kind-${k}`} key={k} title={k}>
                  {kindLabel(k)}
                </span>
              ))
            )}
            <StatusPill
              kind={risky ? 'warn' : 'ok'}
              title={
                risky
                  ? 'Goes through the approval gate before it runs'
                  : 'Never needs approval'
              }
            >
              {risky ? 'needs approval' : 'safe'}
            </StatusPill>
            {tool ? (
              <StatusPill
                kind={tool.scope === 'all' ? 'ok' : 'off'}
                title={tool.scope === 'all' ? 'Every agent gets it' : 'Only agents it is attached to'}
              >
                {tool.scope === 'all' ? 'all agents' : 'assigned'}
              </StatusPill>
            ) : null}
            <span className="chip" title={item.serverId ?? undefined}>
              {source === 'builtin' ? 'built-in' : source === 'plugin' ? 'plug-in' : source}
            </span>
            {tool && isStarter(tool) ? (
              <span className="chip chip-tag" title="Seeded example">
                example
              </span>
            ) : null}
            {item.serverId ? <code className="muted small mono">{item.serverId}</code> : null}
          </div>
        </div>
        <span className="spacer" />
        <label className="toggle" title={off ? 'Switched off' : 'Available to agents'}>
          <input
            type="checkbox"
            checked={!off}
            disabled={busy}
            onChange={(e) => onToggle(e.target.checked)}
          />
          {off ? 'Off' : 'On'}
        </label>
        <button className="btn btn-xs" onClick={close} aria-label="Close details">
          Close
        </button>
      </div>

      {tool && isStarter(tool) && off ? (
        <div className="muted small wrap">
          Starter example, shipped disabled so nothing calls out unexpectedly — enable it (or copy it
          into a tool of your own) once you have read what it does.
        </div>
      ) : null}

      {tool && globallyOff ? (
        <div className="muted small wrap">
          Also switched off by name in <code className="mono">disabled_tools</code>, so no agent gets it
          even when it is enabled here.
        </div>
      ) : null}

      {item.section === 'mcp' ? (
        <div className="muted small wrap">
          This tool comes from an MCP server
          {item.serverId ? (
            <>
              {' ('}
              <code className="mono">{item.serverId}</code>
              {')'}
            </>
          ) : null}
          .{' '}
          {onOpenTab ? (
            <button className="link-btn" onClick={() => onOpenTab('mcp')}>
              Manage in the MCP tab
            </button>
          ) : (
            'Manage it in the MCP tab.'
          )}
        </div>
      ) : null}

      {tool ? (
        <div className="chip-row f1-tool-drawer-meta">
          {params.length ? (
            <span className="muted small" title={params.map((p) => p.name).join(', ')}>
              {params.length} parameter{params.length === 1 ? '' : 's'}
            </span>
          ) : (
            <span className="muted small">no parameters</span>
          )}
          <span className="muted small">
            {countOf(tool.use_count)} call{countOf(tool.use_count) === 1 ? '' : 's'}
            {tool.last_used_at ? ` · last ${ago(tool.last_used_at)}` : ''}
          </span>
          {tool.timeout_seconds ? (
            <span className="muted small">{tool.timeout_seconds}s timeout</span>
          ) : null}
        </div>
      ) : null}

      {tabs.length > 1 ? (
        <div className="f1-tool-drawer-tabs" role="tablist">
          {tabs.map((t) => (
            <button
              key={t.id}
              role="tab"
              aria-selected={tab === t.id}
              className={`btn btn-xs${tab === t.id ? ' btn-active' : ''}`}
              onClick={() => setTab(t.id)}
            >
              {t.label}
            </button>
          ))}
        </div>
      ) : null}

      <div className="f1-tool-drawer-body">
        {tab === 'about' ? <AboutPanel item={item} /> : null}
        {tab === 'actions' ? <OperateCatalogue /> : null}
        {tab === 'edit' && tool ? (
          <ToolForm initial={tool} onCancel={() => setTab('about')} onDone={onSaved} />
        ) : null}
        {tab === 'markdown' && tool ? <MarkdownPanel tool={tool} onSaved={onSaved} /> : null}
        {tab === 'icon' && tool ? <IconPanel tool={tool} onSaved={onSaved} /> : null}
        {tab === 'test' && tool ? <TestPanel tool={tool} /> : null}
      </div>

      {item.section !== 'mcp' ? (
        <div className="row-right">
          {confirming ? (
            <>
              <span className="muted small">Delete “{item.title}”{tool ? ' and its folder' : ' from all agents'}?</span>
              <button className="btn btn-xs" onClick={() => setConfirming(false)}>
                Cancel
              </button>
              <button className="btn btn-xs btn-danger" disabled={busy} onClick={onDelete}>
                Confirm delete
              </button>
            </>
          ) : (
            <button className="btn btn-xs btn-danger" disabled={busy} onClick={() => setConfirming(true)}>
              Delete
            </button>
          )}
        </div>
      ) : null}
    </div>
  )
}
