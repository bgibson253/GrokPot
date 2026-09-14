// localStorage wrappers — every access guarded, so private-mode / blocked
// storage never breaks the app.

export function loadJson<T>(key: string, fallback: T): T {
  try {
    const raw = window.localStorage.getItem(key)
    if (!raw) return fallback
    return JSON.parse(raw) as T
  } catch {
    return fallback
  }
}

export function saveJson(key: string, value: unknown): void {
  try {
    window.localStorage.setItem(key, JSON.stringify(value))
  } catch {
    /* ignore */
  }
}

export const KEYS = {
  collapsed: 'agentdesk.tree.collapsed',
  selectedProject: 'agentdesk.selectedProject',
  /** v2: 'overview' | {type:'project'|'agent', id} — SPEC-v2 C1. */
  selection: 'agentdesk.selection',
  // v2: the project view now opens on Chats; the old saved tab is left behind.
  focusTab: 'agentdesk.focusTab.v2',
  /** AgentConsole "every step" toggle — off by default; agents report what they
   *  are doing and what they finished, not each tool call. */
  consoleSteps: 'agentdesk.consoleSteps',
  speakReplies: 'agentdesk.speakReplies',
  /** Concierge webcam: `{deviceId, sampleSeconds}` — see `camera.ts`. */
  camera: 'agentdesk.camera',
  settingsTab: 'agentdesk.settingsTab',
  usageWindow: 'agentdesk.usageWindow',
}
