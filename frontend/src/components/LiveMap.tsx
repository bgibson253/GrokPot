import dagre from 'dagre'
import { memo, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { orderedAgents } from '../leads'
import { fmtCost, fmtTokens } from '../format'
import { agentFailure, type FailureLedger } from '../agentState'
import type { Agent, AppStateSnapshot, Approval, Message, Selection } from '../types'
import { useContextMenu, type MenuAnchor } from './ContextMenu'
interface Node { id: string; selection: Selection; title: string; detail: string; status: string; usage: string; approvals: number }
interface Edge { from: string; to: string; kind: 'org' | 'wait' | 'message' }
const MapNode = memo(function MapNode({ node, x, y, select, menu }: { node: Node; x: number; y: number; select: (s: Selection) => void; menu: (event: MenuAnchor, node: Node) => void }) {
  return <g transform={`translate(${x - 116},${y - 48})`} role="button" tabIndex={0} aria-label={`${node.title}, ${node.status}, ${node.detail}${node.approvals ? `, ${node.approvals} approvals` : ''}`} className={`map-node map-${node.status}`} onClick={() => select(node.selection)} onContextMenu={(e) => menu(e, node)} onKeyDown={(e) => {
    if (e.key === 'Enter') { e.preventDefault(); select(node.selection) }
    if (e.key === ' ' || e.key === '.' || (e.shiftKey && e.key === 'F10')) { e.preventDefault(); e.stopPropagation(); menu(e, node) }
  }}>
    <title>{node.title}\n{node.detail}\n{node.usage}</title><rect width={232} height={96} rx={10} />
    <text x={12} y={22} className="map-title">{node.title.length > 29 ? `${node.title.slice(0, 28)}…` : node.title}</text>
    <text x={12} y={43}>{node.status === 'failed' ? '✕' : node.status === 'paused' ? 'Ⅱ' : node.status === 'green' ? '●' : '○'} {node.detail.slice(0, 32)}</text>
    <text x={12} y={64}>{node.usage}</text><text x={12} y={84}>{node.approvals ? `${node.approvals} awaiting approval` : ({ red: 'Idle', green: 'Working', yellow: 'Waiting' } as Record<string, string>)[node.status] ?? node.status}</text>
  </g>
}, (a, b) => a.x === b.x && a.y === b.y && a.select === b.select && a.menu === b.menu && JSON.stringify(a.node) === JSON.stringify(b.node))

export function LiveMap({ state, agents, messages, approvals, failures, onSelect }: { state: AppStateSnapshot; agents: Agent[]; messages: Message[]; approvals: Approval[]; failures: FailureLedger; onSelect: (selection: Selection) => void }) {
  const [zoom, setZoom] = useState(1)
  const viewport = useRef<HTMLDivElement>(null)
  const [compact, setCompact] = useState(true)
  useLayoutEffect(() => {
    const element = viewport.current; if (!element) return
    const measure = () => setCompact(element.clientWidth < 520)
    const resize = new ResizeObserver(measure)
    resize.observe(element); measure()
    return () => resize.disconnect()
  }, [])
  useLayoutEffect(() => {
    // A different topology layout invalidates the old viewport coordinates.
    const element = viewport.current; if (!element) return
    element.scrollLeft = 0; element.scrollTop = 0
  }, [compact])
  const { menu, open } = useContextMenu()
  const nodes: Node[] = [], edges: Edge[] = []
  const root = state.administrator ?? state.concierge
  for (const project of state.projects) {
    nodes.push({ id: `p${project.id}`, selection: { type: 'project', id: project.id }, title: project.name, detail: project.goal || project.status, status: project.status, usage: fmtCost(project.usage_24h?.cost_usd), approvals: approvals.filter((a) => a.project_id === project.id && (a.status ?? 'pending') === 'pending').length })
    if (root) edges.push({ from: `a${root.id}`, to: `p${project.id}`, kind: 'org' })
  }
  const ordered = [...agents.filter((a) => a.project_id == null), ...state.projects.flatMap(orderedAgents)]
  const seen = new Set<number>()
  for (const agent of [...ordered, ...agents]) {
    if (seen.has(agent.id)) continue; seen.add(agent.id)
    const failure = agentFailure(agent, failures)
    nodes.push({ id: `a${agent.id}`, selection: { type: 'agent', id: agent.id }, title: `${agent.kind === 'lead' ? '★ ' : ''}${agent.name}`, detail: failure?.message || agent.current_task?.title || agent.status_detail || 'Idle', status: failure ? 'failed' : agent.paused ? 'paused' : agent.status, usage: `${fmtTokens((agent.usage_24h?.input ?? agent.usage_24h?.input_tokens ?? 0) + (agent.usage_24h?.output ?? agent.usage_24h?.output_tokens ?? 0))} tokens · ${fmtCost(agent.usage_24h?.cost_usd)} / 24h`, approvals: approvals.filter((a) => a.agent_id === agent.id && (a.status ?? 'pending') === 'pending').length })
    if (agent.project_id != null) edges.push({ from: `p${agent.project_id}`, to: `a${agent.id}`, kind: 'org' })
    if (agent.waiting_on_agent_id != null) edges.push({ from: `a${agent.id}`, to: `a${agent.waiting_on_agent_id}`, kind: 'wait' })
  }
  if (state.concierge && state.administrator) edges.push({ from: `a${state.concierge.id}`, to: `a${state.administrator.id}`, kind: 'org' })
  const tasks = new Map(state.projects.flatMap((p) => p.tasks ?? []).map((t) => [t.id, t]))
  for (const agent of agents) if (agent.current_task) tasks.set(agent.current_task.id, agent.current_task)
  for (const task of tasks.values()) if (['queued', 'running', 'blocked'].includes(task.status)) {
    nodes.push({ id: `t${task.id}`, selection: { type: 'task', id: task.id }, title: `#${task.id} ${task.title}`, detail: task.status, status: task.status, usage: '', approvals: 0 })
    edges.push({ from: task.agent_id != null ? `a${task.agent_id}` : `p${task.project_id}`, to: `t${task.id}`, kind: 'org' })
  }
  for (const message of messages) if (message.from_agent_id != null && message.to_agent_id != null && Date.now() - Date.parse(message.created_at ?? '') < 600000) edges.push({ from: `a${message.from_agent_id}`, to: `a${message.to_agent_id}`, kind: 'message' })
  // Labels, usage and status never invalidate layout; only topology does.
  const topology = JSON.stringify({ ids: nodes.map((n) => n.id), edges: [...new Map(edges.map((e) => [`${e.from}:${e.to}:${e.kind}`, e])).values()] })
  const layout = useMemo(() => {
    const { ids, edges: links } = JSON.parse(topology) as { ids: string[]; edges: Edge[] }
    const graph = new dagre.graphlib.Graph().setGraph({ rankdir: 'TB', ranksep: 55, nodesep: 24, marginx: 25, marginy: 25 }).setDefaultEdgeLabel(() => ({}))
    for (const id of ids) graph.setNode(id, { width: 232, height: 96 })
    const valid = links.filter((e) => ids.includes(e.from) && ids.includes(e.to))
    for (const edge of valid) if (edge.kind === 'org') graph.setEdge(edge.from, edge.to)
    if (compact) {
      const placed = new Set<string>()
      let y = 60, right = 320
      const place = (id: string, depth: number) => {
        if (placed.has(id)) return
        placed.add(id)
        const x = 128 + Math.min(depth, 5) * 14
        graph.setNode(id, { ...graph.node(id), x, y })
        y += 124; right = Math.max(right, x + 128)
        for (const edge of valid) if (edge.kind === 'org' && edge.from === id) place(edge.to, depth + 1)
      }
      for (const id of ids) if (!valid.some((edge) => edge.kind === 'org' && edge.to === id)) place(id, 0)
      for (const id of ids) place(id, 0)
      graph.setGraph({ width: right, height: y - 48 })
    } else dagre.layout(graph)
    return { graph, edges: valid }
  }, [topology, compact])
  const showMenu = useMemo(() => (event: MenuAnchor, node: Node) => open(event, [{ label: `Open ${node.title}`, onSelect: () => onSelect(node.selection) }]), [open, onSelect])
  const width = layout.graph.graph().width || 600, height = layout.graph.graph().height || 200
  // Keep labels readable at 100%; the graph viewport owns any overflow.
  const scale = zoom
  return <section className="live-map" aria-label="Live project map">
    <div className="map-toolbar"><span>Solid: ownership · dashed: waiting · dotted: recent message · Scroll to explore</span><label>Zoom <select aria-label="Map zoom" value={zoom} onChange={(e) => setZoom(Number(e.target.value))}><option value={0.5}>50%</option><option value={0.75}>75%</option><option value={1}>100%</option><option value={1.25}>125%</option></select></label></div>
    <div ref={viewport} className="map-scroll" tabIndex={0} role="region" aria-label="Scrollable agent graph">
      <svg width={width * scale} height={height * scale} viewBox={`0 0 ${width} ${height}`} preserveAspectRatio="xMinYMin meet" aria-label="Projects, agents and active tasks">
        <defs><marker id="map-arrow" viewBox="0 0 10 10" refX={9} refY={5} markerWidth={6} markerHeight={6} orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="currentColor" /></marker></defs>
        {layout.edges.map((edge) => { const a = layout.graph.node(edge.from), b = layout.graph.node(edge.to); return <path key={`${edge.from}:${edge.to}:${edge.kind}`} className={`map-edge map-edge-${edge.kind}`} d={compact ? `M${a.x - 116},${a.y} H${Math.min(a.x, b.x) - 124} V${b.y} H${b.x - 116}` : `M${a.x},${a.y + 48} C${a.x},${a.y + 72} ${b.x},${b.y - 72} ${b.x},${b.y - 48}`}  markerEnd="url(#map-arrow)" /> })}
        {nodes.map((node) => { const point = layout.graph.node(node.id); return <MapNode key={node.id} node={node} x={point.x} y={point.y} select={onSelect} menu={showMenu} /> })}
      </svg>
    </div>{!nodes.length ? <p className="empty">No projects or agents yet.</p> : null}{menu}
  </section>
}
