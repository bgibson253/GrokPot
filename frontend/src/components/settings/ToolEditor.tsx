// The custom-tool editor and test panel (SPEC-v3 §19/§21), lifted out of
// ToolsTab so the tile grid and the detail drawer stay readable. v3.2 (§22) adds
// the title and emoji-icon inputs at the top of the form.

import { useMemo, useRef, useState } from 'react'
import { api, errMsg, optional, quiet } from '../../api'
import { Field, StatusPill } from './fields'
import { asText } from '../../format'
import {
  bodyToText,
  commandToText,
  exampleArgs,
  exampleFromResponse,
  kvFromRecord,
  kvToRecord,
  parseArgs,
  parseBody,
  resolveToolIcon,
  rowsFromSchema,
  schemaFromRows,
  toolKinds,
  type KvRow,
  type ParamRow,
} from '../../tools'
import {
  HTTP_METHODS,
  SCRIPT_ARGS_MODES,
  TOOL_KINDS,
  TOOL_PARAM_TYPES,
  type CustomTool,
  type CustomToolConfig,
  type CustomToolCreate,
  type CustomToolKind,
  type HttpMethod,
  type ScriptArgsMode,
  type ToolKind,
  type ToolParamType,
  type ToolScope,
  type ToolTestResult,
} from '../../types'

// ---------------------------------------------------------------------------
// Key/value rows — headers, query and env all edit the same way
// ---------------------------------------------------------------------------

function KvEditor({
  rows,
  onChange,
  keyPlaceholder,
  valuePlaceholder,
  addLabel,
}: {
  rows: KvRow[]
  onChange: (rows: KvRow[]) => void
  keyPlaceholder: string
  valuePlaceholder: string
  addLabel: string
}) {
  const upd = (i: number, patch: Partial<KvRow>) =>
    onChange(rows.map((r, j) => (i === j ? { ...r, ...patch } : r)))
  return (
    <div className="f1-tool-kv">
      {rows.map((row, i) => (
        <div className="f1-tool-kv-row" key={i}>
          <input
            className="input mono f1-tool-in"
            placeholder={keyPlaceholder}
            value={row.key}
            onChange={(e) => upd(i, { key: e.target.value })}
            aria-label={keyPlaceholder}
          />
          <input
            className="input mono f1-tool-in"
            placeholder={valuePlaceholder}
            value={row.value}
            onChange={(e) => upd(i, { value: e.target.value })}
            aria-label={valuePlaceholder}
          />
          <button
            className="btn btn-xs"
            onClick={() => onChange(rows.filter((_, j) => j !== i))}
            title="Remove this row"
            aria-label="Remove row"
          >
            ×
          </button>
        </div>
      ))}
      <div>
        <button className="btn btn-xs" onClick={() => onChange([...rows, { key: '', value: '' }])}>
          {addLabel}
        </button>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Draft ⇄ record
// ---------------------------------------------------------------------------

interface Draft {
  kind: CustomToolKind
  name: string
  /** v3.2 §22 — display name on the tile. */
  title: string
  /** v3.2 §22 — emoji only; images are uploaded in the Icon tab. */
  icon: string
  description: string
  params: ParamRow[]
  method: HttpMethod
  url: string
  headers: KvRow[]
  query: KvRow[]
  body: string
  response: 'json' | 'text'
  command: string
  argsMode: ScriptArgsMode
  cwd: string
  env: KvRow[]
  timeout: string
  maxChars: string
  scope: ToolScope
  kinds: ToolKind[]
  requiresApproval: boolean
  enabled: boolean
}

function draftFrom(tool: CustomTool | null): Draft {
  const cfg: CustomToolConfig = tool?.config ?? {}
  const method = HTTP_METHODS.find((m) => m === cfg.method) ?? 'GET'
  const argsMode = SCRIPT_ARGS_MODES.find((m) => m === cfg.args_mode) ?? 'json_stdin'
  // An uploaded image is not editable as text: leave the emoji field empty and
  // let the Icon tab own it (an empty field is never saved over an image).
  const icon = tool ? resolveToolIcon({ icon: tool.icon, slug: tool.slug }) : null
  return {
    kind: tool?.kind === 'script' ? 'script' : 'http',
    name: tool?.name ?? '',
    title: tool?.title ?? '',
    icon: icon && !icon.url && tool?.icon ? (icon.emoji ?? '') : '',
    description: tool?.description ?? '',
    params: rowsFromSchema(tool?.parameters),
    method,
    url: typeof cfg.url === 'string' ? cfg.url : '',
    headers: kvFromRecord(cfg.headers),
    query: kvFromRecord(cfg.query),
    body: bodyToText(cfg.body),
    response: cfg.response === 'text' ? 'text' : 'json',
    command: commandToText(cfg.command),
    argsMode,
    cwd: typeof cfg.cwd === 'string' ? cfg.cwd : '',
    env: kvFromRecord(cfg.env),
    timeout: tool?.timeout_seconds == null ? '' : String(tool.timeout_seconds),
    maxChars: cfg.max_chars == null ? '' : String(cfg.max_chars),
    scope: tool?.scope === 'all' ? 'all' : 'assigned',
    kinds: toolKinds(tool ?? {}),
    requiresApproval: tool?.requires_approval === true,
    enabled: tool ? tool.enabled !== false : true,
  }
}

function buildPayload(d: Draft, base: Draft): CustomToolCreate {
  const config: CustomToolConfig = {}
  if (d.kind === 'http') {
    config.method = d.method
    config.url = d.url.trim()
    const headers = kvToRecord(d.headers)
    if (Object.keys(headers).length) config.headers = headers
    const query = kvToRecord(d.query)
    if (Object.keys(query).length) config.query = query
    const body = parseBody(d.body)
    if (body != null) config.body = body
    config.response = d.response
  } else {
    config.command = d.command.trim()
    if (d.cwd.trim()) config.cwd = d.cwd.trim()
    config.args_mode = d.argsMode
    const env = kvToRecord(d.env)
    if (Object.keys(env).length) config.env = env
  }
  const maxChars = Number(d.maxChars)
  if (d.maxChars.trim() && Number.isFinite(maxChars) && maxChars > 0) config.max_chars = maxChars

  const payload: CustomToolCreate = {
    name: d.name.trim(),
    description: d.description.trim(),
    kind: d.kind,
    parameters: schemaFromRows(d.params),
    config,
    scope: d.scope,
    kinds: d.kinds.length ? d.kinds : ['worker', 'administrator'],
    enabled: d.enabled,
    requires_approval: d.requiresApproval,
  }
  const timeout = Number(d.timeout)
  if (d.timeout.trim() && Number.isFinite(timeout) && timeout > 0) payload.timeout_seconds = timeout
  // §22 fields: sent when set, or when the user cleared one that had a value.
  // An empty emoji field on a tool with an uploaded image sends nothing, so the
  // image survives a save through this form.
  if (d.title.trim() || base.title) payload.title = d.title.trim()
  if (d.icon.trim() || base.icon) payload.icon = d.icon.trim()
  return payload
}

// ---------------------------------------------------------------------------
// Parameters
// ---------------------------------------------------------------------------

function ParamsTable({ rows, onChange }: { rows: ParamRow[]; onChange: (rows: ParamRow[]) => void }) {
  const [preview, setPreview] = useState(false)
  const upd = (i: number, patch: Partial<ParamRow>) =>
    onChange(rows.map((r, j) => (i === j ? { ...r, ...patch } : r)))

  return (
    <>
      <div className="tab-head">
        <span className="lbl">Parameters</span>
        <span className="spacer" />
        <button className="link-btn" onClick={() => setPreview((v) => !v)}>
          {preview ? 'Hide JSON schema' : 'JSON schema'}
        </button>
        <button
          className="btn btn-xs"
          onClick={() => onChange([...rows, { name: '', type: 'string', required: false, description: '' }])}
        >
          + Parameter
        </button>
      </div>
      {rows.length === 0 ? (
        <div className="muted small">
          No parameters — the model calls this tool with an empty argument object.
        </div>
      ) : (
        <div className="table-wrap">
          <table className="table f1-tool-params">
            <thead>
              <tr>
                <th>Name</th>
                <th>Type</th>
                <th>Req.</th>
                <th>Description</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {rows.map((row, i) => (
                <tr key={i}>
                  <td>
                    <input
                      className="input mono f1-tool-in"
                      placeholder="city"
                      value={row.name}
                      onChange={(e) => upd(i, { name: e.target.value })}
                      aria-label="Parameter name"
                    />
                  </td>
                  <td>
                    <select
                      className="select f1-tool-in"
                      value={row.type}
                      onChange={(e) => upd(i, { type: e.target.value as ToolParamType })}
                      aria-label="Parameter type"
                    >
                      {TOOL_PARAM_TYPES.map((t) => (
                        <option key={t} value={t}>
                          {t}
                        </option>
                      ))}
                    </select>
                  </td>
                  <td>
                    <input
                      type="checkbox"
                      checked={row.required}
                      onChange={(e) => upd(i, { required: e.target.checked })}
                      aria-label="Required"
                    />
                  </td>
                  <td>
                    <input
                      className="input f1-tool-in"
                      placeholder="What this value means"
                      value={row.description}
                      onChange={(e) => upd(i, { description: e.target.value })}
                      aria-label="Parameter description"
                    />
                  </td>
                  <td>
                    <button
                      className="btn btn-xs"
                      onClick={() => onChange(rows.filter((_, j) => j !== i))}
                      aria-label="Remove parameter"
                    >
                      ×
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {preview ? (
        <pre className="f1-tool-schema">{JSON.stringify(schemaFromRows(rows), null, 2)}</pre>
      ) : null}
    </>
  )
}

// ---------------------------------------------------------------------------
// The form
// ---------------------------------------------------------------------------

export function ToolForm({
  initial,
  onCancel,
  onDone,
}: {
  /** null → create. */
  initial: CustomTool | null
  onCancel: () => void
  onDone: (msg: string) => void
}) {
  const [d, setD] = useState<Draft>(() => draftFrom(initial))
  // What the record looked like when the form opened — decides whether a now
  // empty title/icon field means "clear it" or "leave it alone".
  const base = useRef<Draft>(draftFrom(initial))
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const upd = (patch: Partial<Draft>) => setD((cur) => ({ ...cur, ...patch }))

  const valid =
    d.name.trim().length > 0 &&
    (d.kind === 'http' ? d.url.trim().length > 0 : d.command.trim().length > 0)

  const save = async () => {
    setBusy(true)
    setErr(null)
    try {
      const payload = buildPayload(d, base.current)
      if (initial) {
        await api.updateCustomTool(initial.slug, payload)
        onDone(`Saved “${payload.title?.trim() || payload.name}”.`)
      } else {
        await api.createCustomTool(payload)
        onDone(`Created “${payload.title?.trim() || payload.name}”.`)
      }
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="inline-form">
      <div className="f1-tool-idrow">
        <input
          className="input"
          placeholder="Name — e.g. Weather"
          value={d.name}
          onChange={(e) => upd({ name: e.target.value })}
          aria-label="Tool name"
        />
        <input
          className="input"
          placeholder="Title (tile label)"
          value={d.title}
          onChange={(e) => upd({ title: e.target.value })}
          aria-label="Tile title"
          title="Shown on the tile; defaults to the name."
        />
        <input
          className="input f1-tool-emoji"
          placeholder="🌤"
          value={d.icon}
          maxLength={8}
          onChange={(e) => upd({ icon: e.target.value })}
          aria-label="Icon emoji"
          title="One emoji for the tile. Upload an image in the Icon tab instead."
        />
        <select
          className="select"
          value={d.kind}
          onChange={(e) => upd({ kind: e.target.value === 'script' ? 'script' : 'http' })}
          aria-label="Tool kind"
        >
          <option value="http">HTTP request</option>
          <option value="script">Script</option>
        </select>
      </div>

      <Field label="Description" hint="One line — this is what the model reads when deciding to call it.">
        <input
          className="input"
          placeholder="What this tool does"
          value={d.description}
          onChange={(e) => upd({ description: e.target.value })}
        />
      </Field>

      <ParamsTable rows={d.params} onChange={(params) => upd({ params })} />

      {d.kind === 'http' ? (
        <>
          <Field label="Request" hint="Use {param} anywhere — values are substituted from the call arguments.">
            <div className="f1-tool-url">
              <select
                className="select f1-tool-method"
                value={d.method}
                onChange={(e) => upd({ method: e.target.value as HttpMethod })}
                aria-label="HTTP method"
              >
                {HTTP_METHODS.map((m) => (
                  <option key={m} value={m}>
                    {m}
                  </option>
                ))}
              </select>
              <input
                className="input mono"
                placeholder="https://api.example.com/items/{id}"
                value={d.url}
                onChange={(e) => upd({ url: e.target.value })}
                aria-label="URL"
              />
            </div>
          </Field>

          <Field
            label="Headers"
            hint={
              <>
                <code className="mono">$ENV:MY_TOKEN</code> reads the backend&rsquo;s environment and{' '}
                <code className="mono">$SETTING:openai_api_key</code> a stored key, so secrets never sit
                in the tool config.
              </>
            }
          >
            <KvEditor
              rows={d.headers}
              onChange={(headers) => upd({ headers })}
              keyPlaceholder="Authorization"
              valuePlaceholder="Bearer $ENV:MY_TOKEN"
              addLabel="+ Header"
            />
          </Field>

          <Field label="Query" hint="Appended to the URL, URL-encoded.">
            <KvEditor
              rows={d.query}
              onChange={(query) => upd({ query })}
              keyPlaceholder="q"
              valuePlaceholder="{query}"
              addLabel="+ Query parameter"
            />
          </Field>

          <Field label="Body" hint="JSON is sent as JSON (placeholders stay quoted); anything else is sent raw.">
            <textarea
              className="input mono f1-tool-body"
              rows={4}
              placeholder={'{\n  "text": "{text}"\n}'}
              value={d.body}
              onChange={(e) => upd({ body: e.target.value })}
            />
          </Field>

          <Field label="Response">
            <select
              className="select"
              value={d.response}
              onChange={(e) => upd({ response: e.target.value === 'text' ? 'text' : 'json' })}
            >
              <option value="json">json</option>
              <option value="text">text</option>
            </select>
          </Field>
        </>
      ) : (
        <>
          <Field label="Command" hint="Runs with the same timeout and kill semantics as run_shell.">
            <input
              className="input mono"
              placeholder="python3 tool.py"
              value={d.command}
              onChange={(e) => upd({ command: e.target.value })}
            />
          </Field>

          <Field
            label="Arguments"
            hint="json_stdin pipes one JSON object · argv appends --name value · env sets ARG_NAME."
          >
            <select
              className="select"
              value={d.argsMode}
              onChange={(e) => upd({ argsMode: e.target.value as ScriptArgsMode })}
            >
              {SCRIPT_ARGS_MODES.map((m) => (
                <option key={m} value={m}>
                  {m}
                </option>
              ))}
            </select>
          </Field>

          <Field label="Working directory" hint="Empty → the tool's own folder under the tools directory.">
            <input
              className="input mono"
              placeholder="(tool folder)"
              value={d.cwd}
              onChange={(e) => upd({ cwd: e.target.value })}
            />
          </Field>

          <Field label="Environment">
            <KvEditor
              rows={d.env}
              onChange={(env) => upd({ env })}
              keyPlaceholder="NAME"
              valuePlaceholder="value"
              addLabel="+ Variable"
            />
          </Field>
        </>
      )}

      <div className="row-2">
        <Field label="Scope">
          <select
            className="select"
            value={d.scope}
            onChange={(e) => upd({ scope: e.target.value === 'all' ? 'all' : 'assigned' })}
          >
            <option value="assigned">Assigned agents only</option>
            <option value="all">All agents</option>
          </select>
        </Field>
        <Field label="Timeout" hint="Seconds; empty → 60.">
          <input
            className="input mono"
            type="number"
            min={1}
            placeholder="60"
            value={d.timeout}
            onChange={(e) => upd({ timeout: e.target.value })}
          />
        </Field>
      </div>

      <Field label="Available to" hint="Which agent kinds may call it.">
        <div className="chips-edit">
          {TOOL_KINDS.map((k) => {
            const on = d.kinds.includes(k)
            return (
              <label className={`chip chip-pick${on ? ' chip-pick-on' : ''}`} key={k}>
                <input
                  type="checkbox"
                  checked={on}
                  onChange={(e) =>
                    upd({ kinds: e.target.checked ? [...d.kinds, k] : d.kinds.filter((x) => x !== k) })
                  }
                />
                {k}
              </label>
            )
          })}
        </div>
      </Field>

      <Field label="Output cap" hint="Characters kept from the result; empty → the backend default.">
        <input
          className="input mono"
          type="number"
          min={1}
          placeholder="12000"
          value={d.maxChars}
          onChange={(e) => upd({ maxChars: e.target.value })}
        />
      </Field>

      <label className="toggle">
        <input
          type="checkbox"
          checked={d.enabled}
          onChange={(e) => upd({ enabled: e.target.checked })}
        />
        Enabled
      </label>
      <label className="toggle">
        <input
          type="checkbox"
          checked={d.requiresApproval}
          onChange={(e) => upd({ requiresApproval: e.target.checked })}
        />
        Every call needs your approval
      </label>

      {initial ? (
        <div className="muted small">
          Slug <code className="mono">{initial.slug}</code>
          {initial.markdown_path ?? initial.path ? (
            <>
              {' · '}
              <code className="mono wrap">{initial.markdown_path ?? initial.path}</code>
            </>
          ) : null}
        </div>
      ) : (
        <div className="muted small">
          The slug (and the tool folder with its <code className="mono">TOOL.md</code>) is derived from
          the name.
        </div>
      )}

      {err ? <div className="error small wrap">{err}</div> : null}

      <div className="row-right">
        <button className="btn btn-xs" onClick={onCancel}>
          Cancel
        </button>
        <button className="btn btn-xs btn-primary" disabled={busy || !valid} onClick={() => void save()}>
          {initial ? 'Save tool' : 'Create tool'}
        </button>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Test panel (SPEC-v3 §19 — runs directly, as the user, no approval)
// ---------------------------------------------------------------------------

export function TestPanel({ tool }: { tool: CustomTool }) {
  const rows = useMemo(() => rowsFromSchema(tool.parameters), [tool.parameters])
  const [mode, setMode] = useState<'form' | 'json'>(rows.length ? 'form' : 'json')
  const [values, setValues] = useState<Record<string, string>>({})
  const [flags, setFlags] = useState<Record<string, boolean>>({})
  const [json, setJson] = useState('{}')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [result, setResult] = useState<ToolTestResult | null>(null)

  const applyExample = (args: Record<string, unknown>) => {
    setJson(JSON.stringify(args, null, 2))
    const text: Record<string, string> = {}
    const bools: Record<string, boolean> = {}
    for (const row of rows) {
      const v = args[row.name]
      if (row.type === 'boolean') bools[row.name] = v === true
      else if (v != null) text[row.name] = typeof v === 'string' ? v : asText(v)
    }
    setValues(text)
    setFlags(bools)
  }

  const fillExample = async () => {
    setErr(null)
    const res = await quiet(api.toolExample(tool.slug))
    applyExample(exampleFromResponse(res) ?? exampleArgs(tool.parameters))
  }

  const collect = (): Record<string, unknown> | null => {
    if (mode === 'json') {
      const parsed = parseArgs(json)
      if ('error' in parsed) {
        setErr(parsed.error)
        return null
      }
      return parsed.args
    }
    const out: Record<string, unknown> = {}
    for (const row of rows) {
      if (row.type === 'boolean') {
        out[row.name] = flags[row.name] === true
        continue
      }
      const raw = (values[row.name] ?? '').trim()
      if (!raw) continue
      if (row.type === 'number' || row.type === 'integer') {
        const n = Number(raw)
        if (!Number.isFinite(n)) {
          setErr(`“${row.name}” must be a number.`)
          return null
        }
        out[row.name] = row.type === 'integer' ? Math.round(n) : n
      } else {
        out[row.name] = raw
      }
    }
    return out
  }

  const run = async () => {
    setErr(null)
    const args = collect()
    if (!args) return
    setBusy(true)
    setResult(null)
    try {
      const res = await optional(api.testCustomTool(tool.slug, args))
      if (res === null) setErr('Testing tools needs a newer backend.')
      else setResult(res)
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const failed = result != null && (result.ok === false || Boolean(result.error))

  return (
    <div className="f1-tool-test">
      <div className="tab-head">
        <span className="lbl">Test</span>
        <span className="spacer" />
        <button className="link-btn" onClick={() => void fillExample()}>
          Fill example
        </button>
        <button
          className="link-btn"
          onClick={() => setMode((m) => (m === 'form' ? 'json' : 'form'))}
          disabled={rows.length === 0}
          title={rows.length === 0 ? 'This tool has no parameters' : undefined}
        >
          {mode === 'form' ? 'Edit as JSON' : 'Use the form'}
        </button>
      </div>

      {mode === 'form' ? (
        rows.length === 0 ? (
          <div className="muted small">No parameters — run it as it is.</div>
        ) : (
          rows.map((row) => (
            <Field
              key={row.name}
              label={`${row.name}${row.required ? ' *' : ''}`}
              hint={row.description || undefined}
            >
              {row.type === 'boolean' ? (
                <label className="toggle">
                  <input
                    type="checkbox"
                    checked={flags[row.name] === true}
                    onChange={(e) => setFlags((cur) => ({ ...cur, [row.name]: e.target.checked }))}
                  />
                  {flags[row.name] === true ? 'true' : 'false'}
                </label>
              ) : (
                <input
                  className="input mono"
                  type={row.type === 'string' ? 'text' : 'number'}
                  value={values[row.name] ?? ''}
                  onChange={(e) => setValues((cur) => ({ ...cur, [row.name]: e.target.value }))}
                />
              )}
            </Field>
          ))
        )
      ) : (
        <textarea
          className="input mono f1-tool-body"
          rows={4}
          value={json}
          onChange={(e) => setJson(e.target.value)}
          aria-label="Arguments as JSON"
        />
      )}

      {err ? <div className="error small wrap">{err}</div> : null}

      <div className="row-right">
        <button className="btn btn-xs btn-primary" disabled={busy} onClick={() => void run()}>
          {busy ? 'Running…' : 'Run test'}
        </button>
      </div>

      {result ? (
        <>
          <div className="f1-status-line">
            <StatusPill kind={failed ? 'err' : 'ok'}>{failed ? 'failed' : 'ok'}</StatusPill>
            {result.elapsed_ms != null ? (
              <span className="muted small">{Math.round(result.elapsed_ms)} ms</span>
            ) : null}
          </div>
          <pre className="f1-tool-out">{result.error || result.output || '(no output)'}</pre>
        </>
      ) : null}
    </div>
  )
}
