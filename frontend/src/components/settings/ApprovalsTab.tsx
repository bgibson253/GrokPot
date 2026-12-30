import { useState } from 'react'
import { Field } from './fields'
import { asList } from './fields'
import type { ApprovalMode, ChannelInfo, Settings } from '../../types'

const MODES: { id: ApprovalMode; label: string; hint: string }[] = [
  { id: 'off', label: 'Off', hint: 'Agents run every tool without asking.' },
  {
    id: 'risky',
    label: 'Risky only',
    hint: 'File writes, shell commands, new custom tools, external messages, flagged keywords and MCP servers marked as requiring approval.',
  },
  { id: 'all', label: 'Everything', hint: 'Every tool call waits for you.' },
]

export function ApprovalsTab({
  settings,
  set,
  channels,
}: {
  settings: Settings
  set: (k: string, v: unknown) => void
  channels: ChannelInfo[] | null
}) {
  const mode = settings.approval_mode ?? 'risky'
  const keywords = asList(settings.approval_keywords)
  const [draft, setDraft] = useState('')

  return (
    <div className="tab-body">
      <h3 className="section-title">Approval mode</h3>
      <div className="modes">
        {MODES.map((m) => (
          <label key={m.id} className={`mode${mode === m.id ? ' mode-on' : ''}`}>
            <input
              type="radio"
              name="approval_mode"
              checked={mode === m.id}
              onChange={() => set('approval_mode', m.id)}
            />
            <span className="strong">{m.label}</span>
            <span className="muted small">{m.hint}</span>
          </label>
        ))}
      </div>

      <Field label="Timeout (seconds)" hint="After this, the tool returns “[approval timed out]”.">
        <input
          className="input mono"
          type="number"
          min={10}
          value={Number(settings.approval_timeout_seconds ?? 900)}
          onChange={(e) => set('approval_timeout_seconds', Number(e.target.value))}
        />
      </Field>

      <Field label="Notify via" hint="Where the “approve 12 / deny 12” prompt is sent.">
        <select
          className="select"
          value={String(settings.approval_notify_channel ?? 'chat')}
          onChange={(e) => set('approval_notify_channel', e.target.value)}
        >
          <option value="chat">In-app chat</option>
          {(channels ?? []).map((c) => (
            <option key={c.id} value={c.id}>
              {c.label || c.id}
            </option>
          ))}
        </select>
      </Field>

      <h3 className="section-title">Keywords that always need approval</h3>
      <div className="chips-edit">
        {keywords.length === 0 ? <span className="muted small">No keywords.</span> : null}
        {keywords.map((k) => (
          <span className="chip chip-kw" key={k}>
            <code className="mono">{k}</code>
            <button
              className="chip-x"
              aria-label={`Remove ${k}`}
              onClick={() => set('approval_keywords', keywords.filter((x) => x !== k))}
            >
              ×
            </button>
          </span>
        ))}
      </div>
      <div className="row-2">
        <input
          className="input mono"
          placeholder="e.g. rm -rf"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && draft.trim()) {
              e.preventDefault()
              if (!keywords.includes(draft.trim())) set('approval_keywords', [...keywords, draft.trim()])
              setDraft('')
            }
          }}
        />
        <button
          className="btn btn-xs"
          disabled={!draft.trim()}
          onClick={() => {
            if (!keywords.includes(draft.trim())) set('approval_keywords', [...keywords, draft.trim()])
            setDraft('')
          }}
        >
          Add
        </button>
      </div>
    </div>
  )
}
