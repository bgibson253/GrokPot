import "./cloudflare.css"
import { useState } from 'react'
import type { ComponentProps } from 'react'
import { DeployTab } from './DeployTab'
import { CloudflareDeployTab } from './CloudflareDeployTab'

export function HostingTab(props: ComponentProps<typeof DeployTab>) {
  const [provider, setProvider] = useState<'vercel' | 'cloudflare'>(props.project.cloudflare_project_name ? 'cloudflare' : 'vercel')
  return <>
    <div className="cf-row" style={{ marginBottom: 16 }}><label htmlFor={`hosting-${props.project.id}`}>Hosting provider</label>
      <select id={`hosting-${props.project.id}`} className="input" value={provider} onChange={(e) => setProvider(e.target.value as 'vercel' | 'cloudflare')}>
        <option value="vercel">Vercel</option><option value="cloudflare">Cloudflare Pages</option>
      </select>
    </div>
    {provider === 'vercel' ? <DeployTab {...props} /> : <CloudflareDeployTab project={props.project} onChanged={props.onChanged} onOpenSettings={() => props.onOpenSettings?.({ tab: 'general', focus: 'cloudflare' })} />}
  </>
}
