import { useEffect, useRef } from 'react'
import { HOTKEYS } from '../hotkeys'
export function KeyboardHelp({ onClose }: { onClose: () => void }) {
  const ref = useRef<HTMLButtonElement>(null)
  useEffect(() => { const previous = document.activeElement as HTMLElement; ref.current?.focus(); return () => { if (previous?.isConnected) previous.focus() } }, [])
  return <div className="palette-backdrop"><section className="palette key-help" role="dialog" aria-modal="true" aria-labelledby="key-help-title" onKeyDown={(e) => { if (e.key === 'Escape') onClose(); if (e.key === 'Tab') { e.preventDefault(); ref.current?.focus() } }}>
    <header><h2 id="key-help-title">Keyboard shortcuts</h2><button ref={ref} className="btn btn-xs" onClick={onClose}>Close</button></header>
    <p>Shortcuts pause while editing text or using a dialog. Needs you row actions apply while its list has focus.</p>
    <dl>{HOTKEYS.map((item) => <div key={item.id}><dt><kbd>{item.keys.join(' / ')}</kbd></dt><dd>{item.label}</dd></div>)}</dl>
  </section></div>
}
