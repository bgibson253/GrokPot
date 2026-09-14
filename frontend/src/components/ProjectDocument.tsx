import { useEffect, useState } from 'react'
import { api, errMsg } from '../api'

type Document = Awaited<ReturnType<typeof api.projectDocument>>
// Preserve edits across project/tab navigation, without persisting workspace text to browser storage.
const drafts = new Map<number, { document: Document; text: string }>()

export function ProjectDocument({ projectId }: { projectId: number }) {
  const cached = drafts.get(projectId)
  const [document, setDocument] = useState<Document | null>(cached?.document ?? null)
  const [text, setText] = useState(cached?.text ?? '')
  const [editing, setEditing] = useState(Boolean(cached))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [note, setNote] = useState('')
  const [reload, setReload] = useState(0)

  useEffect(() => {
    let active = true
    if (drafts.has(projectId)) return
    setBusy(true)
    api.projectDocument(projectId).then(value => {
      if (active) { setDocument(value); setText(value.content); setError('') }
    }).catch(e => { if (active) setError(errMsg(e)) })
      .finally(() => { if (active) setBusy(false) })
    return () => { active = false }
  }, [projectId, reload])

  useEffect(() => {
    if (!editing) return
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [editing])

  const save = async () => {
    if (!document) return
    setBusy(true); setError(''); setNote('')
    try {
      const saved = await api.saveProjectDocument(projectId, text, document.version)
      drafts.delete(projectId)
      setDocument(saved); setEditing(false); setNote('Saved.')
    } catch (e) { setError(errMsg(e)) }
    finally { setBusy(false) }
  }

  return <details open style={{ margin: '8px 16px', flexShrink: 0 }}>
    <summary className="strong">PROJECT.md{editing ? ' · Unsaved edits' : ''}</summary>
    <div className="tab-head">
      <span className="muted small">Project workspace document</span>
      <span className="spacer" />
      {editing ? <>
        <button className="btn btn-xs" disabled={busy} onClick={() => {
          drafts.delete(projectId); setEditing(false); setText(document?.content ?? ''); setError(''); setReload(v => v + 1)
        }}>Cancel</button>
        <button className="btn btn-xs btn-primary" disabled={busy} onClick={() => void save()}>{busy ? 'Saving…' : 'Save'}</button>
      </> : <>
        <button className="btn btn-xs" disabled={busy} onClick={() => setReload(v => v + 1)}>Refresh</button>
        <button className="btn btn-xs" disabled={busy || !document || Boolean(error)} onClick={() => {
          if (!document) return
          drafts.set(projectId, { document, text }); setEditing(true); setNote('')
        }}>{document?.exists ? 'Edit' : 'Create PROJECT.md'}</button>
      </>}
    </div>
    {error ? <div className="error small wrap" role="alert">{error}</div> : null}
    {note ? <div className="muted small" role="status">{note}</div> : null}
    {editing ? <textarea className="input mono" aria-label="PROJECT.md contents" rows={10}
      style={{ width: '100%', resize: 'vertical', maxHeight: '50vh' }} value={text} disabled={busy}
      onChange={e => { setText(e.target.value); if (document) drafts.set(projectId, { document, text: e.target.value }) }} />
      : <pre className="small wrap" style={{ maxHeight: '24vh', overflow: 'auto', whiteSpace: 'pre-wrap', margin: '8px 0' }}>{busy ? 'Loading…' : document?.content || (document?.exists ? 'PROJECT.md is empty.' : document ? 'No PROJECT.md yet. Create one to keep project notes here.' : '')}</pre>}
  </details>
}
