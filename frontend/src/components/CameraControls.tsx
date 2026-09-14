import { useCallback, useEffect, useRef, useState } from 'react'
import { api, errMsg, optional } from '../api'
import {
  CameraSession,
  browserCameraSession,
  cameraSupported,
  nativeCamera,
  visionFromStatus,
  type CameraFrame,
  type CameraSnapshot,
  type VisionStatus,
} from '../camera'

export type { VisionStatus }

/**
 * The Camera toggle beside the microphone: an explicit switch, a live preview with an
 * on-air marker while it runs, and a Snapshot button that pins one frame to the next
 * Send. The session itself lives in `camera.ts`; the panel that owns the composer
 * reads frames from it through `sessionRef` when a message goes out.
 */
export function CameraControls({
  sessionRef,
  snapshot,
  onSnapshot,
  vision,
  onVision,
  onActive,
  disabled,
}: {
  sessionRef: React.MutableRefObject<CameraSession | null>
  /** A pinned frame waiting for the next Send (owned by the composer). */
  snapshot: CameraFrame | null
  onSnapshot: (frame: CameraFrame | null) => void
  vision: VisionStatus | null
  onVision: (status: VisionStatus | null) => void
  /** Fires with `true` while the camera is running (the composer enables Send on it). */
  onActive?: (active: boolean) => void
  disabled?: boolean
}) {
  const videoRef = useRef<HTMLVideoElement | null>(null)
  const [state, setState] = useState<CameraSnapshot | null>(null)
  const [busy, setBusy] = useState(false)
  const supported = cameraSupported()
  const activeRef = useRef(onActive)
  activeRef.current = onActive

  // One session per mounted composer; unmount (agent switch, window close) releases it.
  useEffect(() => {
    if (!supported) return
    const session = browserCameraSession(() => videoRef.current)
    sessionRef.current = session
    const publish = (snapshot: CameraSnapshot) => {
      setState(snapshot)
      activeRef.current?.(snapshot.state === 'on')
    }
    publish(session.current)
    const unsubscribe = session.subscribe(publish)
    return () => {
      unsubscribe()
      session.stop('unloaded')
      activeRef.current?.(false)
      if (sessionRef.current === session) sessionRef.current = null
    }
  }, [sessionRef, supported])

  // Attach the live stream to the preview element whenever it changes.
  useEffect(() => {
    const el = videoRef.current
    if (!el) return
    const stream = state?.stream ?? null
    if ((el.srcObject ?? null) !== stream) {
      el.srcObject = stream as MediaStream | null
      if (stream) void el.play().catch(() => { /* autoplay policy; the frame still renders */ })
    }
  }, [state?.stream])

  const on = state?.state === 'on'
  const starting = state?.state === 'starting'

  const turnOn = useCallback(async () => {
    const session = sessionRef.current
    if (!session) return
    setBusy(true)
    onVision(null)
    try {
      const ok = await session.start()
      if (!ok) return
      // Ask once per activation so a text-only model (or a backend that predates
      // camera input) is explained before the first Send instead of dropping frames.
      try {
        onVision(visionFromStatus(await optional(api.chatVision('chat'))))
      } catch (error) {
        onVision({ available: true, agent: '', model: '', reason: `Could not check the Concierge model: ${errMsg(error)}` })
      }
    } finally {
      setBusy(false)
    }
  }, [onVision, sessionRef])

  const turnOff = useCallback(() => {
    sessionRef.current?.stop()
    onSnapshot(null)
    onVision(null)
  }, [onSnapshot, onVision, sessionRef])

  const takeSnapshot = () => {
    const frame = sessionRef.current?.capture() ?? null
    onSnapshot(frame)
  }

  const bridge = nativeCamera()
  const denied = !!state?.error && /permission denied/i.test(state.error)

  const title = !supported
    ? 'Camera input is not available in this browser'
    : on
      ? 'Camera is on — click to turn it off'
      : 'Turn the camera on to show the Concierge what you see. It stays on until you turn it off.'

  return (
    <div className="camera">
      <button
        className={`btn btn-cam${on ? ' btn-cam-on' : ''}`}
        onClick={() => (on ? turnOff() : void turnOn())}
        disabled={disabled || !supported || busy || starting}
        title={title}
        aria-label={on ? 'Turn the camera off' : 'Turn the camera on'}
        aria-pressed={on}
      >
        {on ? '📷 on' : starting ? '📷 …' : '📷'}
      </button>
      {on ? (
        <>
          <span className="cam-onair" role="status" aria-live="polite" title={state?.device || 'Camera on'}>
            <span className="cam-dot" aria-hidden="true" /> Camera on{state?.device ? ` · ${state.device}` : ''}
          </span>
          <button className="btn btn-xs" onClick={takeSnapshot} disabled={disabled} title="Pin the current picture to your next message">
            Snapshot
          </button>
          {snapshot ? (
            <span className="muted small">
              frame pinned{' '}
              <button className="btn btn-xs" onClick={() => onSnapshot(null)} title="Drop the pinned frame and send the live view instead">
                clear
              </button>
            </span>
          ) : (
            <span className="muted small">Send attaches the live view{state?.lastChangeAt ? ' (+ what changed)' : ''}.</span>
          )}
        </>
      ) : null}
      {state?.stoppedBecause === 'hidden' ? <span className="muted small">Camera turned off while GrokPot was hidden.</span> : null}
      {state?.error ? (
        <span className="error small">
          {state.error}
          {denied && bridge ? (
            <>
              {' '}
              <button className="btn btn-xs" onClick={() => void bridge.openSettings().catch(() => {})}>
                Open Camera settings
              </button>
            </>
          ) : null}
        </span>
      ) : null}
      {on && vision && !vision.available ? <span className="error small">{vision.reason}</span> : null}
      {on && vision && vision.available && vision.reason ? <span className="muted small">{vision.reason}</span> : null}
      {/* The preview is always in the tree so the session can grab from it; it only shows while on. */}
      <video
        ref={videoRef}
        className={`cam-preview${on ? '' : ' cam-hidden'}`}
        muted
        playsInline
        autoPlay
        aria-label="Camera preview"
      />
      {on && snapshot ? (
        <img className="cam-preview cam-pinned" src={`data:image/jpeg;base64,${snapshot.data}`} alt="Pinned camera frame" title="Pinned frame — sent with your next message" />
      ) : null}
    </div>
  )
}
