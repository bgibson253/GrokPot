import { writeAgentDrag } from '../workflowAgents'
import { useAgentFailure } from '../dailyUX'
import { FailureNotice } from './FailureNotice'
import { memo, useCallback, useEffect, useMemo, useState, type ReactNode } from 'react'
import { CronBadge, StatusLight, TierChip } from './StatusLight'
import {
  RowMenuButton,
  useContextMenu,
  type ContextMenuEntry,
  type MenuAnchor,
} from './ContextMenu'
import { KEYS, loadJson, saveJson } from '../storage'
import { isLead } from '../leads'
import { agentForest, type AgentNode } from '../agentHierarchy'
import type { Agent, Approval, AppStateSnapshot, CronJob, Project, Selection } from '../types'

/**
 * SPEC-v3 §27 (v3.5) — everything the tree's context menus can ask the shell to
 * do. The tree knows *what* the menus offer; App owns the dialogs, the API calls
 * and the selection, so nothing here talks to the backend directly.
 */
export interface TreeActions {
  addAgent: (projectId: number) => void
  askAdminForAgent: (project: Project) => void
  /** v3.6 (§27.6): opens the project's Workflows tab with the create dialog up. */
  newWorkflow: (project: Project) => void
  /** Assign leadership to an existing implementation agent. */
  setProjectLead: (project: Project, agent: Agent) => void
  /** v3.7 (§28): a general project coordinates itself — no lead. */
  toggleProjectGeneral: (project: Project) => void
  renameProject: (project: Project) => void
  toggleProjectPause: (project: Project) => void
  exportProject: (project: Project) => void
  deleteProject: (project: Project) => void
  /** v4.0 (§32): a preview deploy of a project linked to Vercel — no confirm. */
  deployPreview: (project: Project) => void
  /** v4.0 (§32): a production deploy — the shell asks first. */
  deployProduction: (project: Project) => void
  /** v4.0 (§32): opens the project's Deploy tab (link it there). */
  openDeploy: (project: Project) => void
  attachChannel: (agent: Agent) => void
  attachWallet: (agent: Agent) => void
  /** Opens Settings → Connected Accounts with this agent pre-selected for grants. */
  attachSocial: (agent: Agent) => void
  /** Opens the Emails view at a new saved-login form scoped to this agent. */
  addEmailLogin: (agent: Agent) => void
  messageAgent: (agent: Agent) => void
  toggleAgentPause: (agent: Agent) => void
  renameAgent: (agent: Agent) => void
  /** Duplicate the agent's configuration into a project the shell asks for. */
  copyAgent: (agent: Agent) => void
  deleteAgent: (agent: Agent) => void
  newProject: () => void
  newAgent: () => void
}

interface Props {
  state: AppStateSnapshot
  selection: Selection
  onSelect: (sel: Selection) => void
  agentsById: Map<number, Agent>
  cronForAgent: (agentId: number) => CronJob[]
  approvals: Approval[]
  actions: TreeActions
  /** v4.0 (§32): false hides the deploy items — the backend has no Vercel. */
  deployAvailable?: boolean
}

type OpenMenu = (anchor: MenuAnchor, items: ContextMenuEntry[]) => void

/**
 * The row shell every tree entry shares: click or Enter opens it, right-click
 * (or Shift+F10 / the ContextMenu key / the hover "⋯") opens its menu, and
 * Delete asks the same question the menu's delete item does.
 */
function TreeRow({
  depth,
  selected,
  onOpen,
  items,
  openMenu,
  onDelete,
  menuLabel,
  children,
  detail,
  leading,
  trailing,
  dragAgent,
}: {
  depth: number
  selected: boolean
  onOpen: () => void
  /** Built on demand — a menu's labels depend on live state (paused, status). */
  items: () => ContextMenuEntry[]
  openMenu: OpenMenu
  onDelete?: (() => void) | null
  menuLabel: string
  children: ReactNode
  detail?: ReactNode
  leading?: ReactNode
  trailing?: ReactNode
  dragAgent?: Agent
}) {
  return (
    <div
      className={`tree-row${selected ? ' tree-row-sel' : ''}`}
      style={{ paddingLeft: 8 + depth * 14 }}
      role="group"
      aria-label={menuLabel.replace(/^Actions for /, '')}
      onContextMenu={(e) => openMenu(e, items())}
    >
      {leading}
      <button
        className="tree-open"
        draggable={!!dragAgent}
        onDragStart={e => { if (dragAgent) writeAgentDrag(e.dataTransfer, dragAgent) }}
        aria-current={selected}
        onClick={onOpen}
        onKeyDown={(e) => {
        if (e.target !== e.currentTarget) return
        if (e.key === 'Delete' || e.key === 'Backspace') {
          if (!onDelete) return
          e.preventDefault()
          onDelete()
        } else if ((e.key === 'F10' && e.shiftKey) || e.key === 'ContextMenu') {
          openMenu(e, items())
        }
        }}
      >{children}</button>
      {trailing}
      <RowMenuButton label={menuLabel} onOpen={(anchor) => openMenu(anchor, items())} />
      {detail}
    </div>
  )
}

function AgentRow({
  agent,
  depth,
  selected,
  onClick,
  agentsById,
  cron,
  pending,
  items,
  openMenu,
  onDelete,
  lead = false,
  expanded,
  onToggle,
}: {
  agent: Agent
  depth: number
  selected: boolean
  onClick: () => void
  agentsById: Map<number, Agent>
  cron: CronJob[]
  pending: number
  items: () => ContextMenuEntry[]
  openMenu: OpenMenu
  onDelete?: (() => void) | null
  /** v3.7 (§28): this agent coordinates its project — listed first, starred. */
  lead?: boolean
  expanded?: boolean
  onToggle?: () => void
}) {
  const failure = useAgentFailure(agent)
  const enabled = cron.filter((c) => c.enabled)
  // v3.6 (§27.3): a schedule the Administrator filed is disabled until approved.
  const awaiting = cron.filter((c) => c.approved === false)
  const badgeJob = enabled[0] ?? awaiting[0] ?? null
  const waitingName =
    agent.status === 'yellow'
      ? agent.waiting_on_agent_name ??
        (agent.waiting_on_agent_id != null ? agentsById.get(agent.waiting_on_agent_id)?.name : null) ??
        null
      : null

  return (
    <TreeRow
      depth={depth}
      selected={selected}
      onOpen={onClick}
      items={items}
      openMenu={openMenu}
      onDelete={onDelete}
      menuLabel={`Actions for ${agent.name}`}
      dragAgent={agent.project_id != null ? agent : undefined}
      detail={<FailureNotice agent={agent} />}
      leading={onToggle ? <button type="button" className="twisty" aria-expanded={expanded}
        aria-label={`${expanded ? 'Collapse' : 'Expand'} subagents of ${agent.name}`}
        onClick={(e) => { e.stopPropagation(); onToggle() }}>
        {expanded ? '▾' : '▸'}
      </button> : <span className="agent-twisty-space" aria-hidden="true" />}
      trailing={<TierChip tier={agent.recommended_tier} />}
    >
      <StatusLight failed={Boolean(failure)} status={agent.status} detail={failure?.message ?? agent.status_detail} />
      <span className="tree-name" title={agent.name}>{agent.name}</span>
      {/* v3.7 §28 — the Project Lead breaks the work down and delegates it. */}
      {lead ? (
        <span className="chip chip-lead" title="Project Lead — coordinates this project">
          <span aria-hidden="true">⭐</span> lead
        </span>
      ) : null}
      {/* SPEC-v3 §4 — paused agents keep their queue but start nothing. */}
      {agent.paused ? (
        <span className="tree-paused" title="Paused" aria-label="Paused">
          ⏸
        </span>
      ) : null}
      {enabled.length > 0 || awaiting.length > 0 || agent.cron_badge ? (
        <CronBadge
          freq={agent.cron_badge || badgeJob?.human_freq || undefined}
          count={enabled.length || awaiting.length}
          approved={enabled.length === 0 && awaiting.length > 0 ? false : undefined}
        />
      ) : null}
      {pending > 0 ? (
        <span className="chip chip-warn" title="Waiting for your approval">
          approve
        </span>
      ) : null}
      {waitingName ? <span className="waiting">→ waiting on {waitingName}</span> : null}
      {!waitingName && pending === 0 && agent.status === 'yellow' && agent.status_detail ? (
        <span className="waiting ellipsis">→ {agent.status_detail}</span>
      ) : null}
    </TreeRow>
  )
}

const TreeContent = memo(function TreeContent({
  state,
  selection,
  onSelect,
  agentsById,
  cronForAgent,
  approvals,
  actions,
  deployAvailable = true,
}: Props) {
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>(() =>
    loadJson<Record<string, boolean>>(KEYS.collapsed, {}),
  )
  const { menu, open: openMenu } = useContextMenu()

  useEffect(() => {
    saveJson(KEYS.collapsed, collapsed)
  }, [collapsed])

  /**
   * `collapsed[key]` is only written once a row has been clicked, so the toggle
   * has to know what "open" meant before that — v3.7 (§28) starts projects
   * closed while the branches above them stay open.
   */
  const toggle = useCallback((key: string, defaultOpen = true) => {
    setCollapsed((c) => ({ ...c, [key]: c[key] === undefined ? defaultOpen : !c[key] }))
  }, [])

  const isOpen = (key: string, defaultOpen = true) =>
    collapsed[key] === undefined ? defaultOpen : !collapsed[key]

  const { concierge, administrator, projects } = state
  const isAgent = (id: number) =>
    selection !== 'overview' && selection.type === 'agent' && selection.id === id
  const isProject = (id: number) =>
    selection !== 'overview' && selection.type === 'project' && selection.id === id
  const pendingFor = (agentId: number) =>
    approvals.filter((a) => a.agent_id === agentId && (a.status ?? 'pending') === 'pending').length

  const renderAgent = (node: AgentNode, project: Project, depth = 3): ReactNode => {
    const a = node.agent
    const key = `agent:${a.id}`
    const open = isOpen(key)
    return <div key={a.id} className="tree-group" data-agent-id={a.id}>
      <AgentRow agent={a} depth={depth} selected={isAgent(a.id)}
        onClick={() => onSelect({ type: 'agent', id: a.id })}
        agentsById={agentsById} cron={cronForAgent(a.id)} pending={pendingFor(a.id)}
        items={() => workerItems(a, project)} openMenu={openMenu}
        onDelete={() => actions.deleteAgent(a)} lead={isLead(a, project)}
        expanded={open} onToggle={node.children.length ? () => toggle(key) : undefined} />
      {open ? node.children.map((child) => renderAgent(child, project, depth + 1)) : null}
    </div>
  }

  // ---- menus (SPEC-v3 §27) -------------------------------------------------

  /** Right-clicking the panel background or the AGENTS header. */
  const backgroundItems = (): ContextMenuEntry[] => [
    { label: 'New project…', icon: '▦', onSelect: actions.newProject },
    { label: 'New agent…', icon: '＋', onSelect: actions.newAgent },
  ]

  const projectItems = (p: Project): ContextMenuEntry[] => {
    const paused = p.status === 'paused'
    const general = p.is_general === true
    return [
      { label: 'Open', icon: '▸', onSelect: () => onSelect({ type: 'project', id: p.id }) },
      { label: 'Add agent…', icon: '＋', onSelect: () => actions.addAgent(p.id) },
      {
        label: 'Ask the Administrator to add an agent…',
        icon: '✦',
        disabled: !administrator,
        title: administrator ? undefined : 'No Administrator yet.',
        onSelect: () => actions.askAdminForAgent(p),
      },
      // v3.6 (§27.6): a workflow is a repeatable pipeline over these agents.
      { label: 'New workflow…', icon: '⑂', onSelect: () => actions.newWorkflow(p) },
      // v4.0 (§32): ship it — previews are free, production asks first.
      ...(deployAvailable
        ? p.vercel_project_id
          ? [
              '-' as const,
              {
                label: 'Deploy preview',
                icon: '▲',
                title: `Build a preview of ${p.vercel_project_name ?? p.name} on Vercel`,
                onSelect: () => actions.deployPreview(p),
              } satisfies ContextMenuEntry,
              {
                label: 'Deploy to production…',
                icon: '▲',
                title: p.vercel_url ? `Ship to ${p.vercel_url}` : 'Ship to the production URL',
                onSelect: () => actions.deployProduction(p),
              } satisfies ContextMenuEntry,
            ]
          : [
              '-' as const,
              {
                label: 'Deploy to Vercel…',
                icon: '▲',
                title: 'Link this project to a Vercel project and deploy it',
                onSelect: () => actions.openDeploy(p),
              } satisfies ContextMenuEntry,
            ]
        : []),
      '-',
      { label: 'Rename…', icon: '✎', onSelect: () => actions.renameProject(p) },
      {
        label: paused ? 'Resume project' : 'Pause project',
        icon: paused ? '▶' : '⏸',
        onSelect: () => actions.toggleProjectPause(p),
      },
      { label: 'Export as Markdown', icon: '↗', onSelect: () => actions.exportProject(p) },
      {
        label: general ? 'Not a general project' : 'Mark as general project',
        icon: '▤',
        title: general
          ? 'Allow a project agent to serve as lead'
          : 'A general project holds standing agents and has no lead',
        onSelect: () => actions.toggleProjectGeneral(p),
      },
      '-',
      {
        label: 'Delete project…',
        icon: '🗑',
        danger: true,
        onSelect: () => actions.deleteProject(p),
      },
    ]
  }

  const workerItems = (a: Agent, project: Project): ContextMenuEntry[] => [
    { label: 'Open', icon: '▸', onSelect: () => onSelect({ type: 'agent', id: a.id }) },
    { label: 'Message…', icon: '✉', onSelect: () => actions.messageAgent(a) },
    {
      label: 'Add workflow…',
      icon: '⑂',
      title: `Create a workflow in ${project.name}, then add agents in the editor.`,
      onSelect: () => actions.newWorkflow(project),
    },
    ...(!project.is_general && !isLead(a, project) ? [{
      label: 'Make project lead',
      icon: '⭐',
      disabled: a.parent_agent_id != null,
      title: a.parent_agent_id != null
        ? 'Choose a parent agent to lead the project.'
        : 'Keep this agent’s work and make it the project’s contact for the Administrator.',
      onSelect: () => actions.setProjectLead(project, a),
    }] : []),
    { label: 'Attach channel…', icon: '✉', onSelect: () => actions.attachChannel(a) },
    { label: 'Attach wallet…', icon: '▣', onSelect: () => actions.attachWallet(a) },
    { label: 'Attach social account…', icon: '📡', onSelect: () => actions.attachSocial(a) },
    { label: 'Add email login…', icon: '✉', onSelect: () => actions.addEmailLogin(a) },
    {
      label: a.paused === true ? 'Resume' : 'Pause',
      icon: a.paused === true ? '▶' : '⏸',
      onSelect: () => actions.toggleAgentPause(a),
    },
    { label: 'Rename…', icon: '✎', onSelect: () => actions.renameAgent(a) },
    {
      label: 'Copy to project…',
      icon: '⧉',
      title: 'Create a new agent elsewhere with this one’s prompt, model, skills and tools.',
      onSelect: () => actions.copyAgent(a),
    },
    '-',
    { label: 'Delete agent…', icon: '🗑', danger: true, onSelect: () => actions.deleteAgent(a) },
  ]

  /** Concierge and Administrator are part of the furniture — no delete. */
  const fixedAgentItems = (a: Agent): ContextMenuEntry[] => [
    { label: 'Open', icon: '▸', onSelect: () => onSelect({ type: 'agent', id: a.id }) },
    { label: 'Message…', icon: '✉', onSelect: () => actions.messageAgent(a) },
    { label: 'Attach channel…', icon: '✉', onSelect: () => actions.attachChannel(a) },
    { label: 'Attach wallet…', icon: '▣', onSelect: () => actions.attachWallet(a) },
    { label: 'Attach social account…', icon: '📡', onSelect: () => actions.attachSocial(a) },
    { label: 'Add email login…', icon: '✉', onSelect: () => actions.addEmailLogin(a) },
    '-',
    {
      label: 'Can’t be deleted',
      icon: '🔒',
      disabled: true,
      title: 'GrokPot always keeps one Concierge and one Administrator.',
    },
  ]

  return (
    <div className="tree" onContextMenu={(e) => openMenu(e, backgroundItems())}>
      <div className="panel-head">
        <span>Agents</span>
        <button
          className={`btn btn-xs${selection === 'overview' ? ' btn-active' : ''}`}
          onClick={() => onSelect('overview')}
          title="Project overview"
        >
          Overview
        </button>
      </div>

      {/* The tree hangs off the Concierge, so say something when it is absent
          instead of leaving an empty panel with no explanation. */}
      {!concierge ? (
        <div className="empty small">
          No Concierge yet. The backend creates Concierge and Administrator on first start.
        </div>
      ) : null}

      {concierge ? (
        <div className="tree-group">
          <div className="tree-branch">
            <button
              className="twisty"
              onClick={() => toggle('concierge')}
              aria-label={isOpen('concierge') ? 'Collapse' : 'Expand'}
            >
              {isOpen('concierge') ? '▾' : '▸'}
            </button>
            <AgentRow
              agent={concierge}
              depth={0}
              selected={isAgent(concierge.id)}
              onClick={() => onSelect({ type: 'agent', id: concierge.id })}
              agentsById={agentsById}
              cron={cronForAgent(concierge.id)}
              pending={pendingFor(concierge.id)}
              items={() => fixedAgentItems(concierge)}
              openMenu={openMenu}
            />
          </div>

          {isOpen('concierge') && administrator ? (
            <div className="tree-group">
              <div className="tree-branch">
                <button
                  className="twisty"
                  style={{ marginLeft: 14 }}
                  onClick={() => toggle('administrator')}
                  aria-label={isOpen('administrator') ? 'Collapse' : 'Expand'}
                >
                  {isOpen('administrator') ? '▾' : '▸'}
                </button>
                <AgentRow
                  agent={administrator}
                  depth={1}
                  selected={isAgent(administrator.id)}
                  onClick={() => onSelect({ type: 'agent', id: administrator.id })}
                  agentsById={agentsById}
                  cron={cronForAgent(administrator.id)}
                  pending={pendingFor(administrator.id)}
                  items={() => fixedAgentItems(administrator)}
                  openMenu={openMenu}
                />
              </div>

              {isOpen('administrator') ? (
                <div>
                  {projects.length === 0 ? (
                    <div className="empty small" style={{ marginLeft: 36 }}>
                      No projects yet.
                    </div>
                  ) : null}
                  {projects.map((p) => {
                    const key = `project:${p.id}`
                    // v3.7 (§28): projects start closed — the focus panel already
                    // lists their agents, and the tree stays readable with many.
                    const open = isOpen(key, false)
                    const agents = agentForest(p)
                    return (
                      <div key={p.id} className="tree-group">
                        <div className="tree-branch">
                          <button
                            className="twisty"
                            style={{ marginLeft: 28 }}
                            onClick={() => toggle(key, false)}
                            aria-label={open ? 'Collapse' : 'Expand'}
                          >
                            {open ? '▾' : '▸'}
                          </button>
                          <TreeRow
                            depth={2}
                            selected={isProject(p.id)}
                            onOpen={() => onSelect({ type: 'project', id: p.id })}
                            items={() => projectItems(p)}
                            openMenu={openMenu}
                            onDelete={() => actions.deleteProject(p)}
                            menuLabel={`Actions for ${p.name}`}
                          >
                            <span className="folder">▦</span>
                            <span className="tree-name" title={p.name}>{p.name}</span>
                            <span
                              className={`chip chip-status chip-${p.status}${p.status === 'paused' ? ' tree-project-paused' : ''}`}
                              title={p.status === 'paused' ? 'Project paused — resume the project to send instructions and run queued work, even if an agent is resumed.' : undefined}
                            >
                              {p.status === 'paused' ? <><span aria-hidden="true">⏸</span> Paused</> : p.status}
                            </span>
                            {/* v3.7 §28: a general project has no lead by design. */}
                            {p.is_general === true ? (
                              <span className="chip" title="General project — standing agents, no lead">
                                general
                              </span>
                            ) : null}
                          </TreeRow>
                        </div>
                        {open ? (
                          <div>
                            {agents.length === 0 ? (
                              <div className="empty small" style={{ marginLeft: 60 }}>
                                {p.status === 'planning' ? 'Administrator is planning…' : 'No agents.'}
                              </div>
                            ) : null}
                            {agents.map((node) => renderAgent(node, p))}
                          </div>
                        ) : null}
                      </div>
                    )
                  })}
                </div>
              ) : null}
            </div>
          ) : null}
        </div>
      ) : null}

      {menu}
    </div>
  )
})

/** Usage ticks do not change the navigation tree or any of its menu inputs. */
export function AgentTree(props: Props) {
  const fingerprint = JSON.stringify(props.state, (key, value: unknown) => key === 'usage_24h' ? undefined : value)
  const state = useMemo(() => JSON.parse(fingerprint) as AppStateSnapshot, [fingerprint])
  const agentsById = useMemo(() => new Map([state.concierge, state.administrator, ...state.projects.flatMap((project) => project.agents ?? []), ...(state.agents ?? [])].filter((agent): agent is Agent => agent != null).map((agent) => [agent.id, agent])), [state])
  const cronForAgent = useCallback((id: number) => agentsById.get(id)?.cron?.length ? agentsById.get(id)!.cron! : state.cron.filter((job) => job.agent_id === id), [agentsById, state.cron])
  return <TreeContent {...props} state={state} agentsById={agentsById} cronForAgent={cronForAgent} />
}
