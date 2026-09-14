import { useCallback, useEffect, useRef, useState } from 'react'
import { ago } from '../format'
import { openExternal } from './settings/ProviderConnect'
// The DOM `Notification` is a different thing entirely — alias the payload type.
import type { Notification as Notice, NotifyLevel, NotifyLink } from '../types'

/** SPEC-v3 §8 — how long a toast stays before it fades on its own. */
const TTL_MS = 8000
/** Never stack more than this many; older ones drop off the top. */
const MAX_VISIBLE = 4

const LEVEL_ICON: Record<string, string> = {
  info: 'ℹ',
  warning: '⚠',
  error: '✕',
}

/**
 * v4.0 (§32): a toast the app raises itself (a deployment that went READY or
 * ERROR) rather than one that came in as a `notify` event. `url` opens in the
 * system browser on click; without it the toast is informational.
 */
export interface LocalToast {
  id: string
  title: string
  body?: string | null
  level: NotifyLevel
  url?: string | null
  created_at?: string | null
}

/** What both kinds of toast boil down to for rendering. */
interface ToastItem {
  key: string
  title: string
  body?: string | null
  level: 'info' | 'warning' | 'error'
  created_at?: string | null
  /** What a click does; absent = not clickable. */
  open?: (() => void) | null
  hint: string
}

function keyOf(n: Notice): string {
  return String(n.id)
}

function levelOf(level: string | null | undefined): ToastItem['level'] {
  return level === 'warning' || level === 'error' ? level : 'info'
}

const NO_LOCAL: LocalToast[] = []

/**
 * Bottom-right toast stack for `notify` events (SPEC-v3 §8) and the app's own
 * toasts (§32).
 *
 * Auto-dismisses after 8 s, pauses while the pointer is over a toast, and
 * follows the notification's `link` when clicked. The desktop `Notification` is
 * raised by `useAppState` (once per event, only while the window is hidden).
 */
export function Toasts({
  notifications,
  onFollow,
  local = NO_LOCAL,
}: {
  /** Newest first — the same list the bell shows. */
  notifications: Notice[]
  onFollow: (link: NotifyLink) => void
  /** Oldest first; every entry is shown once, keyed by `id`. */
  local?: LocalToast[]
}) {
  const [shown, setShown] = useState<ToastItem[]>([])
  // `null` until the first pass: a reconnect must not replay the whole backlog.
  const seenRef = useRef<Set<string> | null>(null)
  const seenLocal = useRef<Set<string>>(new Set())

  useEffect(() => {
    const seen = seenRef.current
    if (seen === null) {
      seenRef.current = new Set(notifications.map(keyOf))
      return
    }
    const fresh = notifications.filter((n) => !seen.has(keyOf(n)))
    if (fresh.length === 0) return
    for (const n of fresh) seen.add(keyOf(n))
    // `notifications` is newest-first; show the batch oldest-first so the newest
    // ends up at the bottom of the stack, nearest the cursor.
    const items: ToastItem[] = fresh
      .slice()
      .reverse()
      .map((n) => {
        const link = n.link ?? null
        return {
          key: `n:${keyOf(n)}`,
          title: n.title,
          body: n.body,
          level: levelOf(n.level),
          created_at: n.created_at,
          open: link ? () => onFollow(link) : null,
          hint: 'Click to open',
        }
      })
    setShown((cur) => [...cur, ...items].slice(-MAX_VISIBLE))
  }, [notifications, onFollow])

  useEffect(() => {
    const fresh = local.filter((t) => !seenLocal.current.has(t.id))
    if (fresh.length === 0) return
    for (const t of fresh) seenLocal.current.add(t.id)
    const items: ToastItem[] = fresh.map((t) => ({
      key: `l:${t.id}`,
      title: t.title,
      body: t.body,
      level: levelOf(t.level),
      created_at: t.created_at,
      open: t.url ? () => void openExternal(t.url) : null,
      hint: 'Click to open in your browser',
    }))
    setShown((cur) => [...cur, ...items].slice(-MAX_VISIBLE))
  }, [local])

  const dismiss = useCallback((key: string) => {
    setShown((cur) => cur.filter((n) => n.key !== key))
  }, [])

  const follow = useCallback((item: ToastItem) => {
    item.open?.()
    setShown((cur) => cur.filter((x) => x.key !== item.key))
  }, [])

  if (shown.length === 0) return null

  return (
    <div className="toasts" role="region" aria-label="Notifications" aria-live="polite">
      {shown.map((item) => (
        <Toast key={item.key} item={item} dismiss={dismiss} follow={follow} />
      ))}
    </div>
  )
}

function Toast({
  item,
  dismiss,
  follow,
}: {
  item: ToastItem
  /** Stable callbacks: the dismiss timer must not restart on every render. */
  dismiss: (key: string) => void
  follow: (item: ToastItem) => void
}) {
  const [paused, setPaused] = useState(false)
  const remaining = useRef(TTL_MS)
  const startedAt = useRef(Date.now())
  const key = item.key

  useEffect(() => {
    if (paused) return
    startedAt.current = Date.now()
    const timer = window.setTimeout(() => dismiss(key), remaining.current)
    return () => {
      window.clearTimeout(timer)
      // Keep what is left of the 8 s so hovering pauses instead of restarting.
      remaining.current = Math.max(500, remaining.current - (Date.now() - startedAt.current))
    }
  }, [paused, key, dismiss])

  const clickable = Boolean(item.open)
  const level = item.level

  return (
    <div
      className={`toast toast-${level}${clickable ? ' toast-link' : ''}${paused ? ' toast-hold' : ''}`}
      onMouseEnter={() => setPaused(true)}
      onMouseLeave={() => setPaused(false)}
      onFocus={() => setPaused(true)}
      onBlur={() => setPaused(false)}
      onClick={clickable ? () => follow(item) : undefined}
      role={clickable ? 'button' : undefined}
      tabIndex={clickable ? 0 : undefined}
      onKeyDown={
        clickable
          ? (e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault()
                follow(item)
              }
            }
          : undefined
      }
    >
      <span className="toast-icon" aria-hidden="true">
        {LEVEL_ICON[level]}
      </span>
      <div className="toast-text">
        <div className="toast-title">
          <span className="strong ellipsis">{item.title}</span>
          {item.created_at ? <span className="muted small toast-ago">{ago(item.created_at)}</span> : null}
        </div>
        {item.body ? <div className="toast-body wrap">{item.body}</div> : null}
        {clickable ? <div className="toast-hint small">{item.hint}</div> : null}
      </div>
      <button
        className="toast-x"
        aria-label="Dismiss"
        title="Dismiss"
        onClick={(e) => {
          e.stopPropagation()
          dismiss(key)
        }}
      >
        ×
      </button>
    </div>
  )
}
