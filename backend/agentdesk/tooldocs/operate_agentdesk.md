---
name: operate_agentdesk
title: Operate GrokPot
icon: 🎛️
group: control
kind: builtin
---

# Operate GrokPot

The Administrator's control panel as a single tool: one `action` plus its `params`. It reads and changes GrokPot itself — settings, projects, agents, tasks, schedules, channels, skills, tools, memory, approvals, usage, MCP servers and backups. Every action returns compact JSON and never raises; `action: "help"` returns the full catalogue.

## When to use it

- `action: "status"` first, whenever the user asks how things are going.
- To reconfigure the program when asked: pause a project, retime a schedule, change a model, attach a skill, add a tool.
- `action: "help"` when you are unsure of an action's exact params.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `action` | string | yes | One action from the catalogue: `status`, `help`, `get_settings`, `list_projects`, `create_agent`, `assign_task`, `add_cron`, `list_tools`, `remember`, `backup` and the rest — `action: "help"` prints them all with their params. Local models (built-in llama.cpp): `local_status`, `local_install_engine`, `local_download` (`catalog_id`, or `repo` + `file`, or `url`), `local_start` (`model`, `pin?`), `local_stop` (`model?` — none stops every loaded model), `local_pin` (`model`, `pinned`), `local_delete_model` (`model`). Several local models can be loaded at once, one server each, within the pool's memory budget; `local_status` lists the running `servers` and the pool usage. Vercel: `vercel_status` (`project_id?`), `link_vercel` (`project_id`, `vercel_project?`, `create?`, `name?`), `unlink_vercel` (`project_id`), `deploy` (`project_id`, `production?`), `list_deployments` (`project_id`), `promote` and `rollback_deployment` (`project_id`, `deployment_id`). Import from other agent tools: `import_sources`, `import_scan` (`source` = `claude_code`, `codex`, `openclaw`, `hermes` or `folder`, `path?`), `import_preview` (`source`, `candidate_id`), `import_run` (`source`, `candidate_ids`, `options?` with `workspace`, `sessions`, `messages_per_session`, `memory`, `skills`, `cron`, `mcp`, `personal`), `import_describe` (`text`, `name?`) for a pasted description (Grok Bot). |
| `params` | object | no | That action's own parameters, e.g. `{"agent_id": 7}`. Omit for an action that takes none. |

## Example

```json
{
  "tool": "operate_agentdesk",
  "arguments": {
    "action": "pause_agent",
    "params": {
      "agent_id": 7
    }
  }
}
```

## Cautions

- Destructive actions (`delete_*`, `local_delete_model`, `rollback`, `update_settings`, `start_channel`, `stop_channel`, `set_default_model`, `set_tier_model`, `promote`, `rollback_deployment`, and `deploy` with `production: true`) go through the approval gate — the user sees the action and decides.
- `deploy` returns at once with a `QUEUED` deployment; the build runs in the background — `list_deployments` shows its state and URL. A preview is free; production, `promote` and `rollback_deployment` change what the world sees and wait for the user.
- `local_install_engine` and `local_download` return at once and finish in the background; check `local_status` before telling the user a model is ready.
- `import_run` only creates — a project, its lead and agents, skills, memories, session transcripts — and returns at once with a `job_id`; the job runs in the background and the user sees its progress. Imported schedules wait for the user's approval like any `schedule_cron`, and imported MCP servers are added switched off. Nothing in the source tool is ever modified.
- Loading a model never unloads another unless the memory budget is full — then the least recently used idle, unpinned one is unloaded first. Pin the models a project relies on (`local_pin`) so they stay warm and start with GrokPot.
- API keys and other secrets can never be read or written here. Tell the user to set those in Settings.
- Deciding an approval is not an action. Only the user approves.
- Prefer the smallest change that does what was asked, then report exactly what you changed.
- An unknown action comes back as an error listing the valid ones — read it rather than guessing again.

*Available to: administrator.*

### Subagent ownership and tier changes

For `create_agent`, pass `parent_agent_id` when creating a helper on behalf of a coder. `update_agent` accepts `parent_agent_id` (null detaches it); only same-project worker parents and acyclic ancestry are valid. Existing helpers can be linked through this operation once their parent is verified. To change the effective tier model, set `recommended_tier` and `model: "auto"` together. This affects future task starts.
