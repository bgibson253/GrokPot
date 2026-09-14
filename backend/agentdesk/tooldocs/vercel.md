---
name: vercel
title: Vercel
icon: 🔺
group: deploy
kind: builtin
---

# Vercel

Deploys the project to Vercel and manages what is there: preview and production deployments, their build logs, environment variables and domains. A project with a linked GitHub repository deploys from git; anything else deploys its folder straight through the REST API — files hashed and uploaded, no Vercel CLI and no Node on PATH needed. Every action works on the calling agent's own project (the Administrator passes `project_id`), and results come back as compact JSON: the deployment's state, URL and, when it failed, the last build-log lines.

## When to use it

- The project produces a website or a web app and the user wants to see it: `deploy` publishes a preview and returns its URL — put the URL in your report.
- Something did not build: `logs` shows the last 100 build-log lines of a deployment.
- The user wants it live: `deploy` with `production: true`, or `promote` a preview that is already good. Both wait for the user's approval.
- The app needs a secret or a config value at build or run time: `env_set` (the value is stored encrypted and never shown again).
- `status` first when you are unsure whether the project is linked; `link` (or a plain `deploy`, which links by creating a Vercel project) when it is not.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `action` | string | yes | What to do: `status`, `deploy`, `deployments`, `logs`, `cancel`, `promote`, `rollback`, `env_list`, `env_set`, `env_remove`, `domains`, `add_domain`, `link`. |
| `project_id` | integer | no | The GrokPot project. Only the Administrator needs it — project agents use their own. |
| `production` | boolean | no | For `deploy`: ship to production instead of a preview (asks the user). |
| `source` | string | no | For `deploy`: `auto` (default — git when the Vercel project is connected to the repo, else the folder), `git` or `files`. |
| `ref` | string | no | For `deploy` from git: the branch or commit (default: the project's branch). |
| `wait` | boolean | no | For `deploy`: wait for the build to finish (default true, up to 10 minutes) and report the final state. |
| `deployment_id` | integer | no | For `logs` / `cancel` / `promote` / `rollback`: the deployment id from `deployments`. |
| `limit` | integer | no | For `deployments`: how many rows (default 10, 50 max). |
| `key` | string | no | For `env_set` / `env_remove`: the variable name. |
| `value` | string | no | For `env_set`: the value. Stored encrypted on Vercel; the transcript keeps `[redacted]`. |
| `targets` | array | no | For `env_set`: any of `production`, `preview`, `development` (default all three). |
| `name` | string | no | For `add_domain`: the domain. For `link` with `create`: the Vercel project name. |
| `vercel_project` | string | no | For `link`: an existing Vercel project id or name. |
| `create` | boolean | no | For `link`: create a Vercel project for this project (the default when no `vercel_project` is given). |

## Example

```json
{
  "tool": "vercel",
  "arguments": {
    "action": "deploy",
    "production": false,
    "wait": true
  }
}
```

## Cautions

- `deploy` with `production: true`, `promote`, `rollback` and `env_set` ask the user for approval and cannot be undone by a rollback of the workspace — deploy previews freely, ship to production only when told to.
- One deployment per project runs at a time from GrokPot; a second `deploy` while one is building is refused — `cancel` it or wait.
- A folder deploy uploads everything under the deploy root except Vercel's default ignores (`.git`, `node_modules`, `.next`, …) and whatever `.vercelignore` lists; keep secrets out of the folder, and never put a `.env` file in a static site.
- Never echo an environment variable's value back — not in a report, not in a message. `env_list` deliberately returns names and targets only.
- Requires a Vercel token in Settings → General → Connect Vercel. Without one the tool is not offered at all.

*Available to: worker, lead, administrator.*
