import type { Agent, Project, SearchResult } from './types'
export interface RunQuery { text: string; phrases: string[]; agent?: string; project?: string; kind?: string; task?: number; sinceMs?: number; error?: string }
export function parseRunQuery(input: string): RunQuery {
  const result: RunQuery = { text: '', phrases: [] }, words: string[] = []
  const tokens = /(?:([a-zA-Z_]\w*):)?(?:"([^"]*)"|'([^']*)'|([^\s]+))/gy
  let cursor = 0
  while (cursor < input.length) {
    while (/\s/.test(input[cursor] ?? '') && cursor < input.length) cursor += 1
    if (cursor === input.length) break
    tokens.lastIndex = cursor
    const match = tokens.exec(input)
    if (!match) { result.error = 'Close the quoted phrase to search.'; break }
    cursor = tokens.lastIndex
    const key = match[1]?.toLowerCase(), value = match[2] ?? match[3] ?? match[4]
    if (match[4]?.startsWith('"') || match[4]?.startsWith("'")) { result.error = 'Close the quoted phrase to search.'; break }
    if (!key) { words.push(value); if (match[2] != null || match[3] != null) result.phrases.push(value); continue }
    if (key === 'agent' || key === 'project' || key === 'kind') result[key] = value.toLowerCase()
    else if (key === 'task') { if (/^[1-9]\d*$/.test(value) && Number.isSafeInteger(Number(value))) result.task = Number(value); else result.error = 'task: needs a positive run number.' }
    else if (key === 'since') {
      const duration = /^(\d+(?:\.\d+)?)(h|d|m)$/i.exec(value)
      if (duration && Number(duration[1]) > 0 && Number.isFinite(Number(duration[1]) * 86400000)) result.sinceMs = Number(duration[1]) * ({ h: 3600000, d: 86400000, m: 60000 }[duration[2].toLowerCase()] ?? 0)
      else result.error = 'since: uses a duration such as 24h or 7d.'
    } else result.error = `Unknown filter ${key}:. Use agent:, project:, kind:, task: or since:.`
  }
  result.text = words.join(' ')
  return result
}
export function filterRunResults(rows: SearchResult[], query: RunQuery, agents: Agent[], projects: Project[], now = Date.now()): SearchResult[] {
  const byAgent = new Map(agents.map((a) => [a.id, a.name.toLowerCase()])), byProject = new Map(projects.map((p) => [p.id, p.name.toLowerCase()]))
  return rows.filter((row) => {
    if (query.agent && !((byAgent.get(row.agent_id ?? -1) ?? '').includes(query.agent) || String(row.agent_id) === query.agent)) return false
    if (query.project && !((byProject.get(row.project_id ?? -1) ?? '').includes(query.project) || String(row.project_id) === query.project)) return false
    if (query.task != null && row.task_id !== query.task) return false
    if (query.sinceMs && (!row.created_at || !(Date.parse(row.created_at) >= now - query.sinceMs))) return false
    // Legacy search titles use the trace kind. Never classify text containing
    // the word "error" as an error trace: enrichment supplies an exact kind.
    const kind = (row as SearchResult & { kind?: string }).kind ?? (/^error(?:\s|$|[·:#—-])/i.test(row.title) ? 'error' : undefined)
    if (query.kind && kind !== query.kind) return false
    const content = `${row.title} ${row.snippet ?? ''}`.toLowerCase()
    return query.phrases.every((phrase) => content.includes(phrase.toLowerCase()))
  })
}
