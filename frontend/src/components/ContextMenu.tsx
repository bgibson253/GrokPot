import { useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'

/**
 * SPEC-v3 §27 (v3.5) — a generic right-click menu.
 *
 * `useContextMenu()` owns one menu at a time and hands back the node to render
 * plus `open(event, items)`, so a caller only writes
 * `onContextMenu={(e) => open(e, items)}`. The same `open` works from a click on
 * a "⋯" button and from the keyboard (Shift+F10 / the ContextMenu key), which is
 * why the anchor falls back to the row's own box when an event carries no
 * pointer coordinates.
 */

export interface ContextMenuItem {
  label: string
  /** A single glyph shown in the gutter — emoji or a symbol, never markup. */
  icon?: string
  danger?: boolean
  disabled?: boolean
  /** Left out for a purely explanatory (disabled) row. */
  onSelect?: () => void
  /** Overrides the label for screen readers / the native tooltip. */
  title?: string
}

/** `'-'` draws a separator; anything else is a row. */
export type ContextMenuEntry = ContextMenuItem | '-'

/** Anything `open()` accepts: a React event, a DOM event or bare coordinates. */
export interface MenuAnchor {
  clientX?: number
  clientY?: number
  currentTarget?: unknown
  target?: unknown
  preventDefault?: () => void
  stopPropagation?: () => void
  /** Open even though text is highlighted (the copy menu itself). */
  __force?: boolean
}

interface MenuState {
  /** Bumped on every open so the menu remounts (and re-measures) each time. */
  seq: number
  x: number
  y: number
  items: ContextMenuEntry[]
}

const isItem = (e: ContextMenuEntry): e is ContextMenuItem => e !== '-'
const usable = (e: ContextMenuEntry): boolean => isItem(e) && e.disabled !== true

/** Where to put the menu: the pointer, or the anchoring element's bottom-left. */
function anchorPoint(src: MenuAnchor): { x: number; y: number } {
  const x = typeof src.clientX === 'number' ? src.clientX : 0
  const y = typeof src.clientY === 'number' ? src.clientY : 0
  // A keyboard-triggered `contextmenu` reports 0/0 (or nothing at all) — hang the
  // menu off the focused row instead of the top-left corner of the window.
  if (x > 0 || y > 0) return { x, y }
  const el = src.currentTarget instanceof Element ? src.currentTarget : src.target
  if (el instanceof Element) {
    const r = el.getBoundingClientRect()
    return { x: Math.round(r.left + Math.min(28, r.width / 2)), y: Math.round(r.bottom) }
  }
  return { x, y }
}

export function useContextMenu(): {
  menu: ReactNode
  open: (event: MenuAnchor, items: ContextMenuEntry[]) => void
  close: () => void
} {
  const [state, setState] = useState<MenuState | null>(null)
  const seq = useRef(0)

  const close = useCallback(() => setState(null), [])

  const open = useCallback((event: MenuAnchor, items: ContextMenuEntry[]) => {
    // Highlighted text wins: the copy menu (`useCopyMenu`) takes that click.
    if (!event.__force && window.getSelection()?.toString().trim()) return
    // Right-clicking a row must not also open the browser menu, nor the menu of
    // the panel behind it.
    event.preventDefault?.()
    event.stopPropagation?.()
    if (items.length === 0) return
    const { x, y } = anchorPoint(event)
    seq.current += 1
    setState({ seq: seq.current, x, y, items })
  }, [])

  const menu = state ? (
    <ContextMenu key={state.seq} x={state.x} y={state.y} items={state.items} onClose={close} />
  ) : null

  return { menu, open, close }
}

function ContextMenu({
  x,
  y,
  items,
  onClose,
}: {
  x: number
  y: number
  items: ContextMenuEntry[]
  onClose: () => void
}) {
  const ref = useRef<HTMLDivElement | null>(null)
  /** What had the focus when the menu opened — the row, for a keyboard open. */
  const openerRef = useRef<Element | null>(null)
  const [pos, setPos] = useState({ x, y })
  // Nothing is highlighted until the keyboard or the pointer picks a row, which
  // keeps a plain right-click looking like a native menu.
  const [active, setActive] = useState(-1)

  // Clamp into the viewport once the real size is known, before the paint.
  useLayoutEffect(() => {
    const el = ref.current
    if (!el) return
    // Not `el` itself: StrictMode runs this twice, and the second pass would
    // otherwise record the menu (which is about to be thrown away) as the opener.
    if (document.activeElement !== el) openerRef.current = document.activeElement
    const { width, height } = el.getBoundingClientRect()
    const pad = 6
    const maxX = window.innerWidth - width - pad
    const maxY = window.innerHeight - height - pad
    setPos({
      // Flip back over the pointer when there is no room to the right/below.
      x: Math.max(pad, Math.min(x, Math.max(pad, maxX))),
      y: Math.max(pad, Math.min(y, Math.max(pad, maxY))),
    })
    el.focus({ preventScroll: true })
  }, [x, y])

  // Shift+F10 then Escape has to land back on the row it came from, or keyboard
  // navigation of the tree is over. Focus is only taken back when the menu's own
  // removal is what dropped it — a dialog that grabbed the caret keeps it,
  // because its mount effect runs after this cleanup.
  useEffect(
    () => () => {
      const opener = openerRef.current
      const active = document.activeElement
      if (active && active !== document.body) return
      if (opener instanceof HTMLElement && document.body.contains(opener)) {
        opener.focus({ preventScroll: true })
      }
    },
    [],
  )

  // Anything that moves the menu away from what it points at closes it.
  useEffect(() => {
    const onPointerDown = (e: PointerEvent | MouseEvent) => {
      const el = ref.current
      if (el && e.target instanceof Node && el.contains(e.target)) return
      onClose()
    }
    const onScroll = (e: Event) => {
      const el = ref.current
      if (el && e.target instanceof Node && el.contains(e.target)) return
      onClose()
    }
    document.addEventListener('pointerdown', onPointerDown, true)
    document.addEventListener('contextmenu', onPointerDown, true)
    document.addEventListener('scroll', onScroll, true)
    window.addEventListener('blur', onClose)
    window.addEventListener('resize', onClose)
    return () => {
      document.removeEventListener('pointerdown', onPointerDown, true)
      document.removeEventListener('contextmenu', onPointerDown, true)
      document.removeEventListener('scroll', onScroll, true)
      window.removeEventListener('blur', onClose)
      window.removeEventListener('resize', onClose)
    }
  }, [onClose])

  const step = (from: number, dir: 1 | -1): number => {
    for (let i = 1; i <= items.length; i += 1) {
      const idx = (from + dir * i + items.length * 2) % items.length
      if (usable(items[idx])) return idx
    }
    return -1
  }

  const run = (idx: number) => {
    const entry = items[idx]
    if (!entry || !isItem(entry) || entry.disabled) return
    // Close first: a handler may open a dialog that wants the focus.
    onClose()
    entry.onSelect?.()
  }

  return createPortal(
    <div
      ref={ref}
      className="ctx-menu"
      role="menu"
      tabIndex={-1}
      aria-label="Context menu"
      aria-activedescendant={active >= 0 ? `ctx-item-${active}` : undefined}
      style={{ left: pos.x, top: pos.y }}
      onContextMenu={(e) => e.preventDefault()}
      onKeyDown={(e) => {
        switch (e.key) {
          case 'Escape':
            e.preventDefault()
            e.stopPropagation()
            onClose()
            break
          case 'ArrowDown':
            e.preventDefault()
            setActive((i) => step(i, 1))
            break
          case 'ArrowUp':
            e.preventDefault()
            setActive((i) => step(i < 0 ? 0 : i, -1))
            break
          case 'Home':
            e.preventDefault()
            setActive(step(-1, 1))
            break
          case 'End':
            e.preventDefault()
            setActive(step(0, -1))
            break
          case 'Enter':
          case ' ':
            e.preventDefault()
            if (active >= 0) run(active)
            break
          case 'Tab':
            e.preventDefault()
            onClose()
            break
          default:
            break
        }
      }}
    >
      {items.map((entry, i) =>
        !isItem(entry) ? (
          <div className="ctx-sep" key={`sep-${i}`} role="separator" />
        ) : (
          <button
            key={`${entry.label}-${i}`}
            id={`ctx-item-${i}`}
            type="button"
            role="menuitem"
            tabIndex={-1}
            className={`ctx-item${entry.danger ? ' ctx-item-danger' : ''}${
              active === i ? ' ctx-item-on' : ''
            }`}
            disabled={entry.disabled === true}
            title={entry.title ?? undefined}
            aria-disabled={entry.disabled === true}
            onMouseEnter={() => setActive(entry.disabled === true ? -1 : i)}
            onMouseLeave={() => setActive((cur) => (cur === i ? -1 : cur))}
            onClick={(e) => {
              e.preventDefault()
              e.stopPropagation()
              run(i)
            }}
          >
            <span className="ctx-icon" aria-hidden="true">
              {entry.icon ?? ''}
            </span>
            <span className="ctx-label">{entry.label}</span>
          </button>
        ),
      )}
    </div>,
    document.body,
  )
}

/**
 * The "⋯" affordance at the right end of a row: the same menu for people who
 * cannot right-click comfortably (trackpads, touch). It swallows the click so
 * the row underneath is not selected as a side effect.
 */
export function RowMenuButton({
  onOpen,
  label = 'More actions',
}: {
  onOpen: (anchor: MenuAnchor) => void
  label?: string
}) {
  return (
    <button
      type="button"
      className="row-menu-btn"
      aria-label={label}
      title={label}
      onClick={(e) => {
        e.preventDefault()
        e.stopPropagation()
        onOpen(e)
      }}
      // Enter/Space on this button must not also fall through to the row.
      onKeyDown={(e) => e.stopPropagation()}
    >
      ⋯
    </button>
  )
}

// ---- Copy menu for highlighted text ---------------------------------------

function isEditable(el: unknown): boolean {
  if (!(el instanceof Element)) return false
  const tag = el.tagName
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true
  return el instanceof HTMLElement && el.isContentEditable
}

async function copyText(text: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(text)
  } catch {
    // Older WebViews / no clipboard permission: the selection is still on the
    // page, so the legacy command copies exactly what is highlighted.
    document.execCommand('copy')
  }
}

/**
 * Right-click on highlighted text anywhere → a Copy menu, drawn by the app
 * itself so it works the same in Electron and in a plain browser tab. Inputs
 * and text areas are left to the native menu (Cut/Paste live there), and any
 * element that opened its own menu first (the tree rows) is not interfered with.
 */
export function useCopyMenu(): ReactNode {
  const { menu, open } = useContextMenu()

  useEffect(() => {
    const onContextMenu = (e: MouseEvent) => {
      if (e.defaultPrevented || isEditable(e.target)) return
      const sel = window.getSelection()
      const text = sel?.toString() ?? ''
      if (!text.trim()) return
      const block =
        e.target instanceof Element
          ? e.target.closest('.msg-body, .tr-body, .act-body, .msg, .tr, .act, pre, code')
          : null
      const items: ContextMenuEntry[] = [
        { label: 'Copy', icon: '⧉', onSelect: () => void copyText(text) },
      ]
      if (block) {
        items.push({
          label: 'Select all of this',
          icon: '⬚',
          onSelect: () => {
            const range = document.createRange()
            range.selectNodeContents(block)
            sel?.removeAllRanges()
            sel?.addRange(range)
          },
        })
      }
      // `open` skips when text is selected (so the tree yields to the copy
      // menu); here the selection *is* the point, so bypass that guard.
      e.preventDefault()
      openRaw(open, e, items)
    }
    document.addEventListener('contextmenu', onContextMenu)
    return () => document.removeEventListener('contextmenu', onContextMenu)
  }, [open])

  return menu
}

/** Call `open` with a cloned anchor so its selection guard does not apply. */
function openRaw(
  open: (event: MenuAnchor, items: ContextMenuEntry[]) => void,
  e: MouseEvent,
  items: ContextMenuEntry[],
) {
  open({ clientX: e.clientX, clientY: e.clientY, target: e.target, __force: true }, items)
}
