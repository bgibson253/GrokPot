import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, errMsg, optional } from '../api'
import { effectiveSkills, fromAllScope, normalizeSkills, skillLabel } from '../skills'
import type { SettingsTarget } from './settings/SettingsModal'
import type { Agent, Skill } from '../types'

/**
 * Skills row for an agent card / focus view (SPEC-v2 E5): chips for the
 * effective skills plus an "Edit skills…" checkbox popover that saves through
 * PATCH /api/agents/{id}.
 */
export function SkillsRow({
  agent,
  onChanged,
  onOpenSettings,
}: {
  agent: Agent
  onChanged?: () => void
  onOpenSettings?: (target: SettingsTarget) => void
}) {
  const [open, setOpen] = useState(false)
  const [all, setAll] = useState<Skill[] | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [picked, setPicked] = useState<string[]>([])
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const wrapRef = useRef<HTMLDivElement | null>(null)

  const chips = useMemo(() => effectiveSkills(agent), [agent])
  const close = useCallback(() => {
    setOpen(false)
    setErr(null)
  }, [])

  // The card re-renders on every state refresh; the popover reads the agent
  // through a ref so a refresh never discards in-progress checkbox edits.
  const agentRef = useRef(agent)
  agentRef.current = agent

  useEffect(() => {
    if (!open) return
    let live = true
    setErr(null)
    const a = agentRef.current
    setPicked(a.skills ?? effectiveSkills(a).filter((c) => !fromAllScope(a, c)).map((c) => c.slug))
    void optional(api.skills())
      .then((res) => {
        if (!live) return
        if (res === null) {
          setUnavailable(true)
          setAll([])
          return
        }
        setUnavailable(false)
        setAll(normalizeSkills(res).list)
      })
      .catch((e) => {
        if (live) setErr(errMsg(e))
      })
    return () => {
      live = false
    }
  }, [open])

  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) close()
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation()
        close()
      }
    }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey, true)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKey, true)
    }
  }, [open, close])

  const enabled = (all ?? []).filter((s) => s.enabled !== false)

  const save = async () => {
    setBusy(true)
    setErr(null)
    try {
      // Scope-"all" skills apply implicitly and are never stored on the agent.
      const allSlugs = new Set(enabled.filter((s) => s.scope === 'all').map((s) => s.slug))
      await api.patchAgent(agent.id, { skills: picked.filter((s) => !allSlugs.has(s)) })
      setOpen(false)
      onChanged?.()
    } catch (e) {
      setErr(errMsg(e))
    } finally {
      setBusy(false)
    }
  }

  const manage = onOpenSettings ? (
    <button className="link small" onClick={() => onOpenSettings({ tab: 'skills' })}>
      Manage skills
    </button>
  ) : null

  return (
    <div className="card-skills" ref={wrapRef}>
      <span className="muted small">Skills</span>
      {chips.length === 0 ? (
        <span className="muted small">No skills —</span>
      ) : (
        <span className="chip-row">
          {chips.map((c) => {
            const dim = fromAllScope(agent, c)
            return (
              <span
                className={`chip chip-skill${dim ? ' chip-skill-all' : ''}`}
                key={c.slug}
                title={dim ? 'applies to all agents' : (c.description ?? c.slug)}
              >
                {skillLabel(c)}
                {dim ? <span className="chip-skill-tag"> all</span> : null}
              </span>
            )
          })}
        </span>
      )}
      <button className="btn btn-xs" onClick={() => (open ? close() : setOpen(true))}>
        Edit skills…
      </button>
      {chips.length === 0 ? manage : null}

      {open ? (
        <div className="skills-pop" role="dialog" aria-label="Attach skills">
          <div className="skills-pop-head">
            <span className="strong small">Skills for {agent.name}</span>
            <span className="spacer" />
            {manage}
          </div>
          <div className="skills-pop-body">
            {all === null ? (
              <div className="muted small">Loading skills…</div>
            ) : unavailable ? (
              <div className="muted small">Skills are unavailable on this backend.</div>
            ) : enabled.length === 0 ? (
              <div className="muted small">
                No enabled skills yet. Create one in Settings ▸ Skills.
              </div>
            ) : (
              enabled.map((s) => {
                const forced = s.scope === 'all'
                const on = forced || picked.includes(s.slug)
                return (
                  <label
                    className={`skills-pick${forced ? ' skills-pick-forced' : ''}`}
                    key={s.slug}
                    title={forced ? 'applies to all agents' : (s.description || s.slug)}
                  >
                    <input
                      type="checkbox"
                      checked={on}
                      disabled={forced || busy}
                      onChange={(e) =>
                        setPicked((cur) =>
                          e.target.checked
                            ? cur.includes(s.slug)
                              ? cur
                              : [...cur, s.slug]
                            : cur.filter((x) => x !== s.slug),
                        )
                      }
                    />
                    <span className="skills-pick-text">
                      <span className="strong small">{s.name || s.slug}</span>
                      {s.description ? (
                        <span className="muted small wrap"> — {s.description}</span>
                      ) : null}
                    </span>
                    {forced ? <span className="chip chip-skill-all">all</span> : null}
                  </label>
                )
              })
            )}
            {err ? <div className="error small wrap">{err}</div> : null}
          </div>
          <div className="skills-pop-foot">
            <button className="btn btn-xs" onClick={close}>
              Cancel
            </button>
            <button
              className="btn btn-xs btn-primary"
              disabled={busy || unavailable || all === null}
              onClick={() => void save()}
            >
              Save
            </button>
          </div>
        </div>
      ) : null}
    </div>
  )
}
