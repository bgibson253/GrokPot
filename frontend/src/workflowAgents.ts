import type { Agent } from './types'

export const AGENT_DRAG_TYPE = 'application/x-agentdesk-agent'

export function writeAgentDrag(data: DataTransfer, agent: Agent) {
  data.effectAllowed = 'copy'
  data.setData(AGENT_DRAG_TYPE, String(agent.id))
}

export function droppedAgent(data: DataTransfer, agents: Agent[]): Agent | undefined {
  const id = Number(data.getData(AGENT_DRAG_TYPE))
  return Number.isSafeInteger(id) ? agents.find(agent => agent.id === id) : undefined
}

export function canvasPosition(client: { x: number; y: number }, rect: { left: number; top: number }, view: { x: number; y: number; k: number }) {
  return { x: Math.round((client.x - rect.left - view.x) / view.k - 93), y: Math.round((client.y - rect.top - view.y) / view.k - 33) }
}
