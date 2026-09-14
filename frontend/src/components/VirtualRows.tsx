import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from 'react'
/** Variable-height rows; only the visible range and a generous overscan mount. */
export function VirtualRows<T>({ rows, rowKey, render, scrollRef, focusKey, focusToken = 0, focusAlign = 'center', estimate = 120 }: { rows: T[]; rowKey: (row: T) => string; render: (row: T, index: number) => ReactNode; scrollRef?: RefObject<HTMLDivElement>; focusKey?: string; focusToken?: number; focusAlign?: ScrollLogicalPosition; estimate?: number }) {
  const own = useRef<HTMLDivElement>(null), content = useRef<HTMLDivElement>(null)
  const heights = useRef(new Map<string, number>())
  const focusedRequest = useRef<string>()
  const focusedToken = useRef(0)
  const [revision, setRevision] = useState(0), [viewport, setViewport] = useState({ top: 0, height: 640 })
  const [anchor, setAnchor] = useState<string | undefined>()
  const keys = useMemo(() => rows.map(rowKey), [rows, rowKey])
  const offsets = useMemo(() => { void revision; const out = [0]; for (const key of keys) out.push(out[out.length - 1] + (heights.current.get(key) ?? estimate)); return out }, [keys, estimate, revision])
  const scroll = scrollRef ?? own
  const measureViewport = useCallback(() => {
    const el = scroll.current, list = content.current; if (!el || !list) return
    const origin = list.getBoundingClientRect().top - el.getBoundingClientRect().top + el.scrollTop
    setViewport({ top: Math.max(0, el.scrollTop - origin), height: el.clientHeight })
  }, [scroll])
  useEffect(() => {
    const el = scroll.current; if (!el) return
    let frame = 0
    const update = () => { cancelAnimationFrame(frame); frame = requestAnimationFrame(() => { setAnchor(undefined); measureViewport() }) }
    const observer = new ResizeObserver(update); observer.observe(el)
    el.addEventListener('scroll', update, { passive: true }); update()
    return () => { cancelAnimationFrame(frame); observer.disconnect(); el.removeEventListener('scroll', update) }
  }, [scroll, measureViewport])
  useLayoutEffect(() => {
    if (!focusKey) { focusedRequest.current = undefined; return }
    if ((focusKey !== focusedRequest.current || focusToken !== focusedToken.current) && keys.includes(focusKey)) { focusedRequest.current = focusKey; focusedToken.current = focusToken; setAnchor(focusKey) }
  }, [focusKey, focusToken, keys])
  useEffect(() => { const keep = new Set(keys); for (const key of heights.current.keys()) if (!keep.has(key)) heights.current.delete(key) }, [keys])
  const lower = (value: number) => { let lo = 0, hi = keys.length; while (lo < hi) { const mid = (lo + hi) >>> 1; if (offsets[mid + 1] < value) lo = mid + 1; else hi = mid } return lo }
  const focused = anchor ? keys.indexOf(anchor) : -1
  const start = rows.length < 100 ? 0 : Math.max(0, (focused >= 0 ? focused : lower(viewport.top)) - 8)
  const end = rows.length < 100 ? rows.length : Math.min(rows.length, (focused >= 0 ? focused + 1 : lower(viewport.top + viewport.height) + 1) + 8)
  useLayoutEffect(() => {
    const list = content.current; if (!list) return
    let frame = 0
    const observer = new ResizeObserver((entries) => {
      let changed = false
      for (const entry of entries) {
        const key = (entry.target as HTMLElement).dataset.rowKey
        const height = entry.borderBoxSize[0]?.blockSize ?? entry.target.getBoundingClientRect().height
        if (key && Math.abs((heights.current.get(key) ?? estimate) - height) > 1) { heights.current.set(key, height); changed = true }
      }
      if (changed) { cancelAnimationFrame(frame); frame = requestAnimationFrame(() => setRevision((n) => n + 1)) }
    })
    list.querySelectorAll('[data-row-key]').forEach((el) => observer.observe(el))
    return () => { cancelAnimationFrame(frame); observer.disconnect() }
  }, [start, end, keys, estimate])
  useLayoutEffect(() => {
    if (!anchor) return
    const row = Array.from(content.current?.querySelectorAll<HTMLElement>('[data-row-key]') ?? []).find((element) => element.dataset.rowKey === anchor)
    row?.scrollIntoView({ block: focusAlign })
  }, [anchor, start, end, focusToken, focusAlign])
  const body = <div ref={content} className="virtual-content" role="list">
    {start > 0 ? <div aria-hidden="true" style={{ height: offsets[start] }} /> : null}
    {rows.slice(start, end).map((row, index) => <div key={keys[start + index]} data-row-key={keys[start + index]} role="listitem" aria-posinset={start + index + 1} aria-setsize={rows.length}>{render(row, start + index)}</div>)}
    {end < rows.length ? <div aria-hidden="true" style={{ height: offsets[rows.length] - offsets[end] }} /> : null}
  </div>
  return scrollRef ? body : <div ref={own} className="virtual-viewport" tabIndex={0} role="region" aria-label="Scrollable transcript">{body}</div>
}
