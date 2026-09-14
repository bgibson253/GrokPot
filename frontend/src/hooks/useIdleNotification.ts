import { useEffect, useRef } from 'react'
import { allAgentsSettled, createIdleTransition, playIdleChime } from '../idleNotification'

export function useIdleNotification(agents: readonly { status: string }[], ready: boolean) {
  const transition = useRef(createIdleTransition())
  const audio = useRef<AudioContext | null>(null)
  const settled = allAgentsSettled(agents)

  useEffect(() => {
    // Unlock browser audio during normal interaction, before work finishes.
    const unlock = () => {
      try {
        audio.current ??= new AudioContext()
        void audio.current.resume().catch(() => {})
      } catch { /* Audio is unavailable on this device. */ }
    }
    window.addEventListener('pointerdown', unlock)
    window.addEventListener('keydown', unlock)
    return () => {
      window.removeEventListener('pointerdown', unlock)
      window.removeEventListener('keydown', unlock)
      void audio.current?.close().catch(() => {})
      audio.current = null
    }
  }, [])

  useEffect(() => {
    if (!transition.current(settled, ready)) return
    // Allow a brief gap between queued tasks without a premature chime.
    const timer = window.setTimeout(() => {
      try {
        audio.current ??= new AudioContext()
        // Don't queue a stale chime for the next user gesture if autoplay is blocked.
        if (audio.current.state === 'running') playIdleChime(audio.current)
      } catch { /* Notification audio must never interrupt the app. */ }
    }, 1000)
    return () => window.clearTimeout(timer)
  }, [settled, ready])
}
