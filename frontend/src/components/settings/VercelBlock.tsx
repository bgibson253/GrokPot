import { useCallback, useEffect, useRef, useState } from 'react'
import { api, errMsg, optional } from '../../api'
import { StatusPill } from './fields'
import { openExternal } from './ProviderConnect'
import type { VercelStatus, VercelTeam } from '../../types'

/** SPEC-v3 §32.1 — where a personal access token is minted. */
export const VERCEL_TOKEN_URL = 'https://vercel.com/account/tokens'

const REJECTED =
  'Vercel rejected that token — it must start with vcp_ and have access to the team you pick.'

/** How long the block glows after a deep link lands on it. */
const FOCUS_MS = 1800

/** Heuristic: does this look like a pasted Vercel token rather than a half-typed one? */
export function looksLikeToken(v: string): boolean {
  const t = v.trim()
  if (!t || /\s/.test(t)) return false
  return t.startsWith('vcp_') || t.startsWith('vca_') || t.length >= 24
}

function teamLabel(t: VercelTeam): string {
  const name = (t.name ?? '').trim()
  const slug = (t.slug ?? '').trim()
  if (name && slug && name !== slug) return `${name} (${slug})`
  return name || slug || t.id
}

/**
 * SPEC-v3 §32.5 — Settings ▸ General ▸ **Vercel**: one paste connects the
 * account, a Scope select picks the team, Disconnect forgets the token. Mirrors
 * `GithubBlock` so the two read alike.
 */
export function VercelBlock({ focus = false }: { focus?: boolean }) {
  const [status, setStatus] = useState<VercelStatus | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [pasting, setPasting] = useState(false)
  const [token, setToken] = useState('')
  const [checking, setChecking] = useState(false)
  const [waiting, setWaiting] = useState(false)
  const [confirming, setConfirming] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const [glow, setGlow] = useState(false)
  const inputRef = useRef<HTMLInputElement | null>(null)
  const rootRef = useRef<HTMLDivElement | null>(null)
  const timer = useRef<number | null>(null)

  // The paste debounce must not fire after the tab is closed.
  useEffect(
    () => () => {
      if (timer.current != null) window.clearTimeout(timer.current)
      timer.current = null
    },
    [],
  )

  const load = useCallback(async (quiet = true) => {
    if (!quiet) setChecking(true)
    setErr(null)
    try {
      const res = await optional(api.vercelStatus())
      if (res === null) {
        setUnavailable(true)
        setStatus(null)
        return
      }
      setUnavailable(false)
      setStatus(res)
      if (!quiet) {
        setNote(
          res.configured
            ? res.verified === false
              ? null
              : `Verified as ${res.username ?? '—'}.`
            : 'No token stored.',
        )
      }
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setChecking(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  // Deep link (Deploy tab → "Connect Vercel"): bring the block into view and
  // glow briefly so the eye lands on it among the other General sections.
  useEffect(() => {
    if (!focus) return
    const el = rootRef.current
    el?.scrollIntoView({ block: 'center' })
    setGlow(true)
    const t = window.setTimeout(() => setGlow(false), FOCUS_MS)
    return () => window.clearTimeout(t)
  }, [focus])

  const tokenPage = status?.token_page || VERCEL_TOKEN_URL

  const submit = useCallback(async (value: string) => {
    setChecking(true)
    setErr(null)
    setNote(null)
    try {
      const res = await optional(api.vercelConnect(value.trim()))
      if (res === null) {
        setUnavailable(true)
        return
      }
      if (res.verified) {
        setStatus((cur) => ({
          ...(cur ?? {}),
          configured: true,
          verified: true,
          username: res.username ?? null,
          email: res.email ?? null,
          teams: res.teams ?? [],
          // A fresh token starts on the personal account until a scope is picked.
          team_id: '',
          team_slug: '',
          error: null,
        }))
        setToken('')
        setPasting(false)
        setWaiting(false)
        setNote(`Connected as ${res.username ?? '—'}.`)
      } else {
        setErr(res.error || REJECTED)
      }
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setChecking(false)
    }
  }, [])

  const onTokenChange = (v: string) => {
    setToken(v)
    if (timer.current != null) window.clearTimeout(timer.current)
    if (looksLikeToken(v)) timer.current = window.setTimeout(() => void submit(v), 500)
  }

  const connect = () => {
    setPasting(true)
    setWaiting(true)
    setErr(null)
    setNote(null)
    void openExternal(tokenPage)
    window.setTimeout(() => inputRef.current?.focus(), 50)
  }

  const pickTeam = async (teamId: string) => {
    const team =
      (status?.teams ?? []).find((t) => t.id === teamId) ??
      // The fallback option: a team the token is scoped to but cannot list.
      (teamId ? { id: teamId, slug: status?.team_slug ?? '', name: null } : null)
    setChecking(true)
    setErr(null)
    setNote(null)
    try {
      const res = await optional(api.vercelTeam(team?.id ?? '', team?.slug ?? ''))
      if (res === null) {
        setUnavailable(true)
        return
      }
      setStatus(res)
      setNote(
        team
          ? `Scope set to ${teamLabel(team)} — projects and deployments are read from that team.`
          : 'Scope set to your personal account.',
      )
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setChecking(false)
    }
  }

  const disconnect = async () => {
    setChecking(true)
    setErr(null)
    setNote(null)
    try {
      const res = await optional(api.vercelDisconnect())
      if (res === null) {
        setUnavailable(true)
        return
      }
      setStatus({ configured: false })
      setPasting(false)
      setConfirming(false)
      setNote('Token removed. Projects stay linked but nothing can deploy until a new token is pasted.')
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setChecking(false)
    }
  }

  const connected = status?.configured === true && status.verified !== false
  const teams = status?.teams ?? []
  const scope = status?.team_id ?? ''

  return (
    <div ref={rootRef} className={`vc-block${glow ? ' vc-focus' : ''}`} data-block="vercel">
      <div className="tab-head">
        <h3 className="section-title">Vercel</h3>
        <span className="spacer" />
        {status?.configured ? (
          <StatusPill kind={status.verified === false ? 'err' : 'ok'}>
            {status.verified === false ? 'rejected' : 'connected'}
          </StatusPill>
        ) : unavailable ? null : (
          <StatusPill kind="off">not connected</StatusPill>
        )}
      </div>

      {unavailable ? (
        <div className="muted small">
          This backend has no <code className="mono">/api/vercel</code> yet — deploying to Vercel
          needs a newer GrokPot.
        </div>
      ) : (
        <>
          <div className="gh-card">
            {connected ? (
              <div className="gh-ident">
                <span className="gh-avatar gh-avatar-blank" aria-hidden="true">
                  ▲
                </span>
                <span className="gh-who">
                  <span className="strong">Connected as {status?.username ?? '—'}</span>
                  {status?.email ? <span className="muted small">{status.email}</span> : null}
                </span>
                <span className="spacer" />
                <button className="btn btn-xs" disabled={checking} onClick={() => void load(false)}>
                  Re-verify
                </button>
                {confirming ? (
                  <>
                    <span className="muted small">Remove the token?</span>
                    <button className="btn btn-xs" onClick={() => setConfirming(false)}>
                      Cancel
                    </button>
                    <button
                      className="btn btn-xs btn-danger"
                      disabled={checking}
                      onClick={() => void disconnect()}
                    >
                      Disconnect
                    </button>
                  </>
                ) : (
                  <button
                    className="btn btn-xs btn-danger"
                    disabled={checking}
                    onClick={() => setConfirming(true)}
                  >
                    Disconnect
                  </button>
                )}
              </div>
            ) : (
              <div className="gh-ident">
                <span className="gh-avatar gh-avatar-blank" aria-hidden="true">
                  ▲
                </span>
                <span className="muted small wrap">
                  A personal access token lets GrokPot link projects to Vercel and deploy previews
                  and production builds on your behalf.
                </span>
                <span className="spacer" />
                {status?.configured ? (
                  <button
                    className="btn btn-xs btn-danger"
                    disabled={checking}
                    onClick={() => void disconnect()}
                  >
                    Remove
                  </button>
                ) : null}
                <button className="btn btn-xs btn-primary" onClick={connect}>
                  Connect Vercel ↗
                </button>
              </div>
            )}

            {connected ? (
              <div className="vc-scope">
                <label className="lbl" htmlFor="vc-scope">
                  Scope
                </label>
                <select
                  id="vc-scope"
                  className="select"
                  value={scope}
                  disabled={checking}
                  onChange={(e) => void pickTeam(e.target.value)}
                >
                  <option value="">
                    Personal account{status?.username ? ` (${status.username})` : ''}
                  </option>
                  {teams.map((t) => (
                    <option key={t.id} value={t.id}>
                      {teamLabel(t)}
                    </option>
                  ))}
                  {/* A team-scoped token lists no teams but still names one. */}
                  {scope && !teams.some((t) => t.id === scope) ? (
                    <option value={scope}>{status?.team_slug || scope}</option>
                  ) : null}
                </select>
              </div>
            ) : null}

            {status?.configured && status.verified === false ? (
              <div className="error small wrap">
                {status.error ?? 'Vercel rejected the stored token — connect a new one.'}
              </div>
            ) : null}

            {pasting || (status?.configured && status.verified === false) ? (
              <>
                {waiting ? (
                  <div className="connect-wait">
                    The Vercel token page is open in your browser. Create a token (full account
                    access, or scoped to the team your projects live in), copy it, then paste it
                    below — it is saved and verified automatically.
                  </div>
                ) : null}
                <div className="connect-row">
                  <input
                    ref={inputRef}
                    className="input mono"
                    type="password"
                    autoComplete="off"
                    spellCheck={false}
                    placeholder="Paste token (vcp_…)"
                    value={token}
                    onChange={(e) => onTokenChange(e.target.value)}
                    onPaste={(e) => {
                      const text = e.clipboardData.getData('text')
                      if (looksLikeToken(text)) {
                        e.preventDefault()
                        setToken(text.trim())
                        void submit(text)
                      }
                    }}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && token.trim()) void submit(token)
                    }}
                    aria-label="Vercel token"
                  />
                  <button
                    className="btn btn-xs"
                    onClick={() => void openExternal(tokenPage)}
                    title={tokenPage}
                  >
                    Open token page ↗
                  </button>
                </div>
              </>
            ) : null}

            {checking ? <div className="muted small">Talking to Vercel…</div> : null}
          </div>

          <div className="muted small wrap">
            Full-account tokens can act on every team; pick the team your projects live in.
          </div>

          {note && !err ? <div className="muted small wrap">{note}</div> : null}
          {err ? <div className="error small wrap">{err}</div> : null}
        </>
      )}
    </div>
  )
}
