import { ExtensionImportPanel } from './ExtensionImportPanel'
import { useCallback, useEffect, useMemo, useState } from 'react'
import { api, errMsg, optional } from '../../api'
import { Field, StatusPill } from './fields'
import { ago } from '../../format'
import {
  SKILL_TEMPLATE,
  normalizeSkills,
  skillTags,
  skillUsedBy,
  splitTags,
} from '../../skills'
import type { Agent, Skill, SkillProposal, SkillScope } from '../../types'

/** The editor form, shared by "+ New skill" and per-skill Edit (SPEC-v2 E5). */
function SkillForm({
  initial,
  onCancel,
  onDone,
}: {
  /** null → create. */
  initial: Skill | null
  onCancel: () => void
  onDone: (msg: string) => void
}) {
  const [name, setName] = useState(initial?.name ?? '')
  const [description, setDescription] = useState(initial?.description ?? '')
  const [tags, setTags] = useState(skillTags(initial ?? {}).join(', '))
  const [scope, setScope] = useState<SkillScope>(initial?.scope === 'all' ? 'all' : 'assigned')
  const [enabled, setEnabled] = useState(initial ? initial.enabled !== false : true)
  const [body, setBody] = useState(initial ? (initial.body ?? '') : SKILL_TEMPLATE)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  const save = async () => {
    setBusy(true)
    setErr(null)
    try {
      const common = {
        name: name.trim(),
        description: description.trim(),
        body,
        tags: splitTags(tags),
        scope,
      }
      if (initial) {
        await api.updateSkill(initial.slug, { ...common, enabled })
        onDone(`Saved “${common.name}”.`)
      } else {
        await api.createSkill(enabled ? common : { ...common, enabled: false })
        onDone(`Created “${common.name}”.`)
      }
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="inline-form">
      <div className="row-2">
        <input
          className="input"
          placeholder="Name — e.g. Web research"
          value={name}
          onChange={(e) => setName(e.target.value)}
          aria-label="Skill name"
        />
        <select
          className="select"
          value={scope}
          onChange={(e) => setScope(e.target.value as SkillScope)}
          aria-label="Scope"
        >
          <option value="assigned">Assigned agents only</option>
          <option value="all">All agents</option>
        </select>
      </div>

      <Field label="Description" hint="One line — this is what an agent reads when deciding to load it.">
        <input
          className="input"
          placeholder="What this skill is for"
          value={description}
          onChange={(e) => setDescription(e.target.value)}
        />
      </Field>

      <Field label="Tags" hint="Comma-separated.">
        <input
          className="input mono"
          placeholder="research, web"
          value={tags}
          onChange={(e) => setTags(e.target.value)}
        />
      </Field>

      <label className="toggle">
        <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />
        Enabled
      </label>

      <Field
        label="Instructions"
        hint={
          <>
            Markdown body of <code className="mono">SKILL.md</code> — front-matter is written for you
            from the fields above.
          </>
        }
      >
        <textarea
          className="input mono skill-body"
          rows={14}
          value={body}
          onChange={(e) => setBody(e.target.value)}
          placeholder={SKILL_TEMPLATE}
        />
      </Field>

      {initial?.slug ? (
        <div className="muted small">
          Slug <code className="mono">{initial.slug}</code>
          {initial.path ? (
            <>
              {' · '}
              <code className="mono">{initial.path}</code>
            </>
          ) : null}
        </div>
      ) : (
        <div className="muted small">The folder slug is derived from the name.</div>
      )}

      {err ? <div className="error small wrap">{err}</div> : null}

      <div className="row-right">
        <button className="btn btn-xs" onClick={onCancel}>
          Cancel
        </button>
        <button
          className="btn btn-xs btn-primary"
          disabled={busy || !name.trim() || !description.trim() || !body.trim()}
          onClick={() => void save()}
        >
          {initial ? 'Save skill' : 'Create skill'}
        </button>
      </div>
    </div>
  )
}

function countOf(v: unknown): number {
  if (Array.isArray(v)) return v.length
  const n = Number(v)
  return Number.isFinite(n) ? n : 0
}

// ---------------------------------------------------------------------------
// Skill proposals (SPEC-v3 §2)
// ---------------------------------------------------------------------------

const PROPOSAL_POLL_MS = 30_000

function asProposals(res: unknown): SkillProposal[] {
  const raw = Array.isArray(res)
    ? res
    : res && typeof res === 'object'
      ? ((res as { proposals?: unknown }).proposals ?? (res as { items?: unknown }).items ?? [])
      : []
  if (!Array.isArray(raw)) return []
  const out: SkillProposal[] = []
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue
    const o = item as Partial<SkillProposal>
    if (typeof o.id !== 'number') continue
    out.push({
      id: o.id,
      slug: typeof o.slug === 'string' ? o.slug : '',
      name: typeof o.name === 'string' && o.name ? o.name : (o.slug ?? `proposal ${o.id}`),
      description: typeof o.description === 'string' ? o.description : '',
      body: typeof o.body === 'string' ? o.body : '',
      rationale: o.rationale ?? null,
      proposed_by_agent_id: o.proposed_by_agent_id ?? null,
      proposed_by: o.proposed_by ?? null,
      project_id: o.project_id ?? null,
      status: o.status ?? 'pending',
      existing_slug: o.existing_slug ?? null,
      created_at: o.created_at ?? null,
      decided_at: o.decided_at ?? null,
    })
  }
  return out
}

function ProposalCard({
  proposal,
  agentName,
  busy,
  onAccept,
  onReject,
}: {
  proposal: SkillProposal
  agentName: string | null
  busy: boolean
  onAccept: (edits: { name: string; description: string; body: string } | undefined) => void
  onReject: () => void
}) {
  const [open, setOpen] = useState(false)
  const [name, setName] = useState(proposal.name)
  const [description, setDescription] = useState(proposal.description)
  const [body, setBody] = useState(proposal.body)

  const edited =
    name !== proposal.name || description !== proposal.description || body !== proposal.body
  const preview = proposal.body.split('\n').slice(0, 3).join('\n')

  return (
    <div className="f1-prop">
      <div className="f1-prop-head">
        <span className="strong">{proposal.name}</span>
        {proposal.slug ? <code className="muted small mono">{proposal.slug}</code> : null}
        {proposal.existing_slug ? (
          <span className="chip chip-warn" title={`Updates ${proposal.existing_slug}`}>
            update
          </span>
        ) : (
          <span className="chip">new skill</span>
        )}
        <span className="spacer" />
        <span className="muted small">
          {agentName ?? proposal.proposed_by ?? 'an agent'}
          {proposal.created_at ? ` · ${ago(proposal.created_at)}` : ''}
        </span>
      </div>

      <div className="muted small wrap">{proposal.description || 'No description.'}</div>
      {proposal.rationale ? (
        <div className="small wrap f1-prop-why">
          <span className="muted">Why: </span>
          {proposal.rationale}
        </div>
      ) : null}

      <button className="link-btn" onClick={() => setOpen((v) => !v)}>
        {open ? 'Hide instructions' : 'Review instructions'}
      </button>

      {open ? (
        <div className="inline-form">
          <div className="row-2">
            <input
              className="input"
              value={name}
              onChange={(e) => setName(e.target.value)}
              aria-label="Skill name"
            />
            <input
              className="input"
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              aria-label="Skill description"
            />
          </div>
          <textarea
            className="input mono skill-body"
            rows={12}
            value={body}
            onChange={(e) => setBody(e.target.value)}
            aria-label="Skill instructions"
          />
          <div className="muted small">
            {edited ? 'Your edits are what gets saved.' : 'Edit anything before accepting.'}
          </div>
        </div>
      ) : preview ? (
        <pre className="f1-prop-preview">{preview}</pre>
      ) : null}

      <div className="row-right">
        <button className="btn btn-xs btn-danger" disabled={busy} onClick={onReject}>
          Reject
        </button>
        <button
          className="btn btn-xs btn-primary"
          disabled={busy || !name.trim() || !body.trim()}
          onClick={() => onAccept(edited ? { name, description, body } : undefined)}
        >
          {edited ? 'Accept with edits' : 'Accept'}
        </button>
      </div>
    </div>
  )
}

function ProposalsBlock({
  skillsTick,
  pendingProposals,
  agents,
  onAccepted,
}: {
  skillsTick: number
  /** Bell count; a change means a `skill_proposal` event just arrived. */
  pendingProposals: number
  agents: Agent[]
  onAccepted: (msg: string) => void
}) {
  const [rows, setRows] = useState<SkillProposal[] | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    try {
      const res = await optional(api.skillProposals('pending'))
      if (res === null) {
        setUnavailable(true)
        setRows([])
        return
      }
      setUnavailable(false)
      setRows(asProposals(res).filter((p) => (p.status ?? 'pending') === 'pending'))
    } catch (e) {
      setErr(errMsg(e))
      setRows((cur) => cur ?? [])
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load, skillsTick, pendingProposals])

  // The websocket `skill_proposal` event lives in the app shell — it reaches this
  // tab as a `pendingProposals` change when it is wired up, and the tab polls
  // while it is open either way (SPEC-v3 §2).
  useEffect(() => {
    if (unavailable) return
    const id = window.setInterval(() => void load(), PROPOSAL_POLL_MS)
    return () => window.clearInterval(id)
  }, [load, unavailable])

  const names = useMemo(() => {
    const m = new Map<number, string>()
    for (const a of agents) m.set(a.id, a.name)
    return m
  }, [agents])

  const decide = async (p: SkillProposal, accept: boolean, edits?: { name: string; description: string; body: string }) => {
    setBusy(true)
    setErr(null)
    try {
      const res = accept
        ? await optional(api.acceptSkillProposal(p.id, edits))
        : await optional(api.rejectSkillProposal(p.id))
      if (res === null) {
        setErr('Deciding proposals needs a newer backend.')
        return
      }
      setRows((cur) => (cur ?? []).filter((x) => x.id !== p.id))
      onAccepted(accept ? `Accepted “${edits?.name ?? p.name}”.` : `Rejected “${p.name}”.`)
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  if (unavailable) {
    return (
      <div className="muted small">
        Skill proposals need a newer backend (no <code className="mono">/api/skills/proposals</code>).
      </div>
    )
  }

  const list = rows ?? []
  if (!list.length && !err) return null

  return (
    <div className="f1-prop-block">
      <div className="tab-head">
        <h3 className="section-title">
          Proposals{list.length ? ` (${list.length})` : ''}
        </h3>
        <span className="spacer" />
        <button className="btn btn-xs" disabled={busy} onClick={() => void load()}>
          Refresh
        </button>
      </div>
      <div className="hint">
        Agents propose reusable procedures after finishing work. Accepting writes a real skill.
      </div>
      {err ? <div className="error small wrap">{err}</div> : null}
      {list.map((p) => (
        <ProposalCard
          key={p.id}
          proposal={p}
          agentName={p.proposed_by_agent_id != null ? (names.get(p.proposed_by_agent_id) ?? null) : null}
          busy={busy}
          onAccept={(edits) => void decide(p, true, edits)}
          onReject={() => void decide(p, false)}
        />
      ))}
    </div>
  )
}

export function SkillsTab({
  skillsTick = 0,
  root: declaredRoot = null,
  agents = [],
  pendingProposals = 0,
}: {
  skillsTick?: number
  /** `state.settings.skills_root`; used in preference to guessing from a path. */
  root?: string | null
  /** Used to name the agent behind a skill proposal (SPEC-v3 §2). */
  agents?: Agent[]
  /** Pending-proposal count from the app shell; a change reloads the list. */
  pendingProposals?: number
}) {
  const [list, setList] = useState<Skill[] | null>(null)
  const [derivedRoot, setDerivedRoot] = useState<string | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const [adding, setAdding] = useState(false)
  const [importing, setImporting] = useState(false)
  const [editing, setEditing] = useState<string | null>(null)
  const [draft, setDraft] = useState<Skill | null>(null)
  const [confirming, setConfirming] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    setErr(null)
    try {
      const res = await optional(api.skills())
      if (res === null) {
        setUnavailable(true)
        setList([])
        return
      }
      const { list: rows, root: r } = normalizeSkills(res)
      setList(rows)
      setDerivedRoot(r)
      setUnavailable(false)
    } catch (e) {
      setErr(errMsg(e))
      setList((cur) => cur ?? [])
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load, skillsTick])

  const afterMutation = (msg: string) => {
    setNote(msg)
    setErr(null)
    setAdding(false)
    setImporting(false)
    setEditing(null)
    setDraft(null)
    void load()
  }

  const openEdit = async (s: Skill) => {
    if (editing === s.slug) {
      setEditing(null)
      setDraft(null)
      return
    }
    setEditing(s.slug)
    setDraft(null)
    setErr(null)
    // The list omits `body`; the detail endpoint carries it (SPEC-v2 E4).
    const full = await optional(api.skill(s.slug)).catch((e: unknown) => {
      setErr(errMsg(e))
      return null
    })
    if (!full || typeof full !== 'object') {
      setErr((cur) => cur ?? `Could not load the instructions for “${s.name}”.`)
      setDraft({ ...s, body: s.body ?? '' })
      return
    }
    setDraft({ ...s, ...full })
  }

  const guard = async (fn: () => Promise<void>) => {
    setBusy(true)
    setErr(null)
    try {
      await fn()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const toggleEnabled = (s: Skill, on: boolean) =>
    guard(async () => {
      await api.updateSkill(s.slug, { enabled: on })
      setNote(`${on ? 'Enabled' : 'Disabled'} “${s.name}”.`)
      await load()
    })

  const remove = (s: Skill) =>
    guard(async () => {
      await api.deleteSkill(s.slug)
      setConfirming(null)
      setNote(`Deleted “${s.name}”.`)
      await load()
    })

  const openFolder = (s: Skill) =>
    guard(async () => {
      const res = await optional(api.openSkillFolder(s.slug))
      if (res === null) setNote('Opening folders is unavailable on this backend.')
      else if (res.error) setErr(res.error)
      else setNote(`Opened ${res.path ?? s.path}.`)
    })

  const rescan = () =>
    guard(async () => {
      const res = await optional(api.rescanSkills())
      if (res === null) {
        setNote('Rescan is unavailable on this backend.')
        return
      }
      setNote(
        `Rescanned: ${countOf(res.added)} added, ${countOf(res.updated)} updated, ${countOf(
          res.removed,
        )} removed.`,
      )
      await load()
    })

  const rows = list ?? []
  const root = declaredRoot || derivedRoot

  return (
    <div className="tab-body">
      <ProposalsBlock
        skillsTick={skillsTick}
        pendingProposals={pendingProposals}
        agents={agents}
        onAccepted={(msg) => {
          setNote(msg)
          setErr(null)
          void load()
        }}
      />

      <div className="tab-head">
        <h3 className="section-title">Skills</h3>
        <button className="btn btn-xs" disabled={busy || unavailable} onClick={() => void guard(load)}>Refresh counts</button>
        <span className="spacer" />
        <button className="btn btn-xs" disabled={busy || unavailable} onClick={() => void rescan()}>
          Rescan
        </button>
        <button
          className="btn btn-xs"
          disabled={unavailable || importing}
          onClick={() => {
            setImporting((v) => !v)
            setAdding(false)
          }}
        >
          Browse repositories
        </button>
        <button
          className="btn btn-xs btn-primary"
          disabled={unavailable || importing}
          onClick={() => {
            setAdding((v) => !v)
            setImporting(false)
          }}
        >
          + New skill
        </button>
      </div>

      <div className="hint">
        A skill is a folder with <code className="mono">SKILL.md</code> — drop folders in and press
        Rescan.
        {root ? (
          <>
            {' '}
            Skills live in <code className="mono wrap">{root}</code>.
          </>
        ) : null}
      </div>

      {unavailable ? (
        <div className="muted small">
          This backend has no <code className="mono">/api/skills</code> yet — skills are unavailable.
        </div>
      ) : null}
      {err ? <div className="error small wrap">{err}</div> : null}
      {note && !err ? <div className="muted small wrap">{note}</div> : null}

      {adding ? <SkillForm initial={null} onCancel={() => setAdding(false)} onDone={afterMutation} /> : null}
      {importing ? <ExtensionImportPanel registry registryKind="skill" onCancel={() => setImporting(false)} onDone={afterMutation} /> : null}

      {list === null ? (
        <div className="muted small">Loading skills…</div>
      ) : rows.length === 0 && !unavailable ? (
        <div className="empty small">
          No skills yet. Create one, choose Browse repositories to find public skills, or drop a
          folder into the skills directory and press Rescan.
        </div>
      ) : null}

      <div className="skill-list">
        {rows.map((s) => {
          const tags = skillTags(s)
          const used = skillUsedBy(s)
          const all = s.scope === 'all'
          const on = s.enabled !== false
          return (
            <div className={`skill-card${on ? '' : ' skill-card-off'}`} key={s.slug}>
              <div className="skill-head">
                <span className="strong">{s.name || s.slug}</span>
                <span className="chip" title="Recorded skill loads and supporting-file reads across agents. Activity before tracking began is not included.">
                  {typeof s.use_count === 'number' ? `${s.use_count.toLocaleString()} ${s.use_count === 1 ? 'use' : 'uses'}` : 'Usage unavailable'}
                </span>
                <code className="muted small mono">{s.slug}</code>
                {s.version ? <span className="chip">v{s.version}</span> : null}
                <StatusPill
                  kind={all ? 'ok' : 'off'}
                  title={all ? 'Every agent gets this skill' : 'Only agents it is attached to'}
                >
                  {all ? 'all agents' : 'assigned'}
                </StatusPill>
                {s.source && s.source !== 'local' ? (
                  <span className="chip" title={s.source_url ?? undefined}>
                    {s.source}
                  </span>
                ) : null}
                <span className="spacer" />
                <label className="toggle" title="Enabled">
                  <input
                    type="checkbox"
                    checked={on}
                    disabled={busy}
                    onChange={(e) => void toggleEnabled(s, e.target.checked)}
                  />
                  Enabled
                </label>
              </div>

              <div className="skill-desc muted small wrap">{s.description || 'No description.'}</div>

              {tags.length ? (
                <div className="chip-row">
                  {tags.map((t) => (
                    <span className="chip chip-tag" key={t}>
                      {t}
                    </span>
                  ))}
                </div>
              ) : null}

              <div className="muted small wrap">
                {all
                  ? 'available to every agent (scope: all)'
                  : used.length
                    ? `assigned to ${used.length} agent${used.length === 1 ? '' : 's'} — ${used.join(', ')}`
                    : 'not assigned to any agents yet'}
              </div>

              {s.path ? (
                <code className="muted small mono ellipsis" title={s.path}>
                  {s.path}
                </code>
              ) : null}

              <div className="row-right">
                {confirming === s.slug ? (
                  <>
                    <span className="muted small">Delete “{s.name}” and its folder?</span>
                    <button className="btn btn-xs" onClick={() => setConfirming(null)}>
                      Cancel
                    </button>
                    <button
                      className="btn btn-xs btn-danger"
                      disabled={busy}
                      onClick={() => void remove(s)}
                    >
                      Confirm delete
                    </button>
                  </>
                ) : (
                  <>
                    <button
                      className="btn btn-xs btn-danger"
                      disabled={busy}
                      onClick={() => setConfirming(s.slug)}
                    >
                      Delete
                    </button>
                    <button className="btn btn-xs" disabled={busy} onClick={() => void openFolder(s)}>
                      Open folder
                    </button>
                    <button className="btn btn-xs" onClick={() => void openEdit(s)}>
                      {editing === s.slug ? 'Close' : 'Edit'}
                    </button>
                  </>
                )}
              </div>

              {editing === s.slug ? (
                draft ? (
                  <SkillForm
                    key={s.slug}
                    initial={draft}
                    onCancel={() => {
                      setEditing(null)
                      setDraft(null)
                    }}
                    onDone={afterMutation}
                  />
                ) : (
                  <div className="muted small">Loading instructions…</div>
                )
              ) : null}
            </div>
          )
        })}
      </div>
    </div>
  )
}
