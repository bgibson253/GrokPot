import { apiToken } from './api'
import { descriptorFilename, type ImportSource } from './extensionImport'
import type { McpServerConfig } from './types'
export class ImportError extends Error {
  constructor(public code: string, message: string, public retryable = false) { super(message) }
}
async function request<T>(path: string, init: RequestInit): Promise<T> {
  const token = apiToken()
  const response = await fetch(path, {...init, headers:{'Content-Type':'application/json', ...(token ? {Authorization:`Bearer ${token}`} : {}), ...init.headers}})
  const body: unknown = await response.json()
  if (!response.ok) {
    const detail = body && typeof body === 'object' && 'detail' in body ? body.detail : null
    const error = detail && typeof detail === 'object' ? detail as Record<string, unknown> : {}
    throw new ImportError(typeof error.code === 'string' ? error.code : 'request_failed', typeof detail === 'string' ? detail : typeof error.message === 'string' ? error.message : `HTTP ${response.status}`, error.retryable === true)
  }
  return body as T
}
export interface ImportCapabilities { formats: string[]; sources: string[]; maxBytes: number }
/** One row of `GET /api/tools/registry/search` — GitHub and mcp.so, ranked by GitHub stars. */
export interface RegistryResult {
  id: string; sources: string[]; name: string; full_name: string | null; description: string;
  repo_url: string | null; page_url: string | null; stars: number | null; language: string | null;
  license: string | null; topics: string[]; updated_at: string | null; archived: boolean; category: string | null;
}
export type RegistrySource = 'all' | 'github' | 'mcp.so'
/** What the search is looking for: MCP servers / tools, or agent skills (GitHub only). */
export type RegistryKind = 'tool' | 'skill'
export interface RegistrySearch { query: string; source: string; results: RegistryResult[]; warnings: string[]; github_connected: boolean }
export interface ImportPreview {
  name: string; kind: string; description: string; warnings: string[]; duplicate: boolean; actions: string[]; token?: string; descriptor?: string; files?: {path:string;bytes:number;sha256:string}[];
  /** Registry previews: a `TOOL.md`/`SKILL.md` repo commits like any import; an MCP server installs into settings. */
  candidates?: { path: string; name: string; kind: string }[]; install?: 'tool' | 'skill' | 'mcp' | 'collection'; server?: McpServerConfig; repo?: { full_name: string; stars: number | null; repo_url: string; license?: string | null; updated_at?: string | null; archived?: boolean };
}
interface ServerPreview {
  contract_version: number; name?: string; kind: string; description?: string; warnings?: string[];
  errors?: {code:string;message:string;retryable:boolean}[]; can_import: boolean; preview_token?: string | null;
  descriptor?: string; files?: {path:string;bytes:number;sha256:string}[]; signature_verified?: boolean;
}
interface RegistryPreview extends ServerPreview {
  candidates?: { path: string; name: string; kind: string }[];
  install?: string; server?: McpServerConfig | null; can_install?: boolean;
  repo?: { full_name: string; stars: number | null; repo_url: string; license?: string | null; updated_at?: string | null; archived?: boolean };
}
const capabilities: ImportCapabilities = { formats: ['skill.md', 'tool.md', 'zip', 'adpkg'], sources: ['text', 'url', 'folder', 'registry'], maxBytes: 2 * 1024 * 1024 }
async function folderBody(files: File[]) {
  if (!files.length || files.length > 128) throw new Error('Choose a folder containing 1–128 files.')
  if (files.reduce((total,file)=>total+file.size,0) > capabilities.maxBytes) throw new Error('Folder content exceeds 2 MiB.')
  return {files: await Promise.all(files.map(async file => {
    const bytes = new Uint8Array(await file.arrayBuffer())
    let binary = ''
    for (const byte of bytes) binary += String.fromCharCode(byte)
    return {path:file.webkitRelativePath || file.name,content_base64:btoa(binary)}
  }))}
}
function fromServer(result: ServerPreview, fallbackName = 'Package validation'): ImportPreview {
  if(result.contract_version !== 1 || !['skill','tool'].includes(result.kind)) throw new Error('Unsupported import response. Update the backend before retrying.')
  const errors=result.errors ?? []
  return {name:result.name ?? fallbackName,kind:result.kind,description:result.description ?? '',
    warnings:[...(result.warnings ?? []),...errors.map(e=>`${e.message} (${e.code})`),...(result.signature_verified ? ['Signature verified. Signed package installation is unavailable because its permissions cannot be enforced.'] : []),'New imports are disabled and assigned scope. Review before enabling.'],
    duplicate:errors.some(e=>e.code==='duplicate'), actions:result.can_import === true && !!result.preview_token && errors.length===0 ? ['create'] : [],
    token:result.preview_token ?? undefined, descriptor:result.descriptor,files:result.files,
  }
}
export const extensionImporter = {
  capabilities: (): Promise<ImportCapabilities> => Promise.resolve(capabilities),
  preview: async (source: ImportSource, _caps: ImportCapabilities, signal: AbortSignal): Promise<ImportPreview> => {
    const init = 'file' in source
      ? {body:source.file,headers:{'Content-Type':'application/octet-stream','X-Import-Filename':source.file.name}}
      : {body:JSON.stringify('files' in source ? await folderBody(source.files) : 'text' in source ? {...source,filename:descriptorFilename(source.text)} : source)}
    if (typeof init.body === 'string' && new TextEncoder().encode(init.body).length > 3 * 1024 * 1024) throw new Error('Encoded request exceeds 3 MiB. Choose smaller content.')
    signal.throwIfAborted()
    return fromServer(await request<ServerPreview>('/api/skills/import/preview', {method:'POST',signal,...init}))
  },
  commit: async (preview: ImportPreview, action: string): Promise<string> => {
    if(action !== 'create' || !preview.actions.includes(action) || !preview.token || preview.install === 'mcp') throw new Error('Review the source again before importing.')
    const result=await request<{contract_version:number;enabled:boolean;status:string;kind:string;record:{name?:string;slug?:string};notification_pending?:boolean}>('/api/skills/import/commit',{method:'POST',body:JSON.stringify({preview_token:preview.token,approved:true})})
    if(result.contract_version!==1 || result.enabled!==false || result.status!=='installed') throw new Error('Import status is unknown. Check the catalogue before retrying.')
    return `Imported “${result.record.name ?? result.record.slug ?? preview.name}” as a disabled ${result.kind}. Review it in ${result.kind==='tool'?'Tools':'Skills'} before enabling.${result.notification_pending ? ' Notification delivery is pending.' : ''}`
  },
  /** GitHub + mcp.so, one list ranked by GitHub stars. Nothing is fetched from a result until it is reviewed. */
  registrySearch: async (query: string, source: RegistrySource, signal: AbortSignal, kind: RegistryKind = 'tool'): Promise<RegistrySearch> => {
    signal.throwIfAborted()
    const params = new URLSearchParams({ q: query, source, kind })
    const result = await request<RegistrySearch & { contract_version: number }>(`/api/tools/registry/search?${params}`, { method: 'GET', signal })
    if (result.contract_version !== 1 || !Array.isArray(result.results)) throw new Error('Unsupported registry response. Update the backend before retrying.')
    return result
  },
  /** A `TOOL.md` repository previews as a custom tool (committed like any import); anything else as an MCP server. */
  registryPreview: async (result: RegistryResult, signal: AbortSignal, kind: RegistryKind = 'tool', path = ''): Promise<ImportPreview> => {
    if (!result.repo_url) throw new Error('This entry has no GitHub repository to import from.')
    signal.throwIfAborted()
    const preview = await request<RegistryPreview>('/api/tools/registry/preview', { method: 'POST', signal, body: JSON.stringify({ repo_url: result.repo_url, kind, path }) })
    if (preview.contract_version !== 1) throw new Error('Unsupported registry response. Update the backend before retrying.')
    const repo = preview.repo ? { full_name: preview.repo.full_name, stars: preview.repo.stars, repo_url: preview.repo.repo_url, license: preview.repo.license, updated_at: preview.repo.updated_at, archived: preview.repo.archived } : undefined
    if (preview.install === 'collection') return { name: preview.name ?? result.name, kind: 'collection', description: preview.description ?? '', warnings: preview.warnings ?? [], duplicate: false, actions: [], install: 'collection', candidates: preview.candidates ?? [], repo }
    if (preview.install !== 'mcp') {
      const parsed = fromServer(preview, result.name)
      return { ...parsed, install: parsed.kind === 'skill' ? 'skill' : 'tool', repo }
    }
    const server = preview.server ?? undefined
    const descriptor = server ? JSON.stringify({ mcpServers: { [server.id]: { command: server.command, args: server.args, env: server.env } } }, null, 2) : undefined
    return {
      name: preview.name ?? result.name, kind: 'mcp', description: preview.description ?? '',
      warnings: [...(preview.warnings ?? []), 'The server is added disabled, with approval required. Review its command and environment in Settings ▸ MCP before enabling it.'],
      duplicate: false, actions: preview.can_install === true && !!preview.preview_token && server ? ['create'] : [],
      token: preview.preview_token ?? undefined, descriptor, install: 'mcp', server, repo,
    }
  },
  /** Adds the reviewed MCP server to settings, disabled. The token is single-use; never retry blindly. */
  installMcp: async (preview: ImportPreview): Promise<{ message: string; server: McpServerConfig }> => {
    if (preview.install !== 'mcp' || !preview.actions.includes('create') || !preview.token) throw new Error('Review the server again before installing.')
    const result = await request<{ contract_version: number; status: string; enabled: boolean; kind: string; record: McpServerConfig; notification_pending?: boolean }>('/api/tools/registry/install', { method: 'POST', body: JSON.stringify({ preview_token: preview.token, approved: true }) })
    if (result.contract_version !== 1 || result.enabled !== false || result.status !== 'installed' || !result.record?.id) throw new Error('Install status is unknown. Check Settings ▸ MCP before retrying.')
    return {
      message: `Added MCP server “${result.record.name ?? result.record.id}” (${result.record.id}), disabled. Fill in its environment and enable it in Settings ▸ MCP.${result.notification_pending ? ' Notification delivery is pending.' : ''}`,
      server: result.record,
    }
  },
}
