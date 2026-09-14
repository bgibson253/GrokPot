import { GrokPotMascot } from './GrokPotMascot'
import { JumpToBottom } from './JumpToBottom'
import { JumpToLatestPrompt } from './JumpToLatestPrompt'
import { useDailyUX } from '../dailyUX'
import { RequestError } from './RequestState'
import { useEffect, useMemo, useRef, useState } from 'react'
import { api, errMsg, optional } from '../api'
import { KEYS, loadJson, saveJson } from '../storage'
import { loadDraft, saveDraft } from '../drafts'
import { PUSH_TO_TALK_ATTR, VoiceControls, speak } from './VoiceControls'
import { CameraControls, type VisionStatus } from './CameraControls'
import { composeCameraTurn, type CameraFrame, type CameraSession } from '../camera'
import { useRollback } from '../rollback'
import { clockTime } from '../format'
import type { Channel, Known, Message, RollbackPoint } from '../types'

export function channelIcon(channel: Known<Channel>): string {
  switch (channel) {
    case 'voice':
      return '🎙'
    case 'sms':
    case 'twilio_sms':
      return '💬'
    case 'internal':
      return '⇄'
    // SPEC-v2 B1 channels.
    case 'telegram':
      return '✈'
    case 'discord':
      return '🎮'
    case 'slack':
      return '#'
    case 'whatsapp':
      return '🟢'
    case 'email':
      return '✉'
    case 'imessage':
      return '🍎'
    default:
      return '⌨'
  }
}

/**
 * v3.7 (SPEC-v3 §29) — "undo what my last request set off". One checkpoint per
 * project (the first one taken after this message), so the popover is a list of
 * projects the request touched.
 */
function RollbackPoints({
  messageId,
  busy,
  onPick,
  onClose,
}: {
  messageId: number
  busy: boolean
  onPick: (point: RollbackPoint) => void
  onClose: () => void
}) {
  const [points, setPoints] = useState<RollbackPoint[] | null>(null)
  const [err, setErr] = useState<string | null>(null)
  /** Flipped above the message when the scrolling list would cut it off. */
  const [up, setUp] = useState(false)
  const ref = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    let live = true
    void optional(api.messageRollbackPoints(messageId))
      .then((res) => {
        if (!live) return
        if (res === null) setErr('Rollback needs a newer backend.')
        else setPoints(Array.isArray(res) ? res : [])
      })
      .catch((e: unknown) => {
        if (live) setErr(errMsg(e))
      })
    return () => {
      live = false
    }
  }, [messageId])

  // The list scrolls, so a panel hanging below the newest message is clipped —
  // re-measure once its real height is known and flip it above if it spills.
  useEffect(() => {
    const el = ref.current
    if (!el || up) return
    const limit = el.closest('.chat-list')?.getBoundingClientRect().bottom ?? window.innerHeight
    if (el.getBoundingClientRect().bottom > limit) setUp(true)
  }, [points, err, up])

  useEffect(() => {
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) onClose()
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKey)
    }
  }, [onClose])

  return (
    <div
      className={`rb-pop${up ? ' rb-pop-up' : ''}`}
      role="dialog"
      aria-label="Roll back to before this message"
      ref={ref}
    >
      <div className="rb-pop-head">
        <span className="strong small">Roll back to before this</span>
        <span className="spacer" />
        <button className="btn btn-xs" onClick={onClose}>
          Close
        </button>
      </div>
      {err ? <div className="error small wrap">{err}</div> : null}
      {!err && points === null ? <div className="muted small">Looking for checkpoints…</div> : null}
      {points !== null && points.length === 0 ? (
        <div className="muted small wrap">
          Nothing had been changed on disk after this message — there is nothing to undo.
        </div>
      ) : null}
      {(points ?? []).map((p) => {
        const cp = p.checkpoint
        const what = cp.task_title ?? cp.label ?? 'that work'
        const files = typeof cp.files_changed === 'number' ? ` (${cp.files_changed} files)` : ''
        return (
          <button
            key={p.project_id}
            className="rb-pop-item"
            disabled={busy}
            onClick={() => onPick(p)}
          >
            <span className="strong ellipsis">{p.project_name}</span>
            <span className="muted small ellipsis">
              — before ‘{what}’{files}
            </span>
          </button>
        )
      })}
    </div>
  )
}

export function ChatPanel({
  messages,
  addMessage,
  wsStatus,
  busyProjects,
  onRolledBack,
  backTo,
}: {
  messages: Message[]
  addMessage: (m: Message) => void
  wsStatus: 'connecting' | 'open' | 'closed'
  /** v3.7 (§29): projects with a working agent — a rollback offers to stop them. */
  busyProjects?: number[]
  /** v3.7 (§29): called after a successful rollback. */
  onRolledBack?: () => void
  /** Shown when this panel replaced a project's agent chats — the way back. */
  backTo?: { label: string; onClick: () => void }
}) {
  const { messagesLoading, messagesError, retryMessages } = useDailyUX()
  // The draft survives opening another agent and coming back (this panel remounts).
  const [text, setText] = useState(() => loadDraft('concierge'))
  useEffect(() => saveDraft('concierge', text), [text])
  const [voicePreview, setVoicePreview] = useState('')
  // Webcam: the session lives in CameraControls; a Send reads frames from it.
  const cameraRef = useRef<CameraSession | null>(null)
  const [snapshot, setSnapshot] = useState<CameraFrame | null>(null)
  const [vision, setVision] = useState<VisionStatus | null>(null)
  const [jumpMessage, setJumpMessage] = useState<Message | null>(null)
  const [sending, setSending] = useState(false)
  const [sendingChannel, setSendingChannel] = useState<'chat' | 'voice'>('chat')
  const [err, setErr] = useState<string | null>(null)
  const [speakReplies, setSpeakReplies] = useState<boolean>(() =>
    loadJson<boolean>(KEYS.speakReplies, false),
  )
  const listRef = useRef<HTMLDivElement | null>(null)
  const nextLocalId = useRef(-1)
  const stickToBottom = useRef(true)
  const seenReplies = useRef(new Set(messages.map(message => message.id)))
  const repliesInitialized = useRef(false)
  const voiceOutput = useRef(speakReplies)
  const sendingRef = useRef(false)
  voiceOutput.current = speakReplies
  /** Which user message has its rollback popover open (v3.7 §29). */
  const [rbFor, setRbFor] = useState<number | null>(null)
  const rb = useRollback({ onDone: () => onRolledBack?.() })

  useEffect(() => {
    saveJson(KEYS.speakReplies, speakReplies)
  }, [speakReplies])

  // Mirrors the session state so the Send button knows a frame is available.
  const [cameraOn, setCameraOn] = useState(false)

  // Replies can arrive later over the live feed, after the send has returned.
  // Seed from history and share IDs with the HTTP path to avoid reading twice.
  useEffect(() => {
    if (messagesLoading || !repliesInitialized.current) {
      for (const message of messages) seenReplies.current.add(message.id)
      repliesInitialized.current = !messagesLoading
      return
    }
    for (const message of messages) {
      if (message.id < 0 || seenReplies.current.has(message.id)) continue
      seenReplies.current.add(message.id)
      if (message.role === 'assistant' && message.project_id == null &&
          (message.channel === 'chat' || message.channel === 'voice') &&
          (message.channel === 'voice' || voiceOutput.current)) {
        speak(message.content)
      }
    }
  }, [messages, messagesLoading])

  // Only the user ↔ Concierge conversation belongs here. Optimistic sends get a
  // negative id; drop one once the server's copy of the same line arrives, but
  // never collapse two real messages — saying "yes" twice must show twice.
  const shown = useMemo(() => {
    const merged = new Map(messages.map((message) => [message.id, message]))
    if (jumpMessage) merged.set(jumpMessage.id, jumpMessage)
    const eligible = [...merged.values()].filter(
      (m) =>
        m.channel !== 'internal' &&
        (m.role === 'user' || m.role === 'assistant') &&
        m.project_id == null,
    )
    const fromServer = new Set(
      eligible.filter((m) => m.id >= 0).map((m) => `${m.role}|${m.content}`),
    )
    const out = eligible.filter((m) => m.id >= 0 || !fromServer.has(`${m.role}|${m.content}`))
    return out.sort((a, b) => {
      const ta = a.created_at ? Date.parse(a.created_at) : 0
      const tb = b.created_at ? Date.parse(b.created_at) : 0
      if (ta && tb && ta !== tb) return ta - tb
      return a.id - b.id
    })
  }, [messages, jumpMessage])

  const latestPrompt = [...shown].reverse().find((message) => message.role === 'user')

  // Follow new messages only while the user is already at the bottom — reading
  // back through the history should not be yanked away by an arriving reply.
  useEffect(() => {
    const el = listRef.current
    if (el && stickToBottom.current) el.scrollTop = el.scrollHeight
  }, [shown.length])

  const onScroll = () => {
    const el = listRef.current
    if (el) stickToBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40
  }

  const send = async (value: string, channel: 'chat' | 'voice') => {
    if (sendingRef.current) return
    // Camera frames ride along with the text: a pinned snapshot, else the live view.
    const camera = cameraRef.current
    const live = camera?.current.state === 'on' ? camera.framesForSend() : []
    const pinned = snapshot
    // `shownContent` carries the same note as the stored copy, so the server row replaces this one.
    const { body, images, notice, shownContent } = composeCameraTurn({ text: value, live, snapshot: pinned, vision })
    // A notice (frames kept home) is shown even when there is nothing else to send.
    if (notice) setErr(notice)
    if (!body) return
    sendingRef.current = true
    setSendingChannel(channel)
    setSending(true)
    if (!notice) setErr(null)
    stickToBottom.current = true
    const now = new Date().toISOString()
    addMessage({
      id: nextLocalId.current--,
      project_id: null,
      from_agent_id: null,
      to_agent_id: null,
      channel,
      role: 'user',
      content: shownContent,
      created_at: now,
    })
    setText('')
    setSnapshot(null)
    try {
      const response = images.length ? api.chat(body, channel, images) : api.chat(body, channel)
      if (channel === 'voice') speak(`I'll pass your request to the Administrator: ${body.length > 240 ? `${body.slice(0, 240)}…` : body}`)
      const res = await response
      if (res?.reply) {
        const alreadySeen = res.message_id != null && seenReplies.current.has(res.message_id)
        if (res.message_id != null) seenReplies.current.add(res.message_id)
        addMessage({
          id: res.message_id ?? nextLocalId.current--,
          project_id: null,
          from_agent_id: 0,
          to_agent_id: null,
          channel,
          role: 'assistant',
          content: res.reply,
          created_at: new Date().toISOString(),
        })
        if (!alreadySeen && (channel === 'voice' || voiceOutput.current)) speak(res.reply)
      }
    } catch (e) {
      setText(current => current || value.trim())
      // A pinned frame is restored with the draft while the camera is still on.
      if (pinned && cameraRef.current?.current.state === 'on') setSnapshot(current => current ?? pinned)
      setErr(e instanceof Error ? e.message : String(e))
      if (channel === 'voice' || voiceOutput.current) speak('Sorry, I could not complete that request. Please check the error in chat.')
    } finally {
      sendingRef.current = false
      setSending(false)
    }
  }

  return (
    <div className="chat">
      <div className="panel-head">
        <span>Concierge</span>
        {backTo ? (
          <button className="btn btn-xs" onClick={backTo.onClick} title="Back to the project's agent chats">
            ← {backTo.label}
          </button>
        ) : null}
        <span className={`ws ws-${wsStatus}`} title={`websocket ${wsStatus}`}>
          {wsStatus === 'open' ? 'live' : wsStatus}
        </span>
      </div>

      <JumpToLatestPrompt scrollRef={listRef} targetSelector={latestPrompt ? `[data-message-id="${latestPrompt.id}"]` : undefined} onJump={async () => {
        const optimistic = [...shown].reverse().find((m) => m.role === 'user' && m.id < 0)
        const message = optimistic ?? (await api.latestUserPrompt())?.message
        if (!message) throw new Error('No user prompt in this chat yet.')
        stickToBottom.current = false
        setJumpMessage(message)
        requestAnimationFrame(() => {
          const el = listRef.current
          const row = el?.querySelector<HTMLElement>(`[data-message-id="${message.id}"]`)
          if (el && row) el.scrollTop += row.getBoundingClientRect().top - el.getBoundingClientRect().top
        })
      }} />
      <div className="chat-list" ref={listRef} onScroll={onScroll} role="log" aria-label="Concierge chat" aria-live="polite" aria-relevant="additions" tabIndex={0}>
        {messagesError ? <RequestError error={messagesError} retry={retryMessages} busy={messagesLoading} /> : null}
        {messagesLoading ? <div role="status" className="empty small">Loading chat history…</div> : null}
        {shown.length === 0 && !messagesLoading && !messagesError ? (
          <div className="chat-welcome">
            <GrokPotMascot size={88} />
            <h3>What shall we cook up?</h3>
            <p>Say hello, or describe a project. Your Concierge will help you get started.</p>
          </div>
        ) : (
          shown.map((m) => (
            <div key={m.id} data-message-id={m.id} className={`msg msg-${m.role}`}>
              <div className="msg-meta">
                <span className="chan" title={m.channel}>
                  {channelIcon(m.channel)}
                </span>
                <span className="muted small">
                  {m.role === 'user' ? 'You' : 'Concierge'}
                  {clockTime(m.created_at) ? ` · ${clockTime(m.created_at)}` : ''}
                </span>
                {/* v3.7 (§29): undo whatever this request set the agents off doing.
                    Optimistic copies have a negative id the backend cannot resolve. */}
                {m.role === 'user' && m.id >= 0 ? (
                  <button
                    className="msg-rb"
                    aria-haspopup="dialog"
                    aria-expanded={rbFor === m.id}
                    disabled={rb.busy}
                    title="Roll back a project to before this request"
                    onClick={() => setRbFor((cur) => (cur === m.id ? null : m.id))}
                  >
                    ↶
                  </button>
                ) : null}
              </div>
              <div className="msg-body wrap">{m.content}</div>
              {rbFor === m.id ? (
                <RollbackPoints
                  messageId={m.id}
                  busy={rb.busy}
                  onClose={() => setRbFor(null)}
                  onPick={(point) => {
                    setRbFor(null)
                    void rb.rollbackTo({
                      checkpointId: point.checkpoint.id,
                      taskTitle: point.checkpoint.task_title ?? null,
                      label: point.checkpoint.label ?? null,
                      projectName: point.project_name,
                      running: (busyProjects ?? []).includes(point.project_id),
                    })
                  }}
                />
              ) : null}
            </div>
          ))
        )}
        {sending ? <div className="muted small typing">{sendingChannel === 'voice' ? 'Administrator is working…' : 'Concierge is thinking…'}</div> : null}
      </div>
      <JumpToBottom scrollRef={listRef} onJump={() => { stickToBottom.current = true }} />

      {rb.banner}
      {err ? <div className="error small chat-err">{err}</div> : null}

      <div className="chat-input">
        <textarea
          // v3.5 (§27): the tree's "Message…" menu item focuses this by id.
          id="chat-panel-input"
          className="input"
          // Holding Space in the empty composer talks instead of typing a space.
          {...{ [PUSH_TO_TALK_ATTR]: '' }}
          rows={2}
          value={voicePreview ? `${text.trimEnd()}${text.trim() ? ' ' : ''}${voicePreview}` : text}
          readOnly={!!voicePreview}
          placeholder="Message the Concierge…"
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey && !voicePreview) {
              e.preventDefault()
              void send(text, 'chat')
            }
          }}
        />
        <div className="chat-input-row">
          <VoiceControls
            onPreview={setVoicePreview}
            onTranscript={(t) => void send(text.trim() ? `${text.trimEnd()} ${t}` : t, 'voice')}
            speakReplies={speakReplies}
            onToggleSpeak={setSpeakReplies}
            disabled={sending}
          />
          <CameraControls
            sessionRef={cameraRef}
            snapshot={snapshot}
            onSnapshot={setSnapshot}
            vision={vision}
            onVision={setVision}
            onActive={setCameraOn}
            disabled={sending}
          />
          <span className="spacer" />
          <button
            className="btn btn-primary"
            disabled={sending || !!voicePreview || (!text.trim() && !snapshot && !cameraOn)}
            onClick={() => void send(text, 'chat')}
            title={!text.trim() && (snapshot || cameraOn) ? 'Send the camera frame with a default question' : undefined}
          >
            Send
          </button>
        </div>
      </div>

      {rb.dialog}
    </div>
  )
}
