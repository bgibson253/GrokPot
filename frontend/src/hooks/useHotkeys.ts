import { useEffect, useRef } from 'react'
import { ignoredTarget, matchHotkey } from '../hotkeys'
export function useHotkeys(run: (id: string, event: KeyboardEvent) => boolean | void) {
  const handler = useRef(run); handler.current = run
  useEffect(() => {
    let chord = '', at = 0
    const keydown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || event.repeat || ignoredTarget(event.target) || event.altKey) { chord = ''; return }
      if (Date.now() - at > 1200) chord = ''
      const key = event.metaKey || event.ctrlKey ? `mod+${event.key.toLowerCase()}` : event.key
      const match = matchHotkey(key, chord); chord = match.chord; at = Date.now()
      if (chord) event.preventDefault()
      if (match.id && handler.current(match.id, event) !== false) event.preventDefault()
    }
    window.addEventListener('keydown', keydown)
    return () => window.removeEventListener('keydown', keydown)
  }, [])
}
