import { useEffect, useState, type RefObject } from 'react'
import { errMsg } from '../api'

/** Above the scroll surface so it remains reachable during long responses. */
export function JumpToLatestPrompt({ scrollRef, targetSelector, targetPosition, onJump }: {
  scrollRef: RefObject<HTMLDivElement>
  targetSelector?: string
  /** 1-based position of the target in a virtualised row list (matches aria-posinset). */
  targetPosition?: number
  onJump: () => Promise<void>
}) {
  const [visible, setVisible] = useState(false)
  useEffect(() => {
    const el = scrollRef.current
    if (!el) return
    const update = () => {
      const row = targetSelector ? el.querySelector<HTMLElement>(targetSelector) : null
      const viewport = el.getBoundingClientRect()
      const bounds = row?.getBoundingClientRect()
      const top = viewport.top + el.clientTop
      // Show only when the latest prompt has scrolled entirely above the viewport (its
      // bottom edge is above the top). When the prompt is displayed, or the reader is
      // above it, an up arrow makes no sense.
      let scrolledAbove = false
      if (bounds) scrolledAbove = bounds.bottom <= top
      else if (targetPosition) {
        // Virtualised list: the row is unmounted, so it is outside the mounted window.
        // It is above the reader only when every mounted row comes after it.
        let first = Infinity
        el.querySelectorAll<HTMLElement>('[data-row-key][aria-posinset]').forEach((mounted) => {
          const pos = Number(mounted.getAttribute('aria-posinset'))
          if (pos && pos < first) first = pos
        })
        scrolledAbove = Number.isFinite(first) && targetPosition < first
      }
      setVisible(Boolean(targetSelector) && scrolledAbove)
    }
    const resize = new ResizeObserver(update)
    const observeContent = () => {
      resize.disconnect()
      resize.observe(el)
      for (const child of el.children) resize.observe(child)
      const row = targetSelector ? el.querySelector(targetSelector) : null
      if (row) resize.observe(row)
      update()
    }
    const changes = new MutationObserver(observeContent)
    changes.observe(el, { childList: true, subtree: true, characterData: true, attributes: true })
    el.addEventListener('scroll', update, { passive: true })
    observeContent()
    return () => { el.removeEventListener('scroll', update); changes.disconnect(); resize.disconnect() }
  }, [scrollRef, targetSelector, targetPosition])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  return <div style={{ position: 'relative', height: 0, flexShrink: 0, zIndex: 3 }}>
    {visible ? <button className="btn btn-primary" style={{ position: 'absolute', top: 10, right: 16, borderRadius: 24 }}
      aria-label="Jump to latest user prompt" title="Jump to latest user prompt" disabled={busy}
      onClick={() => {
        setBusy(true); setError('')
        void onJump().catch((e) => setError(errMsg(e))).finally(() => setBusy(false))
      }}>↑</button> : null}
    {error ? <div className="request-error small" role="alert" style={{ position: 'absolute', top: 46, right: 16, maxWidth: 280 }}>
      {error} <button className="btn btn-xs" aria-label="Dismiss jump message" onClick={() => setError('')}>×</button>
    </div> : null}
  </div>
}
