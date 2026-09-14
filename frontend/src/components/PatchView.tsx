import { useState } from 'react'
export function PatchView({ patch, truncated }: { patch?: string | null; truncated?: boolean }) {
  const [split, setSplit] = useState(false)
  return <>{patch ? <details><summary>View patch</summary><button className="btn btn-xs" aria-pressed={split} onClick={() => setSplit((value) => !value)}>{split ? 'Unified view' : 'Side-by-side view'}</button>
    {split ? <div className="patch-split" role="region" aria-label="Side-by-side patch" tabIndex={0}><div><h3>Before</h3><pre>{patch.split('\n').map((line) => line.startsWith('+') && !line.startsWith('+++') ? '' : line).join('\n')}</pre></div><div><h3>After</h3><pre>{patch.split('\n').map((line) => line.startsWith('-') && !line.startsWith('---') ? '' : line).join('\n')}</pre></div></div> : <pre className="run-patch" tabIndex={0}>{patch}</pre>}
  </details> : null}{truncated ? <p>Patch truncated. Only part of the workspace changes is shown.</p> : null}</>
}
