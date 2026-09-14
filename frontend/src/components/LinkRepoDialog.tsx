import { useEffect, useRef, useState } from 'react'
import { api, errMsg, optional } from '../api'
import { openExternal } from './settings/ProviderConnect'
import { ago } from '../format'
import type { GithubRepoSummary, GithubStatus, ProjectRepo } from '../types'

/**
 * `owner/name` out of anything a person is likely to paste: `owner/name`,
 * `https://github.com/owner/name(.git)`, `git@github.com:owner/name.git`.
 * Returns `null` when the text is not a repository reference yet.
 */
export function parseRepoInput(raw: string): string | null {
  const t = raw.trim().replace(/\s+/g, '')
  if (!t) return null
  const url = /github\.com[/:]([A-Za-z0-9._-]+)\/([A-Za-z0-9._-]+?)(?:\.git)?(?:[/?#].*)?$/.exec(t)
  if (url) return `${url[1]}/${url[2]}`
  const direct = /^([A-Za-z0-9._-]+)\/([A-Za-z0-9._-]+?)(?:\.git)?$/.exec(t)
  if (direct) return `${direct[1]}/${direct[2]}`
  return null
}

type Mode = 'link' | 'create'

/**
 * SPEC-v3 §25/§26 (FG) — link a GitHub repository to a project, either by
 * pasting a URL / picking one of the user's repositories, or by creating a new
 * one on GitHub. Degrades to the paste field alone when GitHub is not connected
 * (or the backend has no `/api/github/*` yet).
 */
export function LinkRepoDialog({
  projectId,
  projectName,
  github,
  onClose,
  onLinked,
}: {
  projectId: number
  projectName?: string | null
  /** `null` = the GitHub endpoints are unavailable (older backend). */
  github: GithubStatus | null
  onClose: () => void
  onLinked: (repo: ProjectRepo | null) => void
}) {
  const connected = github?.configured === true
  const [mode, setMode] = useState<Mode>('link')
  const [url, setUrl] = useState('')
  const [branch, setBranch] = useState('')
  const [clone, setClone] = useState(true)
  const [query, setQuery] = useState('')
  const [repos, setRepos] = useState<GithubRepoSummary[] | null>(null)
  const [searching, setSearching] = useState(false)
  const [searchErr, setSearchErr] = useState<string | null>(null)
  const [newName, setNewName] = useState('')
  const [priv, setPriv] = useState(true)
  const [desc, setDesc] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const dialogRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    dialogRef.current?.focus()
  }, [])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  // "Your repositories" — only meaningful with a token; debounced while typing.
  useEffect(() => {
    if (!connected || mode !== 'link') return
    let live = true
    const q = query.trim()
    const timer = window.setTimeout(() => {
      setSearching(true)
      setSearchErr(null)
      void optional(api.githubRepos(q || undefined))
        .then((res) => {
          if (!live) return
          setRepos(res ?? [])
          if (res === null) setSearchErr('This backend cannot list your repositories yet.')
        })
        .catch((e: unknown) => {
          if (live) setSearchErr(errMsg(e))
        })
        .finally(() => {
          if (live) setSearching(false)
        })
    }, q ? 350 : 0)
    return () => {
      live = false
      window.clearTimeout(timer)
    }
  }, [connected, mode, query])

  const pick = (r: GithubRepoSummary) => {
    setUrl(r.full_name)
    setBranch(r.default_branch || '')
    setErr(null)
  }

  const link = async () => {
    const full = parseRepoInput(url)
    if (!full) {
      setErr('Enter a repository as owner/name, or paste its GitHub URL.')
      return
    }
    setBusy(true)
    setErr(null)
    try {
      const res = await optional(
        api.linkRepo(projectId, {
          repo_url: url.trim(),
          branch: branch.trim() || undefined,
          clone,
        }),
      )
      if (res === null) {
        setErr('Linking a repository needs a newer backend.')
        return
      }
      onLinked(res)
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const create = async () => {
    const name = newName.trim()
    if (!name) {
      setErr('Give the new repository a name.')
      return
    }
    setBusy(true)
    setErr(null)
    try {
      const res = await optional(
        api.createRepo(projectId, {
          name,
          private: priv,
          description: desc.trim() || undefined,
        }),
      )
      if (res === null) {
        setErr('Creating a repository needs a newer backend.')
        return
      }
      onLinked(res)
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const picked = parseRepoInput(url)
  const list = repos ?? []

  return (
    <div
      className="modal-backdrop"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div
        ref={dialogRef}
        className="modal"
        role="dialog"
        aria-modal="true"
        aria-label="Link a GitHub repository"
        tabIndex={-1}
      >
        <div className="modal-head">
          <h2>Repository{projectName ? ` for ${projectName}` : ''}</h2>
          <button className="btn btn-xs" onClick={onClose}>
            Close
          </button>
        </div>

        <div className="modal-body">
          <div className="tabs" role="tablist">
            <button
              role="tab"
              aria-selected={mode === 'link'}
              className={`tab${mode === 'link' ? ' tab-on' : ''}`}
              onClick={() => setMode('link')}
            >
              Link an existing repository
            </button>
            <button
              role="tab"
              aria-selected={mode === 'create'}
              className={`tab${mode === 'create' ? ' tab-on' : ''}`}
              onClick={() => setMode('create')}
            >
              Create a new repository
            </button>
          </div>

          {github === null ? (
            <div className="muted small">
              This backend has no <code className="mono">/api/github</code> yet — searching and
              creating repositories are unavailable.
            </div>
          ) : !connected ? (
            <div className="hint">
              No GitHub token yet. Settings ▸ General ▸ GitHub connects one — private repositories,
              pull requests and issues need it.
            </div>
          ) : null}

          {mode === 'link' ? (
            <>
              <div className="field-block">
                <label className="lbl" htmlFor="lrd-url">
                  Repository
                </label>
                <div className="field-ctl">
                  <input
                    id="lrd-url"
                    className="input mono"
                    placeholder="owner/name — or https://github.com/owner/name"
                    value={url}
                    spellCheck={false}
                    onChange={(e) => setUrl(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && picked) void link()
                    }}
                  />
                </div>
                {url.trim() && !picked ? (
                  <div className="muted small">
                    That does not look like a repository yet — use{' '}
                    <code className="mono">owner/name</code>.
                  </div>
                ) : null}
              </div>

              {connected ? (
                <>
                  <div className="tab-head">
                    <h3 className="section-title">Your repositories</h3>
                    <span className="spacer" />
                    <input
                      className="input input-xs repo-search"
                      placeholder="Search…"
                      value={query}
                      onChange={(e) => setQuery(e.target.value)}
                      aria-label="Search your repositories"
                    />
                  </div>
                  {searchErr ? <div className="error small wrap">{searchErr}</div> : null}
                  {repos === null && !searchErr ? (
                    <div className="muted small">Loading repositories…</div>
                  ) : null}
                  {repos !== null && list.length === 0 && !searchErr ? (
                    <div className="empty small">
                      {query.trim() ? 'Nothing matched that search.' : 'GitHub returned no repositories.'}
                    </div>
                  ) : null}
                  <div className="repo-pick-list">
                    {list.map((r) => (
                      <div
                        key={r.full_name}
                        className={`repo-pick-row${picked === r.full_name ? ' repo-pick-on' : ''}`}
                        role="button"
                        tabIndex={0}
                        onClick={() => pick(r)}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter' || e.key === ' ') {
                            e.preventDefault()
                            pick(r)
                          }
                        }}
                      >
                        <span className="repo-pick-main">
                          <span className="strong mono">{r.full_name}</span>
                          {r.private ? <span className="chip">private</span> : null}
                          <span className="chip chip-tag">{r.default_branch || 'main'}</span>
                          <span className="spacer" />
                          {r.pushed_at ? (
                            <span className="muted small">{ago(r.pushed_at)}</span>
                          ) : null}
                          <button
                            className="btn btn-xs btn-ghost"
                            title="Open on GitHub"
                            onClick={(e) => {
                              e.stopPropagation()
                              void openExternal(r.html_url)
                            }}
                          >
                            ↗
                          </button>
                        </span>
                        {r.description ? (
                          <span className="muted small wrap clamp-2">{r.description}</span>
                        ) : null}
                      </div>
                    ))}
                  </div>
                  {searching ? <div className="muted small">Searching…</div> : null}
                </>
              ) : null}

              <div className="row-2">
                <div className="field-block">
                  <label className="lbl" htmlFor="lrd-branch">
                    Branch
                  </label>
                  <div className="field-ctl">
                    <input
                      id="lrd-branch"
                      className="input mono"
                      placeholder="repository default"
                      value={branch}
                      spellCheck={false}
                      onChange={(e) => setBranch(e.target.value)}
                    />
                  </div>
                </div>
                <label className="toggle">
                  <input type="checkbox" checked={clone} onChange={(e) => setClone(e.target.checked)} />
                  Clone now
                </label>
              </div>
              <div className="muted small">
                The clone lands in the project workspace at <code className="mono">repo/</code>, so
                the agents’ file and shell tools can already reach it.
              </div>
            </>
          ) : (
            <>
              <div className="row-2">
                <div className="field-block">
                  <label className="lbl" htmlFor="lrd-name">
                    Name
                  </label>
                  <div className="field-ctl">
                    <input
                      id="lrd-name"
                      className="input mono"
                      placeholder="my-new-repo"
                      value={newName}
                      spellCheck={false}
                      onChange={(e) => setNewName(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' && newName.trim() && connected) void create()
                      }}
                    />
                  </div>
                </div>
                <label className="toggle">
                  <input type="checkbox" checked={priv} onChange={(e) => setPriv(e.target.checked)} />
                  Private
                </label>
              </div>
              <div className="field-block">
                <label className="lbl" htmlFor="lrd-desc">
                  Description
                </label>
                <div className="field-ctl">
                  <input
                    id="lrd-desc"
                    className="input"
                    placeholder="What this repository is for (optional)"
                    value={desc}
                    onChange={(e) => setDesc(e.target.value)}
                  />
                </div>
              </div>
              <div className="muted small">
                Created under {github?.login ? <code className="mono">{github.login}</code> : 'your account'}
                , then linked and cloned into this project.
              </div>
            </>
          )}

          {err ? <div className="error small wrap">{err}</div> : null}
        </div>

        <div className="modal-foot">
          <span className="spacer" />
          <button className="btn btn-xs" onClick={onClose}>
            Cancel
          </button>
          {mode === 'link' ? (
            <button
              className="btn btn-xs btn-primary"
              disabled={busy || !picked}
              onClick={() => void link()}
            >
              {busy ? 'Linking…' : 'Link'}
            </button>
          ) : (
            <button
              className="btn btn-xs btn-primary"
              disabled={busy || !newName.trim() || !connected}
              onClick={() => void create()}
              title={connected ? undefined : 'Connect GitHub in Settings ▸ General first'}
            >
              {busy ? 'Creating…' : 'Create & link'}
            </button>
          )}
        </div>
      </div>
    </div>
  )
}
