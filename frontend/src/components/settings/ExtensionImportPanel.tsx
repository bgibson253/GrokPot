import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { api, errMsg } from '../../api'
import { fileFormat, sourceLabel, validateFile, validateUrl, type ImportSource } from '../../extensionImport'
import { extensionImporter, ImportError, type ImportCapabilities, type ImportPreview, type RegistryKind, type RegistryResult, type RegistrySearch, type RegistrySource } from '../../extensionImporter'
import type { McpServerConfig } from '../../types'
import './extension-import.css'

type Mode = 'file' | 'url' | 'text' | 'folder' | 'registry'
const MODE_LABEL: Record<Mode, string> = { file: 'File', folder: 'Folder', url: 'URL', text: 'Paste Markdown', registry: 'Repositories' }
const SOURCE_LABEL: Record<RegistrySource, string> = { all: 'GitHub + mcp.so', github: 'GitHub', 'mcp.so': 'mcp.so' }
const stars = (n: number | null) => n === null ? '—' : n >= 1000 ? `${(n / 1000).toFixed(n >= 10000 ? 0 : 1)}k` : String(n)

/** Shared skill/tool importer. A source selection never commits an import. */
export function ExtensionImportPanel({ onCancel, onDone, registry = false, registryKind = 'tool', onMcpInstalled }: {
  onCancel: () => void; onDone: (message: string) => void
  /** Offer "Search the web": Tools searches GitHub + mcp.so, Skills searches GitHub. Ranked by GitHub stars. */
  registry?: boolean
  /** What the registry search looks for. Skills tabs pass 'skill'. */
  registryKind?: RegistryKind
  /** Called after an MCP server was added to settings so the caller's draft stays in sync. */
  onMcpInstalled?: (server: McpServerConfig) => void
}) {
  const id = useId()
  const skillSearch = registryKind === 'skill'
  const heading = useRef<HTMLHeadingElement>(null)
  const controller = useRef<AbortController | null>(null)
  const generation = useRef(0)
  const locked = useRef(false)
  const [caps, setCaps] = useState<ImportCapabilities | null>(null)
  const [mode, setMode] = useState<Mode>(registry ? 'registry' : 'file')
  const [file, setFile] = useState<File | null>(null)
  const [folder, setFolder] = useState<File[]>([])
  const [value, setValue] = useState('')
  const [query, setQuery] = useState('')
  const [regSource, setRegSource] = useState<RegistrySource>('all')
  const [search, setSearch] = useState<RegistrySearch | null>(null)
  const [selected, setSelected] = useState<RegistryResult | null>(null)
  const [preview, setPreview] = useState<ImportPreview | null>(null)
  const [collection, setCollection] = useState<ImportPreview | null>(null)
  const [itemQuery, setItemQuery] = useState('')
  const [choice, setChoice] = useState('')
  const [busy, setBusy] = useState<'loading' | 'search' | 'preview' | 'commit' | null>('loading')
  const [error, setError] = useState('')
  const [success, setSuccess] = useState('')
  const [dragging, setDragging] = useState(false)
  const [uncertain, setUncertain] = useState(false)

  useEffect(() => {
    const lifecycle = generation
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null
    heading.current?.focus()
    return () => { controller.current?.abort(); lifecycle.current++; opener?.focus() }
  }, [])

  const load = useCallback(async () => {
    locked.current = true
    setBusy('loading'); setError('')
    const seq = ++generation.current
    const abort = new AbortController(); controller.current = abort
    try {
      const result = await extensionImporter.capabilities()
      if (seq !== generation.current) return
      setCaps(result)
      if (registry) {
        setBusy('search')
        const popular = await extensionImporter.registrySearch('', skillSearch ? 'github' : 'all', abort.signal, registryKind)
        if (seq === generation.current) setSearch(popular)
      }
    } catch (e) { if (seq === generation.current && !abort.signal.aborted) setError(errMsg(e)) }
    finally { if (seq === generation.current) { setBusy(null); locked.current = false } }
  }, [registry, registryKind, skillSearch])
  useEffect(() => { void load() }, [load])

  const reset = () => { setPreview(null); setChoice(''); setError(''); setUncertain(false) }
  const selectFile = (files: FileList | File[]) => {
    reset(); setFile(null); setCollection(null); setSelected(null)
    if (files.length !== 1) { setError('Choose one file at a time.'); return }
    const next = files[0]
    const invalid = validateFile(next, caps?.formats ?? [], caps?.maxBytes ?? 0)
    if (invalid) setError(invalid)
    else { setMode('file'); setFile(next) }
  }
  const source = (): ImportSource => mode === 'folder' ? {files:folder} : mode === 'file' ? { file: file! } : mode === 'url' || mode === 'registry' ? { url: mode === 'registry' ? selected?.repo_url ?? '' : value.trim() } : { text: value }
  const runSearch = async (text = query) => {
    const q = text.trim()
    if (locked.current) return
    if (q && q.length < 2) { setError('Type at least two characters, or browse popular repositories.'); return }
    locked.current = true
    setBusy('search'); setError(''); setSearch(null); setSelected(null); setPreview(null); setChoice(''); setCollection(null); setItemQuery('')
    const seq = ++generation.current
    const abort = new AbortController(); controller.current = abort
    try {
      const result = await extensionImporter.registrySearch(q, skillSearch ? 'github' : regSource, abort.signal, registryKind)
      if (seq === generation.current) setSearch(result)
    } catch (e) { if (seq === generation.current && !abort.signal.aborted) setError(errMsg(e)) }
    finally { if (seq === generation.current) { setBusy(null); locked.current = false } }
  }
  const review = async (folder = '', repository = selected) => {
    if (!caps || locked.current) return
    if (mode === 'registry' && !repository) { setError('Pick a search result to review.'); return }
    if (mode === 'text' && new TextEncoder().encode(value).length > caps.maxBytes) { setError('Pasted content is too large. Choose a smaller Markdown document.'); return }
    if (mode === 'url') { const invalid = validateUrl(value.trim()); if (invalid) { setError(invalid); return } }
    locked.current = true
    setBusy('preview'); setError(''); setPreview(null); setChoice('')
    const seq = ++generation.current
    const abort = new AbortController(); controller.current = abort
    try {
      const result = mode === 'registry' ? await extensionImporter.registryPreview(repository!, abort.signal, registryKind, folder) : await extensionImporter.preview(source(), caps, abort.signal)
      if (seq === generation.current) {
        setPreview(result)
        if (result.install === 'collection') { setCollection(result); setItemQuery('') }
        heading.current?.focus()
        heading.current?.scrollIntoView({ block: 'nearest' })
      }
    } catch (e) { if (seq === generation.current) setError(errMsg(e)) }
    finally { if (seq === generation.current) { setBusy(null); locked.current = false } }
  }
  const cancelPreview = () => {
    generation.current++; controller.current?.abort(); locked.current = false; setBusy(null)
    setError(busy === 'search' ? 'Search cancelled. Nothing was imported. You can retry.' : 'Preview cancelled. Nothing was imported. You can retry.'); heading.current?.focus()
  }
  const commit = async () => {
    if (!preview || !choice || locked.current) return
    locked.current = true; setBusy('commit'); setError('')
    const seq = ++generation.current
    try {
      let result: string
      if (preview.install === 'mcp') {
        const installed = await extensionImporter.installMcp(preview)
        result = installed.message
        if (seq === generation.current) onMcpInstalled?.(installed.server)
      } else result = await extensionImporter.commit(preview, choice)
      if (seq === generation.current) { setSuccess(result); setPreview(null); heading.current?.focus(); void Promise.allSettled([api.skills(), api.tools()]) }
    } catch (e) {
      if (seq === generation.current) {
        setError(e instanceof ImportError && e.code === 'preview_expired' ? 'This preview expired or was already used. Go back to source and review again.' : `${errMsg(e)} Check the catalogue before retrying if the connection was lost.`)
        // A lost response may follow a successful write. Never blindly repeat a commit.
        setUncertain(true)
      }
    } finally { if (seq === generation.current) { locked.current = false; setBusy(null) } }
  }
  const selectRepository = (repository: RegistryResult) => {
    if (locked.current || !repository.repo_url) return
    reset(); setSelected(repository); setCollection(null); setItemQuery('')
    void review('', repository)
  }
  const browseRepository = (full: string) => {
    const repository: RegistryResult = { id: full, name: full, full_name: full, repo_url: `https://github.com/${full}`, sources: ['github'], description: '', page_url: null, stars: null, language: null, license: null, topics: [], updated_at: null, archived: false, category: null }
    selectRepository(repository)
  }
  const disabled = !!busy || !!preview || !!success
  const visibleItems = (preview?.candidates ?? []).filter(item => `${item.name} ${item.path}`.toLowerCase().includes(itemQuery.trim().toLowerCase()))
  return (
    <section className="inline-form extension-import" aria-labelledby={`${id}-heading`} aria-busy={!!busy}>
      <h4 ref={heading} tabIndex={-1} id={`${id}-heading`}>{success ? 'Import complete' : preview ? 'Review import' : 'Add skills or tools'}</h4>
      <p className="hint">Choose a source, review it, then confirm. Imported instructions and tools may affect what agents can do. Only import content you trust.</p>
      <div role="status" aria-live="polite">{busy === 'loading' ? 'Checking supported formats…' : busy === 'search' ? (skillSearch ? 'Searching GitHub…' : 'Searching GitHub and mcp.so…') : busy === 'preview' ? 'Reading and validating source…' : busy === 'commit' ? 'Importing… Keep this panel open until the result arrives.' : success}</div>
      {error ? <div role="alert" className="error wrap">{error}</div> : null}
      {!caps && !busy ? <button className="btn" onClick={() => void load()}>Retry connection</button> : null}
      <div className="extension-actions">
        {busy === 'preview' || busy === 'search' ? <button className="btn" onClick={cancelPreview}>{busy === 'search' ? 'Cancel search' : 'Cancel preview'}</button> : <button className="btn" disabled={busy === 'commit'} onClick={() => success ? onDone(success) : onCancel()}>{success ? 'Done' : 'Close'}</button>}
        {preview && !busy ? <button className="btn" onClick={() => { reset(); heading.current?.focus() }}>Back to source</button> : null}
        {collection && preview !== collection && !busy && !success ? <button className="btn" onClick={() => { reset(); setPreview(collection); heading.current?.focus() }}>Back to repository items</button> : null}
        {caps && !preview && !success ? <button className="btn btn-primary" disabled={!!busy || (mode === 'registry' ? !selected?.repo_url : mode === 'folder' ? !folder.length : mode === 'file' ? !file : !value.trim())} onClick={() => void review()}>Review import</button> : null}
      </div>
      {caps && !success ? <>
        <details className="hint"><summary>Supported files and import limits</summary>Create only; existing entries are never overwritten. Limits: 2 MiB compressed/expanded, 3 MiB request, 128 files, one SKILL.md or TOOL.md at root or in one folder. Only passive UTF-8 .md, .txt, .json, .yaml, .yml and .csv files are allowed. Hidden, executable, binary and unsafe paths are rejected. URLs must be public HTTPS; redirects are rejected. Signed packages can be verified but cannot be installed. Previews expire after 10 minutes or restart.</details>
        <fieldset disabled={disabled} hidden={!!preview}>
          <legend>Import source</legend>
          <div className="extension-modes">{(['file', 'folder', 'url', 'text', 'registry'] as const).filter(m => m === 'file' || (caps.sources.includes(m) && (m !== 'registry' || registry))).map(m => <label key={m}><input type="radio" name={`${id}-source`} checked={mode === m} onChange={() => { reset(); setMode(m); setValue(''); setFile(null); setSelected(null); setCollection(null) }} />{MODE_LABEL[m]}</label>)}</div>
          {mode === 'registry' ? <div className="registry-search">
            <div className="registry-bar" role="group" aria-label="Established repositories">
              <span className="small">Browse a repository:</span>
              {(skillSearch ? ['anthropics/skills'] : ['modelcontextprotocol/servers', 'microsoft/playwright-mcp']).map(full =>
                <button key={full} type="button" className="btn btn-xs" onClick={() => browseRepository(full)}>{full}</button>)}
            </div>
            <p className="hint">{skillSearch
              ? <>Browse popular agent skill repositories or search GitHub, ranked by stars. Choose a repository, then a skill to review.</>
              : <>Browse popular tools or search GitHub and mcp.so in one list, ranked by GitHub stars. Review a server or choose an item from a collection.</>}</p>
            <form className="registry-bar" onSubmit={e => { e.preventDefault(); void runSearch() }}>
              <input className="input" value={query} aria-label="Search query" placeholder={skillSearch ? 'e.g. code review, research, writing…' : 'e.g. filesystem, postgres, browser…'} onChange={e => setQuery(e.target.value)} />
              {skillSearch ? null : <select className="input" aria-label="Registry" value={regSource} onChange={e => setRegSource(e.target.value as RegistrySource)}>{(Object.keys(SOURCE_LABEL) as RegistrySource[]).map(s => <option key={s} value={s}>{SOURCE_LABEL[s]}</option>)}</select>}
              <button className="btn" type="submit" disabled={!!busy || query.trim().length === 1}>{query.trim() ? 'Search' : 'Show popular'}</button>
              {query.trim() ? <button className="btn" type="button" onClick={() => { setQuery(''); void runSearch('') }}>Show popular</button> : null}
            </form>
            {search ? <>
              <h5>{search.query ? `Results for “${search.query}”` : 'Popular repositories'} · ranked by GitHub stars</h5>
              {!search.github_connected ? <p className="hint">GitHub is not connected, so searches are rate-limited and stars may be missing. Connect GitHub in Settings to improve results.</p> : null}
              {search.warnings.map((w, i) => <p className="hint wrap" key={i}>{w}</p>)}
              {search.results.length ? <ul className="registry-results" aria-label="Search results">{search.results.map(r => <li key={r.id} className="registry-row">
                <input type="radio" name={`${id}-result`} aria-label={r.full_name ?? r.name} checked={selected?.id === r.id} disabled={!r.repo_url} onChange={() => selectRepository(r)} />
                <div>
                  <div className="registry-meta"><strong className="wrap">{r.full_name ?? r.name}</strong>{r.sources.map(s => <span key={s} className="muted small">{s}</span>)}{r.language ? <span className="muted small">{r.language}</span> : null}{r.license ? <span className="muted small">{r.license}</span> : null}{r.updated_at ? <span className="muted small">Updated {r.updated_at.slice(0, 10)}</span> : null}{r.archived ? <span className="muted small">archived</span> : null}</div>
                  <p className="registry-desc small wrap">{r.description || (r.repo_url ? '' : 'No GitHub repository listed — cannot be imported.')}</p>
                  <p className="registry-launch small">{r.repo_url ? <a href={r.repo_url} target="_blank" rel="noreferrer noopener">GitHub</a> : null}{r.repo_url && r.page_url ? ' · ' : ''}{r.page_url ? <a href={r.page_url} target="_blank" rel="noreferrer noopener">mcp.so</a> : null}</p>
                </div>
                <div className="registry-stars small"><span title="GitHub stars">★ {stars(r.stars)}</span><br /><button type="button" className="btn btn-xs" disabled={!r.repo_url} onClick={() => selectRepository(r)}>Review</button></div>
              </li>)}</ul> : <p className="hint">{search.query ? `No results for “${search.query}”.` : 'No popular repositories could be loaded. Try another source or search.'}</p>}
            </> : null}
          </div> : mode === 'folder' ? <label>Choose a folder<input type="file" multiple {...{webkitdirectory:''}} onChange={e => { reset(); setFolder(Array.from(e.target.files ?? [])) }} /><span>{folder.length} files selected</span></label> : mode === 'file' ? <div className={`extension-drop ${dragging ? 'dragging' : ''}`} onDragOver={e => { e.preventDefault(); if (!disabled) setDragging(true) }} onDragLeave={() => setDragging(false)} onDrop={e => { e.preventDefault(); setDragging(false); if (!disabled) selectFile(e.dataTransfer.files) }}>
            <label htmlFor={`${id}-file`}>Choose a file or drop it here</label>
            <input id={`${id}-file`} type="file" accept={caps.formats.map(f => f.endsWith('.md') ? '.md' : `.${f}`).join(',')} aria-describedby={`${id}-formats`} onChange={e => { if (e.target.files?.length) selectFile(e.target.files); e.target.value = '' }} />
            <p id={`${id}-formats`} className="hint">Supported: {caps.formats.join(', ')}. Maximum {Math.floor(caps.maxBytes / 1024 / 1024)} MB.</p>
            {file ? <p className="wrap">Selected: {file.name} ({fileFormat(file.name)})</p> : null}
          </div> : <label className="extension-value">{mode === 'url' ? 'Source URL' : 'Markdown content'}{mode === 'url' ? <input className="input" value={value} onChange={e => { reset(); setValue(e.target.value) }} placeholder="https://…" /> : <textarea className="input mono" rows={8} value={value} onChange={e => { reset(); setValue(e.target.value) }} />}</label>}
        </fieldset>
        {preview ? <div className="extension-preview">
          <p className="wrap">Source: {sourceLabel(source())}</p>
          <p><strong>{preview.name}</strong> · {preview.kind}{preview.repo ? <> · {preview.repo.full_name} · ★ {stars(preview.repo.stars)}</> : null}</p>
          {preview.repo ? <p className="small"><a href={preview.repo.repo_url} target="_blank" rel="noreferrer noopener">Repository source</a> · License: {preview.repo.license || 'check the repository'}{preview.repo.updated_at ? ` · Updated ${preview.repo.updated_at.slice(0, 10)}` : ''}</p> : null}
          <p className="wrap">{preview.description}</p>
          {preview.install === 'collection' ? <>
            <label>Find an item<input className="input" value={itemQuery} onChange={e => setItemQuery(e.target.value)} placeholder="Filter by name or folder…" /></label>
            <p className="hint">{visibleItems.length} of {preview.candidates?.length ?? 0} items</p>
            <div className="registry-results" aria-label="Repository items">
              {visibleItems.map(item => <div className="registry-meta" key={item.path}><code>{item.path}</code><button className="btn btn-xs" disabled={!!busy} onClick={() => void review(item.path)}>Review {item.name}</button></div>)}
              {!visibleItems.length ? <p className="hint">No items match this filter.</p> : null}
            </div>
          </> : null}
          {preview.warnings.map((warning, i) => <p className="hint wrap" key={i}>{warning}</p>)}
          {preview.duplicate ? <p role="status">An item with this name already exists. Use its existing editor, or change the source name and preview again.</p> : null}
          {preview.actions.includes('create') ? <label><input type="checkbox" checked={choice === 'create'} disabled={!!busy || uncertain} onChange={e => setChoice(e.target.checked ? 'create' : '')} />{preview.install === 'mcp' ? 'I reviewed the server command and environment and approve adding it disabled.' : 'I reviewed the descriptor and files and approve creating this disabled item.'}</label> : null}
          {preview.actions.includes('create') ? <button className="btn btn-primary" disabled={!!busy || !choice || uncertain} onClick={() => void commit()}>{preview.install === 'mcp' ? 'Add server (disabled)' : mode === 'registry' ? 'Download and import' : 'Confirm import'}</button> : null}
          {preview.descriptor ? <><h5>Normalized descriptor</h5><pre className="wrap">{preview.descriptor}</pre></> : null}
          {preview.files ? <><h5>Files to install</h5><ul>{preview.files.map(file => <li className="wrap" key={file.path}>{file.path} · {file.bytes} bytes · SHA-256 {file.sha256}</li>)}</ul></> : null}
          {preview.install === 'mcp' && !preview.actions.includes('create') ? <p role="status">No runnable server could be derived from this repository. Add it manually in Settings ▸ MCP if you know its command.</p> : null}
        </div> : null}
      </> : null}
    </section>
  )
}
