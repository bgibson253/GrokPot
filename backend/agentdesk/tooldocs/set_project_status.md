---
name: set_project_status
title: Set project status
icon: 🔁
group: planning
kind: builtin
---

# Set project status

Sets a project's status to `planning`, `active`, `paused` or `done`. `paused` stops its agents from picking up new work; `done` closes it out.

## When to use it

- `active` once the plan and the agents exist and work should start.
- `paused` when the user wants it held, or spending stopped, without losing anything.
- `done` when the goal is met — do this rather than leaving finished projects `active`.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `project_id` | integer | yes | The project to change. |
| `status` | string | yes | One of `planning`, `active`, `paused`, `done`. |

## Example

```json
{
  "tool": "set_project_status",
  "arguments": {
    "project_id": 3,
    "status": "active"
  }
}
```

## Cautions

- `paused` does not kill a task that is already running; it stops the next one from starting.
- Marking a project `done` does not delete anything, and `planning` on a running project is confusing — pick `paused` if you mean stop.
- Tell the user you changed it, and why.

*Available to: administrator.*
