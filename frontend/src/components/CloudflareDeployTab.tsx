import "./cloudflare.css"
import { useCallback, useEffect, useState } from 'react'
import { api, errMsg, optional } from '../api'
import type { Project, ProjectCloudflare } from '../types'
import { openExternal } from './settings/ProviderConnect'

export function CloudflareDeployTab({ project, onChanged, onOpenSettings }: {
  project: Project; onChanged?: () => void; onOpenSettings: () => void
}) {
  const [state, setState] = useState<ProjectCloudflare | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [name, setName] = useState('')
  const [create, setCreate] = useState(true)
  const [directory, setDirectory] = useState(project.cloudflare_deploy_root || 'dist')
  const [domain, setDomain] = useState('')
  const [error, setError] = useState('')
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const [confirmProduction, setConfirmProduction] = useState(false)
  const [confirmUnlink, setConfirmUnlink] = useState(false)
  const [projects, setProjects] = useState<Array<{ name: string; subdomain: string }>>([])
  const refresh = useCallback(async () => {
    const result = await optional(api.projectCloudflare(project.id))
    setUnavailable(result === null); setState(result)
  }, [project.id])
  useEffect(() => { void refresh().catch((e) => setError(errMsg(e))) }, [refresh])
  useEffect(() => {
    if (!state?.connected || state.linked) return
    void api.cloudflareProjects().then(setProjects).catch((e) => setError(errMsg(e)))
  }, [state?.connected, state?.linked])
  useEffect(() => {
    if (!state?.deployments.some((d) => !['success', 'failure', 'canceled'].includes(d.status))) return
    const timer = window.setInterval(() => { void refresh().catch((e) => setError(errMsg(e))) }, 5000)
    return () => window.clearInterval(timer)
  }, [state?.deployments, refresh])
  const perform = async (work: () => Promise<unknown>) => {
    setBusy(true); setError(''); setNote('')
    try { await work(); await refresh(); onChanged?.() }
    catch (e) { setError(errMsg(e)) }
    finally { setBusy(false) }
  }
  const deploy = (production: boolean) => perform(async () => {
    setConfirmProduction(false)
    const row = await api.deployCloudflare(project.id, { production, directory: directory.trim() })
    setNote(`${row.environment} deployment: ${row.status}${row.url ? ` — ${row.url}` : ''}`)
  })
  return <section className="deploy-tab cf-panel">
    <div className="cf-row"><h3>Cloudflare Pages</h3><span className="spacer" /><button className="btn btn-xs" disabled={busy} onClick={() => void perform(refresh)}>Refresh</button></div>
    <p className="muted">Publish a built static website to Cloudflare. Existing Vercel projects can also link here. Server functions and Vercel-specific features need adaptation before moving hosts.</p>
    {error || state?.error ? <p className="error" role="alert">{error || state?.error}</p> : null}
    {note ? <p role="status">{note}</p> : null}
    {busy ? <p role="status">Working with Cloudflare… A first deployment also downloads Wrangler.</p> : null}
    {unavailable ? <p>Restart GrokPot to load Cloudflare hosting support.</p> : !state ? <p>Loading…</p> : !state.connected ? <button className="btn btn-primary" onClick={onOpenSettings}>Connect Cloudflare</button> : <>
      <label className="field"><span>Build-output folder</span><input className="input mono" aria-label="Build-output folder" value={directory} disabled={busy} onChange={(e) => setDirectory(e.target.value)} /></label>
      <p className="muted small">Relative to the linked repository, or the project workspace when no repository is linked. Build first, then enter a folder such as dist, out or frontend/dist. Use “.” for a plain HTML site.</p>
      {!state.linked ? <>
        <label className="check"><input type="checkbox" checked={create} disabled={busy} onChange={(e) => { setCreate(e.target.checked); setName('') }} /> Create a new Cloudflare Pages project</label>
        {create ? <input className="input" aria-label="Cloudflare project name" placeholder="Project name (optional)" value={name} disabled={busy} onChange={(e) => setName(e.target.value)} /> : <select className="input" aria-label="Existing Cloudflare project" value={name} disabled={busy} onChange={(e) => setName(e.target.value)}><option value="">Choose an existing Pages project</option>{projects.map((p) => <option key={p.name} value={p.name}>{p.name}</option>)}</select>}
        <button className="btn btn-primary" disabled={busy || (!create && !name)} onClick={() => void perform(() => api.linkCloudflare(project.id, { name, create, deploy_root: directory }))}>{create ? 'Create and link Cloudflare project' : 'Link Cloudflare project'}</button>
      </> : <>
        <div className="cf-row"><strong>{state.name}</strong><button className="btn btn-xs" onClick={() => void openExternal(`https://dash.cloudflare.com/${state.account_id}/pages/view/${encodeURIComponent(state.name)}`)}>Cloudflare dashboard</button></div>
        {state.url ? <p>Live: <button className="link" onClick={() => void openExternal(state.url)}>{state.url}</button></p> : null}
        <div className="cf-row"><button className="btn btn-primary" disabled={busy} onClick={() => void deploy(false)}>Deploy preview</button><button className="btn" disabled={busy} onClick={() => setConfirmProduction(true)}>Deploy production…</button><button className="btn" disabled={busy} onClick={() => setConfirmUnlink(true)}>Unlink…</button></div>
        {confirmProduction ? <div role="alert"><p>Publish the build in “{directory}” to {state.name}’s production site and custom domains?</p><button className="btn btn-danger" disabled={busy} onClick={() => void deploy(true)}>Publish to production</button> <button className="btn" disabled={busy} onClick={() => setConfirmProduction(false)}>Cancel</button></div> : null}
        {confirmUnlink ? <div><p>Remove this local link? The hosted Cloudflare site stays online.</p><button className="btn" disabled={busy} onClick={() => void perform(async () => { await api.unlinkCloudflare(project.id); setConfirmUnlink(false) })}>Remove link</button> <button className="btn" onClick={() => setConfirmUnlink(false)}>Cancel</button></div> : null}
        <h4>Deployments</h4>
        {state.deployments.length ? <div className="cf-table"><table className="table"><thead><tr><th>Target</th><th>Status</th><th>URL</th></tr></thead><tbody>{state.deployments.map((d) => <tr key={d.id}><td>{d.environment}</td><td>{d.stage}: {d.status}</td><td><button className="link" onClick={() => void openExternal(d.url)}>{d.url}</button></td></tr>)}</tbody></table></div> : <p className="muted">No deployments yet.</p>}
        <h4>Custom domains</h4>
        {state.domains.map((d) => <p key={d.name}>{d.name} — {d.status}</p>)}
        <div className="cf-row"><input className="input" aria-label="Cloudflare custom domain" placeholder="www.example.com" value={domain} disabled={busy} onChange={(e) => setDomain(e.target.value)} /><button className="btn" disabled={busy || !domain.trim()} onClick={() => void perform(async () => { await api.addCloudflareDomain(project.id, domain.trim()); setDomain('') })}>Add domain</button></div>
        <p className="muted small">After adding a domain, complete its DNS setup in Cloudflare. The domain status above shows activation.</p>
        <button className="link" onClick={() => void openExternal('https://developers.cloudflare.com/pages/configuration/custom-domains/')}>Cloudflare domain setup guide</button>
      </>}
    </>}
  </section>
}
