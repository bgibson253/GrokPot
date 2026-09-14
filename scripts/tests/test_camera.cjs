// Camera lifecycle, permission-denied and non-vision-model paths for the Concierge
// webcam (frontend/src/camera.ts), run against the real module without a DOM.
const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const ts = require('../../frontend/node_modules/typescript')

// Values built inside the vm realm carry that realm's prototypes, so compare by shape.
const same = (actual, expected, message) => assert.equal(JSON.stringify(actual), JSON.stringify(expected), message)

function load(storage = {}) {
  const module = { exports: {} }
  const code = ts.transpileModule(fs.readFileSync(require.resolve('../../frontend/src/camera.ts'), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText
  vm.runInNewContext(code, {
    exports: module.exports, module, Map, Set, Date, Math, Object, Error, Number, String, Promise,
    require(name) {
      if (name === './storage') return {
        KEYS: { camera: 'agentdesk.camera' },
        loadJson: (key, fallback) => (key in storage ? storage[key] : fallback),
        saveJson: (key, value) => { storage[key] = value },
      }
      throw new Error(`unexpected import ${name}`)
    },
  })
  return module.exports
}

/** An event target that remembers its listeners so a test can fire them. */
function target(extra = {}) {
  const listeners = new Map()
  return {
    ...extra,
    addEventListener(type, fn) { listeners.set(type, [...(listeners.get(type) || []), fn]) },
    removeEventListener(type, fn) { listeners.set(type, (listeners.get(type) || []).filter(f => f !== fn)) },
    fire(type) { for (const fn of listeners.get(type) || []) fn() },
    count(type) { return (listeners.get(type) || []).length },
  }
}

function fakeStream(label = 'FaceTime HD Camera') {
  const track = { ...target(), label, stopped: 0, stop() { this.stopped++ } }
  return { track, getTracks: () => [track], getVideoTracks: () => [track] }
}

function harness(overrides = {}) {
  const camera = load(overrides.storage)
  const stream = fakeStream()
  const calls = []
  const document = target({ visibilityState: 'visible' })
  const window = target()
  let clock = 1_000_000
  const timers = []
  let grabbed = { data: 'AAA', sample: new Array(256).fill(0) }
  const deps = {
    getUserMedia: async constraints => { calls.push(constraints); return stream },
    grab: () => grabbed,
    document, window,
    now: () => clock,
    setInterval: (fn, ms) => { timers.push({ fn, ms }); return timers.length },
    clearInterval: handle => { timers[handle - 1] = null },
    settings: () => ({ deviceId: '', sampleSeconds: 2, ...(overrides.settings || {}) }),
    ...(overrides.deps || {}),
  }
  const session = new camera.CameraSession(deps)
  const states = []
  session.subscribe(s => states.push(s.state))
  return {
    camera, session, stream, calls, document, window, states, timers,
    tick: ms => { clock += ms },
    show: (data, fill) => { grabbed = { data, sample: new Array(256).fill(fill) } },
    fireTimers: () => { for (const t of timers) if (t) t.fn() },
  }
}

test('toggle on opens the camera with the chosen device and toggle off releases it', async () => {
  const h = harness({ settings: { deviceId: 'cam-2' } })
  assert.equal(await h.session.start(), true)
  same(h.calls[0], { video: { width: { ideal: 1280 }, height: { ideal: 720 }, deviceId: { exact: 'cam-2' } }, audio: false })
  assert.equal(h.session.current.state, 'on')
  assert.equal(h.session.current.device, 'FaceTime HD Camera')
  assert.equal(h.document.count('visibilitychange'), 1)
  assert.equal(h.timers.filter(Boolean).length, 1)
  h.session.stop()
  assert.equal(h.stream.track.stopped, 1)
  assert.equal(h.session.current.state, 'off')
  assert.equal(h.session.current.stream, null)
  assert.equal(h.document.count('visibilitychange'), 0)
  assert.equal(h.window.count('pagehide'), 0)
  assert.equal(h.timers.filter(Boolean).length, 0)
  same(h.states, ['starting', 'on', 'off'])
  // A second stop is harmless and does not stop the track again.
  h.session.stop()
  assert.equal(h.stream.track.stopped, 1)
})

test('the camera stops by itself when the tab is hidden, the window unloads, or the device ends', async () => {
  for (const [how, reason] of [['hidden', 'hidden'], ['pagehide', 'unloaded'], ['ended', 'ended']]) {
    const h = harness()
    await h.session.start()
    if (how === 'hidden') { h.document.visibilityState = 'hidden'; h.document.fire('visibilitychange') }
    else if (how === 'pagehide') h.window.fire('pagehide')
    else h.stream.track.fire('ended')
    assert.equal(h.session.current.state, 'off', how)
    assert.equal(h.session.current.stoppedBecause, reason, how)
    assert.equal(h.stream.track.stopped, 1, how)
    if (how === 'ended') assert.match(h.session.current.error, /disconnected/)
  }
  // A visibility event while still visible leaves the camera alone.
  const h = harness()
  await h.session.start()
  h.document.fire('visibilitychange')
  assert.equal(h.session.current.state, 'on')
})

test('a permission denial explains the macOS setting and never opens the device', async () => {
  const denied = harness({ deps: { access: async () => 'denied' } })
  assert.equal(await denied.session.start(), false)
  assert.equal(denied.calls.length, 0)
  assert.equal(denied.session.current.state, 'off')
  assert.match(denied.session.current.error, /Camera permission denied/)
  assert.match(denied.session.current.error, /System Settings → Privacy & Security → Camera/)

  const browser = harness({ deps: { getUserMedia: async () => { throw Object.assign(new Error('Permission denied'), { name: 'NotAllowedError' }) } } })
  assert.equal(await browser.session.start(), false)
  assert.match(browser.session.current.error, /Camera permission denied/)
  assert.equal(browser.session.current.stream, null)

  const { describeCameraError } = browser.camera
  assert.match(describeCameraError(Object.assign(new Error(), { name: 'NotFoundError' })), /No camera found/)
  assert.match(describeCameraError(Object.assign(new Error(), { name: 'NotReadableError' })), /busy or unavailable/)
  assert.match(describeCameraError(new Error('boom')), /Could not start the camera: boom/)
})

test('turning off while the permission prompt is still up discards the late stream', async () => {
  let resolve
  const h = harness({ deps: { getUserMedia: () => new Promise(r => { resolve = r }) } })
  const started = h.session.start()
  h.session.stop()
  resolve(h.stream)
  assert.equal(await started, false)
  assert.equal(h.stream.track.stopped, 1)
  assert.equal(h.session.current.state, 'off')
})

test('a remembered device that is unplugged falls back to the default camera', async () => {
  let attempts = 0
  const h = harness({ settings: { deviceId: 'gone' }, deps: { getUserMedia: async constraints => {
    attempts++
    if (constraints.video.deviceId) throw Object.assign(new Error(), { name: 'OverconstrainedError' })
    return fakeStream('Built-in')
  } } })
  assert.equal(await h.session.start(), true)
  assert.equal(attempts, 2)
  assert.equal(h.session.current.device, 'Built-in')
})

test('background sampling keeps the last changed frame and a send attaches it with the live view', async () => {
  const h = harness()
  await h.session.start()
  assert.equal(h.timers[0].ms, 2000)
  h.fireTimers() // first sample: baseline only
  assert.equal(h.session.current.lastChangeAt, null)
  h.fireTimers() // same picture: no change
  assert.equal(h.session.current.lastChangeAt, null)
  h.show('BBB', 200) // the user holds something up
  h.tick(2000)
  h.fireTimers()
  assert.equal(h.session.current.lastChangeAt, 1_002_000)
  // They move it away again before pressing Send.
  h.show('CCC', 0)
  h.tick(3000)
  const frames = h.session.framesForSend()
  same(frames.map(f => f.data), ['BBB', 'CCC'])
  // Once the change is stale it is dropped, and an unchanged live view is sent alone.
  h.tick(30_000)
  same(h.session.framesForSend().map(f => f.data), ['CCC'])
  // Nothing is grabbed while the camera is off.
  h.session.stop()
  same(h.session.framesForSend(), [])
  assert.equal(h.session.capture(), null)
})

test('sampling can be switched off and the picture-difference measure is bounded', async () => {
  const h = harness({ settings: { sampleSeconds: 0 } })
  await h.session.start()
  assert.equal(h.timers.length, 0)
  const { frameDifference, CHANGE_THRESHOLD } = h.camera
  assert.equal(frameDifference([0, 0], [0, 0]), 0)
  assert.equal(frameDifference([0, 0], [255, 255]), 1)
  assert.equal(frameDifference(undefined, [1]), 1)
  assert.ok(frameDifference([10, 10], [12, 12]) < CHANGE_THRESHOLD)
})

test('a text-only Concierge model keeps the frames home and names the requirement', () => {
  const { outgoingFrames, cameraNote, DEFAULT_CAMERA_PROMPT } = load()
  const live = [{ media_type: 'image/jpeg', data: 'L', at: 1, sample: [] }]
  const pinned = { media_type: 'image/jpeg', data: 'P', at: 2, sample: [] }
  const blind = { available: false, reason: "Concierge's model (deepseek:deepseek-chat) cannot view images. In Settings → Models pick a vision-capable model" }
  same(outgoingFrames({ live, snapshot: null, vision: blind }), { images: [], notice: blind.reason })
  same(outgoingFrames({ live, snapshot: null, vision: { available: true, reason: '' } }), { images: [{ media_type: 'image/jpeg', data: 'L' }], notice: null })
  // A pinned snapshot replaces the live view; nothing to send means nothing attached.
  same(outgoingFrames({ live, snapshot: pinned, vision: null }).images, [{ media_type: 'image/jpeg', data: 'P' }])
  same(outgoingFrames({ live: [], snapshot: null, vision: blind }), { images: [], notice: null })
  // At most two frames go out even if more were collected.
  const many = [live[0], { ...live[0], data: 'M' }, { ...live[0], data: 'N' }]
  assert.equal(outgoingFrames({ live: many, snapshot: null, vision: null }).images.length, 2)
  assert.equal(cameraNote(1), '📷 1 camera frame attached')
  assert.equal(cameraNote(2), '📷 2 camera frames attached')
  assert.equal(cameraNote(0), '')
  assert.equal(DEFAULT_CAMERA_PROMPT, 'Look at what I am showing the camera and respond to it.')
})

test('a send with the camera on never drops frames silently', () => {
  const { composeCameraTurn, visionFromStatus, BACKEND_TOO_OLD_NOTICE, DEFAULT_CAMERA_PROMPT } = load()
  const live = [{ media_type: 'image/jpeg', data: 'L', at: 1, sample: [] }]
  const blind = { available: false, agent: 'Concierge', model: 'deepseek:deepseek-chat', reason: 'Concierge\'s model (deepseek:deepseek-chat) cannot view images.' }
  const sees = { available: true, agent: 'Concierge', model: 'mock:mock', reason: '' }
  // Camera on, nothing typed, model can see: the default question goes out with the frame.
  same(composeCameraTurn({ text: '  ', live, snapshot: null, vision: sees }), {
    body: DEFAULT_CAMERA_PROMPT, images: [{ media_type: 'image/jpeg', data: 'L' }], notice: null,
    shownContent: `${DEFAULT_CAMERA_PROMPT}\n\n📷 1 camera frame attached`,
  })
  // Camera on, nothing typed, text-only model: nothing to send, but the requirement is shown.
  const silent = composeCameraTurn({ text: '', live, snapshot: null, vision: blind })
  assert.equal(silent.body, '')
  assert.equal(silent.notice, blind.reason)
  // Typed text with a text-only model still goes out as text, with the notice beside it.
  const typed = composeCameraTurn({ text: 'read this', live, snapshot: null, vision: blind })
  same(typed, { body: 'read this', images: [], notice: blind.reason, shownContent: 'read this' })
  // Plain text with the camera off is untouched.
  same(composeCameraTurn({ text: 'hi', live: [], snapshot: null, vision: null }), { body: 'hi', images: [], notice: null, shownContent: 'hi' })
  // A backend without /api/chat/vision (404 → null) counts as "cannot see" and names the restart.
  const old = visionFromStatus(null)
  assert.equal(old.available, false)
  assert.equal(old.reason, BACKEND_TOO_OLD_NOTICE)
  assert.match(old.reason, /restart GrokPot/)
  same(composeCameraTurn({ text: 'look', live, snapshot: null, vision: old }).images, [])
  same(visionFromStatus(sees), sees)
})

test('camera settings round-trip through storage and reject junk', () => {
  const storage = {}
  const camera = load(storage)
  same(camera.loadCameraSettings(), { deviceId: '', sampleSeconds: 2 })
  camera.saveCameraSettings({ deviceId: 'abc', sampleSeconds: 5 })
  same(storage['agentdesk.camera'], { deviceId: 'abc', sampleSeconds: 5 })
  same(load(storage).loadCameraSettings(), { deviceId: 'abc', sampleSeconds: 5 })
  storage['agentdesk.camera'] = { deviceId: 7, sampleSeconds: 'fast' }
  same(load(storage).loadCameraSettings(), { deviceId: '', sampleSeconds: 2 })
})
