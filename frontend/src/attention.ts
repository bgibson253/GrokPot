import { agentFailure, type FailureLedger } from './agentState.ts'
import type { Agent, AppStateSnapshot, Approval, ChannelInfo, McpServerStatus, Selection, WorkflowRun } from './types'
export type AttentionAction = { type: 'approval' | 'retry' | 'resumeAgent' | 'resumeProject' | 'schedule'; id: number } | { type: 'open'; selection: Selection } | { type: 'settings'; tab: 'models' | 'skills' | 'mcp' | 'channels' | 'general' }
export interface AttentionItem { key: string; title: string; detail: string; at?: string | null; label: string; action: AttentionAction; approval?: Approval }
export function waitChain(agent: Agent, agents: Map<number, Agent>): { root: Agent; via: Agent[]; cycle: boolean; missing: boolean } {
  const visited = new Set([agent.id]), via: Agent[] = []
  let root = agent
  while (root.waiting_on_agent_id != null) {
    const next = agents.get(root.waiting_on_agent_id)
    if (!next) return { root, via, cycle: false, missing: true }
    if (visited.has(next.id)) return { root, via, cycle: true, missing: false }
    visited.add(next.id); via.push(next); root = next
  }
  return { root, via, cycle: false, missing: false }
}
export function attentionItems({ state, agents, approvals, failures, channels, mcp, noProvider, proposals, runs, now = Date.now() }: {
  state: AppStateSnapshot; agents: Agent[]; approvals: Approval[]; failures: FailureLedger; channels: ChannelInfo[]; mcp: McpServerStatus[]; noProvider: boolean; proposals: number; runs: WorkflowRun[]; now?: number
}): AttentionItem[] {
  const items: AttentionItem[] = [], byId = new Map(agents.map((a) => [a.id, a]))
  const pending = approvals.filter((a) => (a.status ?? 'pending') === 'pending')
  for (const approval of pending) items.push({ key: `approval:${approval.id}`, title: `${approval.tool} · approval #${approval.id}`, detail: approval.reason || `Waiting for your decision for ${approval.agent_name ?? byId.get(approval.agent_id ?? -1)?.name ?? 'an agent'}`, at: approval.created_at, label: 'Approve', action: { type: 'approval', id: approval.id }, approval })
  for (const agent of agents) {
    const chain = waitChain(agent, byId)
    if (agent.status === 'yellow') {
      const approval = pending.find((a) => a.agent_id === chain.root.id)
      const via = chain.via.slice(0, -1).map((a) => a.name)
      items.push({ key: `wait:${agent.id}`, title: chain.via.length ? `${agent.name} blocked by ${chain.root.name}${via.length ? ` (via ${via.join(' → ')})` : ''}` : `${agent.name} waiting`, detail: chain.cycle ? 'Circular wait detected. Open the agent to resolve it.' : chain.missing ? 'Waiting agent is unavailable.' : approval ? `Waiting on approval #${approval.id}: ${approval.reason || approval.tool}` : chain.root.status_detail || 'Waiting for another step', at: agent.current_task?.created_at, label: approval ? 'Approve' : 'Open agent', action: approval ? { type: 'approval', id: approval.id } : { type: 'open', selection: { type: 'agent', id: chain.root.id } } })
    }
    const queued = state.projects.flatMap((p) => p.tasks ?? []).some((t) => t.agent_id === agent.id && t.status === 'queued')
    if (agent.paused && queued) items.push({ key: `paused:${agent.id}`, title: `${agent.name} paused with queued work`, detail: 'Resume to allow queued tasks to start.', at: agent.created_at, label: 'Resume', action: { type: 'resumeAgent', id: agent.id } })
    const failure = agentFailure(agent, failures)
    if (failure) items.push({ key: `failure:${agent.id}`, title: `${agent.name} failed`, detail: failure.message, at: agent.last_error?.at, label: failure.task_id != null ? 'Retry' : 'Open Settings', action: failure.task_id != null ? { type: 'retry', id: failure.task_id } : { type: 'settings', tab: 'models' } })
  }
  for (const project of state.projects) {
    if (project.status === 'paused' && ((project.tasks_summary?.queued ?? 0) > 0 || project.tasks?.some((t) => t.status === 'queued'))) items.push({ key: `project-paused:${project.id}`, title: `${project.name} paused with queued work`, detail: 'Resume the project to continue.', at: project.created_at, label: 'Resume', action: { type: 'resumeProject', id: project.id } })
    if ((project.budget_usd ?? 0) > 0 && (project.spend_month_usd ?? 0) >= project.budget_usd!) items.push({ key: `budget:${project.id}`, title: `${project.name} reached its budget`, detail: 'Review spending and adjust the project budget.', label: 'Review budget', action: { type: 'open', selection: { type: 'project', id: project.id } } })
    for (const task of project.tasks ?? []) {
      if (task.status === 'blocked') items.push({ key: `blocked:${task.id}`, title: task.title, detail: task.result || 'Task blocked; inspect the run for details.', at: task.created_at, label: 'Inspect run', action: { type: 'open', selection: { type: 'task', id: task.id } } })
      if (task.status === 'failed' && now - Date.parse(task.finished_at ?? '') <= 86400000 && !items.some((item) => item.action.type === 'retry' && item.action.id === task.id)) items.push({ key: `failed-task:${task.id}`, title: task.title, detail: task.result || 'Run failed', at: task.finished_at, label: 'Retry', action: { type: 'retry', id: task.id } })
    }
    for (const workflow of project.workflows ?? []) if (!workflow.schedule_approved && workflow.trigger_type === 'schedule' && !pending.some((a) => a.tool === 'workflow_schedule' && Number(a.arguments?.workflow_id) === workflow.id)) items.push({ key: `schedule:${workflow.id}`, title: `${workflow.name} schedule needs approval`, detail: `Scheduled workflow in ${project.name}`, label: 'Review schedule', action: { type: 'open', selection: { type: 'project', id: project.id } } })
  }
  for (const job of state.cron) if (job.approved === false && !pending.some((a) => a.tool === 'schedule_cron' && a.agent_id === job.agent_id)) items.push({ key: `cron:${job.id}`, title: `Schedule for ${byId.get(job.agent_id)?.name ?? 'agent'} needs approval`, detail: `${job.human_freq || job.cron_expr} · ${job.instructions || ''}`, label: 'Review schedule', action: { type: 'open', selection: { type: 'agent', id: job.agent_id } } })
  for (const run of runs) for (const [id, node] of Object.entries(run.state?.nodes ?? {})) if (node.status === 'waiting' && !pending.some((a) => a.id === node.approval_id)) items.push({ key: `gate:${run.id}:${id}`, title: `Workflow run #${run.id} waiting at ${id}`, detail: node.output || 'Open the workflow to review this gate.', at: node.started_at, label: 'Open workflow', action: { type: 'open', selection: run.project_id != null ? { type: 'project', id: run.project_id } : 'overview' } })
  if (proposals) items.push({ key: 'proposals', title: `${proposals} skill proposal${proposals === 1 ? '' : 's'}`, detail: 'Review proposed skills before accepting them.', label: 'Review skills', action: { type: 'settings', tab: 'skills' } })
  if (noProvider) items.push({ key: 'provider', title: 'No provider available', detail: 'Connect a provider to run agents.', label: 'Open Settings', action: { type: 'settings', tab: 'models' } })
  for (const server of mcp) if (server.last_error) items.push({ key: `mcp:${server.id}`, title: `MCP: ${server.id}`, detail: server.last_error, label: 'Open Settings', action: { type: 'settings', tab: 'mcp' } })
  for (const channel of channels) if (channel.last_error) items.push({ key: `channel:${channel.id}`, title: `Channel: ${channel.id}`, detail: channel.last_error, label: 'Open Settings', action: { type: 'settings', tab: 'channels' } })
  return items.sort((a, b) => (Date.parse(a.at ?? '') || Number.MAX_SAFE_INTEGER) - (Date.parse(b.at ?? '') || Number.MAX_SAFE_INTEGER) || a.key.localeCompare(b.key))
}
