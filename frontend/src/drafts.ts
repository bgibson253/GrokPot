/**
 * Unsent chat drafts, one per chat box, kept while the user moves between agents.
 *
 * Chat panels remount when the selection changes, so component state alone loses
 * whatever was typed. Drafts live in memory for the app session and are mirrored to
 * sessionStorage so a window reload keeps them too; sending clears them.
 */
const drafts = new Map<string, string>()
const PREFIX = 'agentdesk.draft.'

function storage(): Storage | null {
  try {
    return typeof sessionStorage === 'undefined' ? null : sessionStorage
  } catch {
    return null
  }
}

export function loadDraft(key: string): string {
  const cached = drafts.get(key)
  if (cached !== undefined) return cached
  try {
    const stored = storage()?.getItem(PREFIX + key) ?? ''
    drafts.set(key, stored)
    return stored
  } catch {
    return ''
  }
}

export function saveDraft(key: string, value: string): void {
  drafts.set(key, value)
  try {
    const store = storage()
    if (!store) return
    if (value) store.setItem(PREFIX + key, value)
    else store.removeItem(PREFIX + key)
  } catch {
    // Quota or privacy errors: the in-memory copy still covers this session.
  }
}
