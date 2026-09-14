import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, errMsg, optional } from '../api'
import { ModelPicker } from './ModelPicker'
import { TierChip } from './StatusLight'
import { leadOf } from '../leads'
import { normalizeSkills } from '../skills'
import {
  TIERS,
  type Agent,
  type AgentTemplate,
  type ModelsResponse,
  type Project,
  type Skill,
  type Tier,
} from '../types'

/** The project a standing agent lands in when the user has none yet (§27). */
const GENERAL_PROJECT_GOAL = 'Standing agents that are not tied to a specific project.'

function asTemplates(res: unknown): AgentTemplate[] {
  const raw = Array.isArray(res)
    ? res
    : res && typeof res === 'object'
      ? ((res as { templates?: unknown }).templates ?? (res as { items?: unknown }).items ?? [])
      : []
  if (!Array.isArray(raw)) return []
  const out: AgentTemplate[] = []
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue
    const o = item as Partial<AgentTemplate>
    if (typeof o.id !== 'string' || !o.id) continue
    out.push({
      id: o.id,
      name: typeof o.name === 'string' && o.name ? o.name : o.id,
      role: typeof o.role === 'string' ? o.role : '',
      system_prompt: typeof o.system_prompt === 'string' ? o.system_prompt : '',
      recommended_tier: o.recommended_tier ?? 'standard',
      rationale: o.rationale ?? null,
      suggested_skills: Array.isArray(o.suggested_skills)
        ? o.suggested_skills.map((s) => String(s))
        : [],
      tools_note: o.tools_note ?? null,
      builtin: o.builtin === true,
    })
  }
  return out
}

/** Folder-safe id for a user-saved template. */
function slugify(name: string): string {
  return (
    name
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, '-')
      .replace(/^-+|-+$/g, '')
      .slice(0, 48) || 'template'
  )
}

/**
 * SPEC-v3 §12 — create an agent in a project by hand: pick a template, edit the
 * fields, choose a model and skills. Degrades to a plain form when the backend
 * has no `/api/templates` yet.
 *
 * v3.5 (§27): pass `projects` to get a project selector at the top, for the
 * "New agent…" entry in the tree's background menu — agents always live in a
 * project, so with none at all the dialog offers to create a "General" one.
 */
export function AddAgentDialog({
  projectId,
  projectName,
  project,
  projects,
  onProjectChange,
  models,
  onClose,
  onCreated,
  onSetupProvider,
  onModelsChanged,
}: {
  /** Null only while a project still has to be chosen or created. */
  projectId: number | null
  projectName?: string | null
  /**
   * v3.7 (§28): the project itself, when the caller has it — the "Project Lead"
   * switch needs to know whether it already has one, or is a general project.
   */
  project?: Project | null
  /** Given → a selector is shown; omitted → the project is fixed. */
  projects?: Project[] | null
  onProjectChange?: (projectId: number) => void
  models: ModelsResponse | null
  onClose: () => void
  onCreated: (agent: Agent | null) => void
  onSetupProvider?: (providerId: string) => void
  onModelsChanged?: () => void
}) {
  const [templates, setTemplates] = useState<AgentTemplate[] | null>(null)
  const [templatesGone, setTemplatesGone] = useState(false)
  const [skills, setSkills] = useState<Skill[] | null>(null)
  const [picked, setPicked] = useState<string | null>(null)

  const [name, setName] = useState('')
  const [role, setRole] = useState('')
  const [prompt, setPrompt] = useState('')
  const [tier, setTier] = useState<Tier>('standard')
  const [model, setModel] = useState('auto')
  const [chosenSkills, setChosenSkills] = useState<string[]>([])

  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const dialogRef = useRef<HTMLDivElement | null>(null)
  // The selector is controlled by the caller, but a project created from inside
  // the dialog has to take effect before the caller's state has caught up.
  const [override, setOverride] = useState<number | null>(null)

  const list = projects ?? null
  const activeId = override ?? projectId ?? list?.[0]?.id ?? null
  const activeProject =
    (list ? list.find((p) => p.id === activeId) : null) ??
    (project && project.id === activeId ? project : null)
  const activeName = activeProject?.name ?? projectName ?? null

  // v3.7 (§28): one lead per project, and a general project has none at all.
  const existingLead = leadOf(activeProject)
  const generalProject = activeProject?.is_general === true
  const leadHint = generalProject
    ? 'A general project holds standing agents and has no lead.'
    : existingLead
      ? `${existingLead.name} leads this project. You can choose another lead from an agent’s right-click menu.`
      : (activeProject?.agents?.length ?? 0) === 0
        ? 'The first agent also serves as lead while keeping its assigned work.'
        : 'Choose a lead from an agent’s right-click menu after creating it.'

  const pickProject = (id: number) => {
    setOverride(id)
    onProjectChange?.(id)
  }

  useEffect(() => {
    let live = true
    void optional(api.templates())
      .then((res) => {
        if (!live) return
        if (res === null) {
          setTemplatesGone(true)
          setTemplates([])
          return
        }
        setTemplates(asTemplates(res))
      })
      .catch((e: unknown) => {
        if (!live) return
        setErr(errMsg(e))
        setTemplates([])
      })
    void optional(api.skills())
      .then((res) => {
        if (!live) return
        setSkills(res === null ? [] : normalizeSkills(res).list)
      })
      .catch(() => {
        if (live) setSkills([])
      })
    return () => {
      live = false
    }
  }, [])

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

  const applyTemplate = useCallback((t: AgentTemplate) => {
    setPicked(t.id)
    setName(t.name)
    setRole(t.role)
    setPrompt(t.system_prompt)
    setTier(t.recommended_tier ?? 'standard')
    setChosenSkills(t.suggested_skills ?? [])
    setNote(null)
  }, [])

  const skillRows = useMemo(
    () => (skills ?? []).filter((s) => s.enabled !== false || chosenSkills.includes(s.slug)),
    [skills, chosenSkills],
  )

  const toggleSkill = (slug: string) =>
    setChosenSkills((cur) => (cur.includes(slug) ? cur.filter((s) => s !== slug) : [...cur, slug]))

  /** No projects at all: make one so the agent has somewhere to live. */
  const createGeneral = async () => {
    setBusy(true)
    setErr(null)
    setNote(null)
    try {
      const project = await api.createProject('General', GENERAL_PROJECT_GOAL)
      if (project && typeof project.id === 'number') {
        pickProject(project.id)
        setNote('Created the “General” project — this agent will be added to it.')
      } else {
        setErr('The backend did not return the new project.')
      }
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const create = async () => {
    if (activeId == null) {
      setErr('Choose a project for this agent first.')
      return
    }
    setBusy(true)
    setErr(null)
    setNote(null)
    try {
      const agent = await optional(
        api.createAgent(activeId, {
          template_id: picked ?? undefined,
          name: name.trim(),
          role: role.trim(),
          system_prompt: prompt,
          recommended_tier: tier,
          model: model || undefined,
          skills: chosenSkills,
        }),
      )
      if (agent === null) {
        setErr(
          'This backend cannot create agents by hand yet (no POST /api/projects/{id}/agents). Ask the Administrator to plan one instead.',
        )
        return
      }
      onCreated(agent)
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const saveTemplate = async () => {
    setBusy(true)
    setErr(null)
    setNote(null)
    try {
      const res = await optional(
        api.saveTemplate({
          id: slugify(name),
          name: name.trim(),
          role: role.trim(),
          system_prompt: prompt,
          recommended_tier: tier,
          rationale: null,
          suggested_skills: chosenSkills,
          tools_note: null,
        }),
      )
      if (res === null) {
        setErr('Saving templates needs a newer backend.')
        return
      }
      setNote(`Saved “${res.name || name.trim()}” as a template.`)
      const refreshed = await optional(api.templates())
      if (refreshed !== null) setTemplates(asTemplates(refreshed))
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const cards = templates ?? []
  const canCreate = Boolean(name.trim()) && Boolean(role.trim()) && activeId != null

  return (
    <div
      className="modal-backdrop"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div
        ref={dialogRef}
        className="modal modal-wide"
        role="dialog"
        aria-modal="true"
        aria-label="Add agent"
        tabIndex={-1}
      >
        <div className="modal-head">
          <h2>Add agent{activeName ? ` to ${activeName}` : ''}</h2>
          <button className="btn btn-xs" onClick={onClose}>
            Close
          </button>
        </div>

        <div className="modal-body">
          {list ? (
            <div className="field-block">
              <label className="lbl" htmlFor="aad-project">
                Project
              </label>
              <div className="field-ctl">
                {list.length === 0 ? (
                  <button className="btn btn-xs" disabled={busy} onClick={() => void createGeneral()}>
                    Create a “General” project for this agent
                  </button>
                ) : (
                  <select
                    id="aad-project"
                    className="select"
                    value={activeId ?? ''}
                    onChange={(e) => pickProject(Number(e.target.value))}
                  >
                    {list.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.name}
                      </option>
                    ))}
                  </select>
                )}
              </div>
              <div className="muted small">
                {list.length === 0
                  ? 'Agents live in a project, and there are none yet.'
                  : 'Agents live in a project — pick where this one belongs.'}
              </div>
            </div>
          ) : null}

          <h3 className="section-title">Start from a template</h3>
          {templatesGone ? (
            <div className="muted small">
              This backend has no <code className="mono">/api/templates</code> yet — fill the fields in
              by hand.
            </div>
          ) : templates === null ? (
            <div className="muted small">Loading templates…</div>
          ) : cards.length === 0 ? (
            <div className="empty small">No templates reported.</div>
          ) : (
            <div className="f1-tpl-grid">
              {cards.map((t) => (
                <button
                  key={t.id}
                  className={`f1-tpl-card${picked === t.id ? ' f1-tpl-card-on' : ''}`}
                  onClick={() => applyTemplate(t)}
                >
                  <span className="f1-tpl-card-head">
                    <span className="strong">{t.name}</span>
                    <TierChip tier={t.recommended_tier} />
                  </span>
                  <span className="muted small wrap clamp-2">{t.role || '—'}</span>
                  {t.suggested_skills?.length ? (
                    <span className="chip-row">
                      {t.suggested_skills.slice(0, 4).map((s) => (
                        <span className="chip chip-skill" key={s}>
                          {s}
                        </span>
                      ))}
                    </span>
                  ) : null}
                </button>
              ))}
            </div>
          )}

          <h3 className="section-title">Agent</h3>
          <div className="row-2">
            <input
              className="input"
              placeholder="Name — e.g. Scout"
              value={name}
              onChange={(e) => setName(e.target.value)}
              aria-label="Agent name"
            />
            <select
              className="select"
              value={tier}
              onChange={(e) => setTier(e.target.value as Tier)}
              aria-label="Recommended tier"
            >
              {TIERS.map((t) => (
                <option key={t} value={t}>
                  tier: {t}
                </option>
              ))}
            </select>
          </div>

          <div className="field-block">
            <label className="lbl" htmlFor="aad-role">
              Role
            </label>
            <div className="field-ctl">
              <input
                id="aad-role"
                className="input"
                placeholder="What this agent is responsible for"
                value={role}
                onChange={(e) => setRole(e.target.value)}
              />
            </div>
          </div>

          <div className="field-block">
            <span className="lbl">Lead</span>
            <div className="field-ctl muted small wrap">{leadHint}</div>
          </div>

          <div className="field-block">
            <label className="lbl" htmlFor="aad-model">
              Model
            </label>
            <div className="field-ctl">
              <ModelPicker
                id="aad-model"
                value={model}
                models={models}
                tier={tier}
                onChange={setModel}
                onSetupProvider={onSetupProvider}
                onModelsChanged={onModelsChanged}
              />
            </div>
            <div className="muted small">“Auto” follows the tier above.</div>
          </div>

          <div className="field-block">
            <label className="lbl" htmlFor="aad-prompt">
              System prompt
            </label>
            <div className="field-ctl">
              <textarea
                id="aad-prompt"
                className="input f1-aad-prompt"
                rows={8}
                placeholder="How this agent should work, what it owns, when to ask."
                value={prompt}
                onChange={(e) => setPrompt(e.target.value)}
              />
            </div>
          </div>

          <div className="field-block">
            <span className="lbl">Skills</span>
            <div className="field-ctl">
              {skills === null ? (
                <span className="muted small">Loading skills…</span>
              ) : skillRows.length === 0 ? (
                <span className="muted small">No skills available — add some in Settings ▸ Skills.</span>
              ) : (
                <div className="f1-aad-skills">
                  {skillRows.map((s) => (
                    <label className="skills-pick" key={s.slug}>
                      <input
                        type="checkbox"
                        checked={chosenSkills.includes(s.slug)}
                        onChange={() => toggleSkill(s.slug)}
                      />
                      <span className="skills-pick-text">
                        <span className="strong">{s.name || s.slug}</span>
                        {s.description ? <span className="muted small ellipsis"> — {s.description}</span> : null}
                      </span>
                    </label>
                  ))}
                </div>
              )}
            </div>
            {chosenSkills.filter((slug) => !(skills ?? []).some((s) => s.slug === slug)).length ? (
              <div className="muted small">
                The template also suggests skills you do not have yet:{' '}
                {chosenSkills
                  .filter((slug) => !(skills ?? []).some((s) => s.slug === slug))
                  .join(', ')}
                .
              </div>
            ) : null}
          </div>

          {err ? <div className="error small wrap">{err}</div> : null}
          {note && !err ? <div className="muted small wrap">{note}</div> : null}
        </div>

        <div className="modal-foot">
          <button
            className="btn btn-xs"
            disabled={busy || !canCreate}
            onClick={() => void saveTemplate()}
            title="Store these fields as a reusable template"
          >
            Save as template
          </button>
          <span className="spacer" />
          <button className="btn btn-xs" onClick={onClose}>
            Cancel
          </button>
          <button
            className="btn btn-xs btn-primary"
            disabled={busy || !canCreate}
            onClick={() => void create()}
          >
            {busy ? 'Creating…' : 'Create agent'}
          </button>
        </div>
      </div>
    </div>
  )
}
