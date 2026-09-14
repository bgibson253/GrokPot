import { useState, type ReactNode } from 'react'
import { asText, fieldKind, labelForKey } from '../../format'

export const MASK = '***'

export function Field({
  label,
  children,
  hint,
  htmlFor,
}: {
  label: string
  children: ReactNode
  hint?: ReactNode
  htmlFor?: string
}) {
  return (
    <div className="field-block">
      <label className="lbl" htmlFor={htmlFor}>
        {label}
      </label>
      <div className="field-ctl">{children}</div>
      {hint ? <div className="muted small">{hint}</div> : null}
    </div>
  )
}

/**
 * A secret input. A stored secret reads back as "***"; it stays untouched until
 * the user presses Replace, which is also what flags the key as "typed" so the
 * save payload includes it (SPEC-v2 A2).
 */
export function SecretInput({
  value,
  placeholder,
  onChange,
  id,
}: {
  value: string
  placeholder?: string
  onChange: (v: string) => void
  id?: string
}) {
  const stored = value === MASK
  const [replacing, setReplacing] = useState(false)

  if (stored && !replacing) {
    return (
      <div className="row-2">
        <input className="input mono" value="•••••••• stored" readOnly aria-label="stored secret" />
        <button
          className="btn btn-xs"
          onClick={() => {
            setReplacing(true)
            onChange('')
          }}
        >
          Replace
        </button>
      </div>
    )
  }

  return (
    <input
      id={id}
      className="input mono"
      type="password"
      autoComplete="off"
      value={value}
      placeholder={placeholder}
      onChange={(e) => onChange(e.target.value)}
    />
  )
}

export function ListInput({
  value,
  placeholder,
  onChange,
  id,
}: {
  value: string[]
  placeholder?: string
  onChange: (v: string[]) => void
  id?: string
}) {
  return (
    <input
      id={id}
      className="input mono"
      value={value.join(', ')}
      placeholder={placeholder}
      onChange={(e) =>
        onChange(
          e.target.value
            .split(',')
            .map((x) => x.trim())
            .filter(Boolean),
        )
      }
    />
  )
}

export function asList(v: unknown): string[] {
  if (Array.isArray(v)) return v.map((x) => String(x))
  if (typeof v === 'string' && v.trim())
    return v
      .split(',')
      .map((x) => x.trim())
      .filter(Boolean)
  return []
}

export function asRecord(v: unknown): Record<string, string> {
  if (v && typeof v === 'object' && !Array.isArray(v)) {
    const out: Record<string, string> = {}
    for (const [k, val] of Object.entries(v as Record<string, unknown>)) out[k] = asText(val)
    return out
  }
  return {}
}

/** Renders one settings key by inferring its widget from the key name. */
export function AutoField({
  keyName,
  value,
  onChange,
  hint,
}: {
  keyName: string
  value: unknown
  onChange: (v: unknown) => void
  hint?: ReactNode
}) {
  const kind = fieldKind(keyName)
  const label = labelForKey(keyName)
  const id = `set-${keyName}`
  if (kind === 'secret') {
    return (
      <Field label={label} hint={hint} htmlFor={id}>
        <SecretInput
          id={id}
          value={typeof value === 'string' ? value : ''}
          onChange={(v) => onChange(v)}
        />
      </Field>
    )
  }
  if (kind === 'list') {
    return (
      <Field label={label} hint={hint ?? 'Comma-separated.'} htmlFor={id}>
        <ListInput id={id} value={asList(value)} onChange={(v) => onChange(v)} />
      </Field>
    )
  }
  if (kind === 'number') {
    return (
      <Field label={label} hint={hint} htmlFor={id}>
        <input
          id={id}
          className="input mono"
          type="number"
          value={value == null || value === '' ? '' : Number(value)}
          onChange={(e) => onChange(e.target.value === '' ? '' : Number(e.target.value))}
        />
      </Field>
    )
  }
  return (
    <Field label={label} hint={hint} htmlFor={id}>
      <input
        id={id}
        className="input mono"
        value={asText(value)}
        onChange={(e) => onChange(e.target.value)}
      />
    </Field>
  )
}

export function StatusPill({
  kind,
  children,
  title,
}: {
  kind: 'ok' | 'warn' | 'err' | 'off'
  children: ReactNode
  title?: string
}) {
  return (
    <span className={`pill pill-${kind}`} title={title}>
      {children}
    </span>
  )
}
