import { useCallback, useEffect, useState } from 'react'
import { api, errMsg, optional } from '../api'
import { openExternal } from './settings/ProviderConnect'
import { parseRepoInput } from './LinkRepoDialog'
import { ago, stamp } from '../format'
import type { RepoProgress } from '../hooks/useAppState'
import type {
  GithubStatus,
  Project,
  ProjectRepo,
  RepoCommit,
  RepoIssue,
  RepoPullRequest,
  RepoStatus,
} from '../types'

/** How often the tab re-reads the repo while a clone is running (SPEC-v3 §25). */
const POLL_MS = 5000

/** `owner/name` for display, falling back to whatever was stored. */
export function repoShortName(url?: string | null): string {
  if (!url) return ''
  return parseRepoInput(url) ?? url.replace(/^https?:\/\//, '').replace(/\.git$/, '')
}

/** `https://github.com/owner/name` for the "Open on GitHub" action. */
export function repoHtmlUrl(repoUrl?: string | null, fallback?: string | null): string | null {
  if (fallback) return fallback
  const full = parseRepoInput(repoUrl ?? '')
  return full ? `https://github.com/${full}` : null
}

/** `✓ clean · ↑2 ↓0` / `● 3 changes` — the working-copy half of the repo chip. */
export function repoStatusText(status?: RepoStatus | null): string {
  if (!status) return ''
  if (status.cloning) return 'cloning…'
  if (!status.cloned) return 'not cloned'
  const parts: string[] = []
  const dirty = status.dirty
  if (typeof dirty === 'number' && dirty > 0) {
    parts.push(`● ${dirty} change${dirty === 1 ? '' : 's'}`)
  } else if (dirty === true) {
    parts.push('● changes')
  } else {
    parts.push('✓ clean')
  }
  const ahead = Number(status.ahead ?? 0) || 0
  const behind = Number(status.behind ?? 0) || 0
  if (ahead || behind) parts.push(`↑${ahead} ↓${behind}`)
  return parts.join(' · ')
}

/** Whether a status describes an in-flight clone. */
export function isCloning(status?: RepoStatus | null): boolean {
  if (!status) return false
  if (status.cloning === true) return true
  return status.cloned === false && !status.error
}

function commitText(commit: RepoStatus['last_commit']): string {
  if (!commit) return ''
  if (typeof commit === 'string') return commit
  const sha = commit.sha ? commit.sha.slice(0, 7) : ''
  const line = [sha, commit.message].filter(Boolean).join(' ')
  return commit.author ? `${line} — ${commit.author}` : line
}

/** One list (commits / PRs / issues) with its own loader and refresh button. */
function useRepoList<T>(
  load: () => Promise<T[] | null>,
  enabled: boolean,
): { rows: T[] | null; err: string | null; busy: boolean; refresh: () => void } {
  const [rows, setRows] = useState<T[] | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const refresh = useCallback(() => {
    setBusy(true)
    setErr(null)
    void load()
      .then((res) => setRows(res ?? []))
      .catch((e: unknown) => setErr(errMsg(e)))
      .finally(() => setBusy(false))
  }, [load])

  useEffect(() => {
    if (enabled) refresh()
  }, [enabled, refresh])

  return { rows, err, busy, refresh }
}

function ListHead({
  title,
  count,
  busy,
  onRefresh,
}: {
  title: string
  count: number | null
  busy: boolean
  onRefresh: () => void
}) {
  return (
    <div className="tab-head">
      <h3 className="section-title">{title}</h3>
      {count != null ? <span className="muted small">{count}</span> : null}
      <span className="spacer" />
      <button
        className="btn btn-xs btn-ghost"
        disabled={busy}
        onClick={onRefresh}
        title={`Reload ${title.toLowerCase()}`}
        aria-label={`Reload ${title.toLowerCase()}`}
      >
        {busy ? '…' : '↻'}
      </button>
    </div>
  )
}

/**
 * SPEC-v3 §25/§26 (FG) — the project's **Repo** tab: working-copy status,
 * clone progress, commits, open pull requests and open issues.
 */
export function RepoTab({
  project,
  progress = null,
  github,
  onChanged,
  onLinkRepo,
}: {
  project: Project
  /** Live `repo_progress` lines for this project. */
  progress?: RepoProgress | null
  /** `null` = the GitHub endpoints are unavailable (older backend). */
  github: GithubStatus | null
  onChanged: () => void
  onLinkRepo: () => void
}) {
  const projectId = project.id
  const [repo, setRepo] = useState<ProjectRepo | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [loaded, setLoaded] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [confirmUnlink, setConfirmUnlink] = useState(false)
  const [deleteFiles, setDeleteFiles] = useState(false)

  const load = useCallback(async () => {
    try {
      const res = await optional(api.projectRepo(projectId))
      if (res === null) {
        setUnavailable(true)
        setRepo(null)
      } else {
        setUnavailable(false)
        setRepo(res.repo_url ? res : null)
      }
      setErr(null)
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setLoaded(true)
    }
  }, [projectId])

  useEffect(() => {
    void load()
  }, [load])

  const linked = Boolean(repo?.repo_url ?? project.repo_url)
  const cloning =
    progress?.status === 'cloning' || (linked && isCloning(repo?.status ?? project.repo_status))

  // While a clone runs the status changes without any event we could merge, so
  // the tab polls; every other read happens on mount and after an action.
  useEffect(() => {
    if (!cloning) return
    const timer = window.setInterval(() => void load(), POLL_MS)
    return () => window.clearInterval(timer)
  }, [cloning, load])

  const status = repo?.status ?? project.repo_status ?? null
  const cloned = status?.cloned === true
  const ghConnected = github?.configured === true

  const loadLog = useCallback(() => optional(api.repoLog(projectId, 20)), [projectId])
  const loadPrs = useCallback(() => optional(api.repoPrs(projectId)), [projectId])
  const loadIssues = useCallback(() => optional(api.repoIssues(projectId)), [projectId])

  const commits = useRepoList<RepoCommit>(loadLog, linked && cloned && !cloning)
  const prs = useRepoList<RepoPullRequest>(loadPrs, linked && ghConnected)
  const issues = useRepoList<RepoIssue>(loadIssues, linked && ghConnected)

  const pull = async () => {
    setBusy(true)
    setErr(null)
    setNote(null)
    try {
      const res = await optional(api.syncRepo(projectId))
      if (res === null) {
        setErr('Pulling needs a newer backend.')
        return
      }
      setRepo(res.repo_url ? res : null)
      setNote('Pulled.')
      commits.refresh()
      onChanged()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const unlink = async () => {
    setBusy(true)
    setErr(null)
    setNote(null)
    try {
      const res = await optional(api.unlinkRepo(projectId, deleteFiles))
      if (res === null) {
        setErr('Unlinking needs a newer backend.')
        return
      }
      setRepo(null)
      setConfirmUnlink(false)
      setDeleteFiles(false)
      setNote(deleteFiles ? 'Unlinked and the local clone was removed.' : 'Unlinked.')
      onChanged()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  if (unavailable && !linked) {
    return (
      <div className="empty">
        This backend has no <code className="mono">/api/projects/…/repo</code> yet — linking a GitHub
        repository needs a newer GrokPot.
      </div>
    )
  }

  if (!linked) {
    return (
      <div className="repo-empty">
        <div className="empty">
          {loaded
            ? 'No repository linked. Link one and the agents get git and GitHub tools on it.'
            : 'Loading…'}
        </div>
        <button className="btn btn-xs btn-primary" onClick={onLinkRepo}>
          Link repo…
        </button>
      </div>
    )
  }

  const url = repo?.repo_url ?? project.repo_url ?? ''
  const branch = repo?.branch ?? project.repo_branch ?? status?.branch ?? ''
  const htmlUrl = repoHtmlUrl(url, repo?.html_url ?? null)
  const last = commitText(status?.last_commit)

  return (
    <div className="repo-tab">
      <div className="card repo-card">
        <div className="repo-card-head">
          <span className="strong mono">{repoShortName(url)}</span>
          {branch ? <span className="chip chip-tag">{branch}</span> : null}
          <span className={`chip ${cloning ? 'chip-planning' : cloned ? 'chip-done' : 'chip-blocked'}`}>
            {cloning ? 'cloning' : cloned ? 'cloned' : 'not cloned'}
          </span>
          <span className="spacer" />
          <button className="btn btn-xs" disabled={busy || cloning || !cloned} onClick={() => void pull()}>
            {busy ? '…' : 'Pull'}
          </button>
          <button
            className="btn btn-xs"
            disabled={!htmlUrl}
            onClick={() => void openExternal(htmlUrl)}
            title={htmlUrl ?? undefined}
          >
            Open on GitHub ↗
          </button>
          <button className="btn btn-xs btn-ghost" disabled={busy} onClick={() => void load()} title="Re-read status">
            ↻
          </button>
        </div>

        <div className="repo-stats">
          <span className="repo-stat">
            <span className="muted small">state</span>
            <span>{repoStatusText(status) || '—'}</span>
          </span>
          <span className="repo-stat">
            <span className="muted small">ahead / behind</span>
            <span className="mono">
              ↑{Number(status?.ahead ?? 0) || 0} ↓{Number(status?.behind ?? 0) || 0}
            </span>
          </span>
          <span className="repo-stat">
            <span className="muted small">open PRs / issues</span>
            <span className="mono">
              {repo?.open_prs ?? prs.rows?.length ?? '—'} / {repo?.open_issues ?? issues.rows?.length ?? '—'}
            </span>
          </span>
          <span className="repo-stat">
            <span className="muted small">checked</span>
            <span className="muted small">{status?.checked_at ? ago(status.checked_at) : '—'}</span>
          </span>
        </div>

        {last ? (
          <div className="muted small wrap">
            last commit <span className="mono">{last}</span>
          </div>
        ) : null}
        {repo?.path ? (
          <div className="muted small mono ellipsis" title={repo.path}>
            {repo.path}
          </div>
        ) : null}
        {status?.error ? <div className="error small wrap">{status.error}</div> : null}

        <div className="repo-card-foot">
          <label className="toggle">
            <input
              type="checkbox"
              checked={deleteFiles}
              onChange={(e) => setDeleteFiles(e.target.checked)}
            />
            also delete the local clone
          </label>
          <span className="spacer" />
          {confirmUnlink ? (
            <>
              <button className="btn btn-xs" onClick={() => setConfirmUnlink(false)}>
                Cancel
              </button>
              <button className="btn btn-xs btn-danger" disabled={busy} onClick={() => void unlink()}>
                {deleteFiles ? 'Unlink & delete' : 'Confirm unlink'}
              </button>
            </>
          ) : (
            <button className="btn btn-xs btn-danger" disabled={busy} onClick={() => setConfirmUnlink(true)}>
              Unlink
            </button>
          )}
        </div>
      </div>

      {note && !err ? <div className="muted small wrap">{note}</div> : null}
      {err ? <div className="error small wrap">{err}</div> : null}

      {cloning || progress?.status === 'error' ? (
        <div className="card repo-progress">
          <div className="repo-card-head">
            {cloning ? <span className="spinner" /> : null}
            <span className="strong">{cloning ? 'Cloning…' : 'Clone failed'}</span>
            <span className="spacer" />
            {cloning ? (
              <span className="muted small">refreshing every {POLL_MS / 1000}s</span>
            ) : null}
          </div>
          {progress?.lines.length ? (
            <pre className="repo-log">{progress.lines.join('\n')}</pre>
          ) : (
            <div className="muted small">Waiting for git…</div>
          )}
        </div>
      ) : null}

      <ListHead
        title="Commits"
        count={commits.rows?.length ?? null}
        busy={commits.busy}
        onRefresh={commits.refresh}
      />
      {commits.err ? <div className="error small wrap">{commits.err}</div> : null}
      {!cloned ? (
        <div className="muted small">The clone has to finish before the log is available.</div>
      ) : commits.rows === null ? (
        <div className="muted small">Loading…</div>
      ) : commits.rows.length === 0 ? (
        <div className="empty small">No commits reported.</div>
      ) : (
        <div className="repo-list">
          {commits.rows.map((c) => (
            <div className="repo-row" key={c.sha}>
              <button
                className="link mono repo-sha"
                disabled={!htmlUrl}
                onClick={() => void openExternal(htmlUrl ? `${htmlUrl}/commit/${c.sha}` : null)}
                title="Open this commit on GitHub"
              >
                {c.sha.slice(0, 7)}
              </button>
              <span className="wrap clamp-2">{c.message}</span>
              <span className="spacer" />
              <span className="muted small">{c.author ?? ''}</span>
              <span className="muted small">{c.date ? stamp(c.date) : ''}</span>
            </div>
          ))}
        </div>
      )}

      <ListHead
        title="Open PRs"
        count={prs.rows?.length ?? null}
        busy={prs.busy}
        onRefresh={prs.refresh}
      />
      {prs.err ? <div className="error small wrap">{prs.err}</div> : null}
      {!ghConnected ? (
        <div className="muted small">
          {github === null
            ? 'This backend cannot read pull requests yet.'
            : 'Connect GitHub in Settings ▸ General to see pull requests.'}
        </div>
      ) : prs.rows === null ? (
        <div className="muted small">Loading…</div>
      ) : prs.rows.length === 0 ? (
        <div className="empty small">No open pull requests.</div>
      ) : (
        <div className="repo-list">
          {prs.rows.map((p) => (
            <div className="repo-row" key={p.number}>
              <button className="link mono repo-num" onClick={() => void openExternal(p.html_url)}>
                #{p.number}
              </button>
              <span className="wrap clamp-2">{p.title}</span>
              {p.draft ? <span className="chip">draft</span> : null}
              {p.head ? (
                <span className="chip chip-tag mono" title={`${p.head} → ${p.base ?? ''}`}>
                  {p.head}
                </span>
              ) : null}
              <span className="spacer" />
              <span className="muted small">{p.user ?? ''}</span>
              <span className="muted small">{p.updated_at ? ago(p.updated_at) : ''}</span>
            </div>
          ))}
        </div>
      )}

      <ListHead
        title="Open issues"
        count={issues.rows?.length ?? null}
        busy={issues.busy}
        onRefresh={issues.refresh}
      />
      {issues.err ? <div className="error small wrap">{issues.err}</div> : null}
      {!ghConnected ? (
        <div className="muted small">
          {github === null
            ? 'This backend cannot read issues yet.'
            : 'Connect GitHub in Settings ▸ General to see issues.'}
        </div>
      ) : issues.rows === null ? (
        <div className="muted small">Loading…</div>
      ) : issues.rows.length === 0 ? (
        <div className="empty small">No open issues.</div>
      ) : (
        <div className="repo-list">
          {issues.rows.map((i) => (
            <div className="repo-row" key={i.number}>
              <button className="link mono repo-num" onClick={() => void openExternal(i.html_url)}>
                #{i.number}
              </button>
              <span className="wrap clamp-2">{i.title}</span>
              {(i.labels ?? []).slice(0, 3).map((l) => (
                <span className="chip chip-tag" key={l}>
                  {l}
                </span>
              ))}
              <span className="spacer" />
              <span className="muted small">{i.user ?? ''}</span>
              <span className="muted small">{i.updated_at ? ago(i.updated_at) : ''}</span>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
