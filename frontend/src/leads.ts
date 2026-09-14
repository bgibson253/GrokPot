// v3.7 (SPEC-v3 §28) — Project Leads.
//
// A project has at most one lead agent, and a *general* project has none. The
// backend reports it twice over (`Project.lead_agent_id` and `Agent.kind`), so
// everything here reads both: an older backend that only sets `kind`, and a
// payload whose nested agents were trimmed, both still answer correctly.

import type { Agent, Project } from './types'

/** The project's lead, or `null` when it has none (general projects never do). */
export function leadOf(project: Project | null | undefined): Agent | null {
  if (!project) return null
  const agents = project.agents ?? []
  const byId =
    project.lead_agent_id != null ? agents.find((a) => a.id === project.lead_agent_id) : undefined
  return byId ?? agents.find((a) => a.kind === 'lead') ?? null
}

/** Is this agent its project's lead? `project` is optional — `kind` usually says. */
export function isLead(agent: Agent, project?: Project | null): boolean {
  if (agent.kind === 'lead') return true
  return project?.lead_agent_id != null && project.lead_agent_id === agent.id
}

/** The project's agents with the lead first, everything else in backend order. */
export function orderedAgents(project: Project | null | undefined): Agent[] {
  const agents = project?.agents ?? []
  const lead = leadOf(project)
  if (!lead) return agents
  return [lead, ...agents.filter((a) => a.id !== lead.id)]
}

/** A project can take a lead when it has none and is not a general project. */
export function canAddLead(project: Project): boolean {
  return project.is_general !== true && leadOf(project) === null
}
