import { createContext, useContext } from 'react'
import { agentFailure, type FailureLedger } from './agentState'
import type { Agent } from './types'

interface DailyContext {
  failures: FailureLedger
  resyncEpoch: number
  openTask: (id: number, traceId?: number) => void
  openProvider: (agent?: Agent) => void
  messagesLoading: boolean
  messagesError: string | null
  retryMessages: () => void
}
export const DailyUX = createContext<DailyContext>({
  failures: {}, resyncEpoch: 0, openTask: () => {}, openProvider: () => {},
  messagesLoading: false, messagesError: null, retryMessages: () => {},
})
export const useDailyUX = () => useContext(DailyUX)
export function useAgentFailure(agent: Agent) {
  return agentFailure(agent, useDailyUX().failures)
}
