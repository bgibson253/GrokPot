import { useEffect, useMemo, useState } from 'react'
import { renderMarkdown } from '../markdown'
import { api } from '../api'
import { stamp } from '../format'
import { TierChip } from './StatusLight'
import type { Plan, PlannedAgent, Project } from '../types'

function plannedAgents(plan: Plan | null): PlannedAgent[] {
  const list = plan?.json?.agents
  return Array.isArray(list) ? list : []
}

/** SPEC-v3 §12: a plan may name the template an agent came from. */
function plannedTemplate(a: PlannedAgent): string {
  const raw = (a as { template?: unknown; template_id?: unknown }).template
  const alt = (a as { template_id?: unknown }).template_id
  const pick = typeof raw === 'string' ? raw : typeof alt === 'string' ? alt : ''
  return pick.trim()
}

/** Plan JSON is LLM-written: accept a list or a comma-separated string. */
function plannedSkills(a: PlannedAgent): string[] {
  const raw = (a as { skills?: unknown }).skills
  if (Array.isArray(raw)) return raw.map((s) => String(s)).filter(Boolean)
  if (typeof raw === 'string')
    return raw
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean)
  return []
}

/**
 * The project's current plan only. Older versions are not listed or viewable
 * here: the plan is a live record, not a version history to revert to.
 */
export function PlanView({ project }: { project: Project }) {
  // The snapshot's `current_plan` (kept fresh by websocket events) is authoritative;
  // fetch the current plan only when the snapshot has none yet.
  const [fetched, setFetched] = useState<Plan | null>(null)
  const [loaded, setLoaded] = useState(false)
  const snapshotPlanId = project.current_plan?.id ?? null

  useEffect(() => {
    let live = true
    setFetched(null)
    if (snapshotPlanId != null) {
      setLoaded(true)
      return
    }
    setLoaded(false)
    api
      .currentPlan(project.id)
      .then((res) => {
        if (!live) return
        setFetched(res && typeof res === 'object' ? res : null)
        setLoaded(true)
      })
      .catch(() => {
        // 404 means no plan yet; other failures fall back to the snapshot.
        if (live) setLoaded(true)
      })
    return () => {
      live = false
    }
  }, [project.id, snapshotPlanId])

  const plan = project.current_plan ?? fetched ?? null
  const agents = plannedAgents(plan)
  const anySkills = agents.some((a) => plannedSkills(a).length > 0)
  const anyTemplates = agents.some((a) => plannedTemplate(a) !== '')
  const html = useMemo(() => (plan?.markdown ? renderMarkdown(plan.markdown) : ''), [plan])

  if (!loaded && !plan) {
    return <div className="empty">Loading plan…</div>
  }

  if (!plan) {
    return (
      <div className="empty">
        {project.status === 'planning'
          ? 'Administrator is planning…'
          : 'No plan recorded for this project yet.'}
      </div>
    )
  }

  return (
    <div className="plan">
      <div className="plan-head">
        <span className="chip" title="The project's current plan">
          Current plan v{plan.version}
        </span>
        {stamp(plan.created_at) ? <span className="muted small">{stamp(plan.created_at)}</span> : null}
      </div>

      {plan.json?.summary ? <div className="plan-summary">{plan.json.summary}</div> : null}

      {html ? (
        <div className="markdown" dangerouslySetInnerHTML={{ __html: html }} />
      ) : (
        <div className="muted small">This plan version has no markdown body.</div>
      )}

      <h3 className="section-title">Planned agents</h3>
      {agents.length === 0 ? (
        <div className="muted small">The plan lists no agents.</div>
      ) : (
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th>Agent</th>
                <th>Role</th>
                {anyTemplates ? <th>Template</th> : null}
                <th>Recommended tier</th>
                <th>Rationale</th>
                <th>Tools</th>
                {anySkills ? <th>Skills</th> : null}
              </tr>
            </thead>
            <tbody>
              {agents.map((a, i) => {
                const skills = plannedSkills(a)
                const template = plannedTemplate(a)
                return (
                  <tr key={`${a.name}-${i}`}>
                    <td className="strong">{a.name}</td>
                    <td>{a.role ?? '—'}</td>
                    {anyTemplates ? (
                      <td>
                        {template ? (
                          <span className="chip chip-skill" title="Agent template">
                            {template}
                          </span>
                        ) : (
                          '—'
                        )}
                      </td>
                    ) : null}
                    <td>
                      <TierChip tier={a.recommended_tier} />
                    </td>
                    <td className="wrap">{a.rationale ?? '—'}</td>
                    <td className="mono small">{(a.tools ?? []).join(', ') || '—'}</td>
                    {anySkills ? (
                      <td>
                        {skills.length ? (
                          <span className="chip-row">
                            {skills.map((s) => (
                              <span className="chip chip-skill" key={s}>
                                {s}
                              </span>
                            ))}
                          </span>
                        ) : (
                          '—'
                        )}
                      </td>
                    ) : null}
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
      <div className="muted small">
        The plan is a record: changing an agent’s model later never changes its recommendation.
      </div>
    </div>
  )
}
