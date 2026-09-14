import { useCallback, useEffect, useRef, useState } from 'react'
import { api, ApiError, errMsg } from '../../api'
import type { Agent, SocialAccount, SocialAuth, SocialProviderId, SocialState } from '../../types'
import { useConfirm } from '../ConfirmDialog'

/** Settings → Connected Accounts: social accounts agents may act through (mirrors the email vault). */

const PROVIDER_LABEL: Record<SocialProviderId, string> = { x: 'X (Twitter)', bluesky: 'Bluesky', mastodon: 'Mastodon', linkedin: 'LinkedIn', youtube: 'YouTube' }
const AUTH_LABEL: Record<SocialAuth, string> = { token: 'Access token', app_password: 'App password', oauth1: 'API keys', oauth2: 'Signed in with X' }
/** X connection choices offered in the form (the backend also accepts `token`). */
type XMode = 'oauth2' | 'oauth1' | 'token'
/** Inputs sit on their own line under the label instead of overflowing beside it. */
const INPUT = { display: 'block', width: '100%', boxSizing: 'border-box' } as const

const stateError = (e: unknown) =>
  e instanceof ApiError && e.status === 404
    ? 'Connected Accounts need a GrokPot backend restart to finish the update. Once current agent work is complete, restart GrokPot and reopen this tab.'
    : errMsg(e)

function accountUrl(a: SocialAccount): string {
  if (a.provider === 'x') return `https://x.com/${a.handle}`
  if (a.provider === 'bluesky') return `https://bsky.app/profile/${a.handle}`
  if (a.provider === 'youtube') return `https://www.youtube.com/channel/${encodeURIComponent(a.handle)}`
  if (a.provider === 'linkedin') return '' // OIDC member id is not a profile URL.
  return `${a.instance}/@${encodeURIComponent(a.handle)}`
}

export function AccountsTab({ agents, focusAgentId }: { agents: Agent[]; focusAgentId?: number }) {
  const [state, setState] = useState<SocialState | null>(null)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState(false)
  const [password, setPassword] = useState('')
  const [provider, setProvider] = useState<SocialProviderId>('bluesky')
  const [xMode, setXMode] = useState<XMode>('oauth2')
  const [instance, setInstance] = useState('')
  const [fields, setFields] = useState<Record<string, string>>({})
  const [grantIds, setGrantIds] = useState<number[]>(focusAgentId ? [focusAgentId] : [])
  const [signIn, setSignIn] = useState<{ url: string; redirect_uri: string; count: number } | null>(null)
  const { confirm, dialog } = useConfirm()
  const live = useRef(true)

  const load = useCallback(async () => {
    const next = await api.socialState()
    if (live.current) setState(next)
    return next
  }, [])
  useEffect(() => {
    live.current = true
    void load().catch((e) => { if (live.current) setError(stateError(e)) })
    return () => { live.current = false }
  }, [load])

  // While an X sign-in is open in the system browser, watch for the account to appear.
  useEffect(() => {
    if (!signIn) return
    const timer = setInterval(() => {
      void load().then((next) => {
        if (next.accounts.length > signIn.count) { setSignIn(null); setNotice('X account connected.') }
      }).catch(() => { /* keep polling; the visible error comes from user actions */ })
    }, 3000)
    return () => clearInterval(timer)
  }, [signIn, load])

  const run = async (action: () => Promise<unknown>, message = '') => {
    setBusy(true); setError(''); setNotice('')
    try { await action(); await load(); if (message) setNotice(message) } catch (e) { setError(stateError(e)) } finally { setBusy(false) }
  }

  const field = (key: string, label: string, opts: { secret?: boolean; placeholder?: string; hint?: string; optional?: boolean } = {}) => (
    <label className="lbl" key={key} htmlFor={`social-${key}`} style={{ display: 'block' }}>
      {label}
      <input id={`social-${key}`} className="input" style={INPUT} type={opts.secret ? 'password' : 'text'} autoComplete="off" spellCheck={false}
        placeholder={opts.placeholder} maxLength={4096} required={!opts.optional} value={fields[key] ?? ''}
        onChange={(e) => setFields((f) => ({ ...f, [key]: e.target.value }))} />
      {opts.hint ? <span className="muted small" style={{ display: 'block' }}>{opts.hint}</span> : null}
    </label>
  )

  const creating = state !== null && !state.exists
  const unlocked = state !== null && state.exists && !state.locked
  const toggleGrant = (id: number, on: boolean) => setGrantIds((ids) => (on ? [...new Set([...ids, id])] : ids.filter((x) => x !== id)))

  const submit = async () => {
    if (provider === 'x' && xMode === 'oauth2') {
      const count = state?.accounts.length ?? 0
      await run(async () => {
        const started = await api.startXSignIn({ client_id: fields.client_id ?? '', client_secret: fields.client_secret || undefined, agent_ids: grantIds })
        setSignIn({ ...started, count })
        window.open(started.url, '_blank', 'noopener')
      })
      return
    }
    const auth: SocialAuth = provider === 'x' ? xMode : provider === 'bluesky' ? 'app_password' : 'token'
    await run(async () => {
      const account = await api.connectSocial({ provider, auth, instance, credentials: fields, agent_ids: grantIds })
      setFields({}); setInstance('')
      setNotice(`Connected @${account.handle} (${PROVIDER_LABEL[account.provider]}).`)
    })
  }

  const sortedAgents = [...agents].sort((a, b) => Number(b.id === focusAgentId) - Number(a.id === focusAgentId))

  return <div className="stack">
    <h3>Connected Accounts</h3>
    <p className="muted small">Let agents read and post through your social accounts — X, Bluesky, Mastodon, LinkedIn and YouTube. Supported actions vary by provider. Credentials are encrypted with a vault password and unlock for one app session. Posting, replying and deleting always wait for your approval; reading does not.</p>
    {error && <p className="error" role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {!state && <>{!error && <p role="status">Loading connected accounts…</p>}
      <button type="button" className="btn" disabled={busy} onClick={() => void run(load)}>Reload</button></>}

    {state && (creating || state.locked) && <form className="stack" onSubmit={(e) => { e.preventDefault(); const value = password; setPassword(''); void run(() => api.unlockSocial(value)) }}>
      <p className="muted small">{creating ? 'Choose a vault password of at least 12 characters. It cannot be recovered.' : 'Unlock the vault to see, add or remove connected accounts and let agents use them.'}</p>
      <label className="lbl" htmlFor="social-password">{creating ? 'Create vault password' : 'Vault password'}</label>
      <input id="social-password" className="input" style={INPUT} type="password" autoComplete={creating ? 'new-password' : 'current-password'} minLength={creating ? 12 : 1} maxLength={1024} required disabled={busy} value={password} onChange={(e) => setPassword(e.target.value)} />
      <button className="btn btn-primary" disabled={busy || !password}>{creating ? 'Create vault' : 'Unlock vault'}</button>
    </form>}

    {unlocked && <>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
        <h3 style={{ margin: 0 }}>Accounts</h3>
        <button type="button" className="btn btn-xs" disabled={busy} onClick={() => void run(api.lockSocial, 'Vault locked.')}>Lock vault</button>
      </div>
      {state.accounts.length === 0 ? <p className="muted">No accounts connected yet.</p> : state.accounts.map((a) => <article key={a.id} className="social-account" data-account-id={a.id} style={{ borderTop: '1px solid var(--line)', padding: '12px 0' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <strong>@{a.handle}</strong>
          <span className="chip">{PROVIDER_LABEL[a.provider]}</span>
          <span className="muted small">{a.display_name ? `${a.display_name} · ` : ''}{a.provider === 'x' ? AUTH_LABEL[a.auth] : a.instance.replace('https://', '')}</span>
          {accountUrl(a) ? <a className="small" href={accountUrl(a)} target="_blank" rel="noreferrer">Open profile</a> : null}
          <span className="spacer" />
          <button type="button" className="btn btn-xs" disabled={busy} onClick={() => void (async () => {
            const answer = await confirm({ title: 'Remove connected account?', body: `Forget the saved credentials for @${a.handle}? Agents lose access immediately. Nothing is deleted at ${PROVIDER_LABEL[a.provider]}.`, confirmLabel: 'Remove account', danger: true })
            if (answer.ok) await run(() => api.removeSocial(a.id), `Removed @${a.handle}.`)
          })()}>Remove</button>
        </div>
        <p className="muted small">{state.providers.find((p) => p.id === a.provider)?.limitations}</p>
        <p className="muted small" style={{ margin: '6px 0 4px' }}>Agents allowed to use this account:</p>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '4px 16px' }}>
          {sortedAgents.length === 0 ? <span className="muted small">No agents yet.</span> : sortedAgents.map((agent) => <label key={agent.id} className="small" style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
            <input type="checkbox" disabled={busy} checked={a.agent_ids.includes(agent.id)} aria-label={`${agent.name} may use @${a.handle}`}
              onChange={(e) => void run(() => api.grantSocial(a.id, agent.id, e.target.checked), `${agent.name}: @${a.handle} ${e.target.checked ? 'enabled' : 'disabled'}.`)} />
            {agent.name}{agent.id === focusAgentId ? ' — selected agent' : ''}
          </label>)}
        </div>
      </article>)}

      <h3>Add an account</h3>
      <form className="stack" onSubmit={(e) => { e.preventDefault(); if (!busy) void submit() }}>
        <label className="lbl" htmlFor="social-provider">Network</label>
        <select id="social-provider" className="select" value={provider} disabled={busy} onChange={(e) => { setProvider(e.target.value as SocialProviderId); setFields({}); setInstance('') }}>
          {(state.providers.length ? state.providers.map((p) => p.id) : (['x', 'bluesky', 'mastodon'] as SocialProviderId[])).map((id) => <option key={id} value={id}>{PROVIDER_LABEL[id]}</option>)}
        </select>

        <p className="muted small">{state.providers.find((p) => p.id === provider)?.limitations}</p>
        {(['linkedin', 'youtube'] as SocialProviderId[]).includes(provider) && <>
          {field('access_token', 'User OAuth access token', { secret: true, hint: provider === 'linkedin'
            ? 'Use your LinkedIn developer app with Sign In using OpenID Connect and Share on LinkedIn products. Authorize openid, profile and w_member_social. Member id is checked on connection; posting permissions are checked by LinkedIn when used.'
            : 'Enable YouTube Data API v3 in your Google Cloud project. Authorize the channel with youtube.force-ssl for comment replies/deletion (youtube.readonly works for reads). An API key alone cannot identify your channel.' })}
          <p className="muted small">Obtain the token through your provider app’s OAuth consent flow. Tokens expire; reconnect to replace them. GrokPot does not create provider accounts or refresh these pasted tokens.</p>
          <a href={provider === 'linkedin' ? 'https://learn.microsoft.com/en-us/linkedin/shared/authentication/authorization-code-flow' : 'https://developers.google.com/youtube/v3/guides/authentication'} target="_blank" rel="noreferrer">Official authorization guide</a>
        </>}

        {provider === 'bluesky' && <>
          {field('identifier', 'Handle', { placeholder: 'you.bsky.social' })}
          {field('app_password', 'App password', { secret: true, hint: 'Create one in Bluesky → Settings → Privacy and security → App passwords. Never use your main password.' })}
          <label className="lbl" htmlFor="social-instance" style={{ display: 'block' }}>PDS server (optional)<input id="social-instance" className="input" style={INPUT} placeholder="https://bsky.social" value={instance} onChange={(e) => setInstance(e.target.value)} /></label>
        </>}

        {provider === 'mastodon' && <>
          <label className="lbl" htmlFor="social-instance" style={{ display: 'block' }}>Server<input id="social-instance" className="input" style={INPUT} placeholder="https://mastodon.social" required value={instance} onChange={(e) => setInstance(e.target.value)} /></label>
          {field('access_token', 'Access token', { secret: true, hint: 'On your server: Preferences → Development → New application with read and write scopes, then copy “Your access token”.' })}
        </>}

        {provider === 'x' && <>
          <fieldset style={{ border: 0, padding: 0, margin: 0 }}>
            <legend className="lbl">Connect with</legend>
            {(['oauth2', 'oauth1', 'token'] as XMode[]).map((mode) => <label key={mode} className="small" style={{ display: 'inline-flex', gap: 6, marginRight: 16 }}>
              <input type="radio" name="x-mode" value={mode} checked={xMode === mode} onChange={() => { setXMode(mode); setFields({}) }} />
              {mode === 'oauth2' ? 'Sign in with X (OAuth 2.0)' : mode === 'oauth1' ? 'API keys (OAuth 1.0a)' : 'OAuth 2.0 user access token'}
            </label>)}
          </fieldset>
          {xMode === 'oauth2' && <>
            {field('client_id', 'OAuth 2.0 Client ID', { hint: `From the X developer portal app (User authentication settings, Read and write, Web App). Add ${signIn?.redirect_uri ?? `${window.location.origin}/api/social/oauth/x/callback`} as a Callback URI.` })}
            {field('client_secret', 'Client secret (confidential clients only)', { secret: true, optional: true })}
          </>}
          {xMode === 'oauth1' && <>
            {field('api_key', 'API key', { secret: true })}
            {field('api_secret', 'API key secret', { secret: true })}
            {field('access_token', 'Access token', { secret: true })}
            {field('access_token_secret', 'Access token secret', { secret: true, hint: 'Generate under Keys and tokens with Read and write permissions.' })}
          </>}
          {xMode === 'token' && field('access_token', 'User access token', { secret: true, hint: 'An OAuth 2.0 user-context token with tweet.read, tweet.write and users.read; it is not refreshed automatically.' })}
          <p className="muted small">X API availability depends on scopes, access and usage limits. Errors report HTTP status and safe guidance; provider response bodies are withheld to protect credentials.</p>
        </>}

        <p className="muted small" style={{ marginBottom: 0 }}>Agents allowed to use it (you can change this later):</p>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '4px 16px' }}>
          {sortedAgents.map((agent) => <label key={agent.id} className="small" style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
            <input type="checkbox" checked={grantIds.includes(agent.id)} onChange={(e) => toggleGrant(agent.id, e.target.checked)} />{agent.name}
          </label>)}
        </div>
        <button className="btn btn-primary" disabled={busy}>{provider === 'x' && xMode === 'oauth2' ? 'Sign in with X' : 'Connect account'}</button>
        {signIn && <p className="small" role="status">Finish signing in in your browser. Waiting for X to send the account back… <a href={signIn.url} target="_blank" rel="noreferrer">Reopen sign-in</a> · <button type="button" className="btn btn-xs" onClick={() => setSignIn(null)}>Cancel</button></p>}
      </form>
    </>}
    {dialog}
  </div>
}
