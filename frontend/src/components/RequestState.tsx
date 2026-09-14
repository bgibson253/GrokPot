export function RequestError({ error, retry, busy = false }: { error: string; retry: () => void; busy?: boolean }) {
  return <div className="request-error" role="alert"><span>{error}</span>
    <button className="btn btn-xs" disabled={busy} onClick={retry}>{busy ? 'Retrying…' : 'Retry'}</button>
  </div>
}
