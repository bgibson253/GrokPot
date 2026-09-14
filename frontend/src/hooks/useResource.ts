import { useEffect, useState } from 'react'
import { errMsg } from '../api'

/** Loader identity is the request key. Callers memoize it with useCallback. */
export function useResource<T>(load: () => Promise<T>, epoch: number | string = 0) {
  const [result, setResult] = useState<{ key: () => Promise<T>; value: T } | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    let active = true
    setLoading(true)
    setError(null)
    void load().then((value) => { if (active) setResult({ key: load, value }) })
      .catch((e) => { if (active) setError(errMsg(e)) })
      .finally(() => { if (active) setLoading(false) })
    return () => { active = false }
  }, [load, epoch, attempt])
  return { data: result?.key === load ? result.value : null, loading, error, retry: () => setAttempt((n) => n + 1) }
}
