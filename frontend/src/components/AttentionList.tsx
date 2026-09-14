import { useEffect, useRef, useState } from 'react'
import { errMsg } from '../api'
import type { AttentionAction, AttentionItem } from '../attention'
import { ApprovalItem } from './Approvals'
import type { Agent, Project } from '../types'
export function AttentionList({ items, run, inbox = false, agents, projects, onDecided }: { items: AttentionItem[]; run: (action: AttentionAction) => Promise<void>; inbox?: boolean; agents: Map<number, Agent>; projects: Map<number, Project>; onDecided: () => void }) {
  const [active, setActive] = useState(0), [busy, setBusy] = useState(false), [error, setError] = useState<string | null>(null)
  const ref = useRef<HTMLDivElement>(null)
  const lock = useRef(false)
  const invoke = async (action: AttentionAction) => {
    if (lock.current) return
    lock.current = true; setBusy(true); setError(null)
    try { await run(action) }
    catch (e) { setError(errMsg(e)) }
    finally { lock.current = false; setBusy(false) }
  }
  useEffect(() => { setActive((n) => Math.min(n, Math.max(0, items.length - 1))) }, [items.length])
  useEffect(() => { if (inbox) ref.current?.focus() }, [inbox])
  return <div ref={ref} className="attention-list" role="region" tabIndex={inbox ? 0 : undefined} aria-label={inbox ? 'Needs you items' : 'Blocked work'} aria-busy={busy} onKeyDown={(e) => {
    if (!inbox || e.target instanceof Element && e.target.closest('input, textarea, select, [contenteditable="true"]')) return
    const keys = ['j', 'k', 'a', 'd', 'o', 'Enter']
    if (!keys.includes(e.key)) return
    if (e.key === 'Enter' && e.target instanceof HTMLButtonElement) return
    e.preventDefault(); e.stopPropagation()
    if (e.key === 'j' || e.key === 'k') {
      const next = Math.min(Math.max(0, active + (e.key === 'j' ? 1 : -1)), items.length - 1)
      setActive(Math.max(0, next)); ref.current?.querySelector(`[data-attention-index="${next}"]`)?.scrollIntoView({ block: 'nearest' }); return
    }
    const item = items[active]; if (!item) return
    if (e.key === 'a' || e.key === 'd' || e.key === 'Enter' && item.approval) {
      if (item.approval) {
        const buttons = ref.current?.querySelector(`[data-attention-index="${active}"]`)?.querySelectorAll<HTMLButtonElement>('.appr-actions button')
        buttons?.[e.key === 'd' ? 1 : 0]?.click()
      } else if (e.key !== 'd' && item.action.type === 'approval') void invoke(item.action)
      return
    }
    if (e.key === 'o' && item.approval) { if (item.approval.task_id != null) void invoke({ type: 'open', selection: { type: 'task', id: item.approval.task_id } }); return }
    void invoke(item.action)
  }}>
    {error ? <div role="alert" className="request-error">{error}</div> : null}
    {!items.length ? <p className="empty">Nothing needs your attention.</p> : null}
    {inbox && items[active] ? <span className="sr-only" role="status">{active + 1} of {items.length}: {items[active].title}</span> : null}
    <ol>{items.map((item, index) => <li key={item.key} data-attention-index={index} className={inbox && index === active ? 'attention-active' : ''} onFocus={() => setActive(index)}>
      {inbox && item.approval ? <ApprovalItem approval={item.approval} agentsById={agents} projectsById={projects} onDecided={onDecided} /> : <>
        <strong>{item.title}</strong><p>{item.detail}</p>
        <button className="btn btn-xs" disabled={busy} onClick={() => void invoke(item.action)}>{item.label}</button>
      </>}
    </li>)}</ol>
  </div>
}
