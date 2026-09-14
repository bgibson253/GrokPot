import { useEffect, useState } from 'react'
import { loadJson } from '../../storage'

const DAY = 86_400_000
const PREFIX = 'agentdesk.key-expiry.v1.'
export const KEY_EXPIRY_CHANGED = 'agentdesk:key-expiry-changed'
const CHANGED = KEY_EXPIRY_CHANGED
type Estimate = { days: string; expiresAt: number | null }

export function readKeyExpiry(storageKey: string): Estimate | null {
  const value = loadJson<Estimate | null>(storageKey, null)
  return value && ['7', '30', '60', '90', '180', '365', 'never'].includes(value.days)
    && (value.days === 'never' ? value.expiresAt === null : Number.isFinite(value.expiresAt)) ? value : null
}

export function keyExpiryWarning(provider: string, account: string, reported: string | null | undefined, now: number) {
  const timestamp = reported ? Date.parse(reported) : NaN
  const known = Number.isFinite(timestamp)
  const end = known ? timestamp : readKeyExpiry(expiryStorageKey(provider, account))?.expiresAt
  if (end == null || end - now > 7 * DAY) return null
  return { end, estimated: !known, label: expiryLabel(end, now) }
}

export function expiryStorageKey(provider: string, account = 'default'): string {
  return PREFIX + JSON.stringify([provider, account])
}

export function clearKeyExpiry(provider: string, account = 'default'): void {
  try { window.localStorage.removeItem(expiryStorageKey(provider, account)) } catch { /* unavailable */ }
  window.dispatchEvent(new Event(CHANGED))
}

export function expiryLabel(expiresAt: number, now: number): string {
  const remaining = expiresAt - now
  if (remaining <= 0) return 'Expired · 0 days left'
  const days = Math.ceil(remaining / DAY)
  return `${days} day${days === 1 ? '' : 's'} left`
}

/** Only non-secret reminder dates are stored here; no key values are read. */
export function KeyExpiry({ provider, account = 'default', label, expiresAt }: {
  provider: string
  account?: string
  label: string
  /** Optional ISO timestamp supplied by the provider API. Null means unknown. */
  expiresAt?: string | null
}) {
  const storageKey = expiryStorageKey(provider, account)
  const read = () => readKeyExpiry(storageKey)
  const [estimate, setEstimate] = useState<Estimate | null>(read)
  const [now, setNow] = useState(Date.now)
  const [error, setError] = useState('')
  useEffect(() => {
    const refresh = () => {
      setEstimate(readKeyExpiry(storageKey))
      setNow(Date.now())
    }
    refresh()
    const timer = window.setInterval(() => setNow(Date.now()), 60_000)
    window.addEventListener('storage', refresh)
    window.addEventListener(CHANGED, refresh)
    return () => {
      window.clearInterval(timer)
      window.removeEventListener('storage', refresh)
      window.removeEventListener(CHANGED, refresh)
    }
  }, [storageKey])

  const reported = expiresAt ? Date.parse(expiresAt) : NaN
  const known = Number.isFinite(reported)
  const end = known ? reported : estimate?.expiresAt
  const change = (days: string) => {
    const value = days ? { days, expiresAt: days === 'never' ? null : Date.now() + Number(days) * DAY } : null
    try {
      if (value) window.localStorage.setItem(storageKey, JSON.stringify(value))
      else window.localStorage.removeItem(storageKey)
      setError('')
      window.dispatchEvent(new Event(CHANGED))
    } catch {
      setError('Could not save the duration on this device.')
    }
  }
  return (
    <div className="small" style={{ marginTop: 8 }}>
      <div className="connect-row">
        <span className={end != null && end <= now ? 'error' : 'muted'} role="status">
          Key expiry: {end != null ? expiryLabel(end, now) : estimate?.days === 'never' ? 'No expiry (user set)' : 'Unknown'}
          {end != null ? known ? ' · provider reported' : ' · estimated' : ''}
        </span>
        {!known ? <label>
          <span className="muted"> Remaining duration </span>
          <select className="select" aria-label={`${label} key remaining duration`} value={estimate?.days ?? ''} onChange={e => change(e.target.value)}>
            <option value="">Unknown</option>
            {[7, 30, 60, 90, 180, 365].map(days => <option key={days} value={days}>{days} days from now</option>)}
            <option value="never">No expiry</option>
          </select>
        </label> : null}
      </div>
      <div className="muted small">GrokPot warns you in the app when 7 days or less remain, including when you reopen it.</div>
      {!known ? <div className="muted small">Saved on this device immediately. The countdown starts now and continues while the app is closed. This tracks your estimate; it does not change the provider’s expiry.</div> : null}
      {error ? <div className="error" role="alert">{error}</div> : null}
    </div>
  )
}
