/** Match the lights, rather than treating a running scheduled agent as idle. */
export function allAgentsSettled(agents: readonly { status: string }[]): boolean {
  return agents.length > 0 && agents.every(({ status }) => status === 'red' || status === 'purple')
}

/** Initial snapshots and reconnects establish a silent baseline. */
export function createIdleTransition() {
  let previous: boolean | undefined
  return (settled: boolean, ready: boolean): boolean => {
    if (!ready) {
      previous = undefined
      return false
    }
    const notify = previous === false && settled
    previous = settled
    return notify
  }
}

export function playIdleChime(context: AudioContext): void {
  const start = context.currentTime
  for (const [offset, frequency] of [[0, 660], [0.18, 880]]) {
    const oscillator = context.createOscillator()
    const gain = context.createGain()
    oscillator.frequency.value = frequency
    gain.gain.setValueAtTime(0, start + offset)
    gain.gain.linearRampToValueAtTime(0.16, start + offset + 0.015)
    gain.gain.exponentialRampToValueAtTime(0.001, start + offset + 0.35)
    oscillator.connect(gain)
    gain.connect(context.destination)
    oscillator.onended = () => { oscillator.disconnect(); gain.disconnect() }
    oscillator.start(start + offset)
    oscillator.stop(start + offset + 0.36)
  }
}
