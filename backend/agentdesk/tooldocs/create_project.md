---
name: create_project
title: Create project
icon: 🆕
group: planning
kind: builtin
---

# Create project

Creates a project with a name and a goal and returns its `project_id`. The project starts in `planning` — creating it does not create a plan or any agents.

## When to use it

- The user asks for a body of work that will outlive one task and wants its own agents, budget and workspace.
- Then: `create_plan`, `create_agent` for each role, `assign_task` to start them.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `name` | string | yes | Short project name the user will recognise. |
| `goal` | string | yes | One paragraph in the user's terms, including how you will know it is done. |
| `general` | boolean | no | True for a bucket project with no Project Lead. Default false. |
| `vercel` | boolean | no | True to link the new project to Vercel right away (a Vercel project is created for it, git-connected when it has a repo). Best effort: a failure comes back as a note. Default false. |

| `cloudflare` | boolean | no | Create and link Cloudflare Pages hosting for this project; setup failures return a note. Default false. |

## Example

```json
{
  "tool": "create_project",
  "arguments": {
    "name": "Competitor pricing",
    "goal": "Track the published prices of our five closest competitors and report changes weekly."
  }
}
```

## Cautions

- Write the goal so 'done' is testable — it is what every agent's prompt is built from.
- One project per body of work. Do not open a second one for a follow-up question; assign a task to the existing agents.
- Check `list_projects` first: a near-duplicate project splits the history in two.
- `vercel: true` only makes sense for a website or web app, and only when Vercel is connected — otherwise the reply carries a note saying so.

*Available to: administrator.*
