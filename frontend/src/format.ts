import type { UsageTotals } from './types'

export function tokensIn(u?: UsageTotals | null): number {
  return Number(u?.input ?? u?.input_tokens ?? 0) || 0
}

export function tokensOut(u?: UsageTotals | null): number {
  return Number(u?.output ?? u?.output_tokens ?? 0) || 0
}

export function fmtTokens(n: number): string {
  if (!Number.isFinite(n) || n <= 0) return '0'
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`
  if (n >= 1000) return `${(n / 1000).toFixed(n >= 10_000 ? 0 : 1)}k`
  return String(Math.round(n))
}

/** Cost is nullable throughout the API (unknown pricing → null). */
export function fmtCost(v?: number | null): string {
  if (typeof v !== 'number' || !Number.isFinite(v)) return '—'
  if (v === 0) return '$0.00'
  if (v < 0.01) return `$${v.toFixed(4)}`
  return `$${v.toFixed(2)}`
}

export function usageLine(u?: UsageTotals | null): string | null {
  if (!u) return null
  const i = tokensIn(u)
  const o = tokensOut(u)
  const cost = typeof u.cost_usd === 'number' ? fmtCost(u.cost_usd) : null
  if (!i && !o && !cost) return null
  const parts = [`${fmtTokens(i)} in`, `${fmtTokens(o)} out`]
  if (cost) parts.push(cost)
  return parts.join(' · ')
}

export function ago(iso?: string | null): string {
  if (!iso) return ''
  const t = Date.parse(iso)
  if (!Number.isFinite(t)) return ''
  const s = Math.max(0, Math.round((Date.now() - t) / 1000))
  if (s < 60) return `${s}s ago`
  if (s < 3600) return `${Math.round(s / 60)}m ago`
  if (s < 86400) return `${Math.round(s / 3600)}h ago`
  return `${Math.round(s / 86400)}d ago`
}

/**
 * Local wall-clock time for an API timestamp, or '' when it is missing or not a
 * date — `new Date(junk).toLocaleTimeString()` renders the string "Invalid Date".
 */
export function clockTime(iso?: string | null, opts?: Intl.DateTimeFormatOptions): string {
  if (!iso) return ''
  const t = Date.parse(iso)
  if (!Number.isFinite(t)) return ''
  return new Date(t).toLocaleTimeString([], opts)
}

/** Same, with the date included. */
export function stamp(iso?: string | null): string {
  if (!iso) return ''
  const t = Date.parse(iso)
  if (!Number.isFinite(t)) return ''
  return new Date(t).toLocaleString()
}

/** `String(value)` that never yields "[object Object]" in an input field. */
export function asText(value: unknown): string {
  if (value == null) return ''
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  try {
    return JSON.stringify(value) ?? ''
  } catch {
    return ''
  }
}

/** Pretty-print approval arguments whether the backend sends dict or JSON text. */
export function prettyArgs(
  args?: Record<string, unknown> | null,
  json?: string | null,
): string {
  const src = args ?? (json ? safeParse(json) : null)
  if (src == null) return json ?? ''
  try {
    return JSON.stringify(src, null, 2)
  } catch {
    // Circular arguments: fall back to the raw text rather than "[object Object]".
    return json ?? asText(src)
  }
}

function safeParse(text: string): unknown {
  try {
    return JSON.parse(text)
  } catch {
    return text
  }
}

/** Human label for a settings key used by channel setup forms. */
export function labelForKey(key: string): string {
  return key
    .replace(/_/g, ' ')
    .replace(/\bids\b/i, 'IDs')
    .replace(/\bimap\b/i, 'IMAP')
    .replace(/\bsmtp\b/i, 'SMTP')
    .replace(/\burl\b/i, 'URL')
    .replace(/\bsid\b/i, 'SID')
    .replace(/^\w/, (c) => c.toUpperCase())
}

export type FieldKind = 'secret' | 'list' | 'number' | 'text'

export function fieldKind(key: string): FieldKind {
  if (/(_token|_key|_password|_secret)$/.test(key)) return 'secret'
  if (/(_ids|_numbers|_senders|_handles|_channels|_keywords)$/.test(key)) return 'list'
  if (/(_port|_seconds|_minutes)$/.test(key)) return 'number'
  return 'text'
}
