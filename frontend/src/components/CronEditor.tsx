import { useState } from 'react'
import { api } from '../api'
import { CronBadge } from './StatusLight'
import type { CronJob } from '../types'

interface Preset {
  label: string
  expr: string
}

const PRESETS: Preset[] = [
  { label: 'every 5 min', expr: '*/5 * * * *' },
  { label: 'every 15 min', expr: '*/15 * * * *' },
  { label: 'every 60 min', expr: '0 * * * *' },
  { label: 'daily 09:00', expr: '0 9 * * *' },
  { label: 'weekly Mon 09:00', expr: '0 9 * * mon' },
]

/** Best-effort human text for the presets + simple daily expressions. */
export function humanFreq(expr: string): string {
  const preset = PRESETS.find((p) => p.expr === expr)
  if (preset) return preset.label
  const parts = expr.trim().split(/\s+/)
  if (parts.length === 5) {
    const [min, hour, dom, mon, dow] = parts
    if (/^\*\/\d+$/.test(min) && hour === '*' && dom === '*' && mon === '*' && dow === '*') {
      return `every ${min.slice(2)} min`
    }
    if (/^\d+$/.test(min) && /^\d+$/.test(hour) && dom === '*' && mon === '*' && dow === '*') {
      return `daily ${hour.padStart(2, '0')}:${min.padStart(2, '0')}`
    }
    if (/^\d+$/.test(min) && /^\d+$/.test(hour) && dom === '*' && mon === '*' && /^(sun|mon|tue|wed|thu|fri|sat)$/i.test(dow)) {
      return `weekly ${dow.toUpperCase()} ${hour.padStart(2, '0')}:${min.padStart(2, '0')}`
    }
  }
  return expr
}

export function CronEditor({
  agentId,
  jobs,
  onChanged,
}: {
  agentId: number
  jobs: CronJob[]
  onChanged?: () => void
}) {
  const [expr, setExpr] = useState('0 9 * * *')
  const [editingId, setEditingId] = useState<number | null>(null)
  const [timing, setTiming] = useState('daily')
  const [minutes, setMinutes] = useState('2')
  const [time, setTime] = useState('09:00')
  const [weekday, setWeekday] = useState('mon')
  const [instructions, setInstructions] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  const customExpr = /^\d{2}:\d{2}$/.test(time)
    ? `${Number(time.slice(3))} ${Number(time.slice(0, 2))} * * ${timing === 'weekly' ? weekday : '*'}`
    : ''
  const interval = Number(minutes)
  const intervalExpr = /^\d+$/.test(minutes) && interval >= 1 && interval <= 60
    ? interval === 60 ? '0 * * * *' : `*/${interval} * * * *`
    : ''
  const scheduleExpr = timing === 'advanced' ? expr.trim() : timing === 'interval' ? intervalExpr : customExpr

  const reset = () => {
    setEditingId(null)
    setInstructions('')
    setErr(null)
  }

  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true)
    setErr(null)
    try {
      await fn()
      onChanged?.()
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="cron-editor">
      <div className="cron-list">
        {jobs.length === 0 ? (
          <div className="muted small">No scheduled runs.</div>
        ) : (
          jobs.map((j) => (
            <div key={j.id} className={`cron-row${j.enabled ? '' : ' cron-row-off'}`}>
              <CronBadge
                freq={humanFreq(j.cron_expr)}
                approved={j.approved === false ? false : undefined}
              />
              <code className="small mono">{j.cron_expr}</code>
              {/* v3.6 (§27.3): an Administrator schedule is filed, not started. */}
              {j.approved === false ? (
                <span className="chip chip-warn" title="It runs once you approve it in the 🔔 inbox">
                  awaiting approval
                </span>
              ) : null}
              {j.instructions ? (
                <span className="muted small ellipsis" title={j.instructions}>
                  {j.instructions}
                </span>
              ) : null}
              <span className="spacer" />
              <button
                className="btn btn-xs"
                disabled={busy || j.approved === false}
                onClick={() => {
                  setEditingId(j.id)
                  setExpr(j.cron_expr)
                  const parts = j.cron_expr.trim().split(/\s+/)
                  const simple = parts.length === 5 && /^\d+$/.test(parts[0]) && /^\d+$/.test(parts[1]) && parts[2] === '*' && parts[3] === '*'
                  const weekly = simple && /^(sun|mon|tue|wed|thu|fri|sat)$/i.test(parts[4])
                  const intervalMatch = /^(?:\*\/(\d+)|0) \* \* \* \*$/.exec(j.cron_expr.trim())
                  if (intervalMatch) setMinutes(intervalMatch[1] || '60')
                  setTiming(intervalMatch ? 'interval' : simple && parts[4] === '*' ? 'daily' : weekly ? 'weekly' : 'advanced')
                  if (weekly) setWeekday(parts[4].toLowerCase())
                  if (simple) setTime(`${parts[1].padStart(2, '0')}:${parts[0].padStart(2, '0')}`)
                  setInstructions(j.instructions || '')
                  setErr(null)
                }}
              >
                Edit
              </button>
              <button
                className="btn btn-xs"
                disabled={busy || j.approved === false}
                title={j.approved === false ? 'Approve it in the 🔔 inbox first' : undefined}
                onClick={() => void run(() => api.patchCron(j.id, !j.enabled))}
              >
                {j.enabled ? 'Disable' : 'Enable'}
              </button>
              <button
                className="btn btn-xs btn-danger"
                disabled={busy}
                onClick={() => void run(async () => {
                  await api.deleteCron(j.id)
                  if (editingId === j.id) reset()
                })}
              >
                Delete
              </button>
            </div>
          ))
        )}
      </div>

      <div className="cron-presets">
        {PRESETS.map((p) => (
          <button
            key={p.expr}
            className={`btn btn-xs${scheduleExpr === p.expr ? ' btn-active' : ''}`}
            disabled={busy}
            onClick={() => { setExpr(p.expr); setTiming('advanced') }}
            type="button"
          >
            {p.label}
          </button>
        ))}
      </div>

      <div className="cron-presets">
        <button type="button" className={`btn btn-xs${timing === 'interval' ? ' btn-active' : ''}`} disabled={busy} onClick={() => setTiming('interval')}>Custom interval…</button>
        <label>Timing <select className="input" value={timing} disabled={busy} onChange={(e) => {
          if (e.target.value === 'advanced') setExpr(scheduleExpr)
          setTiming(e.target.value)
        }}>
          <option value="interval">Every N minutes</option>
          <option value="daily">Daily at a custom time</option>
          <option value="weekly">Weekly at a custom time</option>
          <option value="advanced">Custom cron expression</option>
        </select></label>
        {timing === 'weekly' ? <label>Day <select className="input" value={weekday} disabled={busy} onChange={(e) => setWeekday(e.target.value)}>
          {['sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat'].map((day) => <option key={day} value={day}>{day.toUpperCase()}</option>)}
        </select></label> : null}
        {timing === 'interval' ? <label>Every <input className="input" type="number" min="1" max="60" step="1" value={minutes} disabled={busy} onChange={(e) => setMinutes(e.target.value)} aria-label="Interval in minutes" /> minutes</label> : null}
        {timing === 'daily' || timing === 'weekly' ? <label>Time <input className="input" type="time" step="60" value={time} disabled={busy} onChange={(e) => setTime(e.target.value)} /></label> : null}
      </div>
      <div className="cron-form">
        <input
          className="input mono"
          value={scheduleExpr}
          disabled={busy || timing !== 'advanced'}
          onChange={(e) => setExpr(e.target.value)}
          placeholder="min hour dom mon dow"
          aria-label="Cron expression"
        />
        <input
          className="input"
          value={instructions}
          disabled={busy}
          onChange={(e) => setInstructions(e.target.value)}
          placeholder="What should run on this schedule?"
          aria-label="Cron instructions"
        />
        <button
          className="btn btn-xs btn-primary"
          disabled={busy || !scheduleExpr || !instructions.trim()}
          onClick={() =>
            void run(async () => {
              if (editingId === null) await api.createCron(agentId, scheduleExpr, instructions.trim())
              else await api.updateCron(editingId, scheduleExpr, instructions.trim())
              reset()
            })
          }
        >
          {editingId === null ? 'Add schedule' : 'Save schedule'}
        </button>
      </div>
      {editingId !== null ? <button className="btn btn-xs" disabled={busy} onClick={reset}>Cancel editing</button> : null}
      <div className="muted small">Runs in the GrokPot computer’s local time. {scheduleExpr ? `Schedule: ${humanFreq(scheduleExpr)}.` : 'Choose a valid time or interval.'}</div>
      {timing === 'interval' ? <div className="muted small">Enter 1–60 whole minutes. Runs on clock-minute marks, starting at minute 0 each hour.{intervalExpr && 60 % interval !== 0 ? ' This interval resets each hour, so the gap across the hour is shorter.' : ''}</div> : null}
      {timing === 'advanced' ? <div className="muted small">Five fields: minute, hour, day of month, month, weekday. Example: 30 14 * * * runs daily at 14:30. Use weekday names such as mon or fri.</div> : null}
      {err ? <div className="error small">{err}</div> : null}
    </div>
  )
}
