import { GrokPotMascot } from './components/GrokPotMascot'
import { LiveMap } from './components/LiveMap'
import { AttentionList } from './components/AttentionList'
import { KeyboardHelp } from './components/KeyboardHelp'
import { attentionItems, type AttentionAction } from './attention'
import { useHotkeys } from './hooks/useHotkeys'
import { DailyUX } from './dailyUX'
import { TaskFocus } from './components/TaskFocus'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ApiError, api, errMsg, optional, quiet } from './api'
import { useAppState } from './hooks/useAppState'
import { useIdleNotification } from './hooks/useIdleNotification'
import { AgentTree, type TreeActions } from './components/AgentTree'
import { ProjectFocus } from './components/ProjectFocus'
import { AgentFocus } from './components/AgentFocus'
import { AddAgentDialog } from './components/AddAgentDialog'
import { NewProjectDialog } from './components/NewProjectDialog'
import { ImportDialog } from './components/ImportDialog'
import { ChatPanel } from './components/ChatPanel'
import { AgentConsole } from './components/AgentConsole'
import { ProjectChats } from './components/ProjectChats'
import { orderedAgents } from './leads'
import { Toasts } from './components/Toasts'
import { CommandPalette, type PaletteActions } from './components/CommandPalette'
import { UsageChip } from './components/UsagePanel'
import { useConfirm } from './components/ConfirmDialog'
import { useCopyMenu } from './components/ContextMenu'
import { hostOf } from './components/DeployTab'
import { openExternal } from './components/settings/ProviderConnect'
import { SettingsModal, type SettingsTarget } from './components/settings/SettingsModal'
import { KEYS, loadJson, saveJson } from './storage'
import { asSettingsTab, settingsTarget, type SettingsTabId } from './settings-tabs'
import { ConnectBanner } from './components/ConnectBanner'
import { KeyExpiryWarnings } from './components/KeyExpiryWarnings'
import { fmtCost } from './format'
import type { Agent, ModelsResponse, NotifyLink, Project, Selection } from './types'

/** v4.0 (§32): how many deployment toasts the shell remembers (Toasts shows each once). */


/** `/api/…` → an absolute URL the system browser (or Electron) can open. */
function absolute(path: string): string {
  try {
    return new URL(path, window.location.href).href
  } catch {
    return path
  }
}

function isSelection(v: unknown): v is Selection {
  if (v === 'overview') return true
  if (!v || typeof v !== 'object') return false
  const o = v as { type?: unknown; id?: unknown }
  return (o.type === 'project' || o.type === 'agent' || o.type === 'task') && typeof o.id === 'number'
}

/** Reads the v2 selection key, falling back to the v1 selectedProject key. */
function initialSelection(): Selection {
  const raw = loadJson<unknown>(KEYS.selection, null)
  if (isSelection(raw)) return raw
  const legacy = loadJson<number | null>(KEYS.selectedProject, null)
  return typeof legacy === 'number' ? { type: 'project', id: legacy } : 'overview'
}

export default function App() {
  const {
    state,
    loading,
    error,
    wsStatus, failures, resyncEpoch, syncing, syncError, retryConnection,
    messagesLoading, messagesError, refreshMessages,
    messages,
    addMessage,
    refresh,
    agentsById,
    allAgents,
    cronForAgent,
    approvals,
    approvalsError,
    refreshApprovals,
    channels,
    channelsError,
    refreshChannels,
    usageTick,
    skillsTick,
    toolsTick,
    providerTick,
    pulls,
    liveTraces,
    notifications,
    unread,
    markNotificationsRead,
    clearNotifications,
    pendingProposals,
    memoryTick,
    browserInstall,
    digest,
    repoProgress,
    workflowRuns,
    workflowsTick,
    checkpointTick,
    lastCheckpoint,
    engineInstall,
    downloads,
    localServer,
    localServerLog,
    localServers,
    localPool,
    localServerLogs,
    deployments,
    deploymentLogs,
    importJobs,
    chatgptStatus,
    codexInstall,
    codexInstallLog,
    claudeStatus,
    claudeInstall,
    claudeInstallLog,
    runningTaskByAgent,
    authError,
    applyToken, retainProjectMessages, mcpStatuses,
  } = useAppState()

  useIdleNotification(allAgents, !loading && wsStatus === 'open' && !syncing && !syncError && !error)

  const [selection, setSelection] = useState<Selection>(initialSelection)
  const consoleAgent = selection !== 'overview' && selection.type === 'agent' ? agentsById.get(selection.id) ?? null : null
  const [models, setModels] = useState<ModelsResponse | null>(null)
  const [settingsTargetState, setSettingsTarget] = useState<SettingsTarget | null>(null)
  const [newProjectOpen, setNewProjectOpen] = useState(false)
  const [planningName, setPlanningName] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  /** v3.5 (§27): a short "that worked" line — deletes, renames, pauses. */
  const [flash, setFlash] = useState<string | null>(null)
  /** v3.5 (§27): `pick` shows the project selector (tree "New agent…"). */
  const [addAgentFor, setAddAgentFor] = useState<{ projectId: number | null; pick: boolean } | null>(
    null,
  )
  /** v3.6 (§27.6): bumped to open the project's Workflows tab + create dialog. */
  const [workflowCreate, setWorkflowCreate] = useState(0)
  /** v4.0 (§32): bumped to open the selected project's Deploy tab. */
  const [deployOpen, setDeployOpen] = useState(0)
  /** v4.0 (§32): false once `/api/vercel/status` answers 404 — hides the deploy menu items. */
  const [deployAvailable, setDeployAvailable] = useState(true)
  /** v4.1 (§33): the Import dialog, with the source card it should start on. */
  const [importDialog, setImportDialog] = useState<{ source: string | null } | null>(null)
  const [paletteOpen, setPaletteOpen] = useState(false)
  const [bellOpen, setBellOpen] = useState(false)
  const [mapOpen, setMapOpen] = useState(() => loadJson<boolean>('agentdesk.map', false))
  const [helpOpen, setHelpOpen] = useState(false)
  useEffect(() => saveJson('agentdesk.map', mapOpen), [mapOpen])
  const [focusTrace, setFocusTrace] = useState<{ agentId: number; traceId: number } | null>(null)
  const [tokenDraft, setTokenDraft] = useState('')
  const { dialog: confirmDialog, confirm } = useConfirm()
  // Right-click on any highlighted text → Copy (chat, transcripts, everywhere).
  const copyMenu = useCopyMenu()

  useEffect(() => {
    saveJson(KEYS.selection, selection)
  }, [selection])

  // The success line is informational — it clears itself instead of piling up.
  useEffect(() => {
    if (!flash) return
    const t = window.setTimeout(() => setFlash(null), 6000)
    return () => window.clearTimeout(t)
  }, [flash])

  const loadModels = useCallback(() => {
    void quiet(api.models()).then((m) => setModels(m ?? null))
  }, [])

  // v3.9 §31: a `local_pool` event follows every start/stop of a built-in
  // model, and the picker's "M running" note reads the `loaded` tags.
  useEffect(() => {
    loadModels()
  }, [loadModels, providerTick, localPool])

  // Re-read /api/models after a `usage` burst is pointless, but a settings save
  // or a refresh can change resolved models — those call loadModels directly.

  // v4.0 §32: one probe decides whether the tree offers deploy items at all.
  // The focus panel probes on its own for the tab (it wants the status too).
  useEffect(() => {
    let live = true
    void optional(api.vercelStatus())
      .then((res) => {
        if (live) setDeployAvailable(res !== null)
      })
      .catch(() => {
        // A transient failure is not proof the endpoint is gone.
      })
    return () => {
      live = false
    }
    // Re-probe once a bearer token has been applied (the first try answered 401).
  }, [authError])

  const selectedProjectId =
    selection !== 'overview' && selection.type === 'project' ? selection.id : null
  const selectedAgent = useMemo(
    () =>
      selection !== 'overview' && selection.type === 'agent'
        ? agentsById.get(selection.id) ?? null
        : null,
    [selection, agentsById],
  )
  const selectedProject = useMemo(
    () => (selectedProjectId != null ? state.projects.find((p) => p.id === selectedProjectId) ?? null : null),
    [selectedProjectId, state.projects],
  )
  // The right-hand column shows the selected project's agent chats; this flips
  // it back to the Concierge without leaving the project.
  const [sideChat, setSideChat] = useState<'project' | 'concierge'>('project')
  useEffect(() => setSideChat('project'), [selectedProjectId])
  /** v3.7 (§29): the project a rollback from the console would restore. */
  const agentProject = useMemo(
    () =>
      selectedAgent?.project_id != null
        ? state.projects.find((p) => p.id === selectedAgent.project_id) ?? null
        : null,
    [selectedAgent, state.projects],
  )
  /** v3.7 (§29): projects with a working agent — a rollback offers to stop them. */
  const busyProjects = useMemo(
    () =>
      state.projects
        .filter((p) => (p.agents ?? []).some((a) => a.status === 'green'))
        .map((p) => p.id),
    [state.projects],
  )

  // A selection that no longer exists falls back to the overview. `error` keeps a
  // backend hiccup (which leaves the snapshot empty) from clearing the selection,
  // while deleting the *last* project or agent still falls back correctly.
  useEffect(() => {
    if (loading || error || selection === 'overview') return
    if (selection.type === 'project') {
      if (!state.projects.some((p) => p.id === selection.id)) setSelection('overview')
    } else if (selection.type === 'agent' && !agentsById.has(selection.id)) {
      setSelection('overview')
    }
  }, [selection, state.projects, agentsById, loading, error])

  const newProject = useCallback(() => {
    setNotice(null)
    setNewProjectOpen(true)
  }, [])

  useEffect(() => { retainProjectMessages(selectedProjectId ?? selectedAgent?.project_id ?? null) }, [selectedProjectId, selectedAgent?.project_id, retainProjectMessages])

  const onSetupProvider = useCallback((providerId: string) => {
    setSettingsTarget({ tab: 'models', provider: providerId, autoConnect: true })
  }, [])

  const onOpenSettings = useCallback((target: SettingsTarget) => {
    setSettingsTarget(target)
  }, [])

  const openSettingsTab = useCallback((tab: SettingsTabId) => {
    setSettingsTarget(settingsTarget(tab))
  }, [])

  const noProvider = useMemo(() => {
    if (!models?.providers) return false
    return !models.providers.some((p) => {
      const id = p.id ?? p.provider
      if (id === 'mock' || !p.configured) return false
      const local = p.kind === 'local' || id === 'ollama' || id === 'lmstudio'
      return local ? (p.models?.length ?? 0) > 0 : true
    })
  }, [models])

  const afterDecision = useCallback(() => {
    void refreshApprovals()
    void refresh()
  }, [refreshApprovals, refresh])

  // ---- SPEC-v3 §6: command palette ---------------------------------------

  const openTrace = useCallback((agentId: number, traceId: number) => {
    setSelection({ type: 'agent', id: agentId })
    setFocusTrace({ agentId, traceId })
  }, [])

  // Navigating away drops the highlight, so coming back does not re-scroll.
  useEffect(() => {
    if (!focusTrace) return
    const stillThere =
      selection !== 'overview' && selection.type === 'agent' && selection.id === focusTrace.agentId
    if (!stillThere) setFocusTrace(null)
  }, [selection, focusTrace])

  // Read through a ref so the link handlers stay stable across state churn.
  const stateRef = useRef(state)
  stateRef.current = state
  // Same trick for the selection: the tree menus need "what is selected right
  // now" when a confirm dialog finally resolves, not what it was when it opened.
  const beforeTask = useRef<Selection>('overview')
  const returnFocus = useRef<string | null>(null)
  const selectionRef = useRef(selection)
  selectionRef.current = selection
  const openTask = useCallback((id: number, traceId?: number) => {
    if (selectionRef.current === 'overview' || selectionRef.current.type !== 'task') {
      beforeTask.current = selectionRef.current
      returnFocus.current = document.activeElement?.getAttribute('data-task-open') ?? null
    }
    setSelection({ type: 'task', id, traceId })
  }, [])
  const openFailureProvider = useCallback((agent?: import('./types').Agent) => {
    const model = agent?.resolved_model || agent?.model || ''
    const provider = model.includes(':') ? model.split(':')[0] : undefined
    setSettingsTarget({ tab: 'models', ...(provider && !['auto', 'default'].includes(provider) ? { provider } : {}) })
  }, [])
  const backFromTask = () => {
    setSelection(beforeTask.current)
    requestAnimationFrame(() => {
      const target = returnFocus.current && document.querySelector<HTMLButtonElement>(`[data-task-open="${returnFocus.current}"]`)
      if (target) target.focus()
      else document.querySelector<HTMLElement>('main')?.focus()
    })
  }

  const followLink = useCallback((link: NotifyLink) => {
    const id = link.id == null ? NaN : Number(link.id)
    // v4.0 §32: a deployment notification points at the site (or the build inspector).
    if (link.url) {
      void openExternal(link.url)
      return
    }
    switch (link.type) {
      case 'agent':
        if (Number.isFinite(id)) setSelection({ type: 'agent', id })
        break
      case 'project':
        if (Number.isFinite(id)) setSelection({ type: 'project', id })
        break
      case 'task': {
        if (Number.isFinite(id)) openTask(id)
        break
      }
      case 'approval':
        setBellOpen(true)
        break
      case 'proposal':
        setSettingsTarget(settingsTarget('skills'))
        break
      case 'settings':
        setSettingsTarget(settingsTarget(asSettingsTab(link.tab) ?? 'general'))
        break
      default:
        break
    }
  }, [openTask])

  // ---- SPEC-v3 §4: pause / resume everything ------------------------------

  const pausable = useMemo(
    () => allAgents.filter((a) => a.kind === 'worker' && a.paused !== true),
    [allAgents],
  )
  const resumable = useMemo(() => allAgents.filter((a) => a.paused === true), [allAgents])

  const pauseAll = useCallback(() => {
    void (async () => {
      for (const a of pausable) await quiet(api.pauseAgent(a.id))
      await refresh()
    })()
  }, [pausable, refresh])

  const resumeAll = useCallback(() => {
    void (async () => {
      for (const a of resumable) await quiet(api.resumeAgent(a.id))
      await refresh()
    })()
  }, [resumable, refresh])

  // ---- SPEC-v3 §9: export -------------------------------------------------

  const exportProjectId = selectedProjectId ?? selectedAgent?.project_id ?? null
  const exportProjectName =
    exportProjectId == null
      ? null
      : state.projects.find((p) => p.id === exportProjectId)?.name ?? `#${exportProjectId}`

  const exportProject = useCallback(() => {
    if (exportProjectId == null) return
    const url = api.exportProjectUrl(exportProjectId, 'md')
    // A new tab downloads it in the browser; Electron falls back to the OS handler.
    const win = window.open(url, '_blank', 'noopener')
    if (!win) void quiet(api.openUrl(new URL(url, window.location.origin).href))
  }, [exportProjectId])

  // ---- SPEC-v3 §27 (v3.5): what the tree's context menus do ----------------

  /** Selects an agent and puts the caret in whichever input can talk to it. */
  const messageAgent = useCallback((agent: Agent) => {
    setSelection({ type: 'agent', id: agent.id })
    // The console mounts with the next render; take the caret just after it.
    window.setTimeout(() => {
      const el =
        document.getElementById('agent-console-input') ?? document.getElementById('chat-panel-input')
      if (el instanceof HTMLTextAreaElement) el.focus()
    }, 80)
  }, [])

  const renameProject = useCallback(
    (project: Project) => {
      void (async () => {
        const res = await confirm({
          title: `Rename “${project.name}”`,
          danger: false,
          confirmLabel: 'Rename',
          input: { label: 'Project name', default: project.name, required: true },
        })
        if (!res.ok || res.text === project.name) return
        try {
          await api.patchProject(project.id, { name: res.text })
          await refresh()
          setFlash(`Renamed to “${res.text}”.`)
        } catch (e) {
          setNotice(errMsg(e))
        }
      })()
    },
    [confirm, refresh],
  )

  const renameAgent = useCallback(
    (agent: Agent) => {
      void (async () => {
        const res = await confirm({
          title: `Rename “${agent.name}”`,
          danger: false,
          confirmLabel: 'Rename',
          input: { label: 'Agent name', default: agent.name, required: true },
        })
        if (!res.ok || res.text === agent.name) return
        try {
          await api.patchAgent(agent.id, { name: res.text })
          await refresh()
          setFlash(`Renamed to “${res.text}”.`)
        } catch (e) {
          setNotice(errMsg(e))
        }
      })()
    },
    [confirm, refresh],
  )

  /** Right-click → "Copy to project…": a fresh agent elsewhere with this one's set-up. */
  const copyAgent = useCallback(
    (agent: Agent) => {
      void (async () => {
        const projects = stateRef.current.projects
        if (projects.length === 0) {
          setNotice('There is no project to copy into yet.')
          return
        }
        const res = await confirm({
          title: `Copy “${agent.name}” to a project`,
          danger: false,
          confirmLabel: 'Copy',
          body: 'The copy starts fresh with the same role, prompt, model, effort, skills and tools — no tasks, transcript, schedules or channels. The prompt is copied as-is, so review it if it mentions the old project.',
          select: {
            label: 'Project',
            options: projects.map((p) => ({
              value: String(p.id),
              label: p.id === agent.project_id ? `${p.name} (same project)` : p.name,
            })),
            default: projects.find((p) => p.id !== agent.project_id)?.id.toString() ?? null,
          },
          input: { label: 'Name for the copy', default: agent.name, required: true },
        })
        if (!res.ok) return
        const projectId = Number(res.choice)
        const target = projects.find((p) => p.id === projectId)
        if (!target) return
        try {
          const copy = await api.copyAgent(agent.id, projectId, res.text)
          await refresh()
          setSelection({ type: 'agent', id: copy.id })
          setFlash(`Copied ${agent.name} to ${target.name} as “${copy.name}”.`)
        } catch (e) {
          // A backend from before the endpoint answers a bare "Not Found"; the
          // endpoint's own 404s name the agent or project.
          const missingRoute = e instanceof ApiError && (e.status === 404 || e.status === 405) && !/agent|project/i.test(e.message)
          setNotice(missingRoute ? 'Copying agents needs a newer backend — restart GrokPot.' : errMsg(e))
        }
      })()
    },
    [confirm, refresh],
  )

  const toggleProjectPause = useCallback(
    (project: Project) => {
      void (async () => {
        const paused = project.status === 'paused'
        try {
          const res = await optional(
            paused ? api.resumeProject(project.id) : api.pauseProject(project.id),
          )
          if (res === null) {
            setNotice('Pausing projects needs a newer backend.')
            return
          }
          await refresh()
          setFlash(paused ? `Resumed ${project.name}.` : `Paused ${project.name}.`)
        } catch (e) {
          setNotice(errMsg(e))
        }
      })()
    },
    [refresh],
  )

  const toggleAgentPause = useCallback(
    (agent: Agent) => {
      void (async () => {
        const paused = agent.paused === true
        try {
          const res = await optional(paused ? api.resumeAgent(agent.id) : api.pauseAgent(agent.id))
          if (res === null) {
            setNotice('Pausing agents needs a newer backend.')
            return
          }
          await refresh()
          setFlash(paused ? `Resumed ${agent.name}.` : `Paused ${agent.name}.`)
        } catch (e) {
          setNotice(errMsg(e))
        }
      })()
    },
    [refresh],
  )

  const exportProjectMd = useCallback((project: Project) => {
    void (async () => {
      const url = absolute(api.exportProjectUrl(project.id, 'md'))
      const outcome = await openExternal(url)
      if (outcome === 'failed') setNotice(`Could not open your browser — the export lives at ${url}`)
    })()
  }, [])

  const removeProject = useCallback(
    (project: Project) => {
      void (async () => {
        const agents = project.agents ?? []
        const res = await confirm({
          title: `Delete “${project.name}”?`,
          confirmLabel: 'Delete project',
          body: (
            <div className="wrap">
              {agents.length > 0
                ? `This removes its ${agents.length} agent${agents.length === 1 ? '' : 's'}, their tasks, the plan and every transcript.`
                : 'This removes its tasks, plan and transcripts.'}{' '}
              It cannot be undone.
            </div>
          ),
          checkbox: {
            label: 'Also delete the workspace files on disk (repo clone included)',
            default: false,
          },
        })
        if (!res.ok) return
        try {
          // `delete_files` is simply ignored by a backend that predates it.
          await api.deleteProject(project.id, res.checked)
          const sel = selectionRef.current
          const showing =
            sel !== 'overview' &&
            ((sel.type === 'project' && sel.id === project.id) ||
              (sel.type === 'agent' && agents.some((a) => a.id === sel.id)))
          if (showing) setSelection('overview')
          await refresh()
          setFlash(`Deleted project ${project.name}.`)
        } catch (e) {
          setNotice(errMsg(e))
        }
      })()
    },
    [confirm, refresh],
  )

  const removeAgent = useCallback(
    (agent: Agent) => {
      void (async () => {
        const res = await confirm({
          title: `Delete “${agent.name}”?`,
          confirmLabel: 'Delete agent',
          body: 'Its tasks, transcript, cron jobs and channel bindings go with it. This cannot be undone.',
        })
        if (!res.ok) return
        try {
          await api.deleteAgent(agent.id)
          const sel = selectionRef.current
          if (sel !== 'overview' && sel.type === 'agent' && sel.id === agent.id) {
            setSelection(
              agent.project_id != null ? { type: 'project', id: agent.project_id } : 'overview',
            )
          }
          await refresh()
          setFlash(`Deleted ${agent.name}.`)
        } catch (e) {
          setNotice(errMsg(e))
        }
      })()
    },
    [confirm, refresh],
  )

  /** Hands the job to the Administrator instead of filling the form in yourself. */
  const askAdminForAgent = useCallback(
    (project: Project) => {
      void (async () => {
        const admin = stateRef.current.administrator
        if (!admin) {
          setNotice('There is no Administrator to ask yet.')
          return
        }
        const res = await confirm({
          title: `Ask the Administrator for an agent in “${project.name}”`,
          danger: false,
          confirmLabel: 'Ask the Administrator',
          input: {
            label: 'What should the new agent do?',
            multiline: true,
            required: true,
            placeholder: 'watches competitor pricing and summarises the changes every morning',
          },
        })
        if (!res.ok || !res.text) return
        try {
          await api.agentChat(
            admin.id,
            `Add an agent to project "${project.name}" that ${res.text}. ` +
              'Choose a fitting name, role, tier and skills, then assign its first task.',
          )
          setSelection({ type: 'agent', id: admin.id })
          setFlash('Asked the Administrator — it is on it; watch the transcript.')
        } catch (e) {
          setNotice(errMsg(e))
        }
      })()
    },
    [confirm],
  )

  /** v3.6 (§27.6): select the project, show Workflows, open "+ New workflow". */
  const newWorkflow = useCallback((project: Project) => {
    setSelection({ type: 'project', id: project.id })
    setWorkflowCreate((n) => n + 1)
  }, [])

  // ---- v4.0 §32: Vercel deployments ----------------------------------------

  /** Select the project and show its Deploy tab (link it there, or watch a build). */
  const openDeploy = useCallback((project: Project) => {
    setSelection({ type: 'project', id: project.id })
    setDeployOpen((n) => n + 1)
  }, [])

  /**
   * Queue a deploy from the tree or the palette. Previews go straight out;
   * production asks first, like the tab's own button. Progress arrives as
   * `deployment` events — the chip, the tab and a toast follow them.
   */
  const deployProject = useCallback(
    (project: Project, production: boolean) => {
      void (async () => {
        if (production) {
          const host = hostOf(project.vercel_url)
          const res = await confirm({
            title: host ? `Ship ${project.name} to production at ${host}?` : `Ship ${project.name} to production?`,
            body: 'The production URL switches to the new build as soon as it is ready; previous builds stay available for a roll back.',
            danger: false,
            confirmLabel: 'Deploy to production',
          })
          if (!res.ok) return
        }
        try {
          const row = await optional(api.deployProject(project.id, { production }))
          if (row === null) {
            setNotice('Deploying needs a newer backend.')
            return
          }
          setFlash(
            production
              ? `Production deploy of ${project.name} queued — the Deploy tab follows the build.`
              : `Preview deploy of ${project.name} queued — the Deploy tab follows the build.`,
          )
        } catch (e) {
          setNotice(errMsg(e))
        }
      })()
    },
    [confirm],
  )

  const deployPreview = useCallback((project: Project) => deployProject(project, false), [deployProject])
  const deployProduction = useCallback((project: Project) => deployProject(project, true), [deployProject])

  // ---- v4.1 §33: import from other agent tools ------------------------------

  /**
   * Opens the Import dialog. Settings closes first: the dialog is the shell's,
   * and "Open" on an imported project has to land on the project, not under a
   * settings modal.
   */
  const openImport = useCallback((source?: string | null) => {
    setSettingsTarget(null)
    setImportDialog({ source: source ?? null })
  }, [])
  /** The no-argument form for click handlers (a MouseEvent must not become the source). */
  const openImportPlain = useCallback(() => openImport(), [openImport])

  /** "Open" in the dialog's result list (and the *already imported* badges). */
  const openImportedProject = useCallback(
    (id: number) => {
      setImportDialog(null)
      void (async () => {
        // A project the snapshot does not know yet would bounce the selection
        // straight back to the overview — re-read first, then select.
        if (!stateRef.current.projects.some((p) => p.id === id)) await refresh()
        setSelection({ type: 'project', id })
      })()
    },
    [refresh],
  )

  /** Palette: linked projects only — the command names the project. */
  const deployTargets = useMemo(
    () => state.projects.filter((p) => Boolean(p.vercel_project_id)).map((p) => ({ id: p.id, name: p.name })),
    [state.projects],
  )
  const deployPreviewById = useCallback(
    (projectId: number) => {
      const project = stateRef.current.projects.find((p) => p.id === projectId)
      if (project) deployProject(project, false)
    },
    [deployProject],
  )

  // Deployment toasts come from the backend's `notify` (bell + native + channels) —
  // its link carries the site URL, so one toast opens the deployment.
  // ---- v3.7 §28: project leads --------------------------------------------

  /** Transfer leadership while preserving the selected agent’s work. */
  const setProjectLead = useCallback(
    (project: Project, selectedAgent: Agent) => {
      void (async () => {
        try {
          const agent = await optional(api.setProjectLead(project.id, selectedAgent.id))
          if (agent === null) {
            setNotice('Choosing a project lead requires the updated GrokPot backend. Restart GrokPot after preparation is complete.')
            return
          }
          await refresh()
          setFlash(`${agent.name} now leads ${project.name}.`)
          if (typeof agent.id === 'number') setSelection({ type: 'agent', id: agent.id })
        } catch (e) {
          setNotice(errMsg(e))
        }
      })()
    },
    [refresh],
  )

  /** A general project holds standing agents and coordinates itself — no lead. */
  const toggleProjectGeneral = useCallback(
    (project: Project) => {
      void (async () => {
        const general = project.is_general === true
        try {
          const res = await optional(api.setProjectGeneral(project.id, !general))
          if (res === null) {
            setNotice('General projects need a newer backend.')
            return
          }
          await refresh()
          setFlash(
            general
              ? `${project.name} is a normal project again — choose a lead from an agent’s menu when you want one.`
              : `${project.name} is now a general project.`,
          )
        } catch (e) {
          setNotice(errMsg(e))
        }
      })()
    },
    [refresh],
  )

  const treeAgents = useRef(agentsById); treeAgents.current = agentsById
  const treeActions = useMemo<TreeActions>(
    () => ({
      addAgent: (projectId: number) => setAddAgentFor({ projectId, pick: false }),
      askAdminForAgent,
      newWorkflow,
      setProjectLead,
      toggleProjectGeneral,
      renameProject,
      toggleProjectPause,
      exportProject: exportProjectMd,
      deleteProject: removeProject,
      deployPreview,
      deployProduction,
      openDeploy,
      messageAgent,
      attachChannel: (agent: Agent) => setSettingsTarget({ tab: 'channels', agentId: agent.id }),
      attachWallet: (agent: Agent) => setSettingsTarget({ tab: 'wallet', agentId: agent.id }),
      attachSocial: (agent: Agent) => setSettingsTarget({ tab: 'accounts', agentId: agent.id }),
      addEmailLogin: (agent: Agent) => {
        setSettingsTarget({ tab: 'emails', agentId: agent.id, emailLoginRequest: Date.now() })
      },
      toggleAgentPause,
      renameAgent,
      copyAgent,
      deleteAgent: removeAgent,
      newProject: () => void newProject(),
      // Agents live in projects, so start from the one in view and let the
      // dialog's selector move it elsewhere.
      newAgent: () => {
        const sel = selectionRef.current
        const pid =
          sel === 'overview'
            ? null
            : sel.type === 'project'
              ? sel.id
              : treeAgents.current.get(sel.id)?.project_id ?? null
        setAddAgentFor({ projectId: pid, pick: true })
      },
    }),
    [
      setProjectLead,
      askAdminForAgent,
      copyAgent,
      deployPreview,
      deployProduction,
      exportProjectMd,
      messageAgent,
      newProject,
      newWorkflow,
      openDeploy,
      removeAgent,
      removeProject,
      renameAgent,
      renameProject,
      toggleAgentPause,
      toggleProjectGeneral,
      toggleProjectPause,
    ],
  )

  const addAgentProject =
    addAgentFor?.projectId == null
      ? null
      : state.projects.find((p) => p.id === addAgentFor.projectId) ?? null

  const paletteActions = useMemo<PaletteActions>(
    () => ({
      select: (sel) => { if (sel !== 'overview' && sel.type === 'task') openTask(sel.id, sel.traceId); else setSelection(sel) },
      openSettings: openSettingsTab,
      newProject: () => void newProject(),
      pauseAll,
      resumeAll,
      reload: () => void refresh(),
      openTrace,
      exportProject,
      exportProjectName,
      pausableCount: pausable.length,
      resumableCount: resumable.length,
      deployTargets,
      deployPreview: deployPreviewById,
      importProjects: openImportPlain,
      blocked: () => { setSelection('overview'); setMapOpen(true) },
      keyboardHelp: () => setHelpOpen(true),
    }),
    [
      openTask,
      openSettingsTab,
      newProject,
      pauseAll,
      resumeAll,
      refresh,
      openTrace,
      exportProject,
      exportProjectName,
      pausable.length,
      resumable.length,
      deployTargets,
      deployPreviewById,
      openImportPlain,
    ],
  )

  /** v4.0 (§32): names the project in the bell's "Deploy <project> to production?". */
  const projectsById = useMemo(
    () => new Map(state.projects.map((p) => [p.id, p] as const)),
    [state.projects],
  )

  const selectDestination = useCallback((sel: Selection) => { if (sel !== 'overview' && sel.type === 'task') openTask(sel.id, sel.traceId); else setSelection(sel) }, [openTask])
  const attention = useMemo(() => attentionItems({ state, agents: allAgents, approvals, failures, channels: channels ?? [], mcp: mcpStatuses, noProvider, proposals: pendingProposals, runs: Object.values(workflowRuns) }), [state, allAgents, approvals, failures, channels, mcpStatuses, noProvider, pendingProposals, workflowRuns])
  const [attentionDone, setAttentionDone] = useState<string[]>([])
  const runAttention = async (action: AttentionAction) => {
    if (action.type === 'approval') { await api.approve(action.id); setAttentionDone((done) => [...done, `approval:${action.id}`]); afterDecision() }
    else if (action.type === 'retry') { const task = await api.retryTask(action.id); openTask(task.id); void refresh() }
    else if (action.type === 'resumeAgent') { await api.resumeAgent(action.id); await refresh() }
    else if (action.type === 'resumeProject') { await api.resumeProject(action.id); await refresh() }
    else if (action.type === 'settings') openSettingsTab(action.tab)
    else if (action.type === 'open') selectDestination(action.selection)
  }
  useEffect(() => { if (bellOpen) markNotificationsRead() }, [bellOpen, notifications.length, markNotificationsRead])
  useHotkeys((id, event) => {
    if (document.querySelector('[aria-modal="true"]')) return false
    if (id === 'help') setHelpOpen(true)
    else if (id === 'search') setPaletteOpen(true)
    else if (id === 'inbox') setBellOpen((open) => !open)
    else if (id === 'overview') setSelection('overview')
    else if (id === 'project' || id === 'tasks') {
      const project = selectedProject ?? agentProject ?? state.projects[0]
      if (!project) return false
      setSelection({ type: 'project', id: project.id })
      if (id === 'tasks') requestAnimationFrame(() => Array.from(document.querySelectorAll<HTMLButtonElement>('main [role="tab"]')).find((tab) => tab.textContent?.trim() === 'Tasks')?.click())
    } else if (id === 'agent' || id === 'previous' || id === 'next') {
      if (!allAgents.length) return false
      const current = allAgents.findIndex((agent) => agent.id === selectedAgent?.id)
      const offset = id === 'previous' ? -1 : id === 'next' ? 1 : 0
      const agent = allAgents[(Math.max(0, current) + offset + allAgents.length) % allAgents.length]
      setSelection({ type: 'agent', id: agent.id })
    } else if (id === 'tabs') {
      const tab = document.querySelectorAll<HTMLButtonElement>('main [role="tab"]')[Number(event.key) - 1]
      if (!tab) return false
      tab.focus(); tab.click()
    } else if (id === 'pause' && selectedAgent) void toggleAgentPause(selectedAgent)
    else if (id === 'retry') {
      const focused = document.activeElement?.closest('[data-task-open]')?.getAttribute('data-task-open')
      const taskId = selection !== 'overview' && selection.type === 'task' ? selection.id : focused ? Number(focused) : null
      if (taskId == null) return false
      void api.task(taskId).then(async (task) => { if (!['done', 'failed', 'cancelled'].includes(task.status)) return; const next = await api.retryTask(taskId); openTask(next.id) }).catch((e) => setNotice(errMsg(e)))
    } else if (id === 'menu') {
      document.activeElement?.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true }))
    } else if (id === 'back') { if (bellOpen) { setBellOpen(false); document.getElementById('needs-you-toggle')?.focus() } else if (selection !== 'overview' && selection.type === 'task') backFromTask(); else setSelection('overview') }
    else return false
  })

  // ---- SPEC-v3 §5: monthly budget pill ------------------------------------

  const budget = state.budget ?? null
  const budgetPct =
    budget && budget.monthly_budget_usd > 0
      ? Number(budget.spend_month_usd ?? 0) / budget.monthly_budget_usd
      : null

  const dailyContext = useMemo(() => ({ failures, resyncEpoch, openTask, openProvider: openFailureProvider, messagesLoading, messagesError, retryMessages: refreshMessages }), [failures, resyncEpoch, openTask, openFailureProvider, messagesLoading, messagesError, refreshMessages])

  const saveToken = () => {
    applyToken(tokenDraft.trim())
    setTokenDraft('')
  }

  return (
    <DailyUX.Provider value={dailyContext}>
    <div className={`app${selection !== 'overview' && selection.type === 'task' ? ' app-inspector' : ''}`}>
      <a href="#main-content" className="skip-link">Skip to main content</a>
      <header className="topbar">
        <div className="brand">
          <GrokPotMascot />
          <span>GrokPot</span>
          <span className="muted small"> · Concierge → Administrator → Projects</span>
        </div>
        <button
          className="hdr-search"
          onClick={() => setPaletteOpen(true)}
          title="Search everything (Ctrl/Cmd+K)"
          aria-label="Search"
        >
          <span className="hdr-search-glyph" aria-hidden="true">
            ⌕
          </span>
          <span className="hdr-search-text">Search…</span>
          <kbd className="hdr-kbd">⌘K</kbd>
        </button>
        <span className="spacer" />
        <UsageChip tick={usageTick} />
        {budgetPct != null && budget ? (
          <span
            className={`budget-pill${budgetPct >= 1 ? ' budget-over' : budgetPct >= 0.8 ? ' budget-warn' : ''}`}
            title={`Month to date: ${fmtCost(budget.spend_month_usd)} of ${fmtCost(
              budget.monthly_budget_usd,
            )} (${Math.round(budgetPct * 100)}%)`}
          >
            {fmtCost(budget.spend_month_usd)}
            <span className="muted">/{fmtCost(budget.monthly_budget_usd)}</span>
          </span>
        ) : null}
        <button id="needs-you-toggle" className="btn btn-xs" title="Notifications (i)" aria-label={`Notifications — Needs you${attention.length ? ` (${attention.length})` : ''}${unread ? ` · ${unread} new` : ''}`} aria-expanded={bellOpen} aria-controls="needs-you-pane" onClick={() => setBellOpen((open) => !open)}>
          <svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9" /><path d="M10 21h4" /></svg>
          {attention.length ? ` (${attention.length})` : ''}{unread ? ` · ${unread} new` : ''}
        </button>
        {/* v4.1 (§33): a split control — the main button is unchanged, the
            second half brings projects over from another agent tool. */}
        <span className="imp-split" role="group" aria-label="New project">
          <button
            className="btn btn-xs btn-primary"
            onClick={newProject}
            disabled={newProjectOpen}
          >
            + New project
          </button>
          <button
            className="btn btn-xs btn-primary imp-split-alt"
            onClick={openImportPlain}
            title="Import projects from Claude Code, Codex, OpenClaw, Hermes or Grok Bot"
          >
            Import…
          </button>
        </span>
        <button className="btn btn-xs" onClick={() => void refresh()} title="Reload state">
          Refresh
        </button>
        <button
          className="btn btn-xs"
          title="Email a bug report to Grokpot@proton.me using your email app"
          onClick={() => { void (async () => {
            const url = `mailto:Grokpot@proton.me?subject=${encodeURIComponent('GrokPot bug report')}&body=${encodeURIComponent('What happened?\n\nSteps to reproduce:\n1. \n\nWhat did you expect?\n\n')}`
            try {
              if (window.agentdesk?.openExternal) {
                if (!await window.agentdesk.openExternal(url)) throw new Error('Email app could not be opened')
              } else {
                window.location.href = url
              }
            } catch {
              window.alert('Could not open your email app. Please send your bug report to Grokpot@proton.me.')
            }
          })() }}
        >
          Report Issues
        </button>
        <button className="btn btn-xs" onClick={() => setSettingsTarget({})}>
          Settings
        </button>
      </header>

      {/* SPEC-v3 §14 — a token is required when the backend is not on loopback. */}
      {authError ? (
        <div className="banner banner-warn token-banner">
          <span className="strong">This backend needs an API token.</span>
          <span className="muted small">Settings ▸ General on the host shows it.</span>
          <input
            className="input token-input"
            type="password"
            placeholder="Paste API token"
            value={tokenDraft}
            autoComplete="off"
            onChange={(e) => setTokenDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') saveToken()
            }}
            aria-label="API token"
          />
          <button className="btn btn-xs btn-primary" disabled={!tokenDraft.trim()} onClick={saveToken}>
            Save & retry
          </button>
        </div>
      ) : null}

      <KeyExpiryWarnings models={models} onManage={onSetupProvider} />

      {noProvider ? (
        <ConnectBanner models={models} onConnect={onSetupProvider} />
      ) : null}

      {wsStatus !== 'open' || syncing || syncError || (error && !authError) ? (
        <div className="connection-banner" role="status" aria-live="polite">
          <span>{wsStatus !== 'open' ? 'Live updates disconnected — reconnecting… Displayed data may be out of date.'
            : syncing ? 'Connected — refreshing state and history…'
            : syncError || `Could not refresh state: ${error}`}</span>
          <button className="btn btn-xs" disabled={syncing && wsStatus === 'open'} onClick={retryConnection}>Retry connection / refresh</button>
        </div>
      ) : null}
      {notice ? <div className="banner banner-err">{notice}</div> : null}
      {flash ? (
        <div className="banner banner-ok" role="status">
          {flash}
        </div>
      ) : null}

      <div className="layout">
        <aside className="col col-tree">
          {loading ? (
            <div className="empty small">Loading…</div>
          ) : (
            <AgentTree
              state={state}
              selection={selection}
              onSelect={setSelection}
              agentsById={agentsById}
              cronForAgent={cronForAgent}
              approvals={approvals}
              actions={treeActions}
              deployAvailable={deployAvailable}
            />
          )}
        </aside>

        <main className="col col-focus" id="main-content" tabIndex={-1}>
          {selection === 'overview' ? <div className="map-toggle" role="group" aria-label="Overview view"><button className="btn btn-xs" aria-pressed={!mapOpen} onClick={() => setMapOpen(false)}>Cards</button><button className="btn btn-xs" aria-pressed={mapOpen} onClick={() => setMapOpen(true)}>Map</button></div> : null}
          {selection === 'overview' && mapOpen ? <div className="map-workspace"><LiveMap state={state} agents={allAgents} messages={messages} approvals={approvals} failures={failures} onSelect={selectDestination} /><section className="blocked-rail" aria-label="What is blocked and why"><h2>What is blocked and why</h2><AttentionList items={attention} run={runAttention} agents={agentsById} projects={projectsById} onDecided={afterDecision} /></section></div> : <>

          {selection !== 'overview' && selection.type === 'task' ? (
            <TaskFocus key={selection.id} taskId={selection.id} state={state} liveTraces={liveTraces}
              usageTick={usageTick} focusTraceId={selection.traceId} onBack={backFromTask} onAgent={(id) => setSelection({ type: 'agent', id })} />
          ) : loading && !state.projects.length && !selectedAgent ? <div className="empty" role="status">Loading workspace…</div>
          : error && !state.projects.length && !selectedAgent ? <div className="request-error" role="alert">Could not load workspace: {error} <button className="btn btn-xs" onClick={() => void refresh()}>Retry</button></div>
          : selectedAgent ? (
            // Keyed so per-agent draft state (system prompt, task form, usage
            // window) is never carried over to the next agent.
            <AgentFocus
              key={selectedAgent.id}
              agent={selectedAgent}
              state={state}
              models={models}
              agentsById={agentsById}
              cronForAgent={cronForAgent}
              approvals={approvals}
              channels={channels}
              refresh={() => void refresh()}
              onSelect={setSelection}
              onSetupProvider={onSetupProvider}
              onModelsChanged={loadModels}
              onOpenSettings={onOpenSettings}
              memoryTick={memoryTick}
            />
          ) : (
            <ProjectFocus
              state={state}
              selectedProjectId={selectedProjectId}
              onSelect={setSelection}
              models={models}
              agentsById={agentsById}
              cronForAgent={cronForAgent}
              messages={messages}
              refresh={() => void refresh()}
              planningName={planningName}
              approvals={approvals}
              channels={channels}
              onSetupProvider={onSetupProvider}
              onModelsChanged={loadModels}
              onOpenSettings={onOpenSettings}
              memoryTick={memoryTick}
              repoProgress={repoProgress}
              workflowsTick={workflowsTick}
              workflowRuns={workflowRuns}
              openWorkflowCreate={workflowCreate}
              checkpointTick={checkpointTick}
              lastCheckpoint={lastCheckpoint}
              // v4.0 §32: live deployment rows + build logs for the chip and the Deploy tab.
              deployments={deployments}
              deploymentLogs={deploymentLogs}
              openDeploy={deployOpen}
              // v4.1 §33: the empty overview's "Import from another tool" link.
              onImport={openImportPlain}
              liveTraces={liveTraces}
            />
          )}
        </>}
        </main>

        <aside className={`col col-chat${bellOpen ? ' needs-you-column' : ''}`} aria-label={bellOpen ? 'Needs you' : 'Chat'}>
          {bellOpen ? <section id="needs-you-pane" className="needs-you-pane"><header><h2>Needs you</h2><button className="btn btn-xs" onClick={() => { setBellOpen(false); document.getElementById('needs-you-toggle')?.focus() }}>Close</button></header>
            <p className="muted small">j/k move · a approve · d deny · o open · Enter act</p>
            {approvalsError ? <div className="request-error" role="alert">Could not load approvals. <button className="btn btn-xs" onClick={() => void refreshApprovals()}>Retry</button></div> : null}
            <AttentionList inbox items={attention.filter((item) => !attentionDone.includes(item.key) && !(item.action.type === 'approval' && attentionDone.includes(`approval:${item.action.id}`)))} run={runAttention} agents={agentsById} projects={projectsById} onDecided={afterDecision} />
            <details className="recent-notices"><summary>Recent notifications ({notifications.length})</summary><button className="btn btn-xs" onClick={clearNotifications}>Clear notifications</button>{notifications.map((item) => <article key={item.id}><strong>{item.title}</strong><p>{item.body}</p>{item.link ? <button className="btn btn-xs" onClick={() => followLink(item.link!)}>Open</button> : null}</article>)}</details>
          </section> : <>

          {consoleAgent && consoleAgent.kind !== 'concierge' ? (
            <AgentConsole
              key={consoleAgent.id}
              agent={consoleAgent}
              liveTraces={liveTraces}
              liveMessages={messages}
              nameOf={(id) => (id == null ? 'you' : (agentsById.get(id)?.name ?? `#${id}`))}
              onOpenAgent={(id) => setSelection({ type: 'agent', id })}
              onGoToConcierge={() => {
                const c = allAgents.find((a) => a.kind === 'concierge')
                setSelection(c ? { type: 'agent', id: c.id } : 'overview')
              }}
              focusTraceId={
                focusTrace && focusTrace.agentId === consoleAgent.id ? focusTrace.traceId : null
              }
              runningTask={runningTaskByAgent[consoleAgent.id] ?? null}
              onChanged={() => void refresh()}
              projectName={agentProject?.name ?? null}
              projectPaused={agentProject?.status === 'paused'}
              tasks={agentProject?.tasks}
              projectBusy={
                agentProject != null && busyProjects.includes(agentProject.id)
              }
            />
          ) : selectedProject && sideChat === 'project' ? (
            <div className="console">
              <div className="panel-head">
                <span className="panel-title ellipsis">{selectedProject.name}</span>
                <span className="muted small">agent chats</span>
                <span className="spacer" />
                <button className="btn btn-xs" onClick={() => setSideChat('concierge')}>
                  Concierge
                </button>
              </div>
              <ProjectChats
                key={selectedProject.id}
                project={selectedProject}
                agents={orderedAgents(selectedProject)}
                liveTraces={liveTraces}
                liveMessages={messages}
                agentsById={agentsById}
                onOpenAgent={(id) => setSelection({ type: 'agent', id })}
              />
            </div>
          ) : (
            <ChatPanel
              messages={messages}
              addMessage={addMessage}
              wsStatus={wsStatus}
              busyProjects={busyProjects}
              onRolledBack={() => void refresh()}
              backTo={
                selectedProject
                  ? { label: `${selectedProject.name} chats`, onClick: () => setSideChat('project') }
                  : undefined
              }
            />
          )}
          </>}
        </aside>
      </div>

      {helpOpen ? <KeyboardHelp onClose={() => setHelpOpen(false)} /> : null}
      {copyMenu}
      <Toasts notifications={notifications} onFollow={followLink} />

      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        actions={paletteActions}
        agents={allAgents} projects={state.projects}
      />

      {/* v3.5 (§27): "Add agent…" / "New agent…" from the tree. */}
      {addAgentFor ? (
        <AddAgentDialog
          projectId={addAgentProject?.id ?? addAgentFor.projectId}
          projectName={addAgentProject?.name ?? null}
          project={addAgentProject}
          projects={addAgentFor.pick ? state.projects : undefined}
          onProjectChange={(id) => {
            setAddAgentFor({ projectId: id, pick: true })
            void refresh()
          }}
          models={models}
          onClose={() => setAddAgentFor(null)}
          onCreated={(agent) => {
            setAddAgentFor(null)
            setFlash(agent ? `Created “${agent.name}”.` : 'Agent created.')
            void refresh()
            if (agent && typeof agent.id === 'number') setSelection({ type: 'agent', id: agent.id })
          }}
          onSetupProvider={onSetupProvider}
          onModelsChanged={loadModels}
        />
      ) : null}

      {newProjectOpen ? (
        <NewProjectDialog
          onClose={() => setNewProjectOpen(false)}
          onBusyChange={setPlanningName}
          onOpenSettings={(connection) => {
            setSettingsTarget({ tab: 'general', focus: connection })
          }}
          onCreated={(project) => {
            setNewProjectOpen(false)
            setFlash(`Created “${project.name}” with its starting agent team.`)
            setSelection({ type: 'project', id: project.id })
            void refresh()
          }}
        />
      ) : null}

      {confirmDialog}

      {/* v4.1 (§33): import from Claude Code, Codex, OpenClaw, Hermes, a folder or a description. */}
      {importDialog ? (
        <ImportDialog
          open
          initialSource={importDialog.source}
          importJobs={importJobs}
          onClose={() => setImportDialog(null)}
          onOpenProject={openImportedProject}
        />
      ) : null}

      {settingsTargetState ? (
        <SettingsModal
          models={models}
          channels={channels}
          channelsError={channelsError}
          agents={allAgents}
          target={settingsTargetState}
          pulls={pulls}
          // v3.8 §30: live engine install / download / server events for the
          // Built-in card, plus the tick that says /api/models has changed.
          providerTick={providerTick}
          engineInstall={engineInstall}
          downloads={downloads}
          localServer={localServer}
          localServerLog={localServerLog}
          // v3.9 §31: the server pool — one instance per model, its budget, its logs.
          localServers={localServers}
          localPool={localPool}
          localServerLogs={localServerLogs}
          // v5.0 §34: Codex's state, its install output and the sign-in in flight.
          chatgptStatus={chatgptStatus}
          codexInstall={codexInstall}
          codexInstallLog={codexInstallLog}
          claudeStatus={claudeStatus}
          claudeInstall={claudeInstall}
          claudeInstallLog={claudeInstallLog}
          skillsTick={skillsTick}
          skillsRoot={state.settings?.skills_root ?? null}
          // v3.1 §19: any tool mutation reloads the Tools tab.
          toolsTick={toolsTick}
          // v3 live events the settings tabs read (SPEC-v3 §1/§2/§11/§13).
          memoryTick={memoryTick}
          pendingProposals={pendingProposals}
          browserInstall={browserInstall}
          digest={digest}
          onOpenSettings={onOpenSettings}
          onSetupProvider={onSetupProvider}
          reloadModels={loadModels}
          reloadChannels={() => void refreshChannels()}
          // v4.1 §33: General ▸ Import ▸ "Import projects…" opens the shell's dialog.
          onImport={openImportPlain}
          onClose={() => setSettingsTarget(null)}
          onSaved={() => {
            loadModels()
            void refresh()
            void refreshChannels()
          }}
        />
      ) : null}
    </div>
    </DailyUX.Provider>
  )
}
