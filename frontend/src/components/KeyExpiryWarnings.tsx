import { useEffect, useState } from 'react'
import { normalizeProviders } from './ModelPicker'
import { KEY_EXPIRY_CHANGED, keyExpiryWarning } from './settings/KeyExpiry'
import type { ModelsResponse } from '../types'

/** Always mounted: reminders must work even when Settings is closed. */
export function KeyExpiryWarnings({ models, onManage }: {
  models: ModelsResponse | null
  onManage: (provider: string) => void
}) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const refresh = () => setNow(Date.now())
    const timer = window.setInterval(refresh, 60_000)
    window.addEventListener(KEY_EXPIRY_CHANGED, refresh)
    window.addEventListener('storage', refresh)
    window.addEventListener('focus', refresh)
    document.addEventListener('visibilitychange', refresh)
    return () => {
      window.clearInterval(timer)
      window.removeEventListener(KEY_EXPIRY_CHANGED, refresh)
      window.removeEventListener('storage', refresh)
      window.removeEventListener('focus', refresh)
      document.removeEventListener('visibilitychange', refresh)
    }
  }, [])
  const warnings = normalizeProviders(models).flatMap(provider => {
    const accounts = provider.accounts.length ? provider.accounts : [
      { id: 'default', label: 'Default', is_default: true, configured: provider.configured, key_expires_at: null },
    ]
    return accounts.filter(a => a.configured).flatMap(account => {
      const id = account.is_default ? 'default' : account.id
      const warning = keyExpiryWarning(provider.id, id, account.key_expires_at, now)
      return warning ? [{ ...warning, provider: provider.id, id, name: account.is_default ? provider.name : `${provider.name} · ${account.label}` }] : []
    })
  }).sort((a, b) => a.end - b.end)
  if (!warnings.length) return null
  return <section className="banner banner-warn" role="status" aria-label="API key expiration warnings" style={{ flexDirection: 'column', alignItems: 'stretch' }}>
    <strong>API keys need attention</strong>
    {warnings.map(warning => <div className="connect-row" key={`${warning.provider}:${warning.id}`}>
      <span>{warning.name}: {warning.label}{warning.estimated ? ' · estimated' : ''}. {warning.end <= now ? 'Replace this key.' : 'Renew or replace before it expires.'}</span>
      <button className="btn btn-xs" onClick={() => onManage(warning.provider)}>Manage key</button>
    </div>)}
  </section>
}
