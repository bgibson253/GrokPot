import { useState } from 'react'
import { entryKinds } from '../tools'
import type { ProjectStarterAgent, Skill, ToolCatalogue } from '../types'

export function ProjectAgentCapabilities({ agent, kind, skills, tools, onChange }: {
  agent: ProjectStarterAgent
  kind: 'lead' | 'worker'
  skills: Skill[]
  tools: ToolCatalogue
  onChange: (patch: Partial<ProjectStarterAgent>) => void
}) {
  const [query, setQuery] = useState('')
  const matches = (name: string, description?: string | null) => `${name} ${description ?? ''}`.toLowerCase().includes(query.toLowerCase())
  const toggle = (field: 'skills' | 'custom_tools' | 'disabled_tools', value: string, add: boolean) => {
    const current = agent[field] ?? []
    onChange({ [field]: add ? [...new Set([...current, value])] : current.filter((item) => item !== value) })
  }
  return <details>
    <summary>Choose skills and tools</summary>
    <input className="input" type="search" aria-label={`Search skills and tools for ${agent.name}`} placeholder="Search skills and tools…" value={query} onChange={(e) => setQuery(e.target.value)} />
    <div style={{ maxHeight: 320, overflowY: 'auto' }}>
      <h4>Skills</h4>
      {skills.filter((s) => matches(s.name, s.description)).map((skill) => <label className="check" style={{ display: 'flex' }} key={skill.slug} title={skill.description}>
        <input type="checkbox" checked={skill.enabled && (skill.scope === 'all' || agent.skills.includes(skill.slug))} disabled={!skill.enabled || skill.scope === 'all'} onChange={(e) => toggle('skills', skill.slug, e.target.checked)} />
        {skill.name}{!skill.enabled ? ' · disabled globally' : skill.scope === 'all' ? ' · all agents' : ''}
      </label>)}
      {!skills.length ? <p className="muted small">No skills installed.</p> : null}
      {agent.skills.filter((slug) => !skills.some((s) => s.slug === slug)).map((slug) => <label className="check" key={slug}><input type="checkbox" checked onChange={() => toggle('skills', slug, false)} />{slug} · unavailable, remove to continue</label>)}
      <h4>Built-in and connected tools</h4>
      <p className="muted small">Available tools start enabled. Global settings and service connections still apply.</p>
      {(tools.builtin ?? []).filter((tool) => {
        const kinds = entryKinds(tool)
        return (!kinds.length || kinds.includes(kind)) && matches(tool.name, tool.description)
      }).map((tool) => {
        const locked = (tools.disabled ?? []).includes(tool.name)
        return <label className="check" style={{ display: 'flex' }} key={tool.name} title={tool.description ?? ''}>
          <input type="checkbox" checked={!locked && !(agent.disabled_tools ?? []).includes(tool.name)} disabled={locked} onChange={(e) => toggle('disabled_tools', tool.name, !e.target.checked)} />
          {tool.name}{locked ? ' · disabled globally' : ''}
        </label>
      })}
      <h4>Custom tools</h4>
      {(tools.custom ?? []).filter((tool) => (!tool.kinds?.length || tool.kinds.includes(kind)) && matches(tool.name, tool.description)).map((tool) => <label className="check" style={{ display: 'flex' }} key={tool.slug} title={tool.description ?? ''}>
        <input type="checkbox" checked={tool.enabled !== false && (tool.scope === 'all' || (agent.custom_tools ?? []).includes(tool.slug))} disabled={tool.enabled === false || tool.scope === 'all'} onChange={(e) => toggle('custom_tools', tool.slug, e.target.checked)} />
        {tool.name}{tool.enabled === false ? ' · disabled globally' : tool.scope === 'all' ? ' · all agents' : ''}
      </label>)}
      {!tools.custom?.length ? <p className="muted small">No custom tools installed.</p> : null}
    </div>
  </details>
}
