import { useCallback, useEffect, useRef, useState } from 'react'
import { ApprovalItem } from './Approvals'
import { ago } from '../format'
import type { Agent, Approval, Notification as Notice, NotifyLink, Project } from '../types'

type Perm = 'unsupported' | 'default' | 'granted' | 'denied'

function currentPerm(): Perm {
  try {
    const Ctor = window.Notification
    return Ctor ? Ctor.permission : 'unsupported'
  } catch {
    return 'unsupported'
  }
}

/**
 * Header bell (SPEC-v3 §8). The count is pending approvals + pending skill
 * proposals + unread notifications; the panel lists notifications newest-first,
 * then the approvals inbox exactly as before.
 */
export function NotificationsBell({
  approvals,
  agentsById,
  onDecided,
  error,
  notifications,
  unread,
  pendingProposals,
  open,
  onOpenChange,
  onClear,
  onMarkRead,
  onFollow,
  projectsById,
}: {
  approvals: Approval[]
  agentsById: Map<number, Agent>
  onDecided?: () => void
  /** v4.0 (§32): names the project in the Vercel gate titles. */
  projectsById?: Map<number, Project>
  error?: string | null
  notifications: Notice[]
  unread: number
  pendingProposals: number
  /** Controlled by App so a toast/notify link can pop the panel open. */
  open: boolean
  onOpenChange: (open: boolean) => void
  onClear: () => void
  onMarkRead: () => void
  onFollow: (link: NotifyLink) => void
}) {
  const ref = useRef<HTMLDivElement | null>(null)
  const [perm, setPerm] = useState<Perm>(currentPerm)
  const pending = approvals.filter((a) => (a.status ?? 'pending') === 'pending')
  const count = pending.length + pendingProposals + unread

  const close = useCallback(() => onOpenChange(false), [onOpenChange])

  // Opening the panel is what "reads" the notifications — including any that
  // arrive while it is still open.
  useEffect(() => {
    if (open) onMarkRead()
  }, [open, onMarkRead, notifications.length])

  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) close()
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') close()
    }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKey)
    }
  }, [open, close])

  const ask = useCallback(() => {
    try {
      void window.Notification.requestPermission()
        .then((p) => setPerm(p))
        .catch(() => setPerm(currentPerm()))
    } catch {
      // Legacy callback-style implementations reject the promise call itself.
      setPerm(currentPerm())
    }
  }, [])

  const title =
    count > 0
      ? `${pending.length} approval(s), ${pendingProposals} proposal(s), ${unread} new notification(s)`
      : 'Nothing waiting'

  return (
    <div className="hdr-pop" ref={ref}>
      <button
        className={`btn btn-xs${count ? ' btn-alert' : ''}`}
        onClick={() => onOpenChange(!open)}
        title={title}
        aria-label={count ? `Inbox — ${count} waiting` : 'Inbox — nothing waiting'}
        aria-haspopup="dialog"
        aria-expanded={open}
      >
        <span aria-hidden="true">🔔</span>
        {count ? <span className="hdr-count">{count}</span> : null}
      </button>

      {open ? (
        <div className="hdr-panel" role="dialog" aria-label="Notifications and approvals">
          <div className="hdr-panel-head">
            <span className="strong">Inbox</span>
            <span className="spacer" />
            {perm === 'default' ? (
              <button className="btn btn-xs" onClick={ask} title="Ask the browser for permission">
                Enable desktop notifications
              </button>
            ) : null}
            {perm === 'denied' ? (
              <span className="muted small" title="Change this in the browser's site settings">
                desktop notifications blocked
              </span>
            ) : null}
            {perm === 'granted' ? <span className="muted small">desktop notifications on</span> : null}
          </div>

          <div className="hdr-panel-body">
            {pendingProposals > 0 ? (
              <button
                className="notice-cta"
                onClick={() => {
                  onFollow({ type: 'settings', tab: 'skills' })
                  close()
                }}
              >
                <span aria-hidden="true">✨</span>
                <span className="strong small">
                  {pendingProposals} skill proposal{pendingProposals === 1 ? '' : 's'} to review
                </span>
                <span className="spacer" />
                <span className="muted small">Open Skills →</span>
              </button>
            ) : null}

            <div className="notice-head">
              <span className="section-title notice-title">Notifications</span>
              <span className="spacer" />
              {notifications.length ? (
                <button className="link small" onClick={onClear}>
                  Clear
                </button>
              ) : null}
            </div>

            {notifications.length === 0 ? (
              <div className="empty small">
                Nothing yet. Failures, budget warnings and finished projects show up here.
              </div>
            ) : (
              <div className="notice-list">
                {notifications.map((n) => {
                  const level = n.level === 'warning' || n.level === 'error' ? n.level : 'info'
                  const link = n.link ?? null
                  return (
                    <div
                      key={String(n.id)}
                      className={`notice notice-${level}${link ? ' notice-clickable' : ''}`}
                      role={link ? 'button' : undefined}
                      tabIndex={link ? 0 : undefined}
                      onClick={
                        link
                          ? () => {
                              onFollow(link)
                              close()
                            }
                          : undefined
                      }
                      onKeyDown={
                        link
                          ? (e) => {
                              if (e.key === 'Enter' || e.key === ' ') {
                                e.preventDefault()
                                onFollow(link)
                                close()
                              }
                            }
                          : undefined
                      }
                    >
                      <div className="notice-row">
                        <span className={`notice-dot notice-dot-${level}`} aria-hidden="true" />
                        <span className="strong small ellipsis">{n.title}</span>
                        <span className="spacer" />
                        <span className="muted small">{ago(n.created_at)}</span>
                      </div>
                      {n.body ? <div className="muted small wrap notice-body">{n.body}</div> : null}
                    </div>
                  )
                })}
              </div>
            )}

            <div className="notice-head">
              <span className="section-title notice-title">Approvals</span>
              <span className="spacer" />
              <span className="muted small">{pending.length} pending</span>
            </div>
            {error ? <div className="error small">{error}</div> : null}
            {!error && pending.length === 0 ? (
              <div className="empty small">
                Nothing waiting. Risky tool calls appear here when approvals are on.
              </div>
            ) : null}
            {pending.map((a) => (
              <ApprovalItem
                key={a.id}
                approval={a}
                agentsById={agentsById}
                onDecided={onDecided}
                projectsById={projectsById}
              />
            ))}
          </div>
        </div>
      ) : null}
    </div>
  )
}
