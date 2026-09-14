'use strict'
// Real conversion + incremental Whisper decoding. Synthetic PCM replaces the
// physical microphone; no live agent request or recording of the user is made.
const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const os = require('node:os')
const vm = require('node:vm')
const { EventEmitter } = require('node:events')
const { PassThrough } = require('node:stream')
const { spawn, execFileSync } = require('node:child_process')
const wavPath = process.env.AGENTDESK_VOICE_TEST_WAV
const root = path.resolve(__dirname, '../..')
let captureDir, captureBinary

test.before(() => {
  if (!wavPath) return
  captureDir = fs.mkdtempSync(path.join(os.tmpdir(), 'agentdesk-capture-whisper-'))
  captureBinary = path.join(captureDir, 'capture-test')
  const source = fs.readFileSync(path.join(root, 'native/speech/main.swift'), 'utf8').split('\nlet dictation = Dictation()')[0]
  fs.writeFileSync(path.join(captureDir, 'main.swift'), source + `
let dictation = Dictation()
let file = try AVAudioFile(forReading: URL(fileURLWithPath: CommandLine.arguments[1]))
precondition(file.processingFormat.channelCount == 1 && file.processingFormat.sampleRate == 16000)
let audio = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: AVAudioFrameCount(file.length))!
try file.read(into: audio)
let values = audio.floatChannelData![0]
let scenario = CommandLine.arguments[2]
let peak = (0..<Int(audio.frameLength)).reduce(Float(0)) { max($0, abs(values[$1])) }
let gain: Float = scenario == "quiet" ? 0.0018 / peak : 1
let format = AVAudioFormat(standardFormatWithSampleRate: 16000, channels: 1)!
dictation.converter = AVAudioConverter(from: format, to: format)
let chunk = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 320)!
chunk.frameLength = 320
var random: UInt32 = 1
for offset in stride(from: 0, to: 16000 * 14, by: 320) {
    for i in 0..<320 {
        let index = offset + i
        random = 1664525 &* random &+ 1013904223
        let noise = Float(random) / Float(UInt32.max) * 0.006 - 0.003
        let sample = index < Int(audio.frameLength) && scenario != "silence" && scenario != "noise-only" ? values[index] * gain : 0
        chunk.floatChannelData![0][i] = sample + (scenario == "noise" || scenario == "noise-only" ? noise : 0)
    }
    dictation.consume(chunk)
}
dictation.stop()
`)
  execFileSync('xcrun', ['swiftc', '-module-cache-path', path.join(captureDir, 'cache'), path.join(captureDir, 'main.swift'), '-o', captureBinary], { timeout: 60000 })
})
test.after(() => { if (captureDir) fs.rmSync(captureDir, { recursive: true, force: true }) })
for (const scenario of ['normal', 'noise', 'quiet', 'silence', 'noise-only']) test(`direct streaming Whisper: ${scenario}`, { skip: !wavPath, timeout: 120000 }, async () => {
  const captured = execFileSync(captureBinary, [wavPath, scenario], { encoding: 'utf8', timeout: 10000, maxBuffer: 16 * 1024 * 1024 }).trim().split('\n').map(JSON.parse)
  const snapshots = captured.filter(event => event.type === 'audio' && !event.final)
  assert.ok(snapshots.length >= 12)
  const sender = new EventEmitter(); sender.isDestroyed = () => false
  const handlers = new Map(), events = []
  const app = new EventEmitter()
  let finish, capture, latest, next = 0, stopped = false
  const completed = new Promise(resolve => { finish = resolve })
  const nextSnapshot = () => {
    if (stopped) return
    latest = snapshots[next++]
    assert.ok(latest, 'Host did not finish the request automatically')
    capture.stdout.write(JSON.stringify(latest) + '\n')
  }
  sender.send = (_channel, message) => {
    events.push(message)
    if (message.type === 'end') { stopped = true; finish() }
    if (message.type === 'partial') setImmediate(nextSnapshot)
  }
  const module = { exports: {} }
  vm.runInNewContext(fs.readFileSync(path.join(root, 'electron/speech.js'), 'utf8'), {
    module, Buffer, process, setTimeout, clearTimeout,
    require: name => name === 'node:child_process' ? { spawn: (file, args, options) => {
      if (!file.endsWith('/agentdesk-speech')) return spawn(file, args, options)
      capture = new EventEmitter()
      capture.stdin = new PassThrough(); capture.stdout = new PassThrough()
      capture.kill = () => { stopped = true; capture.emit('close', null) }
      capture.stdin.on('data', command => {
        assert.equal(String(command), 'stop\n')
        stopped = true
        capture.stdout.end(JSON.stringify({ ...latest, final: true }) + '\n')
        capture.emit('close', 0)
      })
      setImmediate(nextSnapshot)
      return capture
    } } : require(name),
  })
  module.exports.installSpeech({ ipcMain: { handle: (key, fn) => handlers.set(key, fn) }, app, root, trusted: () => true })
  try {
    handlers.get('agentdesk:speech-start')({ sender }, 'integration', 'en-US', false)
    await completed
    const recognized = events.filter(event => event.type === 'result')
    if (scenario === 'silence' || scenario === 'noise-only') {
      assert.equal(recognized.length, 0, JSON.stringify(events))
      assert.match(events.find(event => event.type === 'error').error, /recognized no words/)
    } else {
      assert.equal(events.filter(event => event.type === 'error').length, 0, JSON.stringify(events))
      assert.equal(recognized.length, 1)
      assert.match(recognized[0].text, /hey desk/i)
      assert.match(recognized[0].text, /administrator to create a project for my website/i)
      assert.ok(next < 12, `Slow endpoint at ${next}s`)
      assert.ok(events.some(event => event.type === 'partial' && event.text), 'No live preview')
      console.log(scenario, `auto-submitted at ${next}s of audio:`, recognized[0].text)
    }
    assert.equal(events.at(-1).type, 'end')
    assert.equal(sender.listenerCount('destroyed'), 0)
  } finally { app.emit('before-quit') }
})
