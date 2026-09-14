import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
} from 'react'
import { AGENT_DRAG_TYPE, canvasPosition, droppedAgent, writeAgentDrag } from '../workflowAgents'
import './workflow-agents.css'
import { projectWorkflowAgents } from '../workflowTemplates'
import { graphlib, layout as dagreLayout } from 'dagre'
import { api, errMsg, optional, quiet } from '../api'
import { StatusLight } from './StatusLight'
import { humanFreq } from './CronEditor'
import { ago, clockTime } from '../format'
import type { ConfirmRequest, ConfirmResult } from './ConfirmDialog'
import type {
  Agent,
  Project,
  Workflow,
  WorkflowEdge,
  WorkflowGraph,
  WorkflowNode,
  WorkflowNodeStatus,
  WorkflowNodeType,
  WorkflowRun,
  WorkflowRunNodeState,
  WorkflowRunStatus,
  WorkflowTrigger,
  WorkflowTriggerType,
} from '../types'

/**
 * SPEC-v3 §27.6 — the visual workflow editor: an SVG edge layer under a layer of
 * HTML node cards, laid out by `dagre` when the backend has no positions yet.
 *
 * Everything here is local until **Save** (PUT /api/workflows/{id}); the run
 * overlay is read-only and paints the same cards from `run.state.nodes`.
 */

// ---------------------------------------------------------------------------
// geometry & vocabulary
// ---------------------------------------------------------------------------

const NODE_W = 186
const NODE_H = 66
const MIN_K = 0.25
const MAX_K = 1.8
/** How much empty room the world keeps past the last node, so panning feels free. */
const WORLD_PAD = 320

export const NODE_ICON: Record<WorkflowNodeType, string> = {
  start: '▶',
  step: '🤖',
  gate: '✋',
  branch: '⑂',
  join: '⨝',
  end: '⏹',
}

const NODE_LABEL: Record<WorkflowNodeType, string> = {
  start: 'Start',
  step: 'Step',
  gate: 'Gate',
  branch: 'Branch',
  join: 'Join',
  end: 'End',
}

const RUN_GLYPH: Record<WorkflowNodeStatus, string> = {
  pending: '·',
  running: '●',
  waiting: '✋',
  done: '✓',
  failed: '✕',
  skipped: '⤫',
}

/** §27.6 — the schedule presets the trigger editor offers. */
const SCHEDULE_PRESETS: { label: string; expr: string }[] = [
  { label: 'every 15 min', expr: '*/15 * * * *' },
  { label: 'hourly', expr: '0 * * * *' },
  { label: 'daily 09:00', expr: '0 9 * * *' },
  { label: 'weekly Mon 09:00', expr: '0 9 * * 1' },
]

/** §27.1 — stored and shown, but only `manual` and `schedule` fire in v3.6. */
const EVENT_SOURCES = ['github_issue', 'github_pr', 'message', 'memory', 'task_done']

const ACTIVE_RUN: WorkflowRunStatus[] = ['queued', 'running', 'waiting']

export function isActiveRun(status?: WorkflowRunStatus | null): boolean {
  return status != null && ACTIVE_RUN.includes(status)
}

function clamp(v: number, lo: number, hi: number): number {
  return Math.min(hi, Math.max(lo, v))
}

/** `n<random>` / `e<random>`, never colliding with an id the graph already has. */
function freshId(prefix: 'n' | 'e', taken: Set<string>): string {
  for (let i = 0; i < 50; i += 1) {
    const id = `${prefix}${Math.random().toString(36).slice(2, 8)}`
    if (!taken.has(id)) return id
  }
  return `${prefix}${Date.now().toString(36)}`
}

export function normalizeGraph(graph?: WorkflowGraph | null): WorkflowGraph {
  const nodes = graph && Array.isArray(graph.nodes) ? graph.nodes : []
  const edges = graph && Array.isArray(graph.edges) ? graph.edges : []
  return { nodes, edges }
}

function hasPosition(node: WorkflowNode): boolean {
  const p = node.position
  return Boolean(p) && Number.isFinite(p?.x) && Number.isFinite(p?.y)
}

function posOf(node: WorkflowNode): { x: number; y: number } {
  const p = node.position
  return p && Number.isFinite(p.x) && Number.isFinite(p.y) ? { x: p.x, y: p.y } : { x: 0, y: 0 }
}

/**
 * Left-to-right suits a wide canvas; the focus column is usually narrow, so a
 * top-to-bottom layout is the default there — it reads at a legible zoom instead
 * of shrinking a long pipeline to a sliver.
 */
export function preferredRankdir(): 'LR' | 'TB' {
  if (typeof document === 'undefined') return 'LR'
  const el = document.querySelector<HTMLElement>('.wf-canvas')
  const width = el?.clientWidth ?? window.innerWidth
  return width < 720 ? 'TB' : 'LR'
}

/** dagre layout; the graph is returned untouched if dagre throws. */
export function autoLayout(graph: WorkflowGraph, rankdir: 'LR' | 'TB' = preferredRankdir()): WorkflowGraph {
  try {
    const g = new graphlib.Graph({ directed: true })
    g.setGraph({ rankdir, nodesep: 22, ranksep: rankdir === 'TB' ? 34 : 44, marginx: 24, marginy: 24 })
    g.setDefaultEdgeLabel(() => ({}))
    const ids = new Set(graph.nodes.map((n) => n.id))
    for (const n of graph.nodes) g.setNode(n.id, { width: NODE_W, height: NODE_H })
    for (const e of graph.edges) {
      if (ids.has(e.from) && ids.has(e.to) && e.from !== e.to) g.setEdge(e.from, e.to)
    }
    dagreLayout(g)
    return {
      ...graph,
      nodes: graph.nodes.map((n) => {
        const laid = g.node(n.id)
        if (!laid || !Number.isFinite(laid.x) || !Number.isFinite(laid.y)) return n
        return {
          ...n,
          position: { x: Math.round(laid.x - NODE_W / 2), y: Math.round(laid.y - NODE_H / 2) },
        }
      }),
    }
  } catch {
    return graph
  }
}

/** Positions only for the nodes that have none — hand-placed cards stay put. */
function withPositions(graph: WorkflowGraph): WorkflowGraph {
  if (graph.nodes.every(hasPosition)) return graph
  const laid = autoLayout(graph)
  const byId = new Map(laid.nodes.map((n) => [n.id, n.position]))
  return {
    ...graph,
    nodes: graph.nodes.map((n) =>
      hasPosition(n) ? n : { ...n, position: byId.get(n.id) ?? { x: 0, y: 0 } },
    ),
  }
}

function nodeLabel(node: WorkflowNode | undefined, id: string): string {
  if (!node) return id
  return node.title.trim() || NODE_LABEL[node.type]
}

/**
 * §27.1 `validate(graph)`, mirrored in the browser so the toolbar can answer
 * before the backend exists. The server's own errors are merged on top.
 */
export function validateGraph(graph: WorkflowGraph): string[] {
  const errors: string[] = []
  const { nodes, edges } = graph
  const byId = new Map(nodes.map((n) => [n.id, n]))
  const starts = nodes.filter((n) => n.type === 'start')
  const ends = nodes.filter((n) => n.type === 'end')

  if (nodes.length === 0) return ['The workflow is empty — add a start, a step and an end.']
  if (starts.length === 0) errors.push('No start node — every workflow begins at exactly one start.')
  if (starts.length > 1) errors.push(`${starts.length} start nodes — keep exactly one.`)
  if (ends.length === 0) errors.push('No end node — add at least one end.')

  for (const e of edges) {
    if (e.from === e.to) errors.push(`“${nodeLabel(byId.get(e.from), e.from)}” connects to itself.`)
    if (!byId.has(e.from) || !byId.has(e.to)) {
      errors.push('An edge points at a node that no longer exists.')
    }
  }

  if (starts.length === 1) {
    const seen = new Set<string>()
    const stack: string[] = [starts[0].id]
    while (stack.length > 0) {
      const id = stack.pop()
      if (id === undefined || seen.has(id)) continue
      seen.add(id)
      for (const e of edges) if (e.from === id) stack.push(e.to)
    }
    for (const n of nodes) {
      if (!seen.has(n.id)) errors.push(`“${nodeLabel(n, n.id)}” is never reached from the start.`)
    }
  }

  if (hasCycle(nodes, edges)) {
    errors.push('The graph loops back on itself — express a retry with “on failure: retry” instead.')
  }

  for (const n of nodes) {
    if (n.type === 'step' && n.agent_id == null && !(n.agent_name ?? '').trim()) {
      errors.push(`Step “${nodeLabel(n, n.id)}” has no agent.`)
    }
    if (n.type === 'branch') {
      if (!(n.condition ?? '').trim()) {
        errors.push(`Branch “${nodeLabel(n, n.id)}” needs a yes/no question.`)
      }
      const out = edges.filter((e) => e.from === n.id)
      const labels = out.map((e) => (e.label ?? '').trim().toLowerCase())
      if (out.length !== 2 || !labels.includes('yes') || !labels.includes('no')) {
        errors.push(
          `Branch “${nodeLabel(n, n.id)}” needs exactly two outgoing edges, labelled yes and no.`,
        )
      }
    }
    if (n.type === 'join' && edges.filter((e) => e.to === n.id).length < 2) {
      errors.push(`Join “${nodeLabel(n, n.id)}” waits for fewer than two branches.`)
    }
  }
  return errors
}

/** Depth-first colouring — cycles are not allowed in this version (§27.1). */
function hasCycle(nodes: WorkflowNode[], edges: WorkflowEdge[]): boolean {
  const out = new Map<string, string[]>()
  for (const e of edges) out.set(e.from, [...(out.get(e.from) ?? []), e.to])
  const state = new Map<string, 1 | 2>()
  const walk = (id: string): boolean => {
    const seen = state.get(id)
    if (seen === 1) return true
    if (seen === 2) return false
    state.set(id, 1)
    for (const next of out.get(id) ?? []) if (walk(next)) return true
    state.set(id, 2)
    return false
  }
  for (const n of nodes) if (walk(n.id)) return true
  return false
}

/** The agent a step points at — by id, else by the name the Administrator used. */
export function findAgent(agents: Agent[], node: WorkflowNode): Agent | null {
  if (node.agent_id != null) {
    const byId = agents.find((a) => a.id === node.agent_id)
    if (byId) return byId
  }
  const name = (node.agent_name ?? '').trim().toLowerCase()
  if (!name) return null
  return agents.find((a) => a.name.trim().toLowerCase() === name) ?? null
}

/** Human text for a schedule trigger, preferring what the backend stored. */
export function triggerFreq(trigger?: WorkflowTrigger | null): string {
  if (!trigger) return ''
  const human = (trigger.human_freq ?? '').trim()
  if (human) return human
  const expr = (trigger.cron_expr ?? '').trim()
  return expr ? humanFreq(expr) : ''
}

/** Everything Save sends — the editor is dirty when this no longer matches. */
function fingerprint(
  name: string,
  description: string,
  graph: WorkflowGraph,
  trigger: WorkflowTrigger,
): string {
  return JSON.stringify({ name: name.trim(), description: description.trim(), graph, trigger })
}

function upsertRun(list: WorkflowRun[], run: WorkflowRun): WorkflowRun[] {
  const idx = list.findIndex((r) => r.id === run.id)
  if (idx === -1) return [run, ...list]
  const next = list.slice()
  next[idx] = run
  return next
}

// ---------------------------------------------------------------------------
// small shared pieces (the list re-uses these)
// ---------------------------------------------------------------------------

export function RunStatusChip({ status }: { status?: WorkflowRunStatus | null }) {
  if (!status) return null
  return <span className={`chip chip-${status}`}>{status}</span>
}

/**
 * §27.6 — manual / ⏰ human_freq (dimmed while the schedule waits for the user) /
 * event with its "coming soon" note.
 */
export function TriggerBadge({
  trigger,
  approved = true,
}: {
  trigger?: WorkflowTrigger | null
  approved?: boolean
}) {
  const type: WorkflowTriggerType = trigger?.type ?? 'manual'
  if (type === 'schedule') {
    const text = triggerFreq(trigger) || 'schedule'
    return (
      <span
        className={`badge-cron${approved ? '' : ' badge-cron-wait'}`}
        title={
          approved
            ? `Runs ${text} (${trigger?.cron_expr ?? ''})`
            : `Runs ${text} once you approve it`
        }
      >
        <span className="badge-cron-dot" />⏰ {text}
      </span>
    )
  }
  if (type === 'event') {
    return (
      <span className="chip wf-chip-event" title="Event triggers are stored but do not fire yet">
        ⚡ {trigger?.source ?? 'event'} · soon
      </span>
    )
  }
  return (
    <span className="chip" title="Runs when you press Run">
      ▷ manual
    </span>
  )
}

// ---------------------------------------------------------------------------
// canvas layers
// ---------------------------------------------------------------------------

interface Point {
  x: number
  y: number
}

function edgeEnds(from: WorkflowNode, to: WorkflowNode): { a: Point; b: Point; c1: Point; c2: Point } {
  const p = posOf(from)
  const q = posOf(to)
  const pc = { x: p.x + NODE_W / 2, y: p.y + NODE_H / 2 }
  const qc = { x: q.x + NODE_W / 2, y: q.y + NODE_H / 2 }
  // Leave from the side that faces the target: right/left for a mostly horizontal
  // hop, bottom/top for a mostly vertical one — so a top-to-bottom layout reads
  // as a flow instead of a tangle of side ports.
  const horizontal = Math.abs(qc.x - pc.x) * 0.9 > Math.abs(qc.y - pc.y)
  if (horizontal) {
    const forward = qc.x >= pc.x
    const a = { x: forward ? p.x + NODE_W : p.x, y: pc.y }
    const b = { x: forward ? q.x : q.x + NODE_W, y: qc.y }
    const dx = Math.max(46, Math.abs(b.x - a.x) / 2) * (forward ? 1 : -1)
    return { a, b, c1: { x: a.x + dx, y: a.y }, c2: { x: b.x - dx, y: b.y } }
  }
  const down = qc.y >= pc.y
  const a = { x: pc.x, y: down ? p.y + NODE_H : p.y }
  const b = { x: qc.x, y: down ? q.y : q.y + NODE_H }
  const dy = Math.max(36, Math.abs(b.y - a.y) / 2) * (down ? 1 : -1)
  return { a, b, c1: { x: a.x, y: a.y + dy }, c2: { x: b.x, y: b.y - dy } }
}

/** Cubic Bézier midpoint — where an edge label sits. */
function midpoint(a: Point, c1: Point, c2: Point, b: Point): Point {
  return {
    x: (a.x + 3 * c1.x + 3 * c2.x + b.x) / 8,
    y: (a.y + 3 * c1.y + 3 * c2.y + b.y) / 8,
  }
}

function EdgeLayer({
  graph,
  width,
  height,
  selectedId,
  runNodes,
  onSelect,
}: {
  graph: WorkflowGraph
  width: number
  height: number
  selectedId: string | null
  runNodes: Record<string, WorkflowRunNodeState> | null
  onSelect: (id: string) => void
}) {
  const byId = new Map(graph.nodes.map((n) => [n.id, n]))
  return (
    <svg className="wf-edges" width={width} height={height} aria-hidden="true">
      <defs>
        <marker
          id="wf-arrow"
          viewBox="0 0 8 8"
          refX="7"
          refY="4"
          markerWidth="7"
          markerHeight="7"
          orient="auto-start-reverse"
        >
          <path d="M0,0 L8,4 L0,8 z" className="wf-arrow-head" />
        </marker>
        <marker
          id="wf-arrow-on"
          viewBox="0 0 8 8"
          refX="7"
          refY="4"
          markerWidth="7"
          markerHeight="7"
          orient="auto-start-reverse"
        >
          <path d="M0,0 L8,4 L0,8 z" className="wf-arrow-head-on" />
        </marker>
      </defs>
      {graph.edges.map((e) => {
        const from = byId.get(e.from)
        const to = byId.get(e.to)
        if (!from || !to) return null
        const { a, b, c1, c2 } = edgeEnds(from, to)
        const d = `M ${a.x} ${a.y} C ${c1.x} ${c1.y}, ${c2.x} ${c2.y}, ${b.x} ${b.y}`
        const on = selectedId === e.id
        const label = (e.label ?? '').trim()
        const m = midpoint(a, c1, c2, b)
        const w = label ? label.length * 6.4 + 14 : 0
        // In run view a taken edge is the one whose target actually ran.
        const taken = runNodes ? runNodes[e.to]?.status : undefined
        const dim = taken === 'skipped'
        return (
          <g key={e.id} className={`wf-edge-g${dim ? ' wf-edge-dim' : ''}`}>
            {/* Selecting on pointerdown, not click: the canvas captures the
                pointer for panning, which re-targets the later click event. */}
            <path
              className="wf-edge-hit"
              d={d}
              onPointerDown={(ev) => {
                ev.stopPropagation()
                onSelect(e.id)
              }}
            />
            <path
              className={`wf-edge${on ? ' wf-edge-sel' : ''}`}
              d={d}
              markerEnd={`url(#${on ? 'wf-arrow-on' : 'wf-arrow'})`}
            />
            {label ? (
              <g>
                <rect
                  className="wf-edge-label-bg"
                  x={m.x - w / 2}
                  y={m.y - 9}
                  width={w}
                  height={18}
                  rx={9}
                />
                <text className="wf-edge-label" x={m.x} y={m.y + 4} textAnchor="middle">
                  {label}
                </text>
              </g>
            ) : null}
          </g>
        )
      })}
    </svg>
  )
}

function NodeCard({
  node,
  agents,
  selected,
  isSource,
  runState,
  onDown,
  onMove,
  onUp,
  onActivate,
}: {
  node: WorkflowNode
  agents: Agent[]
  selected: boolean
  isSource: boolean
  runState: WorkflowRunNodeState | null
  onDown: (e: ReactPointerEvent<HTMLDivElement>, node: WorkflowNode) => void
  onMove: (e: ReactPointerEvent<HTMLDivElement>) => void
  onUp: () => void
  onActivate: (id: string) => void
}) {
  const pos = posOf(node)
  const agent = node.type === 'step' ? findAgent(agents, node) : null
  const status = runState?.status ?? null
  const sub =
    node.type === 'branch'
      ? (node.condition ?? '').trim() || 'no question yet'
      : (node.instructions ?? '').trim()

  const classes = [
    'wf-node',
    `wf-node-${node.type}`,
    selected ? 'wf-node-sel' : '',
    isSource ? 'wf-node-src' : '',
    status ? `wf-node-run wf-node-${status}` : '',
  ]
    .filter(Boolean)
    .join(' ')

  return (
    <div
      className={classes}
      style={{ left: pos.x, top: pos.y, width: NODE_W, height: NODE_H }}
      role="button"
      tabIndex={0}
      aria-pressed={selected}
      title={node.title || NODE_LABEL[node.type]}
      onPointerDown={(e) => onDown(e, node)}
      onPointerMove={onMove}
      onPointerUp={onUp}
      onPointerCancel={onUp}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault()
          onActivate(node.id)
        }
      }}
    >
      <div className="wf-node-head">
        <span className="wf-node-icon" aria-hidden="true">
          {NODE_ICON[node.type]}
        </span>
        <span className="wf-node-title ellipsis">{node.title || NODE_LABEL[node.type]}</span>
        {status ? (
          <span className={`wf-node-flag wf-flag-${status}`} title={`run: ${status}`}>
            {RUN_GLYPH[status]}
          </span>
        ) : null}
      </div>
      <div className="wf-node-sub">
        {node.type === 'step' ? (
          agent ? (
            <>
              <StatusLight status={agent.status} detail={agent.status_detail} />
              <span className="ellipsis">{agent.name}</span>
            </>
          ) : (
            <span className="wf-node-warn ellipsis">
              {(node.agent_name ?? '').trim() || 'no agent yet'}
            </span>
          )
        ) : (
          <span className="muted ellipsis">{sub || NODE_LABEL[node.type]}</span>
        )}
      </div>
      {node.type === 'step' && sub ? <div className="wf-node-note ellipsis">{sub}</div> : null}
    </div>
  )
}

// ---------------------------------------------------------------------------
// inspector
// ---------------------------------------------------------------------------

function NodeInspector({
  node,
  agents,
  graph,
  onPatch,
  onDelete,
  onSelectEdge,
}: {
  node: WorkflowNode
  agents: Agent[]
  graph: WorkflowGraph
  onPatch: (patch: Partial<WorkflowNode>) => void
  onDelete: () => void
  onSelectEdge: (id: string) => void
}) {
  const onFail = node.on_fail ?? 'stop'
  const outgoing = graph.edges.filter((e) => e.from === node.id)
  const incoming = graph.edges.filter((e) => e.to === node.id)
  return (
    <>
      <div className="wf-insp-head">
        <span aria-hidden="true">{NODE_ICON[node.type]}</span>
        <span className="strong">{NODE_LABEL[node.type]}</span>
        <span className="spacer" />
        <code className="mono muted small">{node.id}</code>
      </div>

      <div className="field-block">
        <label className="lbl" htmlFor="wf-i-title">
          {node.type === 'gate' ? 'Gate label' : 'Title'}
        </label>
        <div className="field-ctl">
          <input
            id="wf-i-title"
            className="input"
            value={node.title}
            onChange={(e) => onPatch({ title: e.target.value })}
          />
        </div>
      </div>

      {node.type === 'step' ? (
        <>
          <div className="field-block">
            <label className="lbl" htmlFor="wf-i-agent">
              Agent
            </label>
            <div className="field-ctl">
              <select
                id="wf-i-agent"
                className="select"
                value={node.agent_id == null ? '' : String(node.agent_id)}
                onChange={(e) => {
                  const id = e.target.value ? Number(e.target.value) : null
                  const agent = id == null ? null : agents.find((a) => a.id === id) ?? null
                  onPatch({ agent_id: id, agent_name: agent?.name ?? null })
                }}
              >
                <option value="">— pick an agent —</option>
                {agents.map((a) => (
                  <option key={a.id} value={a.id}>
                    {a.name}
                    {a.role ? ` · ${a.role}` : ''}
                  </option>
                ))}
              </select>
            </div>
            {node.agent_id == null && (node.agent_name ?? '').trim() ? (
              <div className="muted small wrap">
                The Administrator asked for “{node.agent_name}”, which is not in this project yet.
              </div>
            ) : null}
          </div>

          <div className="field-block">
            <label className="lbl" htmlFor="wf-i-instr">
              Instructions
            </label>
            <div className="field-ctl">
              <textarea
                id="wf-i-instr"
                className="input wf-insp-area"
                rows={5}
                placeholder="What this agent should do with the previous steps’ output"
                value={node.instructions ?? ''}
                onChange={(e) => onPatch({ instructions: e.target.value })}
              />
            </div>
          </div>

          <div className="field-block">
            <label className="lbl" htmlFor="wf-i-fail">
              On failure
            </label>
            <div className="field-ctl wf-insp-row">
              <select
                id="wf-i-fail"
                className="select"
                value={onFail}
                onChange={(e) =>
                  onPatch({ on_fail: e.target.value as NonNullable<WorkflowNode['on_fail']> })
                }
              >
                <option value="stop">stop the run</option>
                <option value="continue">carry on</option>
                <option value="retry">retry</option>
              </select>
              {onFail === 'retry' ? (
                <input
                  className="input wf-insp-num"
                  type="number"
                  min={1}
                  max={5}
                  aria-label="Retries"
                  value={node.retries ?? 1}
                  onChange={(e) => onPatch({ retries: clamp(Number(e.target.value) || 1, 1, 5) })}
                />
              ) : null}
            </div>
          </div>
        </>
      ) : null}

      {node.type === 'gate' ? (
        <div className="field-block">
          <label className="lbl" htmlFor="wf-i-gate">
            What you are approving
          </label>
          <div className="field-ctl">
            <textarea
              id="wf-i-gate"
              className="input wf-insp-area"
              rows={4}
              placeholder="Publishing the newsletter to every subscriber"
              value={node.instructions ?? ''}
              onChange={(e) => onPatch({ instructions: e.target.value })}
            />
          </div>
          <div className="muted small wrap">
            The run pauses here and asks you in the 🔔 inbox before going on.
          </div>
        </div>
      ) : null}

      {node.type === 'branch' ? (
        <div className="field-block">
          <label className="lbl" htmlFor="wf-i-cond">
            Yes/no question about the previous output
          </label>
          <div className="field-ctl">
            <textarea
              id="wf-i-cond"
              className="input wf-insp-area"
              rows={3}
              placeholder="Did the review find anything that must be fixed?"
              value={node.condition ?? ''}
              onChange={(e) => onPatch({ condition: e.target.value })}
            />
          </div>
          <div className="muted small wrap">
            Needs two outgoing edges, one labelled <code className="mono">yes</code> and one{' '}
            <code className="mono">no</code>.
          </div>
        </div>
      ) : null}

      {node.type === 'join' ? (
        <div className="muted small wrap">A join waits for every incoming branch to finish.</div>
      ) : null}

      {/* Edges are only clickable on the canvas, so list them here too — this is
          the keyboard route to labelling a branch's yes/no connections. */}
      {outgoing.length > 0 || incoming.length > 0 ? (
        <div className="field-block">
          <span className="lbl">Connections</span>
          <div className="wf-conn-list">
            {incoming.map((e) => (
              <button
                key={e.id}
                className="wf-conn"
                onClick={() => onSelectEdge(e.id)}
                title="Select this connection"
              >
                <span className="muted">←</span>
                <span className="ellipsis">
                  {nodeLabel(
                    graph.nodes.find((n) => n.id === e.from),
                    e.from,
                  )}
                </span>
                {e.label ? <span className="chip">{e.label}</span> : null}
              </button>
            ))}
            {outgoing.map((e) => (
              <button
                key={e.id}
                className="wf-conn"
                onClick={() => onSelectEdge(e.id)}
                title="Select this connection"
              >
                <span className="muted">→</span>
                <span className="ellipsis">
                  {nodeLabel(
                    graph.nodes.find((n) => n.id === e.to),
                    e.to,
                  )}
                </span>
                {e.label ? <span className="chip">{e.label}</span> : null}
              </button>
            ))}
          </div>
        </div>
      ) : null}

      <div className="row-right">
        <button className="btn btn-xs btn-danger" onClick={onDelete}>
          Delete node
        </button>
      </div>
    </>
  )
}

function EdgeInspector({
  edge,
  graph,
  onPatch,
  onDelete,
}: {
  edge: WorkflowEdge
  graph: WorkflowGraph
  onPatch: (patch: Partial<WorkflowEdge>) => void
  onDelete: () => void
}) {
  const from = graph.nodes.find((n) => n.id === edge.from)
  const to = graph.nodes.find((n) => n.id === edge.to)
  const branch = from?.type === 'branch'
  return (
    <>
      <div className="wf-insp-head">
        <span aria-hidden="true">→</span>
        <span className="strong">Connection</span>
        <span className="spacer" />
        <code className="mono muted small">{edge.id}</code>
      </div>
      <div className="muted small wrap">
        {nodeLabel(from, edge.from)} → {nodeLabel(to, edge.to)}
      </div>
      <div className="field-block">
        <label className="lbl" htmlFor="wf-i-label">
          Label
        </label>
        <div className="field-ctl wf-insp-row">
          <input
            id="wf-i-label"
            className="input"
            placeholder={branch ? 'yes or no' : 'optional'}
            value={edge.label ?? ''}
            onChange={(e) => onPatch({ label: e.target.value })}
          />
          {branch ? (
            <>
              <button className="btn btn-xs" onClick={() => onPatch({ label: 'yes' })}>
                yes
              </button>
              <button className="btn btn-xs" onClick={() => onPatch({ label: 'no' })}>
                no
              </button>
            </>
          ) : null}
        </div>
      </div>
      <div className="row-right">
        <button className="btn btn-xs btn-danger" onClick={onDelete}>
          Delete connection
        </button>
      </div>
    </>
  )
}

/** §27.6 — output / error / task link, plus Approve-Deny for a waiting gate. */
function RunNodePanel({
  node,
  state,
  agent,
  onDecided,
  onOpenAgent,
}: {
  node: WorkflowNode
  state: WorkflowRunNodeState
  agent: Agent | null
  onDecided: () => void
  onOpenAgent?: (agentId: number) => void
}) {
  const [busy, setBusy] = useState<'approve' | 'deny' | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const approvalId = state.approval_id ?? null

  const decide = (kind: 'approve' | 'deny') => {
    if (approvalId == null) return
    setBusy(kind)
    setErr(null)
    void (kind === 'approve' ? api.approve(approvalId) : api.deny(approvalId))
      .then(() => onDecided())
      .catch((e: unknown) => setErr(errMsg(e)))
      .finally(() => setBusy(null))
  }

  return (
    <div className="wf-insp-sec">
      <div className="wf-insp-head">
        <span className={`wf-run-dot wf-flag-${state.status}`} aria-hidden="true" />
        <span className="strong">This run · {state.status}</span>
      </div>
      {state.started_at ? (
        <div className="muted small">
          started {clockTime(state.started_at)}
          {state.finished_at ? ` · finished ${clockTime(state.finished_at)}` : ''}
        </div>
      ) : null}
      {state.decision ? <div className="muted small">decision: {state.decision}</div> : null}

      {state.status === 'waiting' && approvalId != null ? (
        <div className="wf-gate-ask">
          <span className="small wrap">
            {node.instructions?.trim() || node.title || 'This gate is waiting for you.'}
          </span>
          <span className="appr-actions">
            <button
              className="btn btn-xs btn-primary"
              disabled={busy !== null}
              onClick={() => decide('approve')}
            >
              {busy === 'approve' ? '…' : 'Approve'}
            </button>
            <button
              className="btn btn-xs btn-danger"
              disabled={busy !== null}
              onClick={() => decide('deny')}
            >
              {busy === 'deny' ? '…' : 'Deny'}
            </button>
          </span>
          {err ? <span className="error small wrap">{err}</span> : null}
        </div>
      ) : null}
      {state.status === 'waiting' && approvalId == null ? (
        <div className="muted small wrap">Waiting — the approval is in the 🔔 inbox.</div>
      ) : null}

      {state.error ? <div className="error small wrap">{state.error}</div> : null}
      {state.output ? <pre className="wf-out mono">{state.output}</pre> : null}
      {!state.output && !state.error && state.status === 'pending' ? (
        <div className="muted small">Not started yet.</div>
      ) : null}

      {state.task_id != null ? (
        <div className="wf-insp-row">
          <span className="muted small">task #{state.task_id}</span>
          {agent && onOpenAgent ? (
            <button className="btn btn-xs" onClick={() => onOpenAgent(agent.id)}>
              Open {agent.name} ↗
            </button>
          ) : null}
        </div>
      ) : null}
    </div>
  )
}

// ---------------------------------------------------------------------------
// trigger editor
// ---------------------------------------------------------------------------

function TriggerEditor({
  trigger,
  scheduleApproved,
  onChange,
  onApprove,
  onReject,
}: {
  trigger: WorkflowTrigger
  scheduleApproved: boolean
  onChange: (trigger: WorkflowTrigger) => void
  onApprove?: () => void
  onReject?: () => void
}) {
  const expr = trigger.cron_expr ?? '0 9 * * *'
  return (
    <div className="wf-trigger">
      <span className="lbl">Trigger</span>
      <div className="wf-trigger-kinds" role="group" aria-label="Trigger type">
        {(['manual', 'schedule', 'event'] as WorkflowTriggerType[]).map((t) => (
          <button
            key={t}
            className={`btn btn-xs${trigger.type === t ? ' btn-active' : ''}`}
            aria-pressed={trigger.type === t}
            onClick={() =>
              onChange(
                t === 'schedule'
                  ? { type: 'schedule', cron_expr: expr, human_freq: humanFreq(expr) }
                  : t === 'event'
                    ? { type: 'event', source: trigger.source ?? 'github_issue', filter: null }
                    : { type: 'manual' },
              )
            }
          >
            {t === 'manual' ? '▷ manual' : t === 'schedule' ? '⏰ schedule' : '⚡ event'}
          </button>
        ))}
      </div>

      {trigger.type === 'schedule' ? (
        <>
          {SCHEDULE_PRESETS.map((p) => (
            <button
              key={p.expr}
              className={`btn btn-xs${expr === p.expr ? ' btn-active' : ''}`}
              onClick={() =>
                onChange({ type: 'schedule', cron_expr: p.expr, human_freq: p.label })
              }
            >
              {p.label}
            </button>
          ))}
          <input
            className="input mono wf-cron"
            value={expr}
            placeholder="min hour dom mon dow"
            aria-label="Cron expression"
            onChange={(e) =>
              onChange({
                type: 'schedule',
                cron_expr: e.target.value,
                human_freq: humanFreq(e.target.value),
              })
            }
          />
          <span className="muted small">shows as “{triggerFreq(trigger) || humanFreq(expr)}”</span>
          {!scheduleApproved ? (
            <>
              <span className="chip chip-warn">awaiting approval</span>
              {onApprove ? (
                <button className="btn btn-xs btn-primary" onClick={onApprove}>
                  Approve
                </button>
              ) : null}
              {onReject ? (
                <button className="btn btn-xs btn-danger" onClick={onReject}>
                  Reject
                </button>
              ) : null}
            </>
          ) : null}
        </>
      ) : null}

      {trigger.type === 'event' ? (
        <>
          <select
            className="select wf-event-src"
            value={trigger.source ?? 'github_issue'}
            aria-label="Event source"
            onChange={(e) =>
              onChange({ type: 'event', source: e.target.value, filter: trigger.filter ?? null })
            }
          >
            {EVENT_SOURCES.map((s) => (
              <option key={s} value={s}>
                {s.replace(/_/g, ' ')}
              </option>
            ))}
          </select>
          <span className="chip wf-chip-event">coming soon — stored, but nothing fires it yet</span>
        </>
      ) : null}
    </div>
  )
}

// ---------------------------------------------------------------------------
// the editor
// ---------------------------------------------------------------------------

export function WorkflowEditor({
  workflowId,
  project,
  liveRuns,
  confirm,
  onClose,
  onChanged,
  onOpenAgent,
}: {
  workflowId: number
  project: Project
  /** Live `workflow_run` events by run id (SPEC-v3 §27.5). */
  liveRuns: Record<number, WorkflowRun>
  confirm: (request: ConfirmRequest) => Promise<ConfirmResult>
  onClose: () => void
  onChanged: () => void
  onOpenAgent?: (agentId: number) => void
}) {
  const agents = useMemo(() => projectWorkflowAgents(project.agents ?? [], project.id), [project.agents, project.id])

  const [wf, setWf] = useState<Workflow | null>(null)
  const [loadErr, setLoadErr] = useState<string | null>(null)
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [graph, setGraph] = useState<WorkflowGraph>({ nodes: [], edges: [] })
  const [trigger, setTrigger] = useState<WorkflowTrigger>({ type: 'manual' })
  const [baseline, setBaseline] = useState<string | null>(null)
  const [sel, setSel] = useState<{ kind: 'node' | 'edge'; id: string } | null>(null)
  const [connect, setConnect] = useState(false)
  const [connectFrom, setConnectFrom] = useState<string | null>(null)
  const [ask, setAsk] = useState<{ from: string; to: string } | null>(null)
  const [errors, setErrors] = useState<string[] | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [view, setView] = useState({ x: 0, y: 0, k: 1 })
  const [runs, setRuns] = useState<WorkflowRun[]>([])
  const [runId, setRunId] = useState<number | null>(null)
  const [showRun, setShowRun] = useState(false)
  const [agentQuery, setAgentQuery] = useState('')
  const [dragOver, setDragOver] = useState(false)

  const canvasRef = useRef<HTMLDivElement | null>(null)
  const dragRef = useRef<{ id: string; px: number; py: number; ox: number; oy: number } | null>(null)
  const panRef = useRef<{ px: number; py: number; ox: number; oy: number } | null>(null)

  const dirty = baseline !== null && fingerprint(name, description, graph, trigger) !== baseline

  // ---- load ---------------------------------------------------------------

  /** Scale and centre so a whole graph is on screen. */
  const fitTo = useCallback((g: WorkflowGraph) => {
    const el = canvasRef.current
    if (!el || g.nodes.length === 0) {
      setView({ x: 0, y: 0, k: 1 })
      return
    }
    const xs = g.nodes.map((n) => posOf(n).x)
    const ys = g.nodes.map((n) => posOf(n).y)
    const minX = Math.min(...xs)
    const minY = Math.min(...ys)
    const w = Math.max(...xs) + NODE_W - minX
    const h = Math.max(...ys) + NODE_H - minY
    const k = clamp(
      Math.min((el.clientWidth - 48) / w, (el.clientHeight - 48) / h, 1),
      MIN_K,
      MAX_K,
    )
    // When the graph is wider than the canvas even at minimum zoom, anchor its start
    // at the left edge instead of centring — the Start card must stay visible.
    const overflowX = w * k > el.clientWidth - 24
    setView({
      k,
      x: overflowX ? 16 - minX * k : (el.clientWidth - w * k) / 2 - minX * k,
      y: (el.clientHeight - h * k) / 2 - minY * k,
    })
  }, [])

  // Only the first load frames the graph; a save must not move the canvas under
  // someone who has just panned to the corner they were working in.
  const framedRef = useRef(false)
  const pendingFitRef = useRef<WorkflowGraph | null>(null)
  const adopt = useCallback(
    (w: Workflow) => {
      const g = withPositions(normalizeGraph(w.graph))
      const t = w.trigger ?? { type: 'manual' }
      const d = w.description ?? ''
      setWf(w)
      setName(w.name)
      setDescription(d)
      setGraph(g)
      setTrigger(t)
      // The generated positions are part of the baseline on purpose: opening a
      // workflow the Administrator wrote should not look like an unsaved edit.
      setBaseline(fingerprint(w.name, d, g, t))
      if (!framedRef.current) {
        framedRef.current = true
        // The canvas may not have its final size on the very first paint (the
        // run strip and trigger row land a frame later), so frame it after layout
        // and once more when the canvas settles.
        fitTo(g)
        pendingFitRef.current = g
        requestAnimationFrame(() => requestAnimationFrame(() => {
          if (pendingFitRef.current === g) fitTo(g)
        }))
      }
    },
    [fitTo],
  )

  // Re-frame on canvas resizes until the person pans or zooms by hand.
  useEffect(() => {
    const el = canvasRef.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver(() => {
      const g = pendingFitRef.current
      if (g && el.clientWidth > 0 && el.clientHeight > 0) fitTo(g)
    })
    ro.observe(el)
    return () => ro.disconnect()
  }, [fitTo])

  const load = useCallback(async () => {
    setLoadErr(null)
    try {
      const res = await optional(api.workflow(workflowId))
      if (res === null) {
        setLoadErr('This backend has no /api/workflows yet — the editor needs a newer GrokPot.')
        return
      }
      adopt(res)
    } catch (e) {
      setLoadErr(errMsg(e))
    }
  }, [adopt, workflowId])

  /** Run history is decoration — a backend that cannot list runs is not an error. */
  const loadRuns = useCallback(async () => {
    const res = await quiet(api.workflowRuns(workflowId, 20))
    if (Array.isArray(res)) setRuns(res)
  }, [workflowId])

  useEffect(() => {
    void load()
  }, [load])

  useEffect(() => {
    void loadRuns()
  }, [loadRuns])

  // A run that is still moving colours the graph as soon as the editor opens.
  const seededRun = useRef(false)
  const mergedRuns = useMemo(() => {
    const byId = new Map<number, WorkflowRun>()
    for (const r of runs) byId.set(r.id, r)
    for (const r of Object.values(liveRuns)) if (r.workflow_id === workflowId) byId.set(r.id, r)
    return [...byId.values()].sort((a, b) => b.id - a.id)
  }, [runs, liveRuns, workflowId])

  useEffect(() => {
    if (seededRun.current || mergedRuns.length === 0) return
    seededRun.current = true
    if (isActiveRun(mergedRuns[0].status)) {
      setRunId(mergedRuns[0].id)
      setShowRun(true)
    }
  }, [mergedRuns])

  const run = useMemo(
    () => mergedRuns.find((r) => r.id === runId) ?? mergedRuns[0] ?? null,
    [mergedRuns, runId],
  )
  const runNodes = showRun && run ? run.state?.nodes ?? {} : null

  // The socket carries every transition, but polling keeps a live run honest if
  // the backend is mid-deploy or the event was missed.
  const activeRunId = run && isActiveRun(run.status) ? run.id : null
  useEffect(() => {
    if (activeRunId == null) return
    const timer = window.setInterval(() => {
      void quiet(api.workflowRun(activeRunId)).then((r) => {
        if (r) setRuns((cur) => upsertRun(cur, r))
      })
    }, 4000)
    return () => window.clearInterval(timer)
  }, [activeRunId])

  // Ctrl/Cmd+wheel zooms about the pointer — React's own wheel listener is
  // passive, so preventDefault needs a native one.
  useEffect(() => {
    const el = canvasRef.current
    if (!el) return
    const onWheel = (e: WheelEvent) => {
      if (!(e.ctrlKey || e.metaKey)) return
      e.preventDefault()
      const rect = el.getBoundingClientRect()
      const px = e.clientX - rect.left
      const py = e.clientY - rect.top
      setView((v) => {
        const k = clamp(v.k * Math.exp(-e.deltaY * 0.0015), MIN_K, MAX_K)
        if (k === v.k) return v
        return { k, x: px - ((px - v.x) * k) / v.k, y: py - ((py - v.y) * k) / v.k }
      })
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => el.removeEventListener('wheel', onWheel)
  }, [])

  useEffect(() => {
    if (!note) return
    const t = window.setTimeout(() => setNote(null), 5000)
    return () => window.clearTimeout(t)
  }, [note])

  useEffect(() => {
    if (!err) return
    const t = window.setTimeout(() => setErr(null), 9000)
    return () => window.clearTimeout(t)
  }, [err])

  // ---- graph editing ------------------------------------------------------

  const patchNode = (id: string, patch: Partial<WorkflowNode>) => {
    setGraph((g) => ({ ...g, nodes: g.nodes.map((n) => (n.id === id ? { ...n, ...patch } : n)) }))
  }

  const patchEdge = (id: string, patch: Partial<WorkflowEdge>) => {
    setGraph((g) => ({ ...g, edges: g.edges.map((e) => (e.id === id ? { ...e, ...patch } : e)) }))
  }

  const addNode = (type: WorkflowNodeType, agent?: Agent, position?: Point) => {
    if (baseline === null) return
    pendingFitRef.current = null
    setShowRun(false)
    const rect = canvasRef.current?.getBoundingClientRect()
    const cx = ((rect ? rect.width : 900) / 2 - view.x) / view.k - NODE_W / 2
    const cy = ((rect ? rect.height : 520) / 2 - view.y) / view.k - NODE_H / 2
    let x = position?.x ?? Math.round(cx)
    let y = position?.y ?? Math.round(cy)
    // Never drop a card exactly on another one.
    while (graph.nodes.some((n) => Math.abs(posOf(n).x - x) < 16 && Math.abs(posOf(n).y - y) < 16)) {
      x += 26
      y += 26
    }
    const id = freshId('n', new Set(graph.nodes.map((n) => n.id)))
    const node: WorkflowNode = {
      id,
      type,
      title:
        type === 'step'
          ? agent?.name ?? 'New step'
          : type === 'gate'
            ? 'Approve before continuing'
            : type === 'branch'
              ? 'Decide'
              : NODE_LABEL[type],
      position: { x, y },
      ...(type === 'step' ? { instructions: '', on_fail: 'stop' as const, ...(agent ? { agent_id: agent.id, agent_name: agent.name } : {}) } : {}),
      ...(type === 'branch' ? { condition: '' } : {}),
    }
    setGraph((g) => ({ ...g, nodes: [...g.nodes, node] }))
    setSel({ kind: 'node', id })
    setErrors(null)
  }

  const addEdge = (from: string, to: string, label: string | null) => {
    const id = freshId('e', new Set(graph.edges.map((e) => e.id)))
    setGraph((g) => ({ ...g, edges: [...g.edges, { id, from, to, label }] }))
    setSel({ kind: 'edge', id })
    setErrors(null)
  }

  const deleteSelection = () => {
    if (!sel) return
    if (sel.kind === 'edge') {
      setGraph((g) => ({ ...g, edges: g.edges.filter((e) => e.id !== sel.id) }))
    } else {
      setGraph((g) => ({
        nodes: g.nodes.filter((n) => n.id !== sel.id),
        edges: g.edges.filter((e) => e.from !== sel.id && e.to !== sel.id),
      }))
    }
    setSel(null)
    setErrors(null)
  }

  /** Connect mode: first tap picks the source, second one draws the edge. */
  const tapNode = (id: string) => {
    if (!connect) {
      setSel({ kind: 'node', id })
      return
    }
    if (connectFrom === null) {
      setConnectFrom(id)
      setSel({ kind: 'node', id })
      return
    }
    if (connectFrom === id) {
      setNote('A node cannot follow itself.')
      return
    }
    if (graph.edges.some((e) => e.from === connectFrom && e.to === id)) {
      setNote('Those two are connected already.')
      setConnectFrom(null)
      return
    }
    const src = graph.nodes.find((n) => n.id === connectFrom)
    if (src?.type === 'branch') {
      setAsk({ from: connectFrom, to: id })
      setConnectFrom(null)
      return
    }
    addEdge(connectFrom, id, null)
    setConnectFrom(null)
  }

  const nudge = (id: string, key: string, step: number) => {
    const node = graph.nodes.find((n) => n.id === id)
    if (!node) return
    const p = posOf(node)
    const dx = key === 'ArrowLeft' ? -step : key === 'ArrowRight' ? step : 0
    const dy = key === 'ArrowUp' ? -step : key === 'ArrowDown' ? step : 0
    patchNode(id, { position: { x: p.x + dx, y: p.y + dy } })
  }

  // ---- pointer: drag a node, pan the background ---------------------------

  const onNodeDown = (e: ReactPointerEvent<HTMLDivElement>, node: WorkflowNode) => {
    if (e.button !== 0) return
    e.stopPropagation()
    if (connect) {
      tapNode(node.id)
      return
    }
    setSel({ kind: 'node', id: node.id })
    const p = posOf(node)
    dragRef.current = { id: node.id, px: e.clientX, py: e.clientY, ox: p.x, oy: p.y }
    e.currentTarget.setPointerCapture(e.pointerId)
  }

  const onNodeMove = (e: ReactPointerEvent<HTMLDivElement>) => {
    const d = dragRef.current
    if (!d) return
    const dx = (e.clientX - d.px) / view.k
    const dy = (e.clientY - d.py) / view.k
    if (Math.abs(dx) < 1 && Math.abs(dy) < 1) return
    patchNode(d.id, { position: { x: Math.round(d.ox + dx), y: Math.round(d.oy + dy) } })
  }

  const onNodeUp = () => {
    dragRef.current = null
  }

  const onCanvasDown = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return
    setSel(null)
    setConnectFrom(null)
    setAsk(null)
    panRef.current = { px: e.clientX, py: e.clientY, ox: view.x, oy: view.y }
    e.currentTarget.setPointerCapture(e.pointerId)
  }

  const onCanvasMove = (e: ReactPointerEvent<HTMLDivElement>) => {
    const p = panRef.current
    if (!p) return
    pendingFitRef.current = null
    setView((v) => ({ ...v, x: p.ox + (e.clientX - p.px), y: p.oy + (e.clientY - p.py) }))
  }

  const onCanvasUp = () => {
    panRef.current = null
  }

  const zoom = (factor: number) => {
    setView((v) => {
      const k = clamp(v.k * factor, MIN_K, MAX_K)
      const el = canvasRef.current
      const cx = (el?.clientWidth ?? 900) / 2
      const cy = (el?.clientHeight ?? 520) / 2
      return { k, x: cx - ((cx - v.x) * k) / v.k, y: cy - ((cy - v.y) * k) / v.k }
    })
  }

  /** Re-layout everything with dagre, then frame it (§27.6 "Auto-layout"). */
  const relayout = () => {
    const laid = autoLayout(graph)
    setGraph(laid)
    setErrors(null)
    fitTo(laid)
  }

  // ---- server actions -----------------------------------------------------

  const save = useCallback(async () => {
    const clean = name.trim()
    if (!clean) {
      setErr('Give the workflow a name first.')
      return
    }
    setBusy('save')
    setNote(null)
    setErr(null)
    try {
      const res = await optional(
        api.updateWorkflow(workflowId, {
          name: clean,
          description: description.trim(),
          trigger,
          graph,
        }),
      )
      if (res === null) {
        setErr('Saving workflows needs a newer backend.')
        return
      }
      adopt(res)
      setErrors(null)
      setNote('Saved.')
      onChanged()
    } catch (e) {
      // A 400 from the backend's own validate() lands here — show it verbatim.
      setErr(errMsg(e))
    } finally {
      setBusy(null)
    }
  }, [adopt, description, graph, name, onChanged, trigger, workflowId])

  // Cmd/Ctrl+S saves from anywhere in the editor (§27.6).
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && (e.key === 's' || e.key === 'S')) {
        e.preventDefault()
        if (dirty) void save()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [dirty, save])

  // Reloading or closing the window with unsaved work asks the browser to check.
  useEffect(() => {
    if (!dirty) return
    const onBeforeUnload = (e: BeforeUnloadEvent) => e.preventDefault()
    window.addEventListener('beforeunload', onBeforeUnload)
    return () => window.removeEventListener('beforeunload', onBeforeUnload)
  }, [dirty])

  const validate = async () => {
    setBusy('validate')
    setErr(null)
    const local = validateGraph(graph)
    try {
      const res = await optional(api.validateWorkflow(workflowId, graph))
      const server = Array.isArray(res?.errors) ? res.errors : []
      const all = [...new Set([...local, ...server])]
      setErrors(all)
      setNote(all.length === 0 ? 'The graph is valid.' : null)
    } catch (e) {
      setErrors(local)
      setErr(errMsg(e))
    } finally {
      setBusy(null)
    }
  }

  const startRun = async () => {
    setBusy('run')
    setNote(null)
    setErr(null)
    try {
      const res = await optional(api.runWorkflow(workflowId))
      if (res === null) {
        setErr('Running workflows needs a newer backend.')
        return
      }
      setRuns((cur) => upsertRun(cur, res))
      setRunId(res.id)
      setShowRun(true)
      onChanged()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(null)
    }
  }

  const cancelRun = async () => {
    if (!run) return
    setBusy('cancel')
    setErr(null)
    try {
      const res = await optional(api.cancelWorkflowRun(run.id))
      if (res === null) setErr('Cancelling runs needs a newer backend.')
      else setRuns((cur) => upsertRun(cur, res))
      onChanged()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(null)
    }
  }

  const decideSchedule = async (approve: boolean) => {
    setBusy('schedule')
    setErr(null)
    try {
      const res = await optional(
        approve ? api.approveWorkflowSchedule(workflowId) : api.rejectWorkflowSchedule(workflowId),
      )
      if (res === null) {
        setErr('Deciding schedules needs a newer backend.')
      } else if (dirty) {
        // Never let a decision throw away the graph being edited: take only the
        // flags and the trigger (a rejection reverts it to manual).
        setWf(res)
        setTrigger(res.trigger ?? { type: 'manual' })
      } else {
        adopt(res)
      }
      onChanged()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(null)
    }
  }

  const refreshRun = () => {
    if (!run) return
    void quiet(api.workflowRun(run.id)).then((r) => {
      if (r) setRuns((cur) => upsertRun(cur, r))
    })
  }

  /** Leaving with unsaved work asks first (§27.6). */
  const leave = () => {
    void (async () => {
      if (dirty) {
        const res = await confirm({
          title: 'Leave without saving?',
          body: `“${name}” has changes that are not saved yet.`,
          confirmLabel: 'Discard changes',
          cancelLabel: 'Keep editing',
        })
        if (!res.ok) return
      }
      onClose()
    })()
  }

  // ---- render -------------------------------------------------------------

  if (loadErr) {
    return (
      <div className="wf-editor">
        <div className="tab-head">
          <button className="btn btn-xs" onClick={onClose}>
            ← Workflows
          </button>
          <span className="spacer" />
          <button className="btn btn-xs" onClick={() => void load()}>
            Retry
          </button>
        </div>
        <div className="empty">{loadErr}</div>
      </div>
    )
  }

  const selectedNode =
    sel?.kind === 'node' ? graph.nodes.find((n) => n.id === sel.id) ?? null : null
  const selectedEdge =
    sel?.kind === 'edge' ? graph.edges.find((e) => e.id === sel.id) ?? null : null
  const selectedRunState =
    runNodes && selectedNode ? runNodes[selectedNode.id] ?? null : null

  const worldW =
    Math.max(NODE_W, ...graph.nodes.map((n) => posOf(n).x + NODE_W), 900) + WORLD_PAD
  const worldH =
    Math.max(NODE_H, ...graph.nodes.map((n) => posOf(n).y + NODE_H), 460) + WORLD_PAD
  const hasStart = graph.nodes.some((n) => n.type === 'start')
  const askNode = ask ? graph.nodes.find((n) => n.id === ask.to) ?? null : null

  return (
    <div className="wf-editor">
      <div className="wf-ed-head">
        <button className="btn btn-xs" onClick={leave} title="Back to the workflow list">
          ← Workflows
        </button>
        <input
          className="input wf-name"
          value={name}
          aria-label="Workflow name"
          onChange={(e) => setName(e.target.value)}
        />
        {wf ? <span className={`chip chip-status chip-${wf.status}`}>{wf.status}</span> : null}
        {wf ? <span className="muted small">v{wf.version}</span> : null}
        {dirty ? (
          <span className="chip chip-warn" title="Unsaved changes">
            unsaved
          </span>
        ) : null}
        <span className="spacer" />
        {err ? <span className="error small wrap">{err}</span> : null}
        {!err && note ? <span className="muted small wrap">{note}</span> : null}
      </div>

      <div className="wf-toolbar">
        <div className="wf-tool-group" role="group" aria-label="Add a node">
          {!hasStart ? (
            <button className="btn btn-xs" onClick={() => addNode('start')}>
              + Start
            </button>
          ) : null}
          <button className="btn btn-xs" onClick={() => addNode('step')}>
            + Step
          </button>
          <button className="btn btn-xs" onClick={() => addNode('gate')}>
            + Gate
          </button>
          <button className="btn btn-xs" onClick={() => addNode('branch')}>
            + Branch
          </button>
          <button className="btn btn-xs" onClick={() => addNode('join')}>
            + Join
          </button>
          <button className="btn btn-xs" onClick={() => addNode('end')}>
            + End
          </button>
        </div>

        <div className="wf-tool-group">
          <button
            className={`btn btn-xs${connect ? ' btn-active' : ''}`}
            aria-pressed={connect}
            title="Click a source node, then its target"
            onClick={() => {
              setConnect((v) => !v)
              setConnectFrom(null)
            }}
          >
            🔗 Connect
          </button>
          <button className="btn btn-xs btn-danger" disabled={!sel} onClick={deleteSelection}>
            Delete
          </button>
          <button className="btn btn-xs" title="Re-layout every card with dagre" onClick={relayout}>
            Auto-layout
          </button>
        </div>

        <div className="wf-tool-group">
          <button className="btn btn-xs" disabled={busy !== null} onClick={() => void validate()}>
            Validate
          </button>
          <button
            className="btn btn-xs btn-primary"
            disabled={!dirty || busy !== null}
            title="Save (⌘/Ctrl+S)"
            onClick={() => void save()}
          >
            {busy === 'save' ? '…' : 'Save'}
          </button>
          <button
            className="btn btn-xs"
            disabled={busy !== null || dirty}
            title={dirty ? 'Save first — a run uses the saved graph' : 'Run this workflow now'}
            onClick={() => void startRun()}
          >
            ▶ Run
          </button>
          {run && isActiveRun(run.status) ? (
            <button className="btn btn-xs btn-danger" disabled={busy !== null} onClick={() => void cancelRun()}>
              Cancel run
            </button>
          ) : null}
        </div>

        <span className="spacer" />
        <div className="wf-zoom" role="group" aria-label="Zoom">
          <button className="btn btn-xs" onClick={() => zoom(1 / 1.2)} aria-label="Zoom out">
            −
          </button>
          <span className="muted small">{Math.round(view.k * 100)}%</span>
          <button className="btn btn-xs" onClick={() => zoom(1.2)} aria-label="Zoom in">
            +
          </button>
          <button className="btn btn-xs" onClick={() => fitTo(graph)} title="Fit the graph">
            ⤢
          </button>
        </div>
      </div>

      <TriggerEditor
        trigger={trigger}
        scheduleApproved={wf?.schedule_approved !== false}
        onChange={(t) => setTrigger(t)}
        onApprove={() => void decideSchedule(true)}
        onReject={() => void decideSchedule(false)}
      />

      {errors && errors.length > 0 ? (
        <ul className="wf-errors">
          {errors.map((e) => (
            <li key={e}>{e}</li>
          ))}
        </ul>
      ) : null}

      {mergedRuns.length > 0 ? (
        <div className="wf-runs" role="group" aria-label="Run history">
          <span className="lbl">Runs</span>
          {mergedRuns.slice(0, 12).map((r) => (
            <button
              key={r.id}
              className={`wf-run-chip${showRun && run?.id === r.id ? ' wf-run-chip-on' : ''}`}
              aria-pressed={showRun && run?.id === r.id}
              title={`${r.trigger} run · ${r.status}${r.started_at ? ` · ${clockTime(r.started_at)}` : ''}`}
              onClick={() => {
                setRunId(r.id)
                setShowRun(true)
              }}
            >
              <span className={`wf-run-dot wf-flag-${r.status}`} aria-hidden="true" />#{r.id}
              <span className="muted">{ago(r.started_at) || r.status}</span>
            </button>
          ))}
          <span className="spacer" />
          {showRun ? (
            <>
              <button className="btn btn-xs" onClick={refreshRun} title="Re-read this run">
                ↻
              </button>
              <button className="btn btn-xs" onClick={() => setShowRun(false)}>
                ✕ run view
              </button>
            </>
          ) : (
            <button className="btn btn-xs" onClick={() => setShowRun(true)}>
              Show latest run
            </button>
          )}
        </div>
      ) : null}

      {showRun && run ? (
        <div className="wf-run-bar">
          <RunStatusChip status={run.status} />
          <span className="muted small">
            run #{run.id} · {run.trigger}
            {run.started_at ? ` · started ${clockTime(run.started_at)}` : ''}
            {run.finished_at ? ` · finished ${clockTime(run.finished_at)}` : ''}
          </span>
          {run.error ? <span className="error small wrap">{run.error}</span> : null}
          <span className="spacer" />
          <span className="muted small">click a card for its output</span>
        </div>
      ) : null}

      <section className="wf-agent-palette" aria-label="Add agents to workflow">
        <div className="wf-agent-palette-head">
          <strong>Agents</strong>
          <input className="input" aria-label="Find workflow agent" placeholder="Find an agent…" value={agentQuery} onChange={e => setAgentQuery(e.target.value)} />
          <span className="muted small">Click to add, or drag an agent onto the canvas. Use Connect to link steps.</span>
        </div>
        <div className="wf-agent-list">
          {agents.filter(a => `${a.name} ${a.role}`.toLowerCase().includes(agentQuery.toLowerCase())).map(agent => (
            <button key={agent.id} className="wf-agent-chip" disabled={baseline === null} draggable={baseline !== null}
              onDragStart={e => writeAgentDrag(e.dataTransfer, agent)} onClick={() => addNode('step', agent)}
              title={`${agent.role || agent.name} — drag to place on canvas`} aria-label={`Add ${agent.name} to workflow`}>
              <StatusLight status={agent.status} detail={agent.status_detail} /> {agent.name} <span aria-hidden="true">＋</span>
            </button>
          ))}
          {agents.length === 0 ? <span className="muted small">Add an agent to this project first, then return here.</span> : null}
        </div>
      </section>
      <div className="wf-stage">
        <div
          ref={canvasRef}
          className={`wf-canvas${connect ? ' wf-canvas-connect' : ''}${dragOver ? ' wf-canvas-drop' : ''}`}
          onDragOver={e => {
            if (baseline === null || !e.dataTransfer.types.includes(AGENT_DRAG_TYPE)) return
            e.preventDefault()
            e.dataTransfer.dropEffect = 'copy'
            setDragOver(true)
          }}
          onDragLeave={e => { if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setDragOver(false) }}
          onDrop={e => {
            if (!e.dataTransfer.types.includes(AGENT_DRAG_TYPE)) return
            e.preventDefault()
            setDragOver(false)
            const agent = droppedAgent(e.dataTransfer, agents)
            if (!agent) { setErr('Choose an agent from this workflow’s project. Copy other agents into this project first.'); return }
            addNode('step', agent, canvasPosition({ x: e.clientX, y: e.clientY }, e.currentTarget.getBoundingClientRect(), view))
          }}
          tabIndex={0}
          role="application"
          aria-label="Workflow canvas — arrow keys move the selected card, Delete removes it"
          onPointerDown={onCanvasDown}
          onPointerMove={onCanvasMove}
          onPointerUp={onCanvasUp}
          onPointerCancel={onCanvasUp}
          onKeyDown={(e) => {
            if (e.key === 'Escape') {
              setSel(null)
              setConnectFrom(null)
              setAsk(null)
              setConnect(false)
              return
            }
            if (e.key === 'Delete' || e.key === 'Backspace') {
              e.preventDefault()
              deleteSelection()
              return
            }
            if (sel?.kind === 'node' && e.key.startsWith('Arrow')) {
              e.preventDefault()
              nudge(sel.id, e.key, e.shiftKey ? 24 : 8)
            }
          }}
        >
          <div
            className="wf-world"
            style={{
              width: worldW,
              height: worldH,
              transform: `translate(${view.x}px, ${view.y}px) scale(${view.k})`,
            }}
          >
            <EdgeLayer
              graph={graph}
              width={worldW}
              height={worldH}
              selectedId={selectedEdge?.id ?? null}
              runNodes={runNodes}
              onSelect={(id) => setSel({ kind: 'edge', id })}
            />
            {graph.nodes.map((n) => (
              <NodeCard
                key={n.id}
                node={n}
                agents={agents}
                selected={sel?.kind === 'node' && sel.id === n.id}
                isSource={connectFrom === n.id}
                runState={runNodes ? runNodes[n.id] ?? null : null}
                onDown={onNodeDown}
                onMove={onNodeMove}
                onUp={onNodeUp}
                onActivate={tapNode}
              />
            ))}
          </div>

          {graph.nodes.length === 0 && baseline !== null ? (
            <div className="wf-canvas-empty">
              Empty graph — add a <span className="strong">Start</span>, a{' '}
              <span className="strong">Step</span> and an <span className="strong">End</span>, then
              use <span className="strong">Connect</span>.
            </div>
          ) : null}
          {baseline === null ? <div className="wf-canvas-empty">Loading…</div> : null}

          {/* The yes/no chooser a branch edge needs (§27.6). */}
          {ask && askNode ? (
            <div
              className="wf-ask"
              role="dialog"
              aria-label="Label this branch edge"
              // The canvas clears the selection on pointerdown; the chooser must
              // survive long enough for its own buttons to be clicked.
              onPointerDown={(e) => e.stopPropagation()}
              style={{
                left: posOf(askNode).x * view.k + view.x,
                top: Math.max(4, posOf(askNode).y * view.k + view.y - 38),
              }}
            >
              <span className="small">Which way?</span>
              <button
                className="btn btn-xs btn-primary"
                onClick={() => {
                  addEdge(ask.from, ask.to, 'yes')
                  setAsk(null)
                }}
              >
                yes
              </button>
              <button
                className="btn btn-xs"
                onClick={() => {
                  addEdge(ask.from, ask.to, 'no')
                  setAsk(null)
                }}
              >
                no
              </button>
              <button className="btn btn-xs" onClick={() => setAsk(null)} aria-label="Cancel">
                ✕
              </button>
            </div>
          ) : null}

          {connect ? (
            <div className="wf-hint-float">
              {connectFrom
                ? 'Now click the node it should lead to.'
                : 'Click the node the connection starts from.'}
            </div>
          ) : null}
        </div>

        <aside className="wf-inspector" aria-label="Inspector">
          {selectedNode && selectedRunState ? (
            <RunNodePanel
              node={selectedNode}
              state={selectedRunState}
              agent={findAgent(agents, selectedNode)}
              onDecided={refreshRun}
              onOpenAgent={onOpenAgent}
            />
          ) : null}

          {selectedNode ? (
            <NodeInspector
              key={selectedNode.id}
              node={selectedNode}
              agents={agents}
              graph={graph}
              onPatch={(patch) => patchNode(selectedNode.id, patch)}
              onDelete={deleteSelection}
              onSelectEdge={(id) => setSel({ kind: 'edge', id })}
            />
          ) : null}

          {selectedEdge ? (
            <EdgeInspector
              key={selectedEdge.id}
              edge={selectedEdge}
              graph={graph}
              onPatch={(patch) => patchEdge(selectedEdge.id, patch)}
              onDelete={deleteSelection}
            />
          ) : null}

          {!selectedNode && !selectedEdge ? (
            <div className="wf-insp-empty">
              <div className="muted small wrap">
                Pick a card or a connection to edit it. Drag a card to move it, drag the background
                to pan, ⌘/Ctrl + wheel to zoom.
              </div>
              <div className="field-block">
                <label className="lbl" htmlFor="wf-i-desc">
                  What this workflow does
                </label>
                <div className="field-ctl">
                  <textarea
                    id="wf-i-desc"
                    className="input wf-insp-area"
                    rows={2}
                    placeholder="one line, for the list"
                    value={description}
                    onChange={(e) => setDescription(e.target.value)}
                  />
                </div>
              </div>
              <div className="wf-legend">
                {(Object.keys(NODE_ICON) as WorkflowNodeType[]).map((t) => (
                  <span key={t} className="wf-legend-row">
                    <span aria-hidden="true">{NODE_ICON[t]}</span>
                    <span className="muted small">{NODE_LABEL[t]}</span>
                  </span>
                ))}
              </div>
              {wf?.created_by ? (
                <div className="muted small">created by {wf.created_by}</div>
              ) : null}
            </div>
          ) : null}
        </aside>
      </div>
    </div>
  )
}
