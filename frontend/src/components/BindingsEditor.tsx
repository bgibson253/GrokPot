import { useCallback, useEffect, useRef, useState } from 'react'
import { api, errMsg, quiet } from '../api'
import type { ChannelBinding, ChannelInfo } from '../types'

const THREAD_HINTS: Record<string, string> = {
  telegram: 'Chat id — message the bot and use /status, or check @userinfobot.',
  discord: 'Channel id or user id — enable Developer Mode, right-click ▸ Copy ID.',
  slack: 'Channel id (C…) or user id (U…) — from the channel details dialog.',
  whatsapp: 'Sender in Twilio form, e.g. whatsapp:+14155550123.',
  twilio_sms: 'Phone number in E.164 form, e.g. +14155550123.',
  sms: 'Phone number in E.164 form, e.g. +14155550123.',
  email: 'Sender email address.',
  imessage: 'iMessage handle — phone number or Apple ID email.',
}

export function channelLabel(id: string, channels: ChannelInfo[] | null): string {
  const c = channels?.find((x) => x.id === id)
  if (c?.label) return c.label
  return id.replace(/_/g, ' ').replace(/^\w/, (ch) => ch.toUpperCase())
}

/**
 * Bindings list + "Bind channel…" form for an agent card (SPEC-v2 C6/B2).
 * Degrades to a quiet hint when the bindings endpoints are missing.
 */
export function BindingsEditor({
  agentId,
  initial,
  channels,
  onChanged,
}: {
  agentId: number
  initial?: ChannelBinding[] | null
  channels: ChannelInfo[] | null
  onChanged?: () => void
}) {
  const [bindings, setBindings] = useState<ChannelBinding[] | null>(initial ?? null)
  const [unavailable, setUnavailable] = useState(false)
  const [adding, setAdding] = useState(false)
  const [channelId, setChannelId] = useState('')
  const [threadKey, setThreadKey] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  // Every websocket snapshot hands down a brand-new `initial` array. Keeping it in
  // the effect's dependencies made this component refetch its bindings several
  // times a second; the seed value is only interesting for the first paint.
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  const hadInitial = useRef(Boolean(initial))

  const load = useCallback(async () => {
    const res = await quiet(api.agentBindings(agentId))
    if (!alive.current) return
    if (res) {
      setBindings(Array.isArray(res) ? res : [])
      setUnavailable(false)
    } else if (!hadInitial.current) setUnavailable(true)
  }, [agentId])

  useEffect(() => {
    void load()
  }, [load])

  useEffect(() => {
    if (!channelId && channels && channels.length) setChannelId(channels[0].id)
  }, [channels, channelId])

  const list = bindings ?? []

  const add = async () => {
    if (!channelId || !threadKey.trim()) return
    setBusy(true)
    setErr(null)
    try {
      await api.createBinding(agentId, channelId, threadKey.trim())
      setThreadKey('')
      setAdding(false)
      await load()
      onChanged?.()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const remove = async (id: number) => {
    setBusy(true)
    setErr(null)
    try {
      await api.deleteBinding(id)
      await load()
      onChanged?.()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="bindings">
      <div className="bindings-head">
        <span className="muted small">Channel bindings</span>
        <span className="spacer" />
        {unavailable ? null : (
          <button className="btn btn-xs" onClick={() => setAdding((v) => !v)}>
            Bind channel…
          </button>
        )}
      </div>

      {unavailable ? (
        <div className="muted small">Channel binding is not available on this backend.</div>
      ) : list.length === 0 ? (
        <div className="muted small">Not bound — messages go to the Concierge.</div>
      ) : (
        <ul className="bindings-list">
          {list.map((b) => (
            <li key={b.id}>
              <span className="chip chip-chan">{channelLabel(b.channel_id, channels)}</span>
              <code className="mono ellipsis" title={b.thread_key}>
                {b.thread_key}
              </code>
              <span className="muted small">→ this agent</span>
              <span className="spacer" />
              <button
                className="btn btn-xs btn-danger"
                disabled={busy}
                onClick={() => void remove(b.id)}
                title="Remove binding"
              >
                Unbind
              </button>
            </li>
          ))}
        </ul>
      )}

      {adding ? (
        <div className="inline-form">
          <div className="row-2">
            <select
              className="select"
              value={channelId}
              onChange={(e) => setChannelId(e.target.value)}
              aria-label="Channel"
            >
              {(channels ?? []).length === 0 ? <option value="">no channels</option> : null}
              {(channels ?? []).map((c) => (
                <option key={c.id} value={c.id}>
                  {c.label || c.id}
                  {c.configured === false ? ' (not configured)' : ''}
                </option>
              ))}
            </select>
            <input
              className="input mono"
              placeholder="thread key"
              value={threadKey}
              onChange={(e) => setThreadKey(e.target.value)}
            />
          </div>
          <div className="hint">
            {THREAD_HINTS[channelId] ??
              'Thread key identifies the conversation: chat id, user id, phone number or email.'}
          </div>
          <div className="row-right">
            <button className="btn btn-xs" onClick={() => setAdding(false)}>
              Cancel
            </button>
            <button
              className="btn btn-xs btn-primary"
              disabled={busy || !channelId || !threadKey.trim()}
              onClick={() => void add()}
            >
              Bind
            </button>
          </div>
        </div>
      ) : null}

      {err ? <div className="error small">{err}</div> : null}
    </div>
  )
}
