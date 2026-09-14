/**
 * Webcam input for the Concierge composer.
 *
 * `CameraSession` owns one `getUserMedia` stream and nothing else: it starts only
 * from an explicit user action, stops on toggle-off, when the tab is hidden, when the
 * window goes away, or when the device disappears, and never writes a frame anywhere.
 * Every browser dependency is injected so the lifecycle is testable without a DOM.
 *
 * Frames travel as JPEG base64 in the `images` field of `POST /api/chat`; the backend
 * hands them to the model's first turn and stores only a short note.
 */

import { KEYS, loadJson, saveJson } from './storage'

// --- Settings (per machine: device ids are local) --------------------------

export interface CameraSettings {
  /** `MediaDeviceInfo.deviceId`; empty = the system default camera. */
  deviceId: string
  /** Seconds between background samples while the camera is on; 0 turns sampling off. */
  sampleSeconds: number
}

export const DEFAULT_CAMERA_SETTINGS: CameraSettings = { deviceId: '', sampleSeconds: 2 }
export const SAMPLE_CHOICES = [0, 1, 2, 5, 10]

export function loadCameraSettings(): CameraSettings {
  const raw = loadJson<Partial<CameraSettings>>(KEYS.camera, {})
  const seconds = Number(raw.sampleSeconds)
  return {
    deviceId: typeof raw.deviceId === 'string' ? raw.deviceId : '',
    sampleSeconds: SAMPLE_CHOICES.includes(seconds) ? seconds : DEFAULT_CAMERA_SETTINGS.sampleSeconds,
  }
}

export function saveCameraSettings(settings: CameraSettings): void {
  saveJson(KEYS.camera, settings)
}

// --- Frames ------------------------------------------------------------------

export interface CameraFrame {
  media_type: 'image/jpeg'
  /** Base64 JPEG bytes, without the data-URL prefix. */
  data: string
  /** `Date.now()` when the frame was grabbed. */
  at: number
  /** Coarse greyscale thumbnail (0–255 per cell) for change detection. */
  sample: number[]
}

/** Mean absolute difference between two thumbnails, 0 (identical) to 1. */
export function frameDifference(a: number[] | undefined, b: number[] | undefined): number {
  if (!a || !b || !a.length || a.length !== b.length) return 1
  let total = 0
  for (let i = 0; i < a.length; i++) total += Math.abs(a[i] - b[i])
  return total / (a.length * 255)
}

/** Below this the picture is "the same" — camera noise and small hand movements. */
export const CHANGE_THRESHOLD = 0.08
/** A frame that changed longer ago than this is no longer worth attaching. */
export const RECENT_CHANGE_MS = 20_000
/** Frames per turn: the live view plus at most one earlier "what changed" frame. */
export const MAX_FRAMES_PER_TURN = 2

/** Mirrors the backend's `camera_note()` so the optimistic row matches the stored copy. */
export function cameraNote(count: number): string {
  if (count <= 0) return ''
  return `📷 ${count} camera frame${count === 1 ? '' : 's'} attached`
}

/** Mirrors the backend's `DEFAULT_CAMERA_PROMPT` for a send with frames and no text. */
export const DEFAULT_CAMERA_PROMPT = 'Look at what I am showing the camera and respond to it.'

export interface OutgoingImage {
  media_type: 'image/jpeg'
  data: string
}

/** `GET /api/chat/vision`: whether the agent answering this channel can see frames. */
export interface VisionStatus {
  available: boolean
  agent: string
  model: string
  reason: string
}

/** Shown when the backend predates camera input: its chat endpoint would drop `images` silently. */
export const BACKEND_TOO_OLD_NOTICE =
  'Camera frames need a newer GrokPot backend — restart GrokPot, then turn the camera on again. ' +
  'Until then your messages are sent without pictures.'

/**
 * The status to keep after turning the camera on. A missing answer (404 from a backend
 * that predates `/api/chat/vision`) is treated as "cannot see" so frames are never
 * posted to an endpoint that would ignore them.
 */
export function visionFromStatus(status: VisionStatus | null | undefined): VisionStatus {
  if (status) return status
  return { available: false, agent: '', model: '', reason: BACKEND_TOO_OLD_NOTICE }
}

/**
 * What one Send carries. A pinned snapshot wins over the live view; when the model
 * cannot see, nothing is attached and the note explains why the frames stayed home.
 */
export function outgoingFrames(input: {
  live: CameraFrame[]
  snapshot: CameraFrame | null
  vision: { available: boolean; reason: string } | null
}): { images: OutgoingImage[]; notice: string | null } {
  const frames = input.snapshot ? [input.snapshot] : input.live
  if (!frames.length) return { images: [], notice: null }
  if (input.vision && !input.vision.available) return { images: [], notice: input.vision.reason }
  return {
    images: frames.slice(0, MAX_FRAMES_PER_TURN).map((frame) => ({ media_type: frame.media_type, data: frame.data })),
    notice: null,
  }
}

/**
 * One Send from the composer: the text that goes out (a default question when only a
 * picture was given), the frames, the optimistic transcript row, and the notice to show
 * when frames had to stay home. An empty `body` means there is nothing to send — the
 * caller still shows `notice`, so a text-only model never fails silently.
 */
export function composeCameraTurn(input: {
  text: string
  live: CameraFrame[]
  snapshot: CameraFrame | null
  vision: VisionStatus | null
}): { body: string; images: OutgoingImage[]; notice: string | null; shownContent: string } {
  const { images, notice } = outgoingFrames(input)
  const body = input.text.trim() || (images.length ? DEFAULT_CAMERA_PROMPT : '')
  const shownContent = images.length ? `${body}\n\n${cameraNote(images.length)}` : body
  return { body, images, notice, shownContent }
}

// --- Errors ------------------------------------------------------------------

export const CAMERA_DENIED_GUIDANCE =
  'Camera permission denied. On macOS open System Settings → Privacy & Security → Camera, ' +
  'switch on GrokPot (listed as Electron while running from source), then turn the camera on again.'

/** A user-facing sentence for whatever `getUserMedia` or the host threw. */
export function describeCameraError(error: unknown): string {
  const name = error instanceof Error ? error.name : typeof error === 'string' ? error : ''
  const message = error instanceof Error ? error.message : typeof error === 'string' ? error : ''
  switch (name) {
    case 'NotAllowedError':
    case 'PermissionDeniedError':
    case 'SecurityError':
    case 'denied':
    case 'restricted':
      return CAMERA_DENIED_GUIDANCE
    case 'NotFoundError':
    case 'OverconstrainedError':
    case 'DevicesNotFoundError':
      return 'No camera found. Connect a webcam, or pick another device in Settings → General → Camera.'
    case 'NotReadableError':
    case 'TrackStartError':
    case 'AbortError':
      return 'The camera is busy or unavailable — another app may be using it. Close it and try again.'
    default:
      return `Could not start the camera${message ? `: ${message}` : '.'}`
  }
}

// --- Session -----------------------------------------------------------------

export type CameraState = 'off' | 'starting' | 'on'
export type MacAccess = 'granted' | 'denied' | 'restricted' | 'not-determined' | 'unknown'

export interface TrackLike {
  stop: () => void
  label?: string
  addEventListener?: (type: 'ended', listener: () => void) => void
  removeEventListener?: (type: 'ended', listener: () => void) => void
}
export interface StreamLike {
  getTracks: () => TrackLike[]
  getVideoTracks?: () => TrackLike[]
}
interface ListenerTarget {
  addEventListener: (type: string, listener: () => void) => void
  removeEventListener: (type: string, listener: () => void) => void
}

export interface CameraDeps {
  getUserMedia: (constraints: MediaStreamConstraints) => Promise<StreamLike>
  /** Host pre-check (Electron on macOS): asks the OS once and reports the outcome. */
  access?: () => Promise<MacAccess>
  /** Reads the current picture from the preview: base64 JPEG plus a thumbnail. */
  grab: () => { data: string; sample: number[] } | null
  document?: ListenerTarget & { visibilityState?: string }
  window?: ListenerTarget
  now?: () => number
  setInterval?: (fn: () => void, ms: number) => unknown
  clearInterval?: (handle: unknown) => void
  settings?: () => CameraSettings
}

export interface CameraSnapshot {
  state: CameraState
  error: string | null
  /** Why the camera turned itself off (`hidden`, `unloaded`, `ended`), if it did. */
  stoppedBecause: string | null
  device: string
  stream: StreamLike | null
  /** Time of the last sample that differed from the one before it. */
  lastChangeAt: number | null
}

export class CameraSession {
  private snapshot: CameraSnapshot = { state: 'off', error: null, stoppedBecause: null, device: '', stream: null, lastChangeAt: null }
  private listeners = new Set<(snapshot: CameraSnapshot) => void>()
  private timer: unknown = null
  private cleanups: (() => void)[] = []
  private lastSample: number[] | null = null
  private recentChange: CameraFrame | null = null
  private generation = 0

  constructor(private deps: CameraDeps) {}

  get current(): CameraSnapshot {
    return this.snapshot
  }

  subscribe(listener: (snapshot: CameraSnapshot) => void): () => void {
    this.listeners.add(listener)
    return () => { this.listeners.delete(listener) }
  }

  private set(patch: Partial<CameraSnapshot>): void {
    this.snapshot = { ...this.snapshot, ...patch }
    for (const listener of this.listeners) listener(this.snapshot)
  }

  private now(): number {
    return this.deps.now ? this.deps.now() : Date.now()
  }

  /** Turn the camera on. Resolves once the stream is live or with the reason it is not. */
  async start(): Promise<boolean> {
    if (this.snapshot.state !== 'off') return this.snapshot.state === 'on'
    const generation = ++this.generation
    const settings = this.deps.settings ? this.deps.settings() : loadCameraSettings()
    this.set({ state: 'starting', error: null, stoppedBecause: null })
    try {
      if (this.deps.access) {
        const status = await this.deps.access()
        if (status === 'denied' || status === 'restricted') throw Object.assign(new Error(status), { name: status })
      }
      const video: MediaTrackConstraints = { width: { ideal: 1280 }, height: { ideal: 720 } }
      if (settings.deviceId) video.deviceId = { exact: settings.deviceId }
      let stream: StreamLike
      try {
        stream = await this.deps.getUserMedia({ video, audio: false })
      } catch (error) {
        // A remembered device that is no longer plugged in should not strand the user.
        if (!settings.deviceId || !(error instanceof Error) || !['OverconstrainedError', 'NotFoundError'].includes(error.name)) throw error
        stream = await this.deps.getUserMedia({ video: { width: { ideal: 1280 }, height: { ideal: 720 } }, audio: false })
      }
      if (generation !== this.generation) {
        // Turned off again while the permission prompt was up.
        for (const track of stream.getTracks()) track.stop()
        return false
      }
      const tracks = stream.getVideoTracks ? stream.getVideoTracks() : stream.getTracks()
      const device = tracks[0]?.label || ''
      this.watch(stream)
      this.lastSample = null
      this.recentChange = null
      this.set({ state: 'on', stream, device, error: null })
      if (settings.sampleSeconds > 0 && this.deps.setInterval) {
        this.timer = this.deps.setInterval(() => this.sample(), settings.sampleSeconds * 1000)
      }
      return true
    } catch (error) {
      if (generation === this.generation) this.set({ state: 'off', stream: null, error: describeCameraError(error) })
      return false
    }
  }

  private watch(stream: StreamLike): void {
    const listen = (target: ListenerTarget | undefined, type: string, handler: () => void) => {
      if (!target) return
      target.addEventListener(type, handler)
      this.cleanups.push(() => target.removeEventListener(type, handler))
    }
    listen(this.deps.document, 'visibilitychange', () => {
      if (this.deps.document?.visibilityState === 'hidden') this.stop('hidden')
    })
    listen(this.deps.window, 'pagehide', () => this.stop('unloaded'))
    listen(this.deps.window, 'beforeunload', () => this.stop('unloaded'))
    for (const track of stream.getTracks()) {
      if (!track.addEventListener) continue
      const ended = () => this.stop('ended')
      track.addEventListener('ended', ended)
      this.cleanups.push(() => track.removeEventListener?.('ended', ended))
    }
  }

  /** Turn the camera off and release the device. Safe to call at any time. */
  stop(reason: string | null = null): void {
    this.generation++
    if (this.timer != null) {
      this.deps.clearInterval?.(this.timer)
      this.timer = null
    }
    for (const cleanup of this.cleanups.splice(0)) cleanup()
    const stream = this.snapshot.stream
    if (stream) for (const track of stream.getTracks()) { try { track.stop() } catch { /* already gone */ } }
    this.lastSample = null
    this.recentChange = null
    if (this.snapshot.state === 'off' && !stream) return
    this.set({
      state: 'off',
      stream: null,
      device: '',
      stoppedBecause: reason,
      error: reason === 'ended' ? 'The camera was disconnected.' : this.snapshot.error,
      lastChangeAt: null,
    })
  }

  /** One background sample: remember the frame when the picture changed. */
  private sample(): void {
    if (this.snapshot.state !== 'on') return
    const frame = this.capture()
    if (!frame) return
    const changed = this.lastSample === null ? false : frameDifference(this.lastSample, frame.sample) >= CHANGE_THRESHOLD
    this.lastSample = frame.sample
    if (changed) {
      this.recentChange = frame
      this.set({ lastChangeAt: frame.at })
    }
  }

  /** The picture right now, or null while the camera is off or still warming up. */
  capture(): CameraFrame | null {
    if (this.snapshot.state !== 'on') return null
    const grabbed = this.deps.grab()
    if (!grabbed || !grabbed.data) return null
    return { media_type: 'image/jpeg', data: grabbed.data, at: this.now(), sample: grabbed.sample }
  }

  /**
   * Frames for a Send: the live view, plus the most recent changed sample when it is
   * fresh and still different from what the camera sees now.
   */
  framesForSend(): CameraFrame[] {
    const live = this.capture()
    if (!live) return []
    const recent = this.recentChange
    if (recent && this.now() - recent.at <= RECENT_CHANGE_MS && recent.data !== live.data &&
        frameDifference(recent.sample, live.sample) >= CHANGE_THRESHOLD) {
      return [recent, live]
    }
    return [live]
  }
}

// --- Browser wiring -----------------------------------------------------------

export interface CameraDeviceInfo {
  deviceId: string
  label: string
}

/** Cameras the browser knows about; labels are blank until permission was granted once. */
export async function listCameras(): Promise<CameraDeviceInfo[]> {
  const media = typeof navigator !== 'undefined' ? navigator.mediaDevices : undefined
  if (!media?.enumerateDevices) return []
  try {
    const devices = await media.enumerateDevices()
    return devices
      .filter((device) => device.kind === 'videoinput')
      .map((device, index) => ({ deviceId: device.deviceId, label: device.label || `Camera ${index + 1}` }))
  } catch {
    return []
  }
}

export const cameraSupported = (): boolean =>
  typeof navigator !== 'undefined' && !!navigator.mediaDevices?.getUserMedia

/** Thumbnail edge for change detection. */
const SAMPLE_EDGE = 16
/** Longest edge of a frame sent to the model: enough to read text, cheap to upload. */
const FRAME_EDGE = 1024

/** A `grab()` that reads the current picture from a `<video>` through a canvas. */
export function videoGrabber(video: () => HTMLVideoElement | null): CameraDeps['grab'] {
  let canvas: HTMLCanvasElement | null = null
  let thumb: HTMLCanvasElement | null = null
  return () => {
    const el = video()
    if (!el || el.readyState < 2 || !el.videoWidth || !el.videoHeight) return null
    canvas ??= document.createElement('canvas')
    thumb ??= document.createElement('canvas')
    const scale = Math.min(1, FRAME_EDGE / Math.max(el.videoWidth, el.videoHeight))
    canvas.width = Math.round(el.videoWidth * scale)
    canvas.height = Math.round(el.videoHeight * scale)
    const ctx = canvas.getContext('2d')
    const tctx = thumb.getContext('2d', { willReadFrequently: true })
    if (!ctx || !tctx) return null
    ctx.drawImage(el, 0, 0, canvas.width, canvas.height)
    thumb.width = SAMPLE_EDGE
    thumb.height = SAMPLE_EDGE
    tctx.drawImage(el, 0, 0, SAMPLE_EDGE, SAMPLE_EDGE)
    const pixels = tctx.getImageData(0, 0, SAMPLE_EDGE, SAMPLE_EDGE).data
    const sample: number[] = []
    for (let i = 0; i < pixels.length; i += 4) sample.push(Math.round((pixels[i] + pixels[i + 1] + pixels[i + 2]) / 3))
    const url = canvas.toDataURL('image/jpeg', 0.82)
    const comma = url.indexOf(',')
    return comma < 0 ? null : { data: url.slice(comma + 1), sample }
  }
}

interface NativeCameraBridge {
  access: () => Promise<MacAccess>
  openSettings: () => Promise<boolean>
}

export function nativeCamera(): NativeCameraBridge | null {
  if (typeof window === 'undefined') return null
  return (window as unknown as { agentdesk?: { nativeCamera?: NativeCameraBridge | null } }).agentdesk?.nativeCamera ?? null
}

/** A session wired to the real browser, previewing into `video()`. */
export function browserCameraSession(video: () => HTMLVideoElement | null): CameraSession {
  const bridge = nativeCamera()
  return new CameraSession({
    getUserMedia: (constraints) => navigator.mediaDevices.getUserMedia(constraints),
    access: bridge ? () => bridge.access().catch((): MacAccess => 'unknown') : undefined,
    grab: videoGrabber(video),
    document,
    window,
    setInterval: (fn, ms) => window.setInterval(fn, ms),
    clearInterval: (handle) => window.clearInterval(handle as number),
  })
}
