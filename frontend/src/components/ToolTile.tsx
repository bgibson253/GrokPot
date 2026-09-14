import { useState, type MouseEventHandler } from 'react'
import type { ResolvedToolIcon, ToolTileItem } from '../tools'

/**
 * A tool's icon (SPEC-v3 §22): the emoji, or the uploaded image. An image that
 * cannot be fetched — an older backend, a deleted file — falls back to the
 * emoji rather than leaving a broken box on the tile.
 */
export function ToolIconView({
  icon,
  alt,
  className,
}: {
  icon: ResolvedToolIcon
  alt: string
  className?: string
}) {
  // Which url failed, not just "one did": a re-upload changes the url and has to
  // get a fresh try rather than being stuck on the emoji.
  const [broken, setBroken] = useState<string | null>(null)
  const cls = `f1-tile-icon${className ? ` ${className}` : ''}`
  if (icon.url && broken !== icon.url) {
    return (
      <span className={cls}>
        <img src={icon.url} alt={alt} onError={() => setBroken(icon.url)} />
      </span>
    )
  }
  return (
    <span className={cls} aria-hidden="true">
      {icon.emoji ?? '🧰'}
    </span>
  )
}

/** The checkbox variant's wiring (agent "Edit tools…" popover, §23). */
export interface ToolTileCheck {
  checked: boolean
  disabled?: boolean
  onChange: (on: boolean) => void
  /** Shown instead of the plain title hint — e.g. "applies to all agents". */
  note?: string | null
}

/**
 * One tile: the icon and the tool's title, nothing else — dimmed when the tool
 * is switched off, with a dot when it needs approval (SPEC-v3 §23).
 *
 * With `check` it renders as a label around a checkbox (the agent popover, where
 * clicking a tile picks the tool); without it as a button, so Enter and Space
 * open the detail drawer.
 */
export function ToolTile({
  item,
  off = false,
  selected = false,
  small = false,
  showUsage = false,
  check,
  onOpen,
  onContextMenu,
}: {
  item: ToolTileItem
  /** Globally switched off — SPEC-v3 §23 dims the tile. */
  off?: boolean
  selected?: boolean
  small?: boolean
  showUsage?: boolean
  check?: ToolTileCheck
  onOpen?: () => void
  onContextMenu?: MouseEventHandler<HTMLButtonElement>
}) {
  const cls = [
    'f1-tile',
    small ? 'f1-tile-sm' : '',
    showUsage ? 'f1-tile-with-usage' : '',
    off ? 'f1-tile-off' : '',
    selected ? 'f1-tile-on' : '',
    check ? 'f1-tile-check' : '',
    check?.disabled ? 'f1-tile-locked' : '',
  ]
    .filter(Boolean)
    .join(' ')

  const hint = check?.note ?? item.description ?? ''
  const title = hint ? `${item.name} — ${hint}` : item.name
  const dot = item.needsApproval ? (
    <span className="f1-tile-dot" title="Needs approval" aria-hidden="true" />
  ) : null
  const label = <span className="f1-tile-title">{item.title}</span>
  const count = item.tool?.use_count ?? item.entry?.use_count
  const usage = showUsage ? <span className="muted small">
    {typeof count === 'number' ? `${count.toLocaleString()} ${count === 1 ? 'use' : 'uses'}` : 'Usage unavailable'}
  </span> : null

  if (check) {
    return (
      <label className={cls} title={title}>
        <input
          type="checkbox"
          className="f1-tile-box"
          checked={check.checked}
          disabled={check.disabled}
          onChange={(e) => check.onChange(e.target.checked)}
        />
        {dot}
        <ToolIconView icon={item.icon} alt={item.title} />
        {label}
      </label>
    )
  }

  return (
    <button
      type="button"
      className={cls}
      title={title}
      aria-pressed={selected}
      onClick={onOpen}
      onContextMenu={onContextMenu}
    >
      {dot}
      <ToolIconView icon={item.icon} alt={item.title} />
      {label}
      {usage}
    </button>
  )
}

/** The "+" tile that ends the custom section (SPEC-v3 §23). */
export function NewToolTile({ onOpen, selected = false }: { onOpen: () => void; selected?: boolean }) {
  return (
    <button
      type="button"
      className={`f1-tile f1-tile-new${selected ? ' f1-tile-on' : ''}`}
      title="Create a custom tool"
      aria-pressed={selected}
      onClick={onOpen}
    >
      <span className="f1-tile-icon" aria-hidden="true">
        +
      </span>
      <span className="f1-tile-title">New tool</span>
    </button>
  )
}
