import { useEffect, useState, type RefObject } from 'react'

/** Observe the actual scroll surface, including streaming and resized content. */
export function JumpToBottom({ scrollRef, onJump }: { scrollRef: RefObject<HTMLDivElement>; onJump: () => void }) {
  const [visible, setVisible] = useState(false)
  useEffect(() => {
    const el = scrollRef.current
    if (!el) return
    const update = () => setVisible(el.scrollHeight - el.scrollTop - el.clientHeight > 40)
    const resize = new ResizeObserver(update)
    resize.observe(el)
    const observeChildren = () => {
      resize.disconnect()
      resize.observe(el)
      for (const child of el.children) resize.observe(child)
      update()
    }
    const changes = new MutationObserver(observeChildren)
    changes.observe(el, { childList: true, subtree: true, characterData: true })
    el.addEventListener('scroll', update, { passive: true })
    observeChildren()
    return () => { el.removeEventListener('scroll', update); changes.disconnect(); resize.disconnect() }
  }, [scrollRef])
  return visible ? <div style={{ position: 'relative', height: 0, flexShrink: 0, zIndex: 2 }}>
    <button className="btn btn-primary" style={{ position: 'absolute', bottom: 10, right: 16, borderRadius: 24 }}
      aria-label="Jump to bottom of chat" title="Jump to bottom" onClick={() => {
        onJump()
        const el = scrollRef.current
        if (el) el.scrollTop = el.scrollHeight
        setVisible(false)
      }}>↓</button>
  </div> : null
}
