'use strict'
const test = require('node:test')
const assert = require('node:assert/strict')
const vm = require('node:vm')
const fs = require('node:fs')
const path = require('node:path')
const { EventEmitter } = require('node:events')
const { PassThrough } = require('node:stream')
function waveFixture() {
  const wav = Buffer.alloc(32044); wav.write('RIFF'); wav.writeUInt32LE(wav.length - 8, 4); wav.write('WAVEfmt ', 8)
  wav.writeUInt32LE(16, 16); wav.writeUInt16LE(1, 20); wav.writeUInt16LE(1, 22); wav.writeUInt32LE(16000, 24)
  wav.writeUInt32LE(32000, 28); wav.writeUInt16LE(2, 32); wav.writeUInt16LE(16, 34); wav.write('data', 36)
  wav.writeUInt32LE(wav.length - 44, 40); wav.writeInt16LE(1000, 44); return wav
}
function transcript(text, end = 500) {
  return JSON.stringify({ transcription: [{ text, tokens: [{ id: 100, text, p: 0.95, offsets: { to: end } }] }] })
}
function fixture() {
  const handlers = new Map(), children = [], timers = new Set()
  const app = new EventEmitter()
  const sender = new EventEmitter()
  sender.isDestroyed = () => false
  const messages = []
  sender.send = (_channel, data) => messages.push(data)
  const module = { exports: {} }
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../../electron/speech.js'), 'utf8'), {
    module, Buffer, process: { platform: 'darwin' },
    setTimeout: callback => { timers.add(callback); return callback },
    clearTimeout: timer => timers.delete(timer),
    require: name => name === 'node:fs' ? { existsSync: () => true } : name === 'node:child_process' ? { spawn: () => {
      const child = new EventEmitter()
      child.stdin = new PassThrough(); child.stdout = new PassThrough()
      child.kill = () => { child.killed = true; child.emit('close', null) }
      children.push(child); return child
    } } : require(name),
  })
  module.exports.installSpeech({ ipcMain: { handle: (name, handler) => handlers.set(name, handler) }, app, root: '/app', trusted: event => event.trusted })
  const event = { sender, trusted: true }
  return { start: (id = 'one', e = event) => handlers.get('agentdesk:speech-start')(e, id, 'en-US', false),
    stop: (abort, e = event) => handlers.get('agentdesk:speech-stop')(e, 'one', abort), children, messages, sender, timers, app, handlers, event }
}
test('untrusted callers cannot open the microphone', () => {
  const f = fixture(); assert.throws(() => f.start('one', { trusted: false })); assert.equal(f.children.length, 0)
})
test('only one session can own microphone; stop sends finalization', () => {
  const f = fixture(); f.start(); assert.throws(() => f.start('two'))
  let command = ''; f.children[0].stdin.on('data', data => command += data)
  assert.equal(f.stop(false), true); assert.equal(command, 'stop\n')
  f.children[0].stdout.write(JSON.stringify({ type: 'audio', data: waveFixture().toString('base64') }) + '\n')
  f.children[0].emit('close', 0)
  f.children[1].stdout.write(transcript('hello')); f.children[1].emit('close', 0)
  assert.equal(f.messages[0].type, 'processing'); assert.equal(f.messages.find(event => event.type === 'result').text, 'hello'); assert.equal(f.messages.at(-1).type, 'end'); assert.equal(f.timers.size, 0)
  f.start('two'); f.app.emit('before-quit')
})
test('abort releases microphone and listeners; late exits do not end the new session', () => {
  const f = fixture(); f.start(); f.stop(true)
  assert.equal(f.children[0].killed, true); assert.equal(f.sender.listenerCount('did-start-navigation'), 0)
  f.start('two'); f.children[0].emit('close', 1); assert.throws(() => f.start('three'))
  f.app.emit('before-quit'); assert.equal(f.children[1].killed, true)
})
test('reload stops capture and startup failure reports a useful error', () => {
  const f = fixture(); f.start(); f.sender.emit('did-start-navigation', {}, '', false, true)
  assert.equal(f.children[0].killed, true)
  f.start('two'); f.children[1].emit('error', new Error('ENOENT'))
  assert.match(f.messages.find(message => message.type === 'error').error, /Rebuild and restart/)
  assert.equal(f.timers.size, 0)
})
test('another renderer cannot stop an active recording', () => {
  const f = fixture(); f.start(); assert.equal(f.stop(true, { trusted: true, sender: {} }), false)
  assert.equal(f.children[0].killed, undefined); f.app.emit('before-quit')
})
test('capture audio is piped locally, and abort during inference drops later text', () => {
  const f = fixture(); f.start()
  const wav = waveFixture()
  f.children[0].stdout.write(JSON.stringify({ type: 'audio', data: wav.toString('base64') }) + '\n')
  assert.deepEqual(f.children[1].stdin.read(), wav)
  assert.equal(f.messages.some(message => message.type === 'audio'), false)
  f.stop(true)
  f.children[1].stdout.write('do not send this'); f.children[1].emit('close', 0)
  assert.equal(f.children[1].killed, true)
  assert.equal(f.messages.filter(message => message.type === 'result').length, 0)
  assert.equal(f.messages.filter(message => message.type === 'end').length, 1)
})
test('malformed audio, decoder failures and watchdog terminate cleanly', () => {
  const malformed = fixture(); malformed.start()
  malformed.children[0].stdout.write('{"type":"audio","data":"bad"}\n')
  assert.match(malformed.messages[0].error, /Invalid microphone audio/)
  assert.equal(malformed.children.length, 1)
  const failed = fixture(); failed.start()
  failed.children[0].stdout.write(JSON.stringify({ type: 'audio', data: waveFixture().toString('base64') }) + '\n')
  failed.children[1].stdout.write('partial command'); failed.children[1].emit('close', 1)
  assert.equal(failed.messages.some(message => message.type === 'result'), false)
  assert.equal(failed.children.length, 3, 'failed GPU inference retries once on CPU')
  failed.children[2].emit('close', 1)
  assert.equal(failed.timers.size, 0)
  const timed = fixture(); timed.start(); [...timed.timers][0]()
  assert.equal(timed.children[0].killed, true)
  assert.match(timed.messages[0].error, /timed out/)
})
function adapterFixture() {
  const ts = require('../../frontend/node_modules/typescript')
  const source = fs.readFileSync(path.join(__dirname, '../../frontend/src/components/VoiceControls.tsx'), 'utf8').replace('class NativeRecognition', 'export class NativeRecognition')
  const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } }).outputText
  const listeners = new Set(), stops = []
  const bridge = { start: async () => true, stop: async (id, abort) => { stops.push({ id, abort }); return true },
    subscribe: callback => { listeners.add(callback); return () => listeners.delete(callback) } }
  const exports = {}
  vm.runInNewContext(code, { exports, require: () => ({}), crypto: { randomUUID: () => 'test-id' }, window: { agentdesk: { nativeSpeech: bridge } } })
  const rec = new exports.NativeRecognition()
  const results = [], errors = []; let ends = 0
  rec.onresult = event => results.push(event.results[0][0].transcript)
  rec.onerror = event => errors.push(event.error)
  rec.onend = () => ends++
  return { rec, results, errors, listeners, stops, bridge, ends: () => ends,
    emit: data => [...listeners].forEach(callback => callback({ id: 'test-id', ...data })) }
}
test('native adapter forwards only matching final text and cleans up at end', () => {
  const f = adapterFixture(); f.rec.start()
  f.emit({ id: 'other', type: 'result', text: 'wrong' }); f.emit({ type: 'result', text: 'hello' })
  f.emit({ type: 'end' }); f.emit({ type: 'result', text: 'late' })
  assert.deepEqual(f.results, ['hello']); assert.equal(f.ends(), 1); assert.equal(f.listeners.size, 0)
})
test('native adapter cancellation drops late results', () => {
  const f = adapterFixture(); f.rec.start(); f.rec.abort(); f.emit({ type: 'result', text: 'late' })
  assert.equal(f.results.length, 0); assert.equal(f.stops[0].abort, true); assert.equal(f.listeners.size, 0)
})
test('native adapter startup rejection leaves no live listener', async () => {
  const f = adapterFixture(); f.bridge.start = async () => { throw new Error('unavailable') }
  f.rec.start(); await new Promise(resolve => setImmediate(resolve))
  assert.equal(f.errors.length, 1); assert.equal(f.ends(), 1); assert.equal(f.listeners.size, 0)
})

test('native adapter preserves actionable macOS failure and ends once', () => {
  const f = adapterFixture(); f.rec.start()
  const message = 'Dictation is disabled on this Mac. Open System Settings → Keyboard → Dictation and turn it on, then try the microphone or hands-free again.'
  f.emit({ type: 'error', error: message }); f.emit({ type: 'end' }); f.emit({ type: 'end' })
  assert.deepEqual(f.errors, [message]); assert.equal(f.ends(), 1); assert.equal(f.listeners.size, 0)
  assert.equal(f.results.length, 0)
})

function chatVoiceFixture(draft = '', options = {}) {
  const ts = require('../../frontend/node_modules/typescript')
  const source = fs.readFileSync(path.join(__dirname, '../../frontend/src/components/ChatPanel.tsx'), 'utf8')
  const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } }).outputText
  const state = [], refs = [], effects = [], sent = [], messages = [], spoken = []
  let stateIndex = 0, refIndex = 0, effectIndex = 0, pendingEffects = []
  const VoiceControls = Symbol('VoiceControls')
  const exports = {}
  const jsx = (type, props) => ({ type, props })
  vm.runInNewContext(code, { exports, Map, Set, Date, window: {}, require: name => {
    if (name === 'react/jsx-runtime') return { jsx, jsxs: jsx }
    if (name === 'react') return {
      useEffect: (fn, deps) => {
        const index = effectIndex++
        if (!effects[index] || deps.some((value, i) => !Object.is(value, effects[index][i]))) pendingEffects.push(fn)
        effects[index] = deps
      }, useMemo: fn => fn(), useRef: value => refs[refIndex++] ?? (refs[refIndex - 1] = { current: value }),
      useState: initial => {
        const index = stateIndex++
        if (!(index in state)) state[index] = index === 0 ? draft : typeof initial === 'function' ? initial() : initial
        return [state[index], value => { state[index] = typeof value === 'function' ? value(state[index]) : value }]
      },
    }
    if (name === '../dailyUX') return { useDailyUX: () => ({ messagesLoading: options.loading ?? false }) }
    if (name === '../rollback') return { useRollback: () => ({}) }
    if (name === '../format') return { clockTime: () => '' }
    if (name === '../storage') return { KEYS: {}, loadJson: (_key, fallback) => options.speakReplies ?? fallback, saveJson() {} }
    if (name === '../api') return { api: { chat: async (...args) => { sent.push(args); if (options.fail) throw new Error('Offline'); return options.response ? await options.response : options.reply ? { reply: options.reply, message_id: 123 } : {} } } }
    if (name === './VoiceControls') return { VoiceControls, speak: text => spoken.push(text) }
    if (name === '../drafts') return { loadDraft: () => '', saveDraft() {} }
    if (name === './CameraControls') return { CameraControls: () => null }
    if (name === '../camera') return { composeCameraTurn: ({ text }) => ({ body: text.trim(), images: [], notice: null, shownContent: text.trim() }) }
    return {}
  } })
  let tree
  const render = (incoming = options.messages ?? []) => {
    stateIndex = 0; refIndex = 0; effectIndex = 0; pendingEffects = []
    tree = exports.ChatPanel({ messages: incoming, addMessage: message => messages.push(message), wsStatus: 'open', handsFree: options.handsFree ?? false })
    pendingEffects.forEach(fn => fn())
  }
  render()
  const find = node => {
    if (!node || typeof node !== 'object') return null
    if (node.type === VoiceControls) return node.props
    const children = node.props?.children
    return (Array.isArray(children) ? children : [children]).map(find).find(Boolean)
  }
  const textarea = node => {
    if (!node || typeof node !== 'object') return null
    if (node.type === 'textarea') return node.props
    const children = node.props?.children
    return (Array.isArray(children) ? children : [children]).map(textarea).find(Boolean)
  }
  return { voice: find(tree), input: textarea(tree), state, sent, messages, spoken, render }
}
test('completed microphone request sends once together with the current draft', () => {
  const f = chatVoiceFixture('Existing draft ')
  f.voice.onTranscript('spoken words', 'dictation')
  assert.equal(f.state[0], '')
  assert.deepEqual(f.sent, [['Existing draft spoken words', 'voice']])
  assert.equal(f.messages.length, 1)
})
test('microphone and hands-free both send voice requests', () => {
  const f = chatVoiceFixture()
  f.voice.onTranscript('spoken words', 'dictation')
  assert.deepEqual(f.sent, [['spoken words', 'voice']])
  const hf = chatVoiceFixture()
  hf.voice.onTranscript('wake word command', 'hands-free')
  assert.deepEqual(hf.sent, [['wake word command', 'voice']])
})

function microphoneFixture(native = false) {
  const ts = require('../../frontend/node_modules/typescript')
  const source = fs.readFileSync(path.join(__dirname, '../../frontend/src/components/VoiceControls.tsx'), 'utf8')
  const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } }).outputText
  const exports = {}, sent = [], cleanups = []
  const state = [], refs = [], listeners = new Set()
  let stateIndex = 0, refIndex = 0, mounted = false
  let rec
  class Recognition {
    constructor() { rec = this }
    start() {}
    stop() { this.onend?.() }
    abort() { this.onend?.() }
  }
  const jsx = (type, props) => ({ type, props })
  const bridge = { start: async () => true, stop: async () => true,
    subscribe: fn => { listeners.add(fn); return () => listeners.delete(fn) } }
  // VoiceControls holds Space for push-to-talk, so the window it runs against has to be a
  // real event target; `keys` lets a test drive those handlers.
  const keys = new Map()
  const key = (type, capture) => `${type}|${!!capture}`
  const windowStub = {
    SpeechRecognition: Recognition,
    addEventListener: (type, fn, capture) => { (keys.get(key(type, capture)) ?? keys.set(key(type, capture), new Set()).get(key(type, capture))).add(fn) },
    removeEventListener: (type, fn, capture) => { keys.get(key(type, capture))?.delete(fn) },
    setTimeout: (fn, ms) => setTimeout(fn, ms),
    clearTimeout: handle => clearTimeout(handle),
    ...(native ? { agentdesk: { nativeSpeech: bridge } } : {}),
  }
  vm.runInNewContext(code, { exports, crypto: { randomUUID: () => 'microphone-test' }, navigator: { language: 'en-US' }, window: windowStub, require: name => {
    if (name === 'react/jsx-runtime') return { jsx, jsxs: jsx }
    if (name === 'react') return {
      useCallback: fn => fn, useRef: value => refs[refIndex++] ?? (refs[refIndex - 1] = { current: value }),
      useState: initial => {
        const index = stateIndex++
        if (!(index in state)) state[index] = typeof initial === 'function' ? initial() : initial
        return [state[index], value => { state[index] = value }]
      },
      useEffect: fn => { if (!mounted) { const cleanup = fn(); if (cleanup) cleanups.push(cleanup) } },
    }
    if (name === '../storage') return { loadJson: (_key, fallback) => fallback, saveJson: () => {} }
    return {}
  } })
  const render = () => {
    stateIndex = 0; refIndex = 0
    const tree = exports.VoiceControls({ onTranscript: (...args) => sent.push(args), speakReplies: false, onToggleSpeak: () => {} })
    mounted = true
    return tree
  }
  const tree = render()
  tree.props.children[0].props.onClick()
  return { rec, sent, render, emit: data => [...listeners].forEach(fn => fn({ id: 'microphone-test', ...data })), cleanup: () => cleanups.forEach(fn => fn()),
    /** Fire a window event the push-to-talk effect listens for. */
    fire: (type, event = {}, capture = false) => [...(keys.get(key(type, capture)) ?? [])].forEach(fn => fn({ preventDefault() {}, ...event })),
    result: (text, index = 0, final = true) => rec.onresult?.({ resultIndex: index, results: { length: index + 1, [index]: { isFinal: final, 0: { transcript: text } } } }) }
}
test('native microphone submits each completed utterance once and keeps listening', () => {
  const f = microphoneFixture(true)
  const status = () => f.render().props.children.find(node => node?.props?.role === 'status')?.props.children
  assert.equal(status(), 'Starting microphone…')
  f.emit({ type: 'ready' })
  // Clicking the button is dictation mode; "Listening… release Space" is the hold mode.
  assert.match(status(), /^Microphone on\./)
  f.emit({ type: 'processing' })
  assert.equal(status(), 'Finishing transcript…')
  f.emit({ type: 'result', text: 'My complete request' })
  assert.deepEqual(f.sent, [['My complete request']])
  f.emit({ type: 'result', text: 'My complete request' })
  f.emit({ type: 'end' }); f.emit({ type: 'end' })
  assert.deepEqual(f.sent, [['My complete request']])
  f.cleanup()
})
test('continuous microphone submits distinct final segments and ignores repeated callbacks', () => {
  const f = microphoneFixture()
  f.result('interim', 0, false)
  f.result('first phrase')
  f.result('first phrase')
  f.result('second phrase', 1)
  assert.deepEqual(f.sent, [['first phrase'], ['second phrase']])
  f.rec.onend(); f.rec.onend(); f.result('late')
  assert.deepEqual(f.sent, [['first phrase'], ['second phrase']])
  f.cleanup()
})
test('silence, recognition failure and unmount do not send a request', () => {
  const silent = microphoneFixture(); silent.rec.onend()
  assert.equal(silent.sent.length, 0)
  const failed = microphoneFixture(); failed.result('partial', 0, false); failed.rec.onerror({ error: 'network' }); failed.result('late final'); failed.rec.onend()
  assert.equal(failed.sent.length, 0)
  const unmounted = microphoneFixture(); unmounted.result('discard', 0, false); unmounted.cleanup()
  assert.equal(unmounted.sent.length, 0)
  silent.cleanup(); failed.cleanup()
})
test('manual microphone stop also sends the completed request', () => {
  const f = microphoneFixture(); f.result('finished'); f.rec.stop()
  assert.deepEqual(f.sent, [['finished']])
  f.cleanup()
})

for (const mode of ['dictation', 'hands-free']) {
  test(`${mode} acknowledges immediately and speaks the returned reply with toggle off`, async () => {
    const f = chatVoiceFixture('', { reply: 'The Administrator is updating your project.' })
    f.voice.onTranscript('Update my project', mode)
    assert.deepEqual(f.spoken, ["I'll pass your request to the Administrator: Update my project"])
    await new Promise(resolve => setImmediate(resolve))
    assert.deepEqual(f.spoken, ["I'll pass your request to the Administrator: Update my project", 'The Administrator is updating your project.'])
  })
}
test('typed replies follow the speech preference without a voice acknowledgment', async () => {
  for (const enabled of [false, true]) {
    const f = chatVoiceFixture('Hello', { reply: 'Hello back', speakReplies: enabled })
    f.input.onKeyDown({ key: 'Enter', preventDefault() {} })
    await new Promise(resolve => setImmediate(resolve))
    assert.deepEqual(f.spoken, enabled ? ['Hello back'] : [])
  }
})
test('failed voice request speaks an error instead of claiming a handoff succeeded', async () => {
  const f = chatVoiceFixture('', { fail: true })
  f.voice.onTranscript('Do something', 'dictation')
  await new Promise(resolve => setImmediate(resolve))
  assert.match(f.spoken[1], /could not complete/)
  assert.equal(f.messages.filter(message => message.role === 'assistant').length, 0)
})

test('speaker toggle speaks typed replies when enabled', async () => {
  const f = chatVoiceFixture('Hello', { speakReplies: true, reply: 'Hello back' })
  f.input.onKeyDown({ key: 'Enter', preventDefault() {} })
  await new Promise(resolve => setImmediate(resolve))
  assert.deepEqual(f.spoken, ['Hello back'])
})
const replyMessage = (id, channel = 'chat', extra = {}) => ({ id, channel, role: 'assistant', project_id: null, content: `Reply ${id}`, ...extra })
test('speaker toggle reads new live replies once, without reading history or internal/project messages', () => {
  const history = replyMessage(1)
  const f = chatVoiceFixture('', { speakReplies: true, messages: [history] })
  assert.deepEqual(f.spoken, [])
  const incoming = [history, replyMessage(2), replyMessage(3, 'internal'), replyMessage(4, 'chat', { project_id: 1 })]
  f.render(incoming); f.render([...incoming])
  assert.deepEqual(f.spoken, ['Reply 2'])
})
test('loading saved history and toggling the speaker do not replay old replies', () => {
  const options = { speakReplies: true, loading: true }
  const f = chatVoiceFixture('', options)
  f.render([replyMessage(1)])
  options.loading = false
  f.render([replyMessage(1), replyMessage(2)])
  f.voice.onToggleSpeak(false)
  f.render([replyMessage(1), replyMessage(2), replyMessage(3)])
  f.voice.onToggleSpeak(true)
  f.render([replyMessage(1), replyMessage(2), replyMessage(3)])
  assert.deepEqual(f.spoken, [])
  f.render([replyMessage(4)])
  assert.deepEqual(f.spoken, ['Reply 4'])
})
test('late voice replies speak with hands-free off; ordinary chat stays silent', () => {
  const f = chatVoiceFixture()
  f.render([replyMessage(1), replyMessage(2, 'voice')])
  assert.deepEqual(f.spoken, ['Reply 2'])
})
for (const liveFirst of [true, false]) {
  test(`HTTP and live delivery speak the same reply once (live first: ${liveFirst})`, async () => {
    let resolve
    const response = new Promise(done => { resolve = done })
    const f = chatVoiceFixture('Hello', { speakReplies: true, response })
    f.input.onKeyDown({ key: 'Enter', preventDefault() {} })
    if (liveFirst) f.render([replyMessage(123)])
    resolve({ reply: 'Reply 123', message_id: 123 })
    await new Promise(done => setImmediate(done))
    f.render([replyMessage(123)])
    assert.deepEqual(f.spoken, ['Reply 123'])
  })
}

test('streaming decodes immediately, previews, then completes once on Whisper word timing', () => {
  const f = fixture(); f.start()
  function snapshot(seconds, final = false) {
    const original = waveFixture()
    const wav = Buffer.alloc(44 + seconds * 32000)
    original.copy(wav)
    wav.writeUInt32LE(wav.length - 8, 4); wav.writeUInt32LE(wav.length - 44, 40)
    f.children[0].stdout.write(JSON.stringify({ type: 'audio', data: wav.toString('base64'), final }) + '\n')
  }
  let stop = ''
  f.children[0].stdin.on('data', data => stop += data)
  snapshot(1)
  assert.equal(f.children.length, 2, 'Whisper starts before silence detection')
  f.children[1].stdout.write(transcript('Complete request', 700)); f.children[1].emit('close', 0)
  assert.equal(f.messages[0].type, 'partial')
  assert.equal(stop, '')
  snapshot(2)
  f.children[2].stdout.write(transcript('Complete request', 700)); f.children[2].emit('close', 0)
  assert.equal(stop, '', 'A short pause must not cut the command off')
  snapshot(3)
  f.children[3].stdout.write(transcript('Complete request', 700)); f.children[3].emit('close', 0)
  assert.equal(stop, 'stop\n')
  assert.equal(f.messages.some(event => event.type === 'result'), false, 'Must drain the last audio')
  snapshot(3, true); f.children[0].emit('close', 0)
  f.children[4].stdout.write(transcript('Complete request', 700)); f.children[4].emit('close', 0)
  assert.equal(f.messages.filter(event => event.type === 'result').length, 1)
  assert.equal(f.messages.at(-1).type, 'end')
})

test('backpressure keeps newest audio and final drain, never overlapping decoders', () => {
  const f = fixture(); f.start()
  const emit = (final = false) => f.children[0].stdout.write(JSON.stringify({ type: 'audio', data: waveFixture().toString('base64'), final }) + '\n')
  emit(); emit(); emit(); emit(true)
  assert.equal(f.children.length, 2)
  f.children[1].stdout.write(transcript('partial')); f.children[1].emit('close', 0)
  assert.equal(f.children.length, 3)
  f.children[2].stdout.write(transcript('final words')); f.children[2].emit('close', 0)
  assert.deepEqual(f.messages.filter(event => event.type === 'result').map(event => event.text), ['final words'])
})

test('voice preview does not send and duplicate callbacks cannot submit twice', () => {
  const f = chatVoiceFixture('Draft')
  f.voice.onPreview('live words'); f.render()
  assert.equal(f.sent.length, 0)
  assert.equal(f.state[0], 'Draft')
  f.voice.onTranscript('Complete request', 'dictation')
  f.voice.onTranscript('Complete request', 'dictation')
  assert.deepEqual(f.sent, [['Draft Complete request', 'voice']])
})

test('native speech output queues full replies instead of cancelling acknowledgments', async () => {
  const ts = require('../../frontend/node_modules/typescript')
  const source = fs.readFileSync(path.join(__dirname, '../../frontend/src/components/VoiceControls.tsx'), 'utf8')
  const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } }).outputText
  const spoken = [], completions = []; let stops = 0
  const exports = {}
  const nativeVoice = { speak: text => { spoken.push(text); return new Promise(resolve => completions.push(resolve)) }, stop: async () => { stops++; return true } }
  vm.runInNewContext(code, { exports, window: { agentdesk: { nativeVoice } }, require: () => ({}) })
  exports.speak('I will ask the Administrator.'); exports.speak('The entire answer, including its ending.')
  assert.deepEqual(spoken, ['I will ask the Administrator.'])
  completions.shift()(true); await new Promise(resolve => setImmediate(resolve))
  assert.deepEqual(spoken, ['I will ask the Administrator.', 'The entire answer, including its ending.'])
  assert.equal(stops, 0)
  exports.speak('queued'); exports.stopSpeaking()
  completions.shift()(true); await new Promise(resolve => setImmediate(resolve))
  assert.equal(spoken.length, 2); assert.equal(stops, 1)
})

test('native output enforces ownership and resolves after the entire say process ends', async () => {
  const f = fixture()
  const speak = f.handlers.get('agentdesk:voice-speak')
  const stop = f.handlers.get('agentdesk:voice-stop')
  assert.throws(() => speak({ trusted: false }, 'no'))
  const result = speak(f.event, 'Complete response.')
  assert.equal(f.children[0].stdin.read().toString(), 'Complete response.')
  assert.throws(() => speak(f.event, 'overlap'))
  assert.equal(stop({ trusted: true, sender: {} }), false)
  f.children[0].emit('close', 0)
  assert.equal(await result, true)
  assert.equal(f.sender.listenerCount('destroyed'), 0)
  const next = speak(f.event, 'second')
  f.app.emit('before-quit')
  assert.equal(await next, true)
  assert.equal(f.children[1].killed, true)
})
