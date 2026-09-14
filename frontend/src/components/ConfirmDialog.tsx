import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'

/**
 * SPEC-v3 §27 (v3.5) — the in-app "Are you sure?" dialog.
 *
 * `window.confirm` blocks the whole renderer, cannot be styled and cannot carry
 * the extra "…and delete the files" switch, so destructive actions go through
 * this modal instead. `useConfirm()` turns it into one await:
 *
 * ```ts
 * const { ok, checked } = await confirm({ title: 'Delete “Scout”?', … })
 * ```
 */

export interface ConfirmCheckbox {
  label: string
  /** Off unless the caller says otherwise — a destructive extra never defaults on. */
  default?: boolean
  hint?: string | null
}

export interface ConfirmInput {
  label?: string | null
  placeholder?: string | null
  /** Pre-filled value — a rename starts from the current name. */
  default?: string | null
  /** A textarea instead of a one-line input. */
  multiline?: boolean
  /** Blocks the confirm button while the field is blank. */
  required?: boolean
}

export interface ConfirmSelectOption {
  value: string
  label: string
  disabled?: boolean
}

export interface ConfirmSelect {
  label?: string | null
  options: ConfirmSelectOption[]
  /** Pre-selected value; the first enabled option otherwise. */
  default?: string | null
}

export interface ConfirmRequest {
  title: string
  body?: ReactNode
  confirmLabel?: string
  cancelLabel?: string
  /** Paint the confirm button red. Defaults to true — most callers are deletes. */
  danger?: boolean
  checkbox?: ConfirmCheckbox
  input?: ConfirmInput
  /** A drop-down (e.g. "which project?") shown above the text field. */
  select?: ConfirmSelect
}

export interface ConfirmResult {
  ok: boolean
  /** The checkbox state when the caller asked for one; false otherwise. */
  checked: boolean
  /** The trimmed field value when the caller asked for one; '' otherwise. */
  text: string
  /** The chosen option value when the caller asked for a select; '' otherwise. */
  choice: string
}

const CANCELLED: ConfirmResult = { ok: false, checked: false, text: '', choice: '' }

const firstChoice = (select: ConfirmSelect | undefined): string => {
  if (!select) return ''
  const wanted = select.default ?? null
  if (wanted !== null && select.options.some((o) => o.value === wanted && o.disabled !== true)) return wanted
  return select.options.find((o) => o.disabled !== true)?.value ?? ''
}

const FOCUSABLE =
  'button:not(:disabled), [href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])'

export function useConfirm(): {
  dialog: ReactNode
  confirm: (request: ConfirmRequest) => Promise<ConfirmResult>
} {
  const [request, setRequest] = useState<ConfirmRequest | null>(null)
  const resolver = useRef<((r: ConfirmResult) => void) | null>(null)
  // Counts asks so a request replaced in place remounts the dialog: field, checkbox
  // and select state are seeded once, and must not leak from the previous question.
  const seq = useRef(0)

  const settle = useCallback((result: ConfirmResult) => {
    const resolve = resolver.current
    resolver.current = null
    setRequest(null)
    resolve?.(result)
  }, [])

  const confirm = useCallback((next: ConfirmRequest) => {
    // Only one question at a time: a second ask cancels the one on screen so no
    // caller is left awaiting a promise that can never settle.
    resolver.current?.(CANCELLED)
    resolver.current = null
    seq.current += 1
    setRequest(next)
    return new Promise<ConfirmResult>((resolve) => {
      resolver.current = resolve
    })
  }, [])

  // A caller that unmounts mid-question must not leave the promise hanging.
  useEffect(
    () => () => {
      resolver.current?.(CANCELLED)
      resolver.current = null
    },
    [],
  )

  const dialog = request ? (
    <ConfirmDialog
      key={seq.current}
      request={request}
      onCancel={() => settle(CANCELLED)}
      onConfirm={(checked, text, choice) => settle({ ok: true, checked, text, choice })}
    />
  ) : null

  return { dialog, confirm }
}

export function ConfirmDialog({
  request,
  onCancel,
  onConfirm,
}: {
  request: ConfirmRequest
  onCancel: () => void
  onConfirm: (checked: boolean, text: string, choice: string) => void
}) {
  const { title, body, checkbox, input, select } = request
  const danger = request.danger !== false
  const [checked, setChecked] = useState(checkbox?.default === true)
  const [text, setText] = useState(input?.default ?? '')
  const [choice, setChoice] = useState(() => firstChoice(select))
  const dialogRef = useRef<HTMLDivElement | null>(null)
  const fieldRef = useRef<HTMLInputElement | HTMLTextAreaElement | null>(null)

  // A select with nothing pickable blocks the same way an empty required field does.
  const blocked = (input?.required === true && text.trim() === '') || (select !== undefined && choice === '')
  const accept = useCallback(() => {
    if (blocked) return
    onConfirm(checked, text.trim(), choice)
  }, [blocked, checked, choice, onConfirm, text])

  // The field when there is one (people are here to type), the safe button
  // otherwise — never the danger button, so a stray Space cannot delete.
  useEffect(() => {
    const field = fieldRef.current
    if (field) {
      field.focus()
      field.select()
    } else {
      dialogRef.current?.focus()
    }
  }, [])

  return (
    <div
      className="modal-backdrop cm-backdrop"
      onClick={(e) => {
        if (e.target === e.currentTarget) onCancel()
      }}
    >
      <div
        ref={dialogRef}
        className="modal cm-modal"
        role="dialog"
        aria-modal="true"
        aria-label={title}
        tabIndex={-1}
        onKeyDown={(e) => {
          if (e.key === 'Escape') {
            e.preventDefault()
            e.stopPropagation()
            onCancel()
            return
          }
          if (e.key === 'Enter') {
            // A focused button owns its own Enter — otherwise tabbing to Cancel
            // and pressing Enter would confirm the very thing you backed out of.
            if (e.target instanceof HTMLButtonElement) return
            // In a textarea Enter is a newline, so Cmd/Ctrl+Enter confirms there.
            const inTextarea = e.target instanceof HTMLTextAreaElement
            if (inTextarea && !(e.metaKey || e.ctrlKey)) return
            e.preventDefault()
            accept()
            return
          }
          if (e.key === 'Tab') {
            // Focus stays inside: a modal question with the focus on the page
            // behind it is how people confirm the wrong thing.
            const nodes = Array.from(
              dialogRef.current?.querySelectorAll<HTMLElement>(FOCUSABLE) ?? [],
            ).filter((el) => el.offsetParent !== null || el === document.activeElement)
            if (nodes.length === 0) {
              e.preventDefault()
              return
            }
            const first = nodes[0]
            const last = nodes[nodes.length - 1]
            const activeEl = document.activeElement
            if (e.shiftKey && (activeEl === first || activeEl === dialogRef.current)) {
              e.preventDefault()
              last.focus()
            } else if (!e.shiftKey && activeEl === last) {
              e.preventDefault()
              first.focus()
            }
          }
        }}
      >
        <div className="modal-head">
          <h2>{title}</h2>
        </div>

        <div className="modal-body cm-body">
          {typeof body === 'string' ? <div className="wrap">{body}</div> : body}

          {select ? (
            <div className="field-block">
              {select.label ? (
                <label className="lbl" htmlFor="cm-select">
                  {select.label}
                </label>
              ) : null}
              <div className="field-ctl">
                <select
                  id="cm-select"
                  className="input"
                  value={choice}
                  onChange={(e) => setChoice(e.target.value)}
                >
                  {select.options.length === 0 ? <option value="">No options</option> : null}
                  {select.options.map((o) => (
                    <option key={o.value} value={o.value} disabled={o.disabled === true}>
                      {o.label}
                    </option>
                  ))}
                </select>
              </div>
            </div>
          ) : null}

          {input ? (
            <div className="field-block">
              {input.label ? (
                <label className="lbl" htmlFor="cm-input">
                  {input.label}
                </label>
              ) : null}
              <div className="field-ctl">
                {input.multiline === true ? (
                  <textarea
                    id="cm-input"
                    ref={(el) => {
                      fieldRef.current = el
                    }}
                    className="input cm-textarea"
                    rows={4}
                    placeholder={input.placeholder ?? undefined}
                    value={text}
                    onChange={(e) => setText(e.target.value)}
                  />
                ) : (
                  <input
                    id="cm-input"
                    ref={(el) => {
                      fieldRef.current = el
                    }}
                    className="input"
                    placeholder={input.placeholder ?? undefined}
                    value={text}
                    onChange={(e) => setText(e.target.value)}
                  />
                )}
              </div>
              {input.multiline === true ? (
                <div className="muted small">⌘/Ctrl + Enter to submit.</div>
              ) : null}
            </div>
          ) : null}

          {checkbox ? (
            <label className="cm-check">
              <input
                type="checkbox"
                checked={checked}
                onChange={(e) => setChecked(e.target.checked)}
              />
              <span className="cm-check-text">
                <span className="wrap">{checkbox.label}</span>
                {checkbox.hint ? <span className="muted small wrap">{checkbox.hint}</span> : null}
              </span>
            </label>
          ) : null}
        </div>

        <div className="modal-foot">
          <span className="spacer" />
          <button className="btn btn-xs" onClick={onCancel}>
            {request.cancelLabel ?? 'Cancel'}
          </button>
          <button
            className={`btn btn-xs ${danger ? 'btn-danger' : 'btn-primary'}`}
            disabled={blocked}
            onClick={accept}
          >
            {request.confirmLabel ?? (danger ? 'Delete' : 'OK')}
          </button>
        </div>
      </div>
    </div>
  )
}
