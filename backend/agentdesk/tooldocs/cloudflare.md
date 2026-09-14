---
name: cloudflare
title: Cloudflare Pages
icon: ☁️
group: deploy
kind: builtin
---

# Cloudflare Pages

Host a built static website on Cloudflare Pages and manage its deployments and custom domains. Connect a Pages Edit API token and account ID in Settings → General. Agents never receive the token; workers operate their own project's link, while the Administrator can select a project.

## When to use it

Build and test a static site locally, check `status`, then link the intended Pages project and deploy a preview. Use deployment history to verify a completed upload. Production and custom domain changes use the normal approval gate.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `action` | string | yes | `status`, `projects`, `link`, `unlink`, `deploy`, `deployments`, `domains`, or `add_domain`. |
| `project_id` | integer | no | Administrator only; workers operate their own project. |
| `name` | string | no | Pages project name for link, or custom domain for add_domain. |
| `create` | boolean | no | Create a Pages project when linking (default false). |
| `directory` | string | no | Static output relative to the linked repo or workspace (default `dist`); use `.` for a plain HTML site. |
| `production` | boolean | no | Publish to production (default false; requires approval). |

## Example

```json
{"tool":"cloudflare","arguments":{"action":"link","name":"example-site","create":true,"directory":"dist"}}
```

## Cautions

- Call `deploy` only after the output is built and checked. Report the returned URL and status; refresh history for deployments still in progress.
- A custom domain needs DNS activation after it is added; `domains` reports its status.
- Uploads use official pinned Wrangler through npm, with lifecycle scripts disabled and credentials withheld during installation. Node 22+ and npm are required; first use downloads the pinned version.
- This uploader accepts static builds. Server-rendered apps/functions need separate Cloudflare adaptation.
- `unlink` removes only GrokPot's local link. A failed or uncertain upload does not establish the site's state; inspect deployment history before retrying.
- Existing Vercel hosting remains independently linked. Never paste API tokens into a tool call, repository or static site.
