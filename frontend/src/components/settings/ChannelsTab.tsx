import { useState } from 'react'
import { api, errMsg, quiet } from '../../api'
import { AutoField, StatusPill } from './fields'
import { BindingsEditor } from '../BindingsEditor'
import type { Agent, ChannelInfo, Settings } from '../../types'

const NOTES: Record<string, string> = {
  imessage:
    'macOS only. Terminal (or the GrokPot app) needs Full Disk Access to read ~/Library/Messages/chat.db, and Messages must be signed in.',
  telegram: 'Long polling — no public URL needed. Leave allowed user ids empty to pair the first user who messages the bot.',
  slack: 'Socket Mode — needs both a bot token (xoxb-) and an app token (xapp-).',
  whatsapp: 'Uses your Twilio credentials; point the WhatsApp sandbox webhook at /api/channels/twilio/whatsapp.',
  twilio_sms: 'Webhook-driven: point your Twilio number at /api/channels/twilio/sms (expose it with ngrok or cloudflared).',
  email: 'Polls UNSEEN mail from allowed senders and replies in-thread.',
  discord: 'Gateway connection. Leave channel ids empty to listen to DMs only.',
}

function statusPill(c: ChannelInfo) {
  const s = c.status ?? 'stopped'
  if (s === 'running') return <StatusPill kind="ok">running</StatusPill>
  if (s === 'starting') return <StatusPill kind="warn">starting</StatusPill>
  if (s === 'error')
    return (
      <StatusPill kind="err" title={c.last_error ?? undefined}>
        error
      </StatusPill>
    )
  return <StatusPill kind="off">stopped</StatusPill>
}

function ChannelCard({
  channel,
  settings,
  set,
  reload,
}: {
  channel: ChannelInfo
  settings: Settings
  set: (k: string, v: unknown) => void
  reload: () => void
}) {
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState<string | null>(null)

  const enabledMap: Record<string, boolean> = settings.channels_enabled ?? {}
  const enabled = enabledMap[channel.id] ?? channel.enabled ?? false
  const needs = channel.setup?.needs ?? []

  const act = async (kind: 'start' | 'stop' | 'test') => {
    setBusy(true)
    setMsg(kind === 'test' ? 'sending…' : `${kind}ing…`)
    try {
      const res =
        kind === 'start'
          ? await quiet(api.startChannel(channel.id))
          : kind === 'stop'
            ? await quiet(api.stopChannel(channel.id))
            : await quiet(api.testChannel(channel.id))
      if (res === null) setMsg('not available on this backend')
      else if (kind === 'test') {
        const r = res as { ok?: boolean; error?: string }
        setMsg(r.ok === false ? r.error || 'test failed' : 'test message sent')
      } else setMsg(null)
      reload()
    } catch (e) {
      setMsg(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="prov-card">
      <button className="prov-head" onClick={() => setOpen((v) => !v)} aria-expanded={open}>
        <span className="strong">{channel.label || channel.id}</span>
        {statusPill(channel)}
        {channel.configured === false ? (
          <StatusPill kind="off">not configured</StatusPill>
        ) : null}
        {enabled ? <span className="muted small">enabled</span> : null}
        <span className="spacer" />
        <span className="muted" aria-hidden="true">
          {open ? '▾' : '▸'}
        </span>
      </button>

      {open ? (
        <div className="prov-body">
          {channel.last_error ? <div className="error small wrap">{channel.last_error}</div> : null}
          {NOTES[channel.id] ? <div className="hint">{NOTES[channel.id]}</div> : null}

          <label className="toggle">
            <input
              type="checkbox"
              checked={enabled}
              onChange={(e) => set('channels_enabled', { ...enabledMap, [channel.id]: e.target.checked })}
            />
            Enable this channel
          </label>

          {needs.length === 0 ? (
            <div className="muted small">No settings needed.</div>
          ) : (
            needs.map((key) => (
              <AutoField
                key={key}
                keyName={key}
                value={settings[key]}
                onChange={(v) => set(key, v)}
              />
            ))
          )}

          {channel.setup?.steps?.length ? (
            <ol className="setup-steps">
              {channel.setup.steps.map((s, i) => (
                <li key={i}>{s}</li>
              ))}
            </ol>
          ) : null}

          {channel.bound_agents?.length ? (
            <div className="muted small">
              Bound agents:{' '}
              {channel.bound_agents
                .map((b) => `${b.name ?? `#${b.agent_id}`}${b.thread_key ? ` (${b.thread_key})` : ''}`)
                .join(', ')}
            </div>
          ) : (
            <div className="muted small">No bound agents — inbound messages go to the Concierge.</div>
          )}

          <div className="row-right">
            {channel.setup?.docs_url ? (
              <a
                className="btn btn-xs"
                href={channel.setup.docs_url}
                target="_blank"
                rel="noreferrer noopener"
              >
                Docs ↗
              </a>
            ) : null}
            <button className="btn btn-xs" disabled={busy} onClick={() => void act('test')}>
              Test
            </button>
            {channel.status === 'running' ? (
              <button className="btn btn-xs" disabled={busy} onClick={() => void act('stop')}>
                Stop
              </button>
            ) : (
              <button
                className="btn btn-xs btn-primary"
                disabled={busy}
                onClick={() => void act('start')}
              >
                Start
              </button>
            )}
          </div>
          {msg ? <div className="muted small">{msg}</div> : null}
        </div>
      ) : null}
    </div>
  )
}

export function ChannelsTab({
  agent,
  channels,
  channelsError,
  settings,
  set,
  reload,
}: {
  agent?: Agent
  channels: ChannelInfo[] | null
  channelsError: string | null
  settings: Settings
  set: (k: string, v: unknown) => void
  reload: () => void
}) {
  const options = ['chat', ...(channels ?? []).map((c) => c.id)]
  return (
    <div className="tab-body">
      <div className="tab-head">
        <h3 className="section-title">Channels</h3>
        <span className="spacer" />
        <button className="btn btn-xs" onClick={reload}>
          Reload
        </button>
      </div>

      {agent ? (
        <section aria-label={`Channel bindings for ${agent.name}`}>
          <h3 className="section-title">Attach channel to {agent.name}</h3>
          <BindingsEditor key={agent.id} agentId={agent.id} initial={agent.bindings ?? null}
            channels={channels} onChanged={reload} />
        </section>
      ) : null}

      {channelsError ? (
        <div className="empty small">
          Channels are not available on this backend yet ({channelsError}).
        </div>
      ) : channels === null ? (
        <div className="empty small">Loading channels…</div>
      ) : channels.length === 0 ? (
        <div className="empty small">No channels reported.</div>
      ) : (
        <div className="prov-grid">
          {channels.map((c) => (
            <ChannelCard key={c.id} channel={c} settings={settings} set={set} reload={reload} />
          ))}
        </div>
      )}

      <h3 className="section-title">Preferred channel</h3>
      <div className="hint">
        Where agents send proactive <code className="mono">message_user</code> notes when they do not
        name a channel.
      </div>
      <select
        className="select"
        value={String(settings.preferred_channel ?? 'chat')}
        onChange={(e) => set('preferred_channel', e.target.value)}
        aria-label="Preferred channel"
      >
        {options.map((id) => (
          <option key={id} value={id}>
            {id === 'chat' ? 'In-app chat' : (channels ?? []).find((c) => c.id === id)?.label || id}
          </option>
        ))}
      </select>
    </div>
  )
}
