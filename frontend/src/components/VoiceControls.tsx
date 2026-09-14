import { useCallback, useEffect, useRef, useState } from 'react'

// --- Minimal Web Speech API typings (not in lib.dom) -----------------------

interface SpeechRecognitionAlternativeLike {
  transcript: string
}
interface SpeechRecognitionResultLike {
  isFinal: boolean
  0: SpeechRecognitionAlternativeLike
  length: number
}
interface SpeechRecognitionEventLike {
  resultIndex: number
  results: { length: number; [i: number]: SpeechRecognitionResultLike }
}
interface SpeechRecognitionLike {
  lang: string
  continuous: boolean
  interimResults: boolean
  maxAlternatives: number
  start: () => void
  stop: () => void
  abort: () => void
  onresult: ((e: SpeechRecognitionEventLike) => void) | null
  onerror: ((e: { error?: string }) => void) | null
  onend: (() => void) | null
  onstatus?: (status: 'ready' | 'processing') => void
  onactivity?: (event: { rms?: number; device?: string; channels?: number[] }) => void
}
type SpeechRecognitionCtor = new () => SpeechRecognitionLike

interface NativeSpeechBridge {
  engine?: string
  streaming?: boolean
  start: (id: string, lang: string, continuous: boolean) => Promise<boolean>
  stop: (id: string, abort: boolean) => Promise<boolean>
  subscribe: (callback: (event: { id: string; type: string; text?: string; error?: string; rms?: number; device?: string; channels?: number[] }) => void) => () => void
}
function nativeSpeech(): NativeSpeechBridge | null {
  return (window as unknown as { agentdesk?: { nativeSpeech?: NativeSpeechBridge } }).agentdesk?.nativeSpeech ?? null
}
class NativeRecognition implements SpeechRecognitionLike {
  lang = 'en-US'
  continuous = false
  interimResults = false
  maxAlternatives = 1
  onresult: SpeechRecognitionLike['onresult'] = null
  onerror: SpeechRecognitionLike['onerror'] = null
  onend: SpeechRecognitionLike['onend'] = null
  onstatus: SpeechRecognitionLike['onstatus']
  onactivity: SpeechRecognitionLike['onactivity']
  private id = crypto.randomUUID()
  private unsubscribe: (() => void) | null = null
  private ended = false
  start() {
    const bridge = nativeSpeech()
    if (!bridge) throw new Error('Native speech unavailable')
    this.unsubscribe = bridge.subscribe(event => {
      if (event.id !== this.id || this.ended) return
      if ((event.type === 'result' || event.type === 'partial') && event.text != null) this.onresult?.({ resultIndex: 0, results: {
        length: 1, 0: { isFinal: event.type === 'result', length: 1, 0: { transcript: event.text } },
      } })
      if (event.type === 'level' || event.type === 'ready') this.onactivity?.(event)
      if (event.type === 'ready' || event.type === 'processing') this.onstatus?.(event.type)
      if (event.type === 'error') this.onerror?.({ error: event.error })
      if (event.type === 'end') this.finish()
    })
    void bridge.start(this.id, this.lang, this.continuous).catch(error => {
      if (this.ended) return
      this.onerror?.({ error: String(error instanceof Error ? error.message : error) })
      this.finish()
    })
  }
  private finish() {
    if (this.ended) return
    this.ended = true
    this.unsubscribe?.()
    this.unsubscribe = null
    this.onend?.()
  }
  stop() { void nativeSpeech()?.stop(this.id, false).catch(() => this.finish()) }
  abort() {
    void nativeSpeech()?.stop(this.id, true).catch(() => {})
    this.finish()
  }
}
function getRecognitionCtor(): SpeechRecognitionCtor | null {
  if (nativeSpeech()) return NativeRecognition
  // Electron advertises Chromium speech even when its service cannot work.
  if ((window as unknown as { agentdesk?: { isElectron?: boolean } }).agentdesk?.isElectron) return null
  const w = window as unknown as {
    SpeechRecognition?: SpeechRecognitionCtor
    webkitSpeechRecognition?: SpeechRecognitionCtor
  }
  return w.SpeechRecognition ?? w.webkitSpeechRecognition ?? null
}

export const speechSupported = (): boolean => getRecognitionCtor() !== null
interface NativeVoiceBridge { speak: (text: string) => Promise<boolean>; stop: () => Promise<boolean> }
function nativeVoice(): NativeVoiceBridge | null {
  return (window as unknown as { agentdesk?: { nativeVoice?: NativeVoiceBridge } }).agentdesk?.nativeVoice ?? null
}
export const ttsSupported = (): boolean =>
  typeof window !== 'undefined' && (!!nativeVoice() || 'speechSynthesis' in window)

let speechGeneration = 0
let queuedSpeech: string[] = []
let reading = false
let utterance: SpeechSynthesisUtterance | null = null
const speechErrors = new Set<(message: string) => void>()

export function stopSpeaking(): void {
  speechGeneration++
  queuedSpeech = []
  reading = false
  utterance = null
  try { window.speechSynthesis?.cancel() } catch { /* unavailable */ }
  void nativeVoice()?.stop().catch(() => {})
}

function readNext(): void {
  if (reading || !queuedSpeech.length) return
  const text = queuedSpeech.shift()!
  const generation = speechGeneration
  reading = true
  const done = () => {
    if (generation !== speechGeneration) return
    reading = false
    utterance = null
    readNext()
  }
  const bridge = nativeVoice()
  const failed = () => {
    if (generation === speechGeneration) for (const listener of speechErrors) listener('Could not play the spoken reply. The full answer is in chat.')
    done()
  }
  if (bridge) { void bridge.speak(text).then(done, failed); return }
  try {
    utterance = new SpeechSynthesisUtterance(text)
    utterance.rate = 1.02
    utterance.onend = done
    utterance.onerror = failed
    window.speechSynthesis.speak(utterance)
  } catch { failed() }
}

export function speak(text: string): void {
  if (!ttsSupported() || !text.trim()) return
  queuedSpeech.push(text)
  readNext()
}

/**
 * Attribute for a text field where holding Space may start push-to-talk while
 * the field is empty (a space typed into an empty composer is never wanted).
 */
export const PUSH_TO_TALK_ATTR = 'data-push-to-talk'

/** True when a held Space bar in `target` should talk rather than type. */
function spaceMayTalk(target: EventTarget | null): boolean {
  const el = target instanceof HTMLElement ? target : null
  if (!el) return true
  if (el.isContentEditable) return false
  if (el instanceof HTMLTextAreaElement || el instanceof HTMLInputElement) {
    return el.hasAttribute(PUSH_TO_TALK_ATTR) && !el.value.trim()
  }
  // Buttons, links and other controls activate on Space — leave them alone.
  return !el.closest('button, a, select, [role="button"], [role="menuitem"], [role="option"], [role="tab"], [role="dialog"]')
}

type Mode = 'toggle' | 'hold'

export function VoiceControls({
  onTranscript,
  onPreview,
  speakReplies,
  onToggleSpeak,
  disabled,
}: {
  /** A finished utterance is ready to send. */
  onTranscript: (text: string) => void
  onPreview?: (text: string) => void
  speakReplies: boolean
  onToggleSpeak: (v: boolean) => void
  disabled?: boolean
}) {
  const [listening, setListening] = useState<Mode | null>(null)
  const [processing, setProcessing] = useState(false)
  const [ready, setReady] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [level, setLevel] = useState(0)
  const [device, setDevice] = useState('')
  const recRef = useRef<SpeechRecognitionLike | null>(null)
  /** Set while the microphone toggle is on; the session restarts itself until cleared. */
  const keepAlive = useRef(false)
  const restartTimer = useRef<number | null>(null)
  const supported = speechSupported()
  const needsRestart = nativeSpeech()?.engine === 'whisper' && !nativeSpeech()?.streaming

  const transcriptRef = useRef(onTranscript)
  transcriptRef.current = onTranscript
  const previewRef = useRef(onPreview)
  previewRef.current = onPreview
  const disabledRef = useRef(disabled)
  disabledRef.current = disabled
  const listeningRef = useRef(listening)
  listeningRef.current = listening

  useEffect(() => {
    speechErrors.add(setErr)
    return () => { speechErrors.delete(setErr) }
  }, [])

  const detach = (rec: SpeechRecognitionLike) => {
    rec.onresult = null
    rec.onerror = null
    rec.onend = null
  }
  const clearRestart = () => {
    if (restartTimer.current != null) {
      window.clearTimeout(restartTimer.current)
      restartTimer.current = null
    }
  }

  // Detach the callbacks *before* aborting: `abort()` fires `onend`, which would
  // otherwise setState on an unmounted component and keep the instance (and the
  // microphone) referenced through the closure.
  useEffect(
    () => () => {
      keepAlive.current = false
      clearRestart()
      const rec = recRef.current
      recRef.current = null
      if (!rec) return
      detach(rec)
      try {
        rec.abort()
      } catch {
        /* ignore */
      }
    },
    [],
  )

  const begin = useCallback((mode: Mode) => {
    const Ctor = getRecognitionCtor()
    if (!Ctor) return
    clearRestart()
    setErr(null)
    setProcessing(false)
    setReady(!nativeSpeech())
    setLevel(0)
    setDevice('')
    previewRef.current?.('')
    stopSpeaking()
    // Never hold two instances: a previous one that never reached `onend` would
    // otherwise keep listening in the background.
    const previous = recRef.current
    if (previous) {
      detach(previous)
      recRef.current = null
      try {
        previous.abort()
      } catch {
        /* ignore */
      }
    }
    let rec: SpeechRecognitionLike
    try {
      rec = new Ctor()
    } catch {
      setErr('Could not start the microphone.')
      keepAlive.current = false
      setListening(null)
      return
    }
    rec.lang = navigator.language || 'en-US'
    // The toggle keeps the microphone open; each finished sentence is sent on
    // its own. Push-to-talk records one request per press.
    rec.continuous = mode === 'toggle'
    rec.interimResults = false
    rec.maxAlternatives = 1
    rec.onstatus = status => {
      setReady(true)
      setProcessing(status === 'processing')
    }
    rec.onactivity = event => {
      if (event.rms != null) setLevel(Math.max(0, (20 * Math.log10(Math.max(event.rms, 0.0001)) + 80) / 80))
      if (event.device) setDevice(`${event.device}${event.channels?.length ? ` · input ${event.channels.join(', ')}` : ''}`)
    }
    const segments = new Map<number, string>()
    let failed = false
    let ended = false
    rec.onresult = (e) => {
      if (ended || failed) return
      for (let i = e.resultIndex; i < e.results.length; i++) {
        const r = e.results[i]
        const text = r[0]?.transcript?.trim() ?? ''
        if (!r.isFinal) {
          previewRef.current?.(text)
          continue
        }
        if (!text) continue
        if (mode === 'toggle') {
          // Browsers may replay finalized result indices. Each index is one
          // utterance; a repeated callback must not submit the command twice.
          if (segments.has(i)) continue
          segments.set(i, text)
          // Microphone stays on: send each completed sentence straight away.
          previewRef.current?.('')
          transcriptRef.current(text)
        } else {
          segments.set(i, text)
        }
      }
    }
    rec.onerror = (e) => {
      const code = e?.error ?? 'error'
      // A quiet stretch is normal while the microphone is left on.
      if (mode === 'toggle' && (code === 'no-speech' || code === 'aborted')) return
      failed = true
      const fatal = code === 'not-allowed' || code === 'service-not-allowed' || code === 'network' || code === 'audio-capture'
      setErr(code === 'not-allowed' ? 'Microphone permission denied.' : nativeSpeech() ? code : `Speech error: ${code}`)
      if (fatal) keepAlive.current = false
    }
    rec.onend = () => {
      if (ended) return
      ended = true
      if (recRef.current === rec) recRef.current = null
      setProcessing(false)
      previewRef.current?.('')
      if (mode === 'hold') {
        const text = [...segments.entries()].sort(([a], [b]) => a - b).map(([, value]) => value).join(' ')
        if (!failed && text) transcriptRef.current(text)
      }
      // Chromium closes continuous sessions every so often; while the toggle is
      // still on, pick the microphone straight back up.
      if (mode === 'toggle' && keepAlive.current && !disabledRef.current) {
        restartTimer.current = window.setTimeout(() => {
          restartTimer.current = null
          if (keepAlive.current) begin('toggle')
        }, 250)
        return
      }
      keepAlive.current = false
      setListening(null)
    }
    try {
      rec.start()
      recRef.current = rec
      setListening(mode)
    } catch {
      detach(rec)
      setErr('Could not start the microphone.')
      keepAlive.current = false
      setListening(null)
    }
  }, [])

  const start = useCallback((mode: Mode) => {
    keepAlive.current = mode === 'toggle'
    begin(mode)
  }, [begin])

  const stop = useCallback(() => {
    keepAlive.current = false
    clearRestart()
    const rec = recRef.current
    if (!rec) {
      setListening(null)
      return
    }
    try {
      rec.stop()
      setProcessing(true)
    } catch {
      /* ignore */
    }
  }, [])

  const cancel = useCallback(() => {
    keepAlive.current = false
    clearRestart()
    const rec = recRef.current
    recRef.current = null
    setListening(null)
    setProcessing(false)
    previewRef.current?.('')
    if (!rec) return
    detach(rec)
    try {
      rec.abort()
    } catch {
      /* ignore */
    }
  }, [])

  // Hold the Space bar to talk: press starts a recording, release sends it.
  useEffect(() => {
    if (!supported || needsRestart) return
    let held = false
    const down = (e: KeyboardEvent) => {
      if (e.code !== 'Space' || e.metaKey || e.ctrlKey || e.altKey) return
      if (!spaceMayTalk(e.target)) return
      if (held) {
        e.preventDefault()
        return
      }
      if (e.repeat || disabledRef.current || listeningRef.current) return
      e.preventDefault()
      held = true
      start('hold')
    }
    const release = () => {
      if (!held) return
      held = false
      if (listeningRef.current === 'hold') stop()
    }
    const up = (e: KeyboardEvent) => {
      if (e.code !== 'Space') return
      if (held) e.preventDefault()
      release()
    }
    window.addEventListener('keydown', down, true)
    window.addEventListener('keyup', up, true)
    window.addEventListener('blur', release)
    return () => {
      window.removeEventListener('keydown', down, true)
      window.removeEventListener('keyup', up, true)
      window.removeEventListener('blur', release)
    }
  }, [supported, needsRestart, start, stop])

  const micTitle = !supported
    ? 'Speech recognition is not supported in this browser'
    : listening === 'toggle'
      ? 'Microphone is on — click to turn it off'
      : listening === 'hold'
        ? 'Recording while Space is held'
        : 'Turn the microphone on — it stays on until you turn it off. Or hold Space to talk.'

  return (
    <div className="voice">
      <button
        className={`btn btn-mic${listening ? ' btn-mic-on' : ''}`}
        onClick={() => (listening ? stop() : start('toggle'))}
        disabled={disabled || !supported || needsRestart || listening === 'hold'}
        title={micTitle}
        aria-label={listening ? 'Turn the microphone off' : 'Turn the microphone on'}
        aria-pressed={!!listening}
      >
        {listening === 'toggle' ? '🎤 on' : listening === 'hold' ? '● rec' : '🎤'}
      </button>

      <label className="toggle" title={ttsSupported() ? 'Microphone requests receive spoken replies. Enable this for typed messages too.' : 'speechSynthesis unavailable'}>
        <input
          type="checkbox"
          checked={speakReplies && ttsSupported()}
          disabled={!ttsSupported()}
          onChange={(e) => onToggleSpeak(e.target.checked)}
        />
        Speak typed replies
      </label>
      {!supported ? <span className="muted small">voice input unavailable</span> : null}
      {supported && !needsRestart && !listening ? <span className="muted small">Hold Space to talk</span> : null}
      {needsRestart ? <span className="error small">Restart GrokPot to activate live Whisper and spoken replies.</span> : null}
      {nativeSpeech()?.engine === 'whisper' ? <span className="muted small" title="English speech recognition runs locally.">{nativeSpeech()?.streaming ? 'Live Whisper · English' : 'Local Whisper · English'}</span> : null}
      {listening ? (
        <span className="muted small" role="status">
          {processing
            ? 'Finishing transcript…'
            : !ready
              ? 'Starting microphone…'
              : listening === 'toggle'
                ? 'Microphone on. Pause after each request to send it.'
                : 'Listening… release Space to send.'}
        </span>
      ) : null}
      {listening && ready ? <span className="muted small"><meter aria-label="Microphone input level" min={0} max={1} value={level} /> {device}</span> : null}
      {listening ? <button className="btn btn-xs" onClick={cancel}>Cancel recording</button> : null}
      {err ? <span className="error small">{err}</span> : null}
    </div>
  )
}
