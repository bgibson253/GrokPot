 'use strict'
const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { execFileSync } = require('node:child_process')

test('native capture routes mic channels and streams all PCM to Whisper without an amplitude gate', { skip: process.platform !== 'darwin' }, () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'agentdesk-speech-test-'))
  try {
    const source = fs.readFileSync(path.join(__dirname, '../../native/speech/main.swift'), 'utf8').split('\nlet dictation = Dictation()')[0]
    fs.writeFileSync(path.join(dir, 'main.swift'), source + `
let dictation = Dictation()
let scenario = CommandLine.arguments[1]
if scenario == "channels" {
    precondition(microphoneChannels(deviceName: "Scarlett Solo 4th Gen", count: 4) == [1])
    precondition(microphoneChannels(deviceName: "Scarlett Solo USB", count: 2) == [0, 1])
    precondition(microphoneChannels(deviceName: "Built-in Microphone", count: 1) == [0])
    for interleaved in [false, true] {
        let layout = AVAudioChannelLayout(layoutTag: kAudioChannelLayoutTag_DiscreteInOrder | 4)!
        let format = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 48000, interleaved: interleaved, channelLayout: layout)
        let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 4)!
        buffer.frameLength = 4
        let input: [[Float]] = [[0, 0, 0, 0], [0.5, -0.25, 0.125, -0.5], [1, 1, 1, 1], [-1, -1, -1, -1]]
        for channel in 0..<4 {
            for frame in 0..<4 {
                if interleaved { buffer.floatChannelData![0][frame * 4 + channel] = input[channel][frame] }
                else { buffer.floatChannelData![channel][frame] = input[channel][frame] }
            }
        }
        let mono = monoMicrophoneBuffer(buffer, channels: microphoneChannels(deviceName: "Scarlett Solo 4th Gen", count: 4))!
        precondition(mono.format.channelCount == 1 && mono.format.sampleRate == 48000 && mono.frameLength == 4)
        for frame in 0..<4 { precondition(mono.floatChannelData![0][frame] == input[1][frame]) }
        let mixed = monoMicrophoneBuffer(buffer, channels: [0, 1])!
        for frame in 0..<4 { precondition(mixed.floatChannelData![0][frame] == input[1][frame] / 2) }
        precondition(monoMicrophoneBuffer(buffer, channels: []) == nil)
        precondition(monoMicrophoneBuffer(buffer, channels: [4]) == nil)
    }
    emit(["channels": "passed"])
    exit(0)
}

if scenario == "abort" {
    dictation.samples = [1000, -1000]
    dictation.finish(deliver: false)
}
if scenario == "wave" {
    emit(["wav": waveData([32767, -32767, 0]).base64EncodedString()]); exit(0)
}
let format = AVAudioFormat(standardFormatWithSampleRate: 48000, channels: 1)!
let target = AVAudioFormat(standardFormatWithSampleRate: 16000, channels: 1)!
dictation.converter = AVAudioConverter(from: format, to: target)
let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 960)!
buffer.frameLength = 960
for _ in 0..<125 {
    let value: Float = scenario == "silence" ? 0 : scenario == "quiet" ? 0.00001 : 0.1
    for i in 0..<960 { buffer.floatChannelData![0][i] = value }
    dictation.consume(buffer)
    precondition(!dictation.ending)
}
dictation.stop()

`)
    const binary = path.join(dir, 'speech-test')
    execFileSync('xcrun', ['swiftc', '-module-cache-path', path.join(dir, 'cache'), path.join(dir, 'main.swift'), '-o', binary], { timeout: 60000 })
    const run = (...args) => execFileSync(binary, args, { encoding: 'utf8', timeout: 10000 }).trim().split('\n').map(JSON.parse)
    assert.deepEqual(run('channels'), [{ channels: 'passed' }])
    const wav = Buffer.from(run('wave')[0].wav, 'base64')
    assert.equal(wav.toString('ascii', 0, 4), 'RIFF'); assert.equal(wav.readUInt32LE(4), wav.length - 8)
    assert.equal(wav.readUInt32LE(24), 16000); assert.equal(wav.readUInt16LE(22), 1)
    assert.equal(wav.readUInt16LE(34), 16); assert.equal(wav.readInt16LE(44), 32767)
    assert.equal(wav.readInt16LE(46), -32767)
    for (const scenario of ['normal', 'quiet', 'silence']) {
      const result = run(scenario).filter(event => event.type !== 'level')
      const snapshots = result.filter(event => event.type === 'audio')
      assert.ok(snapshots.length >= 3, scenario)
      assert.equal(snapshots[0].final, false)
      assert.equal(snapshots.at(-1).final, true)
      const first = Buffer.from(snapshots[0].data, 'base64')
      assert.ok(first.length >= 32000 && first.length < 34000)
      const last = Buffer.from(snapshots.at(-1).data, 'base64')
      assert.ok(last.length >= 79000 && last.length < 81000)
      if (scenario === 'normal') assert.ok(last.readInt16LE(4044) > 3000)
      assert.equal(result.at(-1).type, 'end')
    }
    assert.deepEqual(run('abort'), [{ type: 'end' }])
  } finally { fs.rmSync(dir, { recursive: true, force: true }) }
})

test('real macOS speech output accepts stdin and completes through the production host', { skip: process.platform !== 'darwin' }, async () => {
  const vm = require('node:vm')
  const { EventEmitter } = require('node:events')
  const { spawn } = require('node:child_process')
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'agentdesk-voice-output-'))
  const file = path.join(dir, 'reply.aiff')
  const handlers = new Map(), app = new EventEmitter(), sender = new EventEmitter()
  const module = { exports: {} }
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../../electron/speech.js'), 'utf8'), {
    module, Buffer, process, setTimeout, clearTimeout,
    require: name => name === 'node:child_process' ? { spawn: (exe, args, opts) => {
      assert.equal(exe, '/usr/bin/say')
      // Exercise the native synthesizer without playing sound on the user's speakers.
      return spawn(exe, [...args, '-o', file], opts)
    } } : require(name),
  })
  module.exports.installSpeech({ ipcMain: { handle: (name, fn) => handlers.set(name, fn) }, app, root: '', trusted: () => true })
  try {
    const result = await handlers.get('agentdesk:voice-speak')({ sender }, 'I will ask the Administrator to check the microphone. This is the end of the reply.')
    assert.equal(result, true)
    const audio = fs.readFileSync(file)
    assert.equal(audio.toString('ascii', 0, 4), 'FORM')
    assert.ok(audio.length > 10000)
    assert.equal(sender.listenerCount('destroyed'), 0)
  } finally { app.emit('before-quit'); fs.rmSync(dir, { recursive: true, force: true }) }
})
