---
name: cloudflare
title: Cloudflare Pages
icon: ☁️
group: deploy
kind: builtin
---

# Cloudflare Pages

Host a built static website on Cloudflare. Connect a Pages Edit API token and account ID in Settings → General. Agents never receive the token.

## Parameters

- `action`: `status`, `projects`, `link`, `unlink`, `deploy`, `deployments`, `domains`, `add_domain`.
- `project_id`: Administrator only; workers operate their own project.
- `name`: Pages project name for link, or custom domain for add_domain.
- `create`: create a Pages project when linking (default false).
- `directory`: static build output, relative to the linked repo or project workspace (default `dist`). Use `.` for a plain HTML site.
- `production`: publish to production (default false; requires approval).

## Example

```json
{"action":"link","create":true,"directory":"dist"}
```

Build and test locally, then call `{"action":"deploy"}` for a preview. Report the returned URL and status. Refresh status for deployments still in progress. Production and custom domain changes use the normal approval gate. A domain needs DNS activation after it is added; `domains` reports its status.

Uploads reuse Cloudflare's official Wrangler 4.131.1 through npm, with lifecycle scripts disabled and credentials withheld during installation. Requires Node 22+ and npm; first use downloads the pinned version. Existing Vercel hosting remains independently linked. Server-rendered apps/functions need Cloudflare-specific adaptation and a separate Wrangler deployment; this uploader accepts static builds.

`unlink` removes only GrokPot's local link. A failed or uncertain upload is not proof the site is offline: inspect deployment history before retrying.
