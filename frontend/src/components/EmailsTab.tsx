import { useCallback, useEffect, useRef, useState } from 'react'
import { api, errMsg } from '../api'
import type { Agent, EmailAccount, EmailState, ModelsResponse } from '../types'
import { ModelPicker } from './ModelPicker'
import { SkillsRow } from './SkillsRow'
import { ToolsRow } from './ToolsRow'
import { useConfirm } from './ConfirmDialog'
import type { SettingsTarget } from './settings/SettingsModal'
import './emails.css'

export function EmailsTab({ models, agents, onOpenSettings, onSetupProvider, onModelsChanged, addLoginTarget }: {
  models: ModelsResponse | null
  agents: Agent[]
  onOpenSettings: (target: SettingsTarget) => void
  onSetupProvider: (id: string) => void
  onModelsChanged: () => void
  addLoginTarget?: { agent: Agent; request: number } | null
}) {
  const [state, setState] = useState<EmailState | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [password, setPassword] = useState('')
  const [model, setModel] = useState('default')
  const [provider, setProvider] = useState<'proton' | 'gmail'>('proton')
  const [username, setUsername] = useState('')
  const [shared, setShared] = useState(true)
  const [loginEmail, setLoginEmail] = useState('')
  const [loginPassword, setLoginPassword] = useState('')
  const [loginUrl, setLoginUrl] = useState('')
  const [loginShared, setLoginShared] = useState(true)
  const loginEmailRef = useRef<HTMLInputElement>(null)
  const loginFormRef = useRef<HTMLFormElement>(null)
  const { confirm, dialog } = useConfirm()
  const refresh = useCallback(async () => {
    const next = await api.emailState()
    setState(next)
  }, [])

  useEffect(() => {
    let live = true
    let timer: ReturnType<typeof setTimeout>
    const poll = async () => {
      try {
        const next = await api.emailState()
        if (live) setState(next)
      } catch (e) { if (live) setError(errMsg(e)) }
      finally { if (live) timer = setTimeout(() => void poll(), 3000) }
    }
    void poll()
    return () => { live = false; clearTimeout(timer) }
  }, [])

  useEffect(() => {
    if (!addLoginTarget) return
    // A context-menu request should create a grant for that one agent by default,
    // not silently expose the credentials to every agent.
    setLoginShared(false)
    if (!state?.locked) {
      loginFormRef.current?.scrollIntoView({ block: 'center', behavior: 'smooth' })
      loginEmailRef.current?.focus()
    }
  }, [addLoginTarget, state?.locked])

  const act = async (action: () => Promise<unknown>) => {
    setBusy(true); setError('')
    try { await action(); await refresh() }
    catch (e) { setError(errMsg(e)) }
    finally { setBusy(false) }
  }
  const agent = state?.agent
  const signups = state?.signups ?? []
  const agentNames = new Map(agents.map((item) => [item.id, item.name]))
  const forget = (account: EmailAccount) => void (async () => {
    const ready = account.status === 'ready'
    const answer = await confirm({
      title: ready ? 'Remove saved login?' : 'Discard unfinished signup?',
      body: ready
        ? `Remove the saved username and password for ${account.username} from this computer? This does not delete the account at the provider.`
        : `Discard the unfinished signup for ${account.username}? Its saved password and progress are deleted, so it can no longer be retried. No account was created at the provider.`,
      confirmLabel: ready ? 'Remove saved login' : 'Discard signup', danger: true,
    })
    if (answer.ok) await act(() => api.removeEmail(account.id))
  })()
  const createReason = busy ? 'Finishing your previous request…'
    : !agent ? 'Set up the email agent above to create an address.'
    : state?.locked ? 'Create or unlock your vault above to save the new login securely.'
    : agent.paused ? 'Resume the email agent to create an address.'
    : state?.busy ? 'The email agent is working. Wait for it to finish or stop its active task.'
    : '' 
  return <section className="emails-pane">
    <header><h2>Email accounts</h2><p className="muted">Add an existing login from any email provider, or create a new Proton or Gmail address. Saved logins can be used by other agents.</p></header>
    {error ? <div className="request-error" role="alert">{error} <button className="btn btn-xs" onClick={() => void act(refresh)}>Retry</button></div> : null}
    {!state ? <p role="status">Loading email accounts…</p> : <>
      <section className="email-card">
        <h3>Email agent</h3>
        <label id="email-model-label" className="small muted">Model</label>
        <ModelPicker value={agent?.model || model} models={models} allowDefault allowAuto
          labelledBy="email-model-label" disabled={busy || state.busy}
          resolved={agent?.resolved_model} tier={agent?.recommended_tier}
          onSetupProvider={onSetupProvider} onModelsChanged={onModelsChanged}
          onChange={(value) => { if (agent) void act(() => api.patchAgent(agent.id, { model: value })); else setModel(value) }} />
        {agent ? <>
          <SkillsRow agent={agent} onChanged={() => void act(refresh)} onOpenSettings={onOpenSettings} />
          <ToolsRow agent={agent} onChanged={() => void act(refresh)} onOpenSettings={onOpenSettings} />
          <p className="muted small">{agent.name} handles account creation. Browser, saved-login tools, and built-in Gmail and Proton signup guidance are included; attach any additional skills here.</p>
        </> : <button className="btn btn-primary" disabled={busy} onClick={() => void act(() => api.setupEmailAgent(model))}>Set up email agent</button>}
      </section>
      <section className="email-card">
        <div className="email-heading"><h3>Saved logins</h3>{!state.locked ? <button className="btn btn-xs" disabled={busy} onClick={() => void act(() => api.lockEmails())}>Lock vault</button> : null}</div>
        {state.locked ? <form onSubmit={(e) => {
          e.preventDefault()
          const value = password; setPassword('')
          void act(() => api.unlockEmails(value))
        }}>
          <p className="muted small">{state.exists ? 'Unlock your email vault to create accounts or let agents use saved logins.' : 'Choose a vault password of at least 12 characters. Logins are encrypted on this computer; unlock the vault again after restarting GrokPot.'}</p>
          <label className="email-field">Vault password<input className="input" type="password" autoComplete={state.exists ? 'current-password' : 'new-password'} value={password} onChange={(e) => setPassword(e.target.value)} minLength={state.exists ? 1 : 12} maxLength={1024} required /></label>
          <button className="btn btn-primary" disabled={busy || !password}>{state.exists ? 'Unlock vault' : 'Create vault'}</button>
        </form> : <>
          <p className="muted small">Passwords are encrypted and filled directly on the provider’s site. They are never sent to the agent’s model.</p>
          <form ref={loginFormRef} className="email-add-login" onSubmit={(e) => {
            e.preventDefault()
            void act(async () => {
              await api.addEmailLogin({ email: loginEmail, password: loginPassword, login_url: loginUrl, shared: loginShared, ...(addLoginTarget ? { agent_id: addLoginTarget.agent.id } : {}) })
              setLoginEmail(''); setLoginPassword(''); setLoginUrl('')
            })
          }}>
            <h4>Add existing login</h4>
            {addLoginTarget ? <p role="status">Add a login for <strong>{addLoginTarget.agent.name}</strong>. It is private to this agent unless you share it below.</p> : null}
            <p className="muted small">Works with any provider. The HTTPS provider website limits where GrokPot may fill this password.</p>
            <label className="email-field">Email address<input ref={loginEmailRef} className="input" type="email" autoComplete="email" value={loginEmail} onChange={(e) => setLoginEmail(e.target.value)} maxLength={320} required /></label>
            <label className="email-field">Password<input className="input" type="password" autoComplete="current-password" value={loginPassword} onChange={(e) => setLoginPassword(e.target.value)} maxLength={1024} required /></label>
            <label className="email-field">Provider website (HTTPS)<input className="input" type="url" inputMode="url" placeholder="https://login.example.com" pattern="https://.*" value={loginUrl} onChange={(e) => setLoginUrl(e.target.value)} maxLength={2048} required /></label>
            <label className="small"><input type="checkbox" checked={loginShared} onChange={(e) => setLoginShared(e.target.checked)} /> {addLoginTarget ? 'Also let every other agent use this login' : 'Let other agents use this login'}</label>
            <button className="btn btn-primary" disabled={busy || !loginEmail || !loginPassword || !loginUrl}>Add saved login</button>
          </form>
          {state.accounts.length === 0 ? <p className="muted">No saved logins yet. Add an existing account above, or create and verify one below.</p> : <div className="email-accounts">{state.accounts.map((account) => <article key={account.id} className="email-account">
            <div className="email-heading"><strong>{account.username}</strong><span className="chip">Ready</span></div>
            <p className="small muted">Password saved · {account.provider === 'gmail' ? 'Gmail' : account.provider === 'proton' ? 'Proton' : account.provider_label || 'Other provider'} · {account.imported ? 'Added by you' : 'Verified in the inbox'}</p>
            {account.agent_ids?.length ? <p className="small muted">Assigned to {account.agent_ids.map((id) => agentNames.get(id) ?? `Agent ${id}`).join(', ')}{account.shared ? ' and shared with every agent' : ''}.</p> : null}
            <div className="email-heading"><label className="small"><input type="checkbox" checked={account.shared} disabled={busy} onChange={(e) => void act(() => api.shareEmail(account.id, e.target.checked))} /> Share this login with other agents</label>
              <button className="btn btn-xs" disabled={busy || state.busy} onClick={() => forget(account)}>Remove saved login</button>
            </div>
          </article>)}</div>}
        </>}
      </section>
      {!state.locked && signups.length > 0 ? <section className="email-card">
        <h3>Signups in progress</h3>
        <p className="muted small">Unfinished attempts, not accounts. Nothing here is confirmed to exist at the provider and other agents cannot use it. Each keeps its saved password, so Retry continues where it stopped.</p>
        <div className="email-accounts">{signups.map((account) => <article key={account.id} className="email-account">
          <div className="email-heading"><strong>{account.username}</strong><span className="chip">{account.status === 'draft' ? 'In progress' : 'Blocked'}</span></div>
          <p className="small muted">Not created yet · {account.provider === 'gmail' ? 'Gmail' : 'Proton'}{account.task_status ? ` · Task ${account.task_status}` : ''}</p>
          {account.blocker ? <p className="small">Autonomous signup could not continue: {account.blocker}</p> : null}
          <div className="email-heading">
            <button className="btn btn-xs btn-primary" disabled={busy || state.busy} onClick={() => void act(() => api.continueEmail(account.id))}>Retry</button>
            <button className="btn btn-xs" disabled={busy || state.busy} onClick={() => forget(account)}>Discard signup</button>
          </div>
        </article>)}</div>
      </section> : null}
      <section className="email-card">
        <h3>Create an email address</h3>
        <form onSubmit={(e) => { e.preventDefault(); void act(async () => { await api.createEmail({ provider, username, shared }); setUsername('') }) }}>
          <label className="email-field">Provider<select className="input" value={provider} onChange={(e) => setProvider(e.target.value as 'proton' | 'gmail')}><option value="proton">Proton</option><option value="gmail">Gmail</option></select></label>
          <label className="email-field">Preferred username (optional)<div className="email-heading"><input className="input" value={username} onChange={(e) => setUsername(e.target.value)} placeholder="Choose automatically" minLength={3} maxLength={64} pattern="[A-Za-z0-9][A-Za-z0-9._\-]{2,63}" /><span>@{provider === 'gmail' ? 'gmail.com' : 'proton.me'}</span></div></label>
          <label className="small"><input type="checkbox" checked={shared} onChange={(e) => setShared(e.target.checked)} /> Let other agents use this login once creation is verified</label>
          <p className="muted small">Your preferred username is tried first; if it is taken, the agent adds numeric suffixes and retries automatically. Leaving it blank uses a long random name. Signup runs in a background browser without opening a window and without your input. If the provider prevents autonomous creation, it reports the blocker. Only verified accounts are marked Ready.</p>
          <button className="btn btn-primary" disabled={!!createReason} aria-describedby="email-create-status">Create email address</button>
          <p id="email-create-status" className="small muted" role="status">{createReason || (signups.length ? 'Previous unfinished logins are kept for Retry. Creating a new address starts a fresh background browser session.' : '')}</p>
        </form>
      </section>
    </>}
    {dialog}
  </section>
}
