import { useCallback, useEffect, useRef, useState } from 'react'
import { api, quiet } from '../../api'
import { Field, StatusPill, asRecord } from './fields'
import type { Agent, McpServerConfig, McpServerStatus, Settings } from '../../types'

function recordToText(r: Record<string, string>, sep = '='): string {
  return Object.entries(r)
    .map(([k, v]) => `${k}${sep}${v}`)
    .join('\n')
}

function textToRecord(text: string, sep = '='): Record<string, string> {
  const out: Record<string, string> = {}
  for (const line of text.split('\n')) {
    const t = line.trim()
    if (!t) continue
    const i = t.indexOf(sep)
    if (i <= 0) continue
    out[t.slice(0, i).trim()] = t.slice(i + 1).trim()
  }
  return out
}

const BLANK: McpServerConfig = {
  id: '',
  name: '',
  transport: 'stdio',
  command: '',
  args: [],
  env: {},
  url: '',
  headers: {},
  enabled: true,
  requires_approval: false,
  agents: 'all',
}

function ServerForm({
  value,
  agents,
  onSave,
  onCancel,
}: {
  value: McpServerConfig
  agents: Agent[]
  onSave: (c: McpServerConfig) => void
  onCancel: () => void
}) {
  const [draft, setDraft] = useState<McpServerConfig>(value)
  const [envText, setEnvText] = useState(recordToText(asRecord(value.env)))
  const [headText, setHeadText] = useState(recordToText(asRecord(value.headers), ': '))
  const [test, setTest] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const upd = (patch: Partial<McpServerConfig>) => setDraft((d) => ({ ...d, ...patch }))
  const scoped = Array.isArray(draft.agents)

  const build = (): McpServerConfig => ({
    ...draft,
    id:
      (draft.id || draft.name || 'server')
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, '-')
        .replace(/^-|-$/g, '') || 'server',
    env: textToRecord(envText),
    headers: textToRecord(headText, ':'),
  })

  const runTest = async () => {
    setBusy(true)
    setTest('testing…')
    const res = await quiet(api.testMcp(build()))
    if (!res) setTest('test endpoint unavailable on this backend')
    else if (res.ok === false) setTest(res.error || 'failed')
    else setTest(`ok — ${(res.tools ?? []).length} tool(s)`)
    setBusy(false)
  }

  return (
    <div className="inline-form">
      <div className="row-2">
        <input
          className="input"
          placeholder="Name"
          value={draft.name ?? ''}
          onChange={(e) => upd({ name: e.target.value })}
        />
        <select
          className="select"
          value={draft.transport}
          onChange={(e) => upd({ transport: e.target.value as McpServerConfig['transport'] })}
        >
          <option value="stdio">stdio</option>
          <option value="http">http</option>
        </select>
      </div>

      {draft.transport === 'stdio' ? (
        <>
          <Field label="Command">
            <input
              className="input mono"
              placeholder="npx"
              value={draft.command ?? ''}
              onChange={(e) => upd({ command: e.target.value })}
            />
          </Field>
          <Field label="Arguments" hint="One per line.">
            <textarea
              className="input mono"
              rows={2}
              value={(draft.args ?? []).join('\n')}
              onChange={(e) =>
                upd({ args: e.target.value.split('\n').map((x) => x.trim()).filter(Boolean) })
              }
            />
          </Field>
          <Field label="Environment" hint="KEY=value per line.">
            <textarea
              className="input mono"
              rows={2}
              value={envText}
              onChange={(e) => setEnvText(e.target.value)}
            />
          </Field>
        </>
      ) : (
        <>
          <Field label="URL">
            <input
              className="input mono"
              placeholder="https://example.com/mcp"
              value={draft.url ?? ''}
              onChange={(e) => upd({ url: e.target.value })}
            />
          </Field>
          <Field label="Headers" hint="Header: value per line.">
            <textarea
              className="input mono"
              rows={2}
              value={headText}
              onChange={(e) => setHeadText(e.target.value)}
            />
          </Field>
        </>
      )}

      <label className="toggle">
        <input
          type="checkbox"
          checked={draft.enabled !== false}
          onChange={(e) => upd({ enabled: e.target.checked })}
        />
        Enabled
      </label>
      <label className="toggle">
        <input
          type="checkbox"
          checked={Boolean(draft.requires_approval)}
          onChange={(e) => upd({ requires_approval: e.target.checked })}
        />
        Every tool from this server needs approval
      </label>

      <Field label="Agent scope">
        <select
          className="select"
          value={scoped ? 'some' : 'all'}
          onChange={(e) => upd({ agents: e.target.value === 'all' ? 'all' : [] })}
        >
          <option value="all">All agents</option>
          <option value="some">Selected agents…</option>
        </select>
      </Field>
      {scoped ? (
        <div className="chips-edit">
          {agents.length === 0 ? <span className="muted small">No agents yet.</span> : null}
          {agents.map((a) => {
            const list = draft.agents as number[]
            const on = list.includes(a.id)
            return (
              <label key={a.id} className={`chip chip-pick${on ? ' chip-pick-on' : ''}`}>
                <input
                  type="checkbox"
                  checked={on}
                  onChange={(e) =>
                    upd({
                      agents: e.target.checked ? [...list, a.id] : list.filter((x) => x !== a.id),
                    })
                  }
                />
                {a.name}
              </label>
            )
          })}
        </div>
      ) : null}

      <div className="row-right">
        {test ? <span className="muted small">{test}</span> : null}
        <button className="btn btn-xs" disabled={busy} onClick={() => void runTest()}>
          Test
        </button>
        <button className="btn btn-xs" onClick={onCancel}>
          Cancel
        </button>
        <button
          className="btn btn-xs btn-primary"
          disabled={
            busy ||
            !(draft.name ?? '').trim() ||
            (draft.transport === 'stdio' ? !(draft.command ?? '').trim() : !(draft.url ?? '').trim())
          }
          onClick={() => onSave(build())}
        >
          Save server
        </button>
      </div>
    </div>
  )
}

export function McpTab({
  settings,
  set,
  agents,
}: {
  settings: Settings
  set: (k: string, v: unknown) => void
  agents: Agent[]
}) {
  const servers = Array.isArray(settings.mcp_servers) ? settings.mcp_servers : []
  const [statuses, setStatuses] = useState<McpServerStatus[] | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [editing, setEditing] = useState<string | null>(null)
  const [adding, setAdding] = useState(false)
  const [busy, setBusy] = useState(false)

  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  const load = useCallback(async () => {
    const res = await quiet(api.mcp())
    if (!alive.current) return
    if (res) {
      setStatuses(Array.isArray(res) ? res : [])
      setUnavailable(false)
    } else setUnavailable(true)
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const statusOf = (id: string) => statuses?.find((s) => s.id === id)

  const upsert = (cfg: McpServerConfig) => {
    const idx = servers.findIndex((s) => s.id === cfg.id)
    const next = idx === -1 ? [...servers, cfg] : servers.map((s) => (s.id === cfg.id ? cfg : s))
    set('mcp_servers', next)
    setEditing(null)
    setAdding(false)
  }

  const restart = async (id: string) => {
    setBusy(true)
    await quiet(api.restartMcp(id))
    await load()
    setBusy(false)
  }

  return (
    <div className="tab-body">
      <div className="tab-head">
        <h3 className="section-title">MCP tool servers</h3>
        <span className="spacer" />
        <button className="btn btn-xs" onClick={() => void load()}>
          Reload
        </button>
        <button className="btn btn-xs" onClick={() => setAdding((v) => !v)}>
          + Add server
        </button>
      </div>
      <div className="hint">
        Tools appear to agents as <code className="mono">mcp__&lt;server&gt;__&lt;tool&gt;</code>. Save
        settings to apply changes.
      </div>
      {unavailable ? (
        <div className="muted small">
          Live MCP status is unavailable on this backend — the server list is still editable.
        </div>
      ) : null}

      {adding ? (
        <ServerForm value={BLANK} agents={agents} onSave={upsert} onCancel={() => setAdding(false)} />
      ) : null}

      {servers.length === 0 && !adding ? (
        <div className="empty small">No MCP servers configured.</div>
      ) : null}

      <div className="prov-grid">
        {servers.map((s) => {
          const st = statusOf(s.id)
          const running = (st?.status ?? '').toLowerCase() === 'running'
          // `mcp_status` events carry a count instead of the tool list.
          const toolCount = st?.tools?.length ?? st?.tools_count ?? 0
          return (
            <div className="prov-card" key={s.id}>
              <div className="prov-head prov-head-static">
                <span className="strong">{s.name || s.id}</span>
                <StatusPill
                  kind={st?.last_error ? 'err' : running ? 'ok' : s.enabled === false ? 'off' : 'warn'}
                  title={st?.last_error ?? undefined}
                >
                  {st?.status ?? (s.enabled === false ? 'disabled' : 'unknown')}
                </StatusPill>
                <span className="muted small">
                  {toolCount} tool{toolCount === 1 ? '' : 's'}
                </span>
                {s.requires_approval ? <span className="chip chip-warn">approval</span> : null}
                <span className="spacer" />
                <span className="muted small mono">{s.transport}</span>
              </div>
              <div className="prov-body">
                <code className="mono ellipsis small">
                  {s.transport === 'stdio' ? `${s.command ?? ''} ${(s.args ?? []).join(' ')}` : s.url}
                </code>
                {st?.last_error ? <div className="error small wrap">{st.last_error}</div> : null}
                {(st?.tools ?? []).length ? (
                  <div className="muted small wrap">
                    {(st?.tools ?? []).map((t) => t.name).join(', ')}
                  </div>
                ) : null}
                <div className="muted small">
                  Scope: {Array.isArray(s.agents) ? `${s.agents.length} agent(s)` : 'all agents'}
                </div>
                <div className="row-right">
                  <button
                    className="btn btn-xs btn-danger"
                    onClick={() => set('mcp_servers', servers.filter((x) => x.id !== s.id))}
                  >
                    Remove
                  </button>
                  <button
                    className="btn btn-xs"
                    disabled={busy || unavailable}
                    onClick={() => void restart(s.id)}
                  >
                    Restart
                  </button>
                  <button
                    className="btn btn-xs"
                    onClick={() => setEditing((cur) => (cur === s.id ? null : s.id))}
                  >
                    {editing === s.id ? 'Close' : 'Edit'}
                  </button>
                </div>
                {editing === s.id ? (
                  <ServerForm
                    value={s}
                    agents={agents}
                    onSave={upsert}
                    onCancel={() => setEditing(null)}
                  />
                ) : null}
              </div>
            </div>
          )
        })}
      </div>
    </div>
  )
}
