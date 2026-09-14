import "../cloudflare.css"
import { useEffect, useRef, useState } from 'react'
import { api, errMsg, optional } from '../../api'
import type { CloudflareStatus } from '../../types'
import { openExternal } from './ProviderConnect'

export function CloudflareBlock({ focus = false }: { focus?: boolean }) {
  const [status, setStatus] = useState<CloudflareStatus | null>(null)
  const [token, setToken] = useState('')
  const [account, setAccount] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [unavailable, setUnavailable] = useState(false)
  const root = useRef<HTMLDivElement>(null)
  useEffect(() => { void optional(api.cloudflareStatus()).then((s) => {
    setUnavailable(s === null); setStatus(s); setAccount(s?.account_id ?? '')
  }).catch((e) => setError(errMsg(e))) }, [])
  useEffect(() => { if (focus) root.current?.scrollIntoView({ block: 'center' }) }, [focus])
  const connect = async () => {
    setBusy(true); setError('')
    try { setStatus(await api.cloudflareConnect(token.trim(), account.trim())); setToken('') }
    catch (e) { setError(errMsg(e)) }
    finally { setBusy(false) }
  }
  const disconnect = async () => {
    setBusy(true); setError('')
    try { setStatus(await api.cloudflareDisconnect()); setToken(''); setAccount('') }
    catch (e) { setError(errMsg(e)) }
    finally { setBusy(false) }
  }
  return <div ref={root} className={`vc-block${focus ? ' vc-focus' : ''}`} data-block="cloudflare">
    <div className="cf-row"><h3>Cloudflare Pages</h3><span className="pill">{status?.verified ? 'Connected' : status?.configured ? 'Needs attention' : 'Not connected'}</span></div>
    <p className="muted">Host static websites on Cloudflare and publish preview or production builds from a project’s Deploy tab.</p>
    {unavailable ? <p>Restart GrokPot to load Cloudflare hosting support.</p> : <>
      <p className="muted small">Create an API token with Account → Cloudflare Pages → Edit for your account. Your token stays in local settings and is hidden from agents. Deployment uses Cloudflare’s official Wrangler client (Node.js 22+ and npm required), downloaded on first use.</p>
      <div className="cf-row"><button className="btn btn-xs" onClick={() => void openExternal('https://dash.cloudflare.com/profile/api-tokens')}>Create API token</button>
        <button className="btn btn-xs" onClick={() => void openExternal('https://developers.cloudflare.com/fundamentals/account/find-account-and-zone-ids/')}>Find account ID</button></div>
      <label className="field"><span>Cloudflare account ID</span><input className="input mono" aria-label="Cloudflare account ID" value={account} onChange={(e) => setAccount(e.target.value)} disabled={busy} autoComplete="off" /></label>
      <label className="field"><span>Cloudflare API token</span><input className="input" type="password" aria-label="Cloudflare API token" value={token} onChange={(e) => setToken(e.target.value)} disabled={busy} autoComplete="new-password" placeholder={status?.configured ? 'Paste a token to replace the connection' : 'Paste token'} /></label>
      <div className="cf-row"><button className="btn btn-primary" disabled={busy || !token.trim() || !account.trim()} onClick={() => void connect()}>{busy ? 'Working…' : 'Connect Cloudflare'}</button>
        {status?.configured ? <button className="btn" disabled={busy} onClick={() => void disconnect()}>Disconnect</button> : null}</div>
    </>}
    {error || status?.error ? <p role="alert" className="error">{error || status?.error}</p> : null}
  </div>
}
