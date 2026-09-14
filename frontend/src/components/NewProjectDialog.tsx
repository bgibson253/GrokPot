import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, errMsg, optional } from '../api'
import { normalizeSkills } from '../skills'
import { ProjectAgentCapabilities } from './ProjectAgentCapabilities'
import { AccountsTab } from './settings/AccountsTab'
import type {
  CloudflareStatus,
  GithubStatus,
  GuidedProjectCreate,
  Project,
  ProjectStarter,
  ProjectStarterAgent,
  SocialState,
  Skill,
  ToolCatalogue,
  VercelStatus,
} from '../types'

type Connection = 'github' | 'vercel' | 'cloudflare'

function connected(status: GithubStatus | VercelStatus | CloudflareStatus | null): boolean {
  return status?.configured === true && status.verified !== false
}

function agentSummary(starter: ProjectStarter): string {
  return [starter.lead, ...starter.agents].map((agent) => agent.name).join(' + ')
}

export function NewProjectDialog({
  onClose,
  onCreated,
  onOpenSettings,
  onBusyChange,
}: {
  onClose: () => void
  onCreated: (project: Project) => void
  onOpenSettings: (connection: Connection) => void
  onBusyChange?: (name: string | null) => void
}) {
  const [starters, setStarters] = useState<ProjectStarter[] | null>(null)
  const [starterId, setStarterId] = useState('website')
  const [customAgents, setCustomAgents] = useState<ProjectStarterAgent[]>([])
  const [capabilities, setCapabilities] = useState<{ skills: Skill[]; tools: ToolCatalogue } | null>(null)
  const [capabilitiesError, setCapabilitiesError] = useState('')
  const loadCapabilities = useCallback(async () => {
    setCapabilitiesError('')
    try {
      const [skills, tools] = await Promise.all([api.skills(), api.tools()])
      setCapabilities({ skills: normalizeSkills(skills).list, tools })
    } catch (e) { setCapabilitiesError(errMsg(e)) }
  }, [])
  const [social, setSocial] = useState<SocialState | null>(null)
  const [socialEnabled, setSocialEnabled] = useState(false)
  const [socialSetup, setSocialSetup] = useState(false)
  const [socialGrants, setSocialGrants] = useState<Record<string, string[]>>({})
  const [createdProject, setCreatedProject] = useState<Project | null>(null)
  const [creationNote, setCreationNote] = useState('')
  const [name, setName] = useState('')
  const [goal, setGoal] = useState('')
  const [referenceLinks, setReferenceLinks] = useState('')
  const [repo, setRepo] = useState('')
  const [branch, setBranch] = useState('')
  const [hosting, setHosting] = useState<'vercel' | 'cloudflare'>('vercel')
  const [cloudflare, setCloudflare] = useState<CloudflareStatus | null>(null)
  const [deploy, setDeploy] = useState(true)
  const [github, setGithub] = useState<GithubStatus | null>(null)
  const [vercel, setVercel] = useState<VercelStatus | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [checking, setChecking] = useState(false)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const dialogRef = useRef<HTMLDivElement | null>(null)

  const refreshConnections = useCallback(async () => {
    setChecking(true)
    try {
      const [gh, vc, accounts, cf] = await Promise.all([optional(api.githubStatus()).catch(() => null), optional(api.vercelStatus()).catch(() => null), optional(api.socialState()).catch(() => null), optional(api.cloudflareStatus()).catch(() => null)])
      setCloudflare(cf)
      setGithub(gh)
      setVercel(vc)
      setSocial(accounts)
    } catch {
      // Project creation remains useful when a service status check is offline.
    } finally {
      setChecking(false)
    }
  }, [])

  useEffect(() => {
    dialogRef.current?.focus()
    void optional(api.projectStarters())
      .then((rows) => {
        if (rows === null) {
          setUnavailable(true)
          setStarters([])
          return
        }
        setStarters(rows)
        setStarterId((current) =>
          rows.length && !rows.some((row) => row.id === current) ? rows[0].id : current,
        )
      })
      .catch((e: unknown) => {
        setErr(errMsg(e))
        setStarters([])
      })
    void refreshConnections()
    void loadCapabilities()
  }, [refreshConnections, loadCapabilities])

  const starter = useMemo(
    () => starters?.find((row) => row.id === starterId) ?? null,
    [starters, starterId],
  )
  const baseTeam = starter?.id === 'custom' ? customAgents : starter ? [starter.lead, ...starter.agents] : []
  const team = hosting === 'cloudflare' && deploy && starter?.id === 'website' ? baseTeam.map((a) => ({ ...a,
    skills: a.skills.filter((s) => s !== 'deploy-to-vercel'), tools: a.tools.map((t) => t === 'vercel' ? 'cloudflare' : t),
  })) : baseTeam
  const needsSocial = socialEnabled || (starter?.integrations.includes('social') ?? false)
  const needsGithub = starter?.integrations.includes('github') ?? false
  const needsVercel = starter?.integrations.includes('vercel') ?? false
  const githubReady = connected(github)
  const vercelReady = connected(vercel)

  useEffect(() => {
    if (!needsVercel) setDeploy(false)
    else setDeploy(true)
  }, [starterId, needsVercel])

  const create = async () => {
    if (createdProject) { onCreated(createdProject); return }
    if (!starter) return
    if (!team.length) { setErr('Choose at least one agent.'); return }
    if (socialSetup) { setErr('Finish account setup before creating the project.'); return }
    const grants = needsSocial ? Object.entries(socialGrants).filter(([, keys]) => keys.length).map(([account_id, agent_keys]) => ({ account_id, agent_keys })) : []
    if (grants.length && (!social || social.locked || grants.some((g) => !social.accounts.some((a) => a.id === g.account_id)))) {
      setErr('Unlock the social vault and refresh the selected accounts before creating.'); return
    }
    if (!name.trim()) {
      setErr('Give the project a name.')
      return
    }
    if (!goal.trim()) {
      setErr('Describe what the agents should deliver.')
      return
    }
    const referenceUrls = [...new Set(referenceLinks.split(/\r?\n/).map((url) => url.trim()).filter(Boolean))]
    if (referenceUrls.length > 20 || referenceUrls.some((value) => {
      try {
        const url = new URL(value)
        return !['http:', 'https:'].includes(url.protocol) || !url.hostname || Boolean(url.username || url.password) || value.length > 2048 || /\s/.test(value)
      } catch { return true }
    })) {
      setErr('Attach up to 20 valid HTTP or HTTPS website links, one per line, without login credentials.'); return
    }
    setBusy(true)
    onBusyChange?.(name.trim())
    setErr(null)
    const request: GuidedProjectCreate = {
      name: name.trim(),
      goal: goal.trim(),
      starter_id: starter.id,
      ...(starter.id === 'custom' ? { custom_agents: team.map(({ key, name, template, skills, disabled_tools, custom_tools }) => ({ key, name, template, skills, disabled_tools: disabled_tools ?? [], custom_tools: custom_tools ?? [] })) } : {}),
      social_accounts: grants,
      reference_urls: referenceUrls,
      ...(repo.trim() ? { repo_url: repo.trim(), repo_branch: branch.trim() || undefined } : {}),
      vercel: needsVercel && deploy && hosting === 'vercel',
      cloudflare: needsVercel && deploy && hosting === 'cloudflare',
    }
    try {
      const result = await api.createGuidedProject(request)
      if (result.social_note || result.cloudflare_note) { setCreatedProject(result); setCreationNote([result.social_note, result.cloudflare_note].filter(Boolean).join(" ")) }
      else onCreated(result)
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
      onBusyChange?.(null)
    }
  }

  return (
    <div
      className="modal-backdrop np-backdrop"
      onClick={(e) => {
        if (e.target === e.currentTarget && !busy) onClose()
      }}
    >
      <section
        ref={dialogRef}
        className="modal modal-wide np-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="np-title"
        tabIndex={-1}
        onKeyDown={(e) => {
          if (e.key === 'Escape' && !busy) onClose()
        }}
      >
        <div className="modal-head np-head">
          <div>
            <h2 id="np-title">Create an agent program</h2>
            <p>Pick a proven starting team. You can change its plan, agents, skills and tools afterward.</p>
          </div>
          <button className="btn btn-xs" onClick={onClose} disabled={busy}>Close</button>
        </div>

        {creationNote ? <div className="banner banner-warn" role="status">{creationNote} Open the created project; do not create it again.</div> : null}
        <fieldset className="modal-body np-body" disabled={busy || Boolean(createdProject)} style={{ border: 0, margin: 0, minWidth: 0 }}>
          {unavailable ? (
            <div className="banner banner-warn">
              Guided project creation needs the updated GrokPot backend. Restart GrokPot after the current work is ready.
            </div>
          ) : null}
          {err ? <div className="banner banner-err">{err}</div> : null}

          <section className="np-section" aria-labelledby="np-kind-title">
            <div className="np-section-head">
              <span className="np-step">1</span>
              <div><h3 id="np-kind-title">What are you creating?</h3><p>Each starter has a small team with clear ownership.</p></div>
            </div>
            {starters === null ? <div className="muted">Loading project starters…</div> : (
              <div className="np-starters">
                {starters.map((row) => (
                  <button
                    key={row.id}
                    type="button"
                    className={`np-starter${row.id === starterId ? ' np-starter-on' : ''}`}
                    aria-pressed={row.id === starterId}
                    onClick={() => {
                      setStarterId(row.id); setErr(null); setSocialGrants({})
                      if (row.id === 'custom' && !customAgents.length) setCustomAgents([row.lead])
                    }}
                  >
                    <span className="np-starter-icon" aria-hidden="true">{row.icon}</span>
                    <span className="np-starter-copy"><strong>{row.title}</strong><span>{row.description}</span></span>
                  </button>
                ))}
              </div>
            )}
          </section>

          {starter ? <>
            <section className="np-section" aria-labelledby="np-details-title">
              <div className="np-section-head">
                <span className="np-step">2</span>
                <div><h3 id="np-details-title">Name the outcome</h3><p>The team uses this as its shared definition of success.</p></div>
              </div>
              <div className="np-fields">
                <label htmlFor="np-name">Project name</label>
                <input id="np-name" className="input" autoFocus value={name} onChange={(e) => setName(e.target.value)} placeholder={`My ${starter.title}`} />
                <label htmlFor="np-goal">Goal and requirements</label>
                <textarea id="np-goal" className="input np-goal" value={goal} onChange={(e) => setGoal(e.target.value)} placeholder={starter.goal_placeholder} rows={4} />
              </div>
            </section>

            <section className="np-section" aria-labelledby="np-links-title">
              <h3 id="np-links-title">Attach websites and video references</h3>
              <p className="muted small" id="np-links-help">Add YouTube, Vimeo, TikTok or other website links, one per line (up to 20). Links are saved in the project goal and plan for the team to use. Connect a publishing account separately below.</p>
              <textarea className="input" aria-label="Website and video reference links" aria-describedby="np-links-help" value={referenceLinks} onChange={(e) => setReferenceLinks(e.target.value)} placeholder="https://www.youtube.com/watch?v=…" rows={3} />
            </section>

            <section className="np-section" aria-labelledby="np-team-title">
              <div className="np-section-head">
                <span className="np-step">3</span>
                <div><h3 id="np-team-title">{starter.id === 'custom' ? 'Choose your agents' : 'Review the starting team'}</h3><p>{starter.id === 'custom' ? 'The first selected agent also serves as project lead. Choose skills and tools for each agent below.' : `${agentSummary(starter)}. Skills are attached automatically; the planned toolkit becomes available as its services are connected.`}</p></div>
              </div>
              {starter.id === 'custom' ? <div className="np-chips">
                {(starter.agent_options ?? []).map((option) => <label className="check" key={option.key}>
                  <input type="checkbox" checked={customAgents.some((a) => a.key === option.key)} onChange={(e) => {
                    const checked = e.target.checked
                    setCustomAgents((rows) => checked ? [...rows, option] : rows.filter((a) => a.key !== option.key))
                    if (!checked) setSocialGrants((grants) => Object.fromEntries(Object.entries(grants).map(([id, keys]) => [id, keys.filter((key) => key !== option.key)])))
                  }} />{option.name}
                </label>)}
              </div> : null}
              <div className="np-team">
                {team.map((agent, index) => (
                  <article className="np-agent" key={agent.key}>
                    <div className="np-agent-title"><strong>{agent.name}</strong>{index === 0 ? <span className="pill">Lead</span> : null}</div>
                    {starter.id === 'custom' ? <input className="input" aria-label={`Name for ${agent.template}`} value={agent.name} maxLength={100} onChange={(e) => {
                      const value = e.target.value
                      setCustomAgents((rows) => rows.map((a) => a.key === agent.key ? { ...a, name: value } : a))
                    }} /> : null}
                    <p>{agent.role}</p>
                    {starter.id === 'custom' ? capabilities ? <ProjectAgentCapabilities
                      agent={agent} kind={index === 0 ? 'lead' : 'worker'} skills={capabilities.skills} tools={capabilities.tools}
                      onChange={(patch) => setCustomAgents((rows) => rows.map((row) => row.key === agent.key ? { ...row, ...patch } : row))}
                    /> : <p className="muted small">{capabilitiesError || 'Loading skills and tools…'}{capabilitiesError ? <button type="button" className="btn btn-xs" onClick={() => void loadCapabilities()}>Retry</button> : null}</p> : null}
                    <div className="np-chips" aria-label={`Skills and tools for ${agent.name}`}>
                      {agent.skills.map((skill) => <span className="chip np-skill" key={`skill-${skill}`}>Skill · {skill}</span>)}
                      {agent.tools.map((tool) => <span className="chip mono" key={tool}>{tool}</span>)}
                    </div>
                  </article>
                ))}
              </div>
            </section>

            <section className="np-section" aria-labelledby="np-social-title">
              <h3 id="np-social-title">Social and video accounts</h3>
              {!starter.integrations.includes('social') ? <label className="check"><input type="checkbox" checked={socialEnabled} onChange={(e) => setSocialEnabled(e.target.checked)} /> This project uses social accounts</label> : null}
              {needsSocial ? <>
                <p className="muted small">Choose which new agents may use each account. Connecting and assigning an account does not authorize posting. Every public action still needs approval.</p>
                <div className="np-inline">
                  <button type="button" className="btn btn-xs" onClick={() => setSocialSetup((value) => !value)}>{socialSetup ? 'Hide account setup' : 'Connect or unlock accounts'}</button>
                  <button type="button" className="btn btn-xs" disabled={checking} onClick={() => void refreshConnections()}>Refresh accounts</button>
                </div>
                {socialSetup ? <div className="np-connection">
                  <AccountsTab agents={[]} />
                  <p className="muted small">Choose the new project agents below after connecting. Existing account permissions are preserved.</p>
                  <button type="button" className="btn" onClick={() => { setSocialSetup(false); void refreshConnections() }}>Done connecting — refresh accounts</button>
                </div> : null}
                {!social ? <p className="muted small">Account status is unavailable. You can create the project without accounts and connect them later.</p>
                  : social.locked ? <p className="muted small">Unlock the vault to select accounts, or continue without accounts.</p>
                  : !social.accounts.length ? <p className="muted small">No accounts connected. Connect one above or add it later in Settings.</p>
                  : social.accounts.map((account) => <article className="np-connection" key={account.id}>
                    <strong>{account.display_name || account.handle} · {social.providers.find((p) => p.id === account.provider)?.label || account.provider}</strong>
                    <p className="muted small">{social.providers.find((p) => p.id === account.provider)?.limitations}</p>
                    <div className="np-chips">{team.map((agent) => <label className="check" key={agent.key}>
                      <input type="checkbox" aria-label={`${agent.name} may use ${account.handle}`} checked={(socialGrants[account.id] ?? []).includes(agent.key)} onChange={(e) => {
                        const checked = e.target.checked
                        setSocialGrants((grants) => ({ ...grants, [account.id]: checked ? [...new Set([...(grants[account.id] ?? []), agent.key])] : (grants[account.id] ?? []).filter((key) => key !== agent.key) }))
                      }} />{agent.name}
                    </label>)}</div>
                  </article>)}
                {Object.entries(socialGrants).some(([id, keys]) => keys.length && !social?.accounts.some((a) => a.id === id)) ? <button type="button" className="btn btn-xs" onClick={() => setSocialGrants({})}>Clear unavailable account selections</button> : null}
              </> : null}
            </section>

            {(needsGithub || needsVercel) ? (
              <section className="np-section" aria-labelledby="np-connect-title">
                <div className="np-section-head">
                  <span className="np-step">4</span>
                  <div><h3 id="np-connect-title">Connect delivery</h3><p>Credentials stay in GrokPot settings and are never placed in the project prompt.</p></div>
                  <button className="btn btn-xs" disabled={checking} onClick={() => void refreshConnections()}>{checking ? 'Checking…' : 'Refresh'}</button>
                </div>
                <div className="np-connections">
                  {needsGithub ? <article className="np-connection">
                    <div className="np-connection-title"><strong>GitHub</strong><span className={`pill ${githubReady ? 'pill-ok' : ''}`}>{githubReady ? `Connected${github?.login ? ` as @${github.login}` : ''}` : 'Not connected'}</span></div>
                    <p>Link an existing repository now, or leave this blank and connect one from the project’s Repo tab later.</p>
                    <div className="np-inline">
                      <input className="input mono" value={repo} onChange={(e) => setRepo(e.target.value)} placeholder="owner/repository (optional)" aria-label="GitHub repository" />
                      <input className="input mono np-branch" value={branch} onChange={(e) => setBranch(e.target.value)} placeholder="branch" aria-label="Repository branch" disabled={!repo.trim()} />
                      <button className="btn btn-xs" onClick={() => onOpenSettings('github')}>{githubReady ? 'Manage' : 'Set up GitHub'}</button>
                    </div>
                  </article> : null}
                  {needsVercel ? <article className="np-connection">
                    <label className="field"><span>Website hosting</span><select className="input" aria-label="Website hosting" value={hosting} onChange={(e) => setHosting(e.target.value as 'vercel' | 'cloudflare')}><option value="vercel">Vercel</option><option value="cloudflare">Cloudflare Pages</option></select></label>
                    {hosting === 'cloudflare' ? <>
                      <div className="np-connection-title"><strong>Cloudflare Pages</strong><span className="pill">{connected(cloudflare) ? 'Connected' : 'Not connected'}</span></div>
                      <p>Host a static website on Cloudflare. The agent will build the site and publish previews. Server features need Cloudflare adaptation.</p>
                      <div className="np-inline np-deploy-row"><label className="check"><input type="checkbox" checked={deploy} onChange={(e) => setDeploy(e.target.checked)} /> Create and link a Cloudflare project</label>
                        <button className="btn btn-xs" onClick={() => onOpenSettings('cloudflare')}>{connected(cloudflare) ? 'Manage' : 'Set up Cloudflare'}</button></div>
                      {deploy && !connected(cloudflare) ? <p className="muted small">You can create the project now and connect Cloudflare in Settings later.</p> : null}
                    </> : <>

                    <div className="np-connection-title"><strong>Vercel</strong><span className={`pill ${vercelReady ? 'pill-ok' : ''}`}>{vercelReady ? `Connected${vercel?.username ? ` as ${vercel.username}` : ''}` : 'Not connected'}</span></div>
                    <p>{repo.trim() ? 'GrokPot will create a Vercel project linked to this repository.' : 'GrokPot will create a Vercel project using file-based preview deployments.'}</p>
                    <div className="np-inline np-deploy-row">
                      <label className="check"><input type="checkbox" checked={deploy} onChange={(e) => setDeploy(e.target.checked)} /> Create and link a Vercel project</label>
                      <span className="spacer" />
                      <button className="btn btn-xs" onClick={() => onOpenSettings('vercel')}>{vercelReady ? 'Manage' : 'Set up Vercel'}</button>
                    </div>
                    {deploy && !vercelReady ? <div className="muted small">You can still create the agent program; it will record that Vercel needs connecting.</div> : null}
                    </>}
                  </article> : null}
                </div>
              </section>
            ) : null}
          </> : null}
        </fieldset>

        <div className="modal-foot np-foot">
          <span className="muted small">Creation writes plan v1, creates the team and assigns each agent a first task.</span>
          <span className="spacer" />
          <button className="btn" onClick={onClose} disabled={busy}>Cancel</button>
          <button className="btn btn-primary" disabled={!starter || busy || unavailable || (!createdProject && (socialSetup || !team.length))} onClick={() => void create()}>
            {busy ? <><span className="spinner" /> Creating and planning…</> : createdProject ? 'Open created project' : 'Create project'}
          </button>
        </div>
      </section>
    </div>
  )
}
