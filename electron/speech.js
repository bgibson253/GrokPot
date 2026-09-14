'use strict'
const { spawn } = require('node:child_process')
const fs = require('node:fs')
const path = require('node:path')
const readline = require('node:readline')

// The helper produces only this canonical in-memory PCM format. Derive timing
// from the bytes, not metadata supplied by a renderer or a delayed clock.
function microphoneWave(encoded) {
  if (typeof encoded !== 'string' || encoded.length > 2500000) throw new Error('Invalid microphone audio.')
  const wav = Buffer.from(encoded, 'base64')
  if (wav.length < 46 || wav.toString('ascii', 0, 4) !== 'RIFF' || wav.toString('ascii', 8, 16) !== 'WAVEfmt ' ||
      wav.readUInt32LE(4) !== wav.length - 8 || wav.readUInt32LE(16) !== 16 || wav.readUInt16LE(20) !== 1 ||
      wav.readUInt16LE(22) !== 1 || wav.readUInt32LE(24) !== 16000 || wav.readUInt16LE(34) !== 16 ||
      wav.toString('ascii', 36, 40) !== 'data' || wav.readUInt32LE(40) !== wav.length - 44 || (wav.length - 44) % 2) {
    throw new Error('Invalid microphone audio.')
  }
  return { wav, duration: (wav.length - 44) / 32 }
}
function recognizedWords(output, duration) {
  const decoded = JSON.parse(output)
  if (!Array.isArray(decoded.transcription)) throw new Error('Invalid Whisper response.')
  const segments = decoded.transcription.filter(segment => typeof segment.text === 'string')
  const text = segments.map(segment => segment.text.replace(/\[[^\]]*\]|\([^)]*\)/g, ' ')).join(' ').replace(/\s+/g, ' ').trim()
  const words = segments.flatMap(segment => segment.tokens ?? []).filter(token => token.id < 50256 && /[\p{L}\p{N}]/u.test(token.text ?? ''))
  const lastWord = Math.max(0, ...words.map(word => Number(word.offsets?.to) || 0))
  // Whisper's own token confidence and timestamps confirm words. Digital silence
  // is still decoded; it must not become a command through a hallucinated token.
  const confidence = words.length ? words.reduce((sum, word) => sum + Math.log(Math.max(1e-9, Number(word.p) || 0)), 0) / words.length : -Infinity
  return { text: confidence >= -1 && lastWord > 0 && lastWord <= duration + 200 ? text : '', lastWord }
}
// Adapted from whisper.cpp v1.8.3 examples/common.cpp vad_simple (MIT).
// This is only a stale-result safeguard, never a gate before transcription.
// Compare the newest tail with the utterance's own energy, independent of gain.
function quietTail(wav) {
  const frames = (wav.length - 44) / 2
  const tail = 24000 // 1.5 seconds at 16 kHz
  if (frames <= tail) return false
  let total = 0
  for (let i = 0; i < frames; i++) total += Math.abs(wav.readInt16LE(44 + i * 2))
  const threshold = 0.6 * total / frames
  // Short blocks prevent a new word at the end being diluted by a long pause.
  for (let start = frames - tail; start < frames; start += 3200) {
    const end = Math.min(start + 3200, frames)
    let energy = 0
    for (let i = start; i < end; i++) energy += Math.abs(wav.readInt16LE(44 + i * 2))
    if (energy / (end - start) > threshold) return false
  }
  return true
}
const comparable = text => text.toLowerCase().replace(/[^\p{L}\p{N}]/gu, '')

function installSpeech({ ipcMain, app, root, trusted }) {
  let active = null
  let cpuOnly = false // Remember a failed GPU for subsequent recordings in this app session.
  ipcMain.handle('agentdesk:speech-start', (event, id, lang, continuous) => {
    if (!trusted(event) || process.platform !== 'darwin') throw new Error('Native speech is unavailable.')
    if (typeof id !== 'string' || !id || id.length > 100 || typeof lang !== 'string' || !/^[a-zA-Z0-9-]{2,40}$/.test(lang) || typeof continuous !== 'boolean') throw new Error('Invalid speech request.')
    if (active) throw new Error('The microphone is already in use.')
    const binary = path.join(root, 'native/whisper/whisper-cli')
    const model = path.join(root, 'native/whisper/ggml-small.en-q5_1.bin')
    if (!fs.existsSync(binary) || !fs.existsSync(model)) throw new Error('Local voice model is missing. Run npm run setup:voice in the GrokPot folder, then restart GrokPot.')
    const sender = event.sender
    const children = new Set()
    let ended = false, capture, decoder = null, pending = null, receivedFinal = false, stopping = false
    let previous = { text: '', duration: 0 }
    let lastDuration = 0
    const send = data => { if (!ended && !sender.isDestroyed()) sender.send('agentdesk:speech-event', { id, ...data }) }
    const end = error => {
      if (ended) return
      if (error) send({ type: 'error', error })
      send({ type: 'end' })
      ended = true
      if (active?.id === id && active?.sender === sender) active = null
      clearTimeout(watchdog)
      sender.removeListener('did-start-navigation', onNavigate)
      sender.removeListener('destroyed', onDestroyed)
      for (const child of children) child.kill()
      children.clear()
      pending = null
    }
    const onNavigate = (_event, _url, _inPlace, isMainFrame) => { if (isMainFrame) end() }
    const onDestroyed = () => end()
    const watchdog = setTimeout(() => end('Voice recognition timed out. Please try a shorter command.'), 180000)
    const stop = () => {
      if (stopping || receivedFinal || ended) return
      stopping = true
      send({ type: 'processing' })
      capture?.stdin.end('stop\n')
    }
    active = { sender, id, end, stop }
    sender.on('did-start-navigation', onNavigate)
    sender.once('destroyed', onDestroyed)
    const launch = (file, args) => {
      const child = spawn(file, args, { stdio: ['pipe', 'pipe', 'ignore'] })
      children.add(child)
      child.stdin.on('error', () => {})
      child.once('close', () => children.delete(child))
      return child
    }
    const transcribeNext = (retry = null) => {
      if (ended || decoder || (!retry && !pending)) return
      const snapshot = retry || pending
      if (!retry) pending = null
      // JSON word timestamps let Whisper end the utterance even if the sound
      // interface has a constant noise floor. One decoder + newest pending
      // snapshot bounds work; audio never leaves this process or hits disk.
      const child = launch(binary, ['-m', model, '-f', '-', '-l', 'en', '-np', '-ojf', '-of', '-', '-sns', '-t', '4', ...(cpuOnly ? ['-ng'] : [])])
      const usingCPU = cpuOnly
      decoder = child
      child.stdout.setEncoding('utf8')
      let output = ''
      child.stdout.on('data', chunk => {
        if (ended) return
        output += chunk.toString('utf8')
        if (output.length > 1000000) end('Voice recognition returned too much text.')
      })
      child.on('error', () => end('Could not start local Whisper. Run npm run setup:voice, then restart GrokPot.'))
      child.on('close', code => {
        if (ended) return
        decoder = null
        if (code !== 0) {
          if (!usingCPU) {
            cpuOnly = true
            // Retry these exact samples once. Preserve a newer/final snapshot
            // and never expose output from the failed process.
            try { transcribeNext(snapshot) } catch { end('Could not start local voice recognition.') }
          } else end('Local voice recognition failed on both GPU and CPU. Rebuild the local voice engine.')
          return
        }
        let result
        try { result = recognizedWords(output, snapshot.duration) }
        catch { end('Local Whisper returned an unreadable transcript.'); return }
        // A disconnected device often supplies exact zeros. Do this check AFTER
        // inference, never as a precondition for sending microphone audio.
        if (!snapshot.wav.subarray(44).some(value => value !== 0)) result.text = ''
        if (snapshot.final) {
          if (result.text) send({ type: 'result', text: result.text })
          else if (!continuous) { end('Whisper received audio but recognized no words. Check the input meter and selected microphone.'); return }
          end()
          return
        }
        send({ type: 'partial', text: result.text })
        const stable = result.text && comparable(result.text) === comparable(previous.text) && snapshot.duration - previous.duration >= 900
        previous = { text: result.text, duration: snapshot.duration }
        // A slower decoder always has queued audio. Inspect its newest tail
        // before stopping, then decode the final capture including all samples.
        const tailIsQuiet = !pending || quietTail(pending.wav)
        if (stable && snapshot.duration - result.lastWord >= 1500 && tailIsQuiet) stop()
        // Silent hands-free windows recycle; ordinary clicks give an explanation.
        if (!result.text && snapshot.duration >= 12000 && tailIsQuiet) stop()
        try { transcribeNext() } catch { end('Could not start local voice recognition.') }
      })
      child.stdin.end(snapshot.wav)
    }
    try {
      capture = launch(path.join(root, 'native/bin/agentdesk-speech'), [lang, '--stream', ...(continuous ? ['--continuous'] : [])])
      const lines = readline.createInterface({ input: capture.stdout })
      lines.on('line', line => {
        if (ended) return
        if (line.length > 2500000) { end('Microphone recording was too large.'); return }
        let data
        try { data = JSON.parse(line) } catch { return }
        if (data.type === 'audio') {
          if (receivedFinal) return
          try {
            const snapshot = microphoneWave(data.data)
            // Missing final denotes the previous helper's single finished WAV.
            snapshot.final = data.final !== false
            if (snapshot.duration < lastDuration) throw new Error('Microphone audio arrived out of order.')
            lastDuration = snapshot.duration
            receivedFinal = snapshot.final
            if (snapshot.final) send({ type: 'processing' })
            pending = snapshot
            transcribeNext()
          } catch (error) { end(error.message || 'Could not start local voice recognition.') }
        } else if (data.type === 'ready') {
          send({ type: 'ready', device: String(data.device || ''), channels: Array.isArray(data.channels) ? data.channels : [] })
        } else if (data.type === 'level' && Number.isFinite(data.rms)) {
          send({ type: 'level', rms: Math.max(0, Math.min(1, data.rms)) })
        } else if (data.type === 'error') end(typeof data.error === 'string' ? data.error : 'Microphone failed.')
      })
      capture.on('error', () => end('Could not start microphone capture. Rebuild and restart GrokPot.'))
      capture.on('close', code => {
        if (ended) return
        if (code !== 0) end('Microphone capture stopped. Check Microphone permission in System Settings.')
        else if (!receivedFinal) end('Microphone capture ended without a completed recording.')
      })
    } catch { end('Could not start microphone capture. Rebuild and restart GrokPot.') }
    return true
  })
  ipcMain.handle('agentdesk:speech-stop', (event, id, abort) => {
    if (!trusted(event) || active?.sender !== event.sender || active.id !== id) return false
    if (abort) active.end()
    else active.stop()
    return true
  })

  // Native macOS output avoids Chromium speech-service availability. Calls
  // resolve at completion so the renderer can queue whole replies without cuts.
  let voice = null
  ipcMain.handle('agentdesk:voice-speak', (event, text) => {
    if (!trusted(event) || process.platform !== 'darwin' || typeof text !== 'string' || !text.trim() || text.length > 100000) throw new Error('Invalid spoken reply.')
    if (voice) throw new Error('A reply is already being spoken.')
    return new Promise((resolve, reject) => {
      const sender = event.sender
      const child = spawn('/usr/bin/say', [], { stdio: ['pipe', 'ignore', 'ignore'] })
      let done = false
      const finish = error => {
        if (done) return
        done = true
        clearTimeout(timer)
        sender.removeListener('destroyed', cancel)
        sender.removeListener('did-start-navigation', navigate)
        if (voice?.child === child) voice = null
        child.kill()
        if (error) reject(error)
        else resolve(true)
      }
      const cancel = () => finish()
      const navigate = (_event, _url, _inPlace, main) => { if (main) cancel() }
      const timer = setTimeout(() => finish(new Error('Spoken reply timed out.')), 1800000)
      voice = { sender, child, cancel }
      sender.once('destroyed', cancel)
      sender.on('did-start-navigation', navigate)
      child.stdin.on('error', () => {})
      child.on('error', error => finish(error))
      child.on('close', code => finish(code === 0 ? null : new Error('Could not speak the reply.')))
      child.stdin.end(text)
    })
  })
  ipcMain.handle('agentdesk:voice-stop', event => {
    if (!trusted(event) || (voice && voice.sender !== event.sender)) return false
    voice?.cancel()
    return true
  })
  app.on('before-quit', () => { active?.end(); voice?.cancel() })
}
module.exports = { installSpeech, microphoneWave, recognizedWords, quietTail }
