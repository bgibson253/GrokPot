import { orderedAgents } from './leads'
import type { Agent, Project } from './types'

export interface AgentNode { agent: Agent; children: AgentNode[] }

/** Keep backend order within each branch; malformed legacy links never hide agents. */
export function agentForest(project: Project): AgentNode[] {
  const nodes = new Map<number, AgentNode>()
  for (const agent of orderedAgents(project)) {
    if (!nodes.has(agent.id)) nodes.set(agent.id, { agent, children: [] })
  }
  const parents = new Map<number, number>()
  for (const { agent } of nodes.values()) {
    const parent = nodes.get(agent.parent_agent_id ?? -1)?.agent
    if (!parent || parent.id === agent.id || parent.kind !== 'worker' || agent.kind !== 'worker' ||
      agent.id === project.lead_agent_id || parent.project_id !== agent.project_id) continue
    // Only attach acyclic links. A broken cycle becomes a visible root.
    const seen = new Set([agent.id])
    let ancestor: number | undefined = parent.id
    while (ancestor !== undefined && !seen.has(ancestor)) {
      seen.add(ancestor)
      ancestor = parents.get(ancestor)
    }
    if (ancestor === undefined) parents.set(agent.id, parent.id)
  }
  const roots: AgentNode[] = []
  for (const node of nodes.values()) {
    const parent = nodes.get(parents.get(node.agent.id) ?? -1)
    if (parent) parent.children.push(node)
    else roots.push(node)
  }
  return roots
}
