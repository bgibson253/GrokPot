export interface Hotkey { id: string; keys: string[]; label: string }
export const HOTKEYS: Hotkey[] = [
  { id: 'help', keys: ['?'], label: 'Keyboard help' },
  { id: 'search', keys: ['/', 'mod+k'], label: 'Search runs and commands' },
  { id: 'inbox', keys: ['i'], label: 'Toggle Needs you' },
  { id: 'overview', keys: ['g o'], label: 'Go to Overview' },
  { id: 'project', keys: ['g p'], label: 'Go to Project' },
  { id: 'agent', keys: ['g a'], label: 'Go to Agent' },
  { id: 'tasks', keys: ['g t'], label: 'Go to Tasks' },
  { id: 'previous', keys: ['['], label: 'Previous agent' },
  { id: 'next', keys: [']'], label: 'Next agent' },
  { id: 'tabs', keys: ['1–9'], label: 'Focus tab by number' },
  { id: 'back', keys: ['Escape'], label: 'Back / close Needs you' },
  { id: 'menu', keys: ['.'], label: 'Focused row menu' },
  { id: 'retry', keys: ['r'], label: 'Retry focused run' },
  { id: 'pause', keys: ['p'], label: 'Pause / resume selected agent' },
  { id: 'down', keys: ['j'], label: 'Next Needs you item' },
  { id: 'up', keys: ['k'], label: 'Previous Needs you item' },
  { id: 'approve', keys: ['a'], label: 'Approve selected Needs you item' },
  { id: 'deny', keys: ['d'], label: 'Deny selected Needs you item' },
  { id: 'open', keys: ['o'], label: 'Open selected Needs you item' },
  { id: 'primary', keys: ['Enter'], label: 'Primary action in Needs you' },
]
export function ignoredTarget(target: EventTarget | null): boolean {
  return target instanceof Element && Boolean(target.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"]), [role="textbox"], [role="dialog"], dialog'))
}
export function matchHotkey(key: string, chord = ''): { id?: string; chord: string } {
  if (key === 'g' && !chord) return { chord: 'g' }
  const combined = chord ? `${chord} ${key}` : key
  if (/^[1-9]$/.test(key) && !chord) return { id: 'tabs', chord: '' }
  return { id: HOTKEYS.find((item) => item.keys.includes(combined))?.id, chord: '' }
}

/** Null lets Tab continue to the palette's buttons at either group boundary. */
export function nextPaletteGroup(sizes: number[], active: number, backwards: boolean): number | null {
  const starts: number[] = []
  let count = 0
  for (const size of sizes) { if (size > 0) starts.push(count); count += size }
  const group = starts.reduce((found, start, index) => start <= active ? index : found, 0)
  const next = group + (backwards ? -1 : 1)
  return starts[next] ?? null
}
