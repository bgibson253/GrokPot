---
name: update_workflow
title: Update workflow
icon: 🪄
group: planning
kind: builtin
---

# Update workflow

Changes a workflow that already exists: rename it, rewrite its description, swap its trigger, pause or resume it, or replace its whole graph. Sending `nodes`/`edges` validates and replaces the graph and bumps the workflow's version, so the editor and the run history stay honest about what ran.

## When to use it

- A step turned out to belong to another agent, or its instructions were too vague.
- The pipeline needs a gate it did not have, or a branch that skips work that is no longer needed.
- The user asks for it to stop (or start) running on its schedule.
- Only send what you are changing; leaving a field out leaves it alone.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `workflow_id` | integer | yes | The workflow to change. |
| `name` | string | no | A new name. |
| `description` | string | no | A new one-line description. |
| `trigger` | object | no | A new trigger; a schedule you set here waits for the user's approval. |
| `nodes` | array | no | The full node list, replacing the old graph. |
| `edges` | array | no | The full edge list that goes with it. |
| `status` | string | no | `active`, `paused` or `draft`. |

## Example

```json
{
  "tool": "update_workflow",
  "arguments": {
    "workflow_id": 7,
    "name": "Weekly newsletter (v2)",
    "status": "paused"
  }
}
```

## Cautions

- `nodes` replaces the graph — send every node you want to keep, not only the new one.
- A graph that does not validate changes nothing; read the errors that come back and fix them.
- Changing a schedule takes the workflow's timer away until the user allows the new one.

*Available to: administrator.*
