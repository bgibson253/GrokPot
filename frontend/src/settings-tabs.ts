// SPEC-v3 §6/§8 — the Settings tabs the app shell links to.
//
// The tab union itself lives in `components/settings/SettingsModal.tsx`, which is
// owned by another stream (it is growing a `safety` and a `memory` tab). This
// module is the single place that bridges the two so no shell component has to
// know about the mismatch.

import type { SettingsTarget } from './components/settings/SettingsModal'

/** Every tab the shell may link to, v2 ids included so the cast below is legal. */
export type SettingsTabId =
  | 'models'
  | 'emails'
  | 'channels'
  | 'safety'
  | 'approvals'
  | 'skills'
  /** v3.1 §21 */
  | 'tools'
  | 'mcp'
  | 'memory'
  | 'general'

/** The v3 tab bar, in order — used by the command palette. */
export const SETTINGS_TABS: { id: SettingsTabId; label: string }[] = [
  { id: 'models', label: 'Models' },
  { id: 'emails', label: 'Emails' },
  { id: 'channels', label: 'Channels' },
  { id: 'safety', label: 'Safety' },
  { id: 'skills', label: 'Skills' },
  { id: 'tools', label: 'Tools' },
  { id: 'mcp', label: 'MCP' },
  { id: 'memory', label: 'Memory' },
  { id: 'general', label: 'General' },
]

/**
 * Builds a `SettingsTarget` for any v3 tab. `safety` / `memory` may not be part
 * of the modal's union yet, and this stream must not edit that file — so the id
 * is widened here instead of at every call site.
 */
export function settingsTarget(
  tab: SettingsTabId,
  extra?: Omit<SettingsTarget, 'tab'>,
): SettingsTarget {
  return { ...(extra ?? {}), tab: tab as unknown as SettingsTarget['tab'] }
}

/** Accepts whatever a `notify` link puts in `tab`, falling back to the overview. */
export function asSettingsTab(tab: string | null | undefined): SettingsTabId | null {
  if (!tab) return null
  const known = SETTINGS_TABS.some((t) => t.id === tab) || tab === 'approvals'
  return known ? (tab as SettingsTabId) : null
}
