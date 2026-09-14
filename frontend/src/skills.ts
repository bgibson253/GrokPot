// Shared skill helpers (SPEC-v2 E). The list endpoint is specified as a bare
// array; an object wrapper (`{skills, skills_root}`) is tolerated so the folder
// path can come from the backend instead of being derived.

import type { Agent, EffectiveSkill, Skill, SkillsListResponse } from './types'

/** Prefilled body for a brand-new skill (SPEC-v2 E5). */
export const SKILL_TEMPLATE = `## When to use

Use this skill when … (name the situations, inputs and signals that should
trigger it, so an agent can decide without guessing).

## Steps

1. …
2. …
3. …

## Output format

Describe what the agent should hand back — sections, length, tone, where files
go.
`

export interface SkillsList {
  list: Skill[]
  /** Absolute path of the skills folder, when it can be determined. */
  root: string | null
}

function dirOf(p: string): string | null {
  const trimmed = p.replace(/[/\\]+$/, '')
  const i = Math.max(trimmed.lastIndexOf('/'), trimmed.lastIndexOf('\\'))
  return i > 0 ? trimmed.slice(0, i) : null
}

export function normalizeSkills(res: Skill[] | SkillsListResponse | null): SkillsList {
  if (!res) return { list: [], root: null }
  if (Array.isArray(res)) {
    const first = res.find((s) => typeof s?.path === 'string' && s.path)
    return { list: res, root: first ? dirOf(first.path) : null }
  }
  const list = Array.isArray(res.skills) ? res.skills : Array.isArray(res.items) ? res.items : []
  const declared = res.skills_root ?? res.root ?? null
  const first = list.find((s) => typeof s?.path === 'string' && s.path)
  return { list, root: declared || (first ? dirOf(first.path) : null) }
}

export function skillTags(s: { tags?: unknown }): string[] {
  return Array.isArray(s.tags) ? s.tags.map((t) => String(t)).filter(Boolean) : []
}

export function skillUsedBy(s: { used_by?: unknown }): string[] {
  return Array.isArray(s.used_by) ? s.used_by.map((t) => String(t)).filter(Boolean) : []
}

export function splitTags(text: string): string[] {
  return text
    .split(',')
    .map((t) => t.trim())
    .filter(Boolean)
}

/** Effective skills of an agent, tolerating a backend that omits the field. */
export function effectiveSkills(agent: Agent): EffectiveSkill[] {
  if (Array.isArray(agent.effective_skills)) return agent.effective_skills
  return (agent.skills ?? []).map((slug) => ({ slug }))
}

/**
 * True when a chip comes from a scope-"all" skill rather than an explicit
 * attachment: either the backend said so, or the slug is not in `agent.skills`.
 */
export function fromAllScope(agent: Agent, eff: EffectiveSkill): boolean {
  if (eff.scope === 'all') return true
  if (eff.scope === 'assigned') return false
  return Array.isArray(agent.skills) ? !agent.skills.includes(eff.slug) : false
}

export function skillLabel(eff: EffectiveSkill): string {
  return (eff.name ?? '').trim() || eff.slug
}
