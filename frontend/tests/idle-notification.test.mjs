import test from 'node:test'
import assert from 'node:assert/strict'
import { build } from 'esbuild'

const built = await build({ entryPoints: ['src/idleNotification.ts'], bundle: true, platform: 'node', format: 'esm', write: false })
const { allAgentsSettled, createIdleTransition, playIdleChime } = await import(`data:text/javascript;base64,${Buffer.from(built.outputFiles[0].text).toString('base64')}`)

test('all lights must be red or purple, including scheduled agents', () => {
  const agents = (...statuses) => statuses.map(status => ({ status, cron: [{ enabled: true }] }))
  assert.equal(allAgentsSettled([]), false)
  assert.equal(allAgentsSettled(agents('red', 'purple')), true)
  for (const status of ['green', 'yellow', 'unknown']) assert.equal(allAgentsSettled(agents('red', status)), false)
})

test('one sound per work cycle; startup and reconnect stay silent', () => {
  const next = createIdleTransition()
  assert.equal(next(true, true), false)
  assert.equal(next(true, true), false)
  assert.equal(next(false, true), false)
  assert.equal(next(true, true), true)
  assert.equal(next(true, true), false)
  assert.equal(next(false, true), false)
  assert.equal(next(true, true), true)
  assert.equal(next(false, false), false)
  assert.equal(next(true, true), false)
})

test('chime schedules two bounded tones and disconnects nodes', () => {
  const tones = []
  let disconnected = 0
  const context = {
    currentTime: 10, destination: {},
    createOscillator() {
      const tone = { frequency: {}, connect() {}, disconnect() { disconnected++ }, start(t) { this.startAt = t }, stop(t) { this.stopAt = t } }
      tones.push(tone)
      return tone
    },
    createGain() { return { gain: { setValueAtTime() {}, linearRampToValueAtTime() {}, exponentialRampToValueAtTime() {} }, connect() {}, disconnect() { disconnected++ } } },
  }
  playIdleChime(context)
  assert.deepEqual(tones.map(t => t.frequency.value), [660, 880])
  assert.deepEqual(tones.map(t => t.startAt), [10, 10.18])
  for (const tone of tones) { assert.ok(tone.stopAt > tone.startAt && tone.stopAt < 11); tone.onended() }
  assert.equal(disconnected, 4)
})
