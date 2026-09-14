import { useEffect, useState } from 'react'
import { api, ApiError, errMsg } from '../../api'
import type { Agent } from '../../types'
import { locationOptions, updateAddress } from './wallet-locations'
import './wallet.css'

export interface WalletState {
  exists: boolean; locked: boolean; card_number: string; expiry?: string
  billing: Record<string, string>; agent_ids: number[]; origins: string[]
}
const walletError = (e: unknown) => e instanceof ApiError && e.status === 404 ? 'Wallet setup needs a GrokPot backend restart to finish the update. Once current agent work is complete, restart GrokPot and reopen Wallet to enter your card and address.' : errMsg(e)
const BILLING_FIELDS: [string, string, string?][] = [
  ['email', 'Email', 'email'], ['phone', 'Phone', 'tel'],
  ['company', 'Company', 'organization'], ['address1', 'Billing street address', 'address-line1'],
  ['address2', 'Apartment / suite', 'address-line2'], ['city', 'City', 'address-level2'],
  ['country', 'Country', 'country-name'], ['region', 'State / province', 'address-level1'], ['postal_code', 'Postal code', 'postal-code'],
]
const SHIPPING_FIELDS: [string, string, string?][] = [
  ['shipping_name', 'Shipping recipient'], ['shipping_address1', 'Shipping street address'],
  ['shipping_address2', 'Shipping apartment / suite'], ['shipping_city', 'Shipping city'],
  ['shipping_country', 'Shipping country', 'country-name'], ['shipping_region', 'Shipping state / province', 'address-level1'], ['shipping_postal_code', 'Shipping postal code'],
]

export function WalletTab({ agents, focusAgentId }: { agents: Agent[]; focusAgentId?: number }) {
  const [wallet, setWallet] = useState<WalletState | null>(null)
  const [password, setPassword] = useState('')
  const [number, setNumber] = useState('')
  const [code, setCode] = useState('')
  const [expiry, setExpiry] = useState('')
  const [billing, setBilling] = useState<Record<string, string>>({})
  const [origins, setOrigins] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const load = (w: WalletState) => {
    setWallet(w); setNumber(''); setCode(''); setExpiry(w.expiry ?? ''); setBilling(w.billing); setOrigins(w.origins.join('\n'))
  }
  useEffect(() => { let live = true; void api.wallet().then(w => { if (live) load(w) }).catch(e => { if (live) setError(walletError(e)) }); return () => { live = false } }, [])
  const run = async (action: () => Promise<WalletState>, message = '') => {
    setBusy(true); setError(''); setNotice('')
    try { load(await action()); setNotice(message) } catch (e) { setError(walletError(e)) } finally { setBusy(false); setPassword('') }
  }
  const creating = wallet !== null && !wallet.exists
  const editable = wallet !== null && (creating || !wallet.locked)
  const addressFields = (fields: typeof BILLING_FIELDS) => <div className="wallet-address-grid">
    {fields.map(([key, label, complete]) => {
      const isCountry = key === 'country' || key === 'shipping_country'
      const isRegion = key === 'region' || key === 'shipping_region'
      const country = billing[key.startsWith('shipping_') ? 'shipping_country' : 'country'] ?? ''
      const value = billing[key] ?? ''
      const autoComplete = complete ? `${key.startsWith('shipping_') ? 'shipping' : 'billing'} ${complete}` : 'off'
      return <div className="wallet-address-field" key={key}>
      <label className="lbl" htmlFor={`wallet-${key}`}>{label}</label>
      {isCountry || isRegion ? <select id={`wallet-${key}`} className="select" autoComplete={autoComplete} required={key === 'country'} disabled={isRegion && !country && !value} value={value} onChange={e => setBilling(b => updateAddress(b, key, e.target.value))}>
        <option value="">{isCountry ? 'Select country' : country || value ? 'Select state / province (optional)' : 'Select country first'}</option>
        {locationOptions(isCountry, country, value).map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
      </select> : <input id={`wallet-${key}`} className="input" maxLength={300} autoComplete={autoComplete} required={key === 'address1'} value={value} onChange={e => setBilling(b => ({ ...b, [key]: e.target.value }))} />}
    </div>})}
  </div>
  return <div className="stack">
    <h3>Wallet</h3>
    <p className="muted small">Enter your card and billing address below. Your wallet is encrypted with a password and unlocks for one app session. Keep the password safe; it cannot be recovered.</p>
    <p><a href="https://privacy.com/" target="_blank" rel="noreferrer">Sign up for Privacy</a> — virtual cards and spending limits.{' '}
      <a href="https://link.com/" target="_blank" rel="noreferrer">Set up Stripe Link</a> — save payment methods for supported checkouts.</p>
    {error && <p className="error" role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {!wallet && <>
      {!error && <p role="status">Loading wallet…</p>}
      <button type="button" className="btn" disabled={busy} onClick={() => void run(api.wallet)}>Reload wallet</button>
    </>}
    {wallet?.exists && wallet.locked && <form className="stack" onSubmit={e => { e.preventDefault(); void run(() => api.unlockWallet(password)) }}>
      <p className="muted small">Unlock your wallet to edit the card and address fields below.</p>
      <label className="lbl" htmlFor="wallet-password">Wallet password</label>
      <input id="wallet-password" className="input" type="password" autoComplete="current-password" maxLength={1024} required disabled={busy} value={password} onChange={e => setPassword(e.target.value)} />
      <button className="btn btn-primary" disabled={busy}>Unlock wallet</button>
    </form>}
    {wallet && !wallet.locked && <button type="button" className="btn" disabled={busy} onClick={() => void run(api.lockWallet)}>Lock wallet</button>}
    <form className="stack" onSubmit={e => {
      e.preventDefault()
      if (!editable || busy) return
      void run(async () => {
        if (creating) {
          // Keep the entered card/address if creation succeeds but saving fails.
          setWallet(await api.unlockWallet(password))
        }
        const saved = await api.saveWallet({ ...(number ? { card_number: number } : {}), expiry, billing, origins: origins.split('\n').map(s => s.trim()).filter(Boolean) })
        load(saved)
        if (code) {
          try { await api.walletSecurityCode(code) }
          catch { throw new Error('Card and address saved, but the CVV could not be prepared. Enter it again and retry.') }
        }
        return saved
      }, code ? 'Card and address saved. CVV ready for one checkout; expires in 10 minutes.' : 'Card and address saved. Card number masked.')
    }}>
      <fieldset className="stack" disabled={!editable || busy} style={{ border: 0, padding: 0, margin: 0, minWidth: 0 }}>
        {creating && <>
          <label className="lbl" htmlFor="wallet-new-password">Create wallet password (12+ characters)</label>
          <input id="wallet-new-password" className="input" type="password" autoComplete="new-password" minLength={12} maxLength={1024} required value={password} onChange={e => setPassword(e.target.value)} />
        </>}
        <h3>Card details</h3>
          <label className="lbl" htmlFor="wallet-card-name">Cardholder name</label>
          <input id="wallet-card-name" className="input" autoComplete="cc-name" required maxLength={300} value={billing.name ?? ''} onChange={e => setBilling(b => ({ ...b, name: e.target.value }))} />
          <label className="lbl" htmlFor="wallet-card">Card number</label>
          {wallet?.card_number && <p className="muted small" id="wallet-card-hint">A card is saved. Leave this blank to keep it, or enter a new number to replace it.</p>}
          <input id="wallet-card" className="input" type="password" inputMode="numeric" autoComplete="off" aria-describedby={wallet?.card_number ? 'wallet-card-hint' : undefined} required={!wallet?.card_number} maxLength={30} value={number} onChange={e => setNumber(e.target.value)} />
          <label className="lbl" htmlFor="wallet-expiry">Expiry (MM/YYYY)</label>
          <input id="wallet-expiry" className="input" placeholder="MM/YYYY" required pattern="(0[1-9]|1[0-2])/[0-9]{4}" value={expiry} onChange={e => setExpiry(e.target.value)} />
          <label className="lbl" htmlFor="wallet-cvv">Security code (CVV)</label>
          <input id="wallet-cvv" className="input" type="password" inputMode="numeric" autoComplete="off" pattern="[0-9]{3,4}" maxLength={4} aria-describedby="wallet-cvv-hint" value={code} onChange={e => setCode(e.target.value)} />
          <p id="wallet-cvv-hint" className="muted small">Optional when saving your card. Enter the 3 or 4 digit code for your next checkout. It stays in memory for up to 10 minutes and is cleared after use or when you lock the wallet; it is never saved to disk.</p>
          {wallet && !wallet.locked && <button type="button" className="btn" disabled={busy || !/^[0-9]{3,4}$/.test(code)} onClick={() => {
            setBusy(true); setError(''); setNotice('')
            void api.walletSecurityCode(code).then(() => setNotice('CVV ready for one checkout; expires in 10 minutes.')).catch(e => setError(walletError(e))).finally(() => { setCode(''); setBusy(false) })
          }}>Use CVV for next checkout</button>}
          {wallet?.exists && wallet.locked && <p className="muted small">Unlock your wallet above to enter a CVV.</p>}
          <h3>Billing address</h3>
          {addressFields(BILLING_FIELDS)}
          <details>
            <summary>Shipping address (optional)</summary>
            {addressFields(SHIPPING_FIELDS)}
          </details>
          <label className="lbl" htmlFor="wallet-origins">Allowed checkout sites (one HTTPS origin per line)</label>
          <textarea id="wallet-origins" className="input" placeholder="https://shop.example.com" rows={3} value={origins} onChange={e => setOrigins(e.target.value)} />
          <button className="btn btn-primary">{creating ? 'Create wallet and save card' : 'Save card and address'}</button>
      </fieldset>
    </form>
    {wallet && !wallet.locked && <>
        <h3>Attached agents</h3>
        <p className="muted small">Attached agents can fill this card at allowed sites while the wallet is unlocked. Set card spending limits with your card provider.</p>
        {[...agents].sort((a, b) => Number(b.id === focusAgentId) - Number(a.id === focusAgentId)).map(a => <label key={a.id} className="lbl" style={{ display: 'flex', gap: 8 }}>
          <input type="checkbox" disabled={busy || !wallet.card_number} checked={wallet.agent_ids.includes(a.id)} onChange={e => {
            const attached = e.target.checked
            setBusy(true); setError('')
            void api.attachWallet(a.id, attached).then(w => { setWallet(w); setNotice(`${a.name}: wallet ${attached ? 'attached' : 'detached'}.`) }).catch(e => setError(walletError(e))).finally(() => setBusy(false))
          }} />{a.name}{a.id === focusAgentId ? ' — selected agent' : ''}
        </label>)}
      </>}
  </div>
}
