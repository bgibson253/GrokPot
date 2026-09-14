---
name: schedule_cron
title: Schedule
icon: ⏰
group: planning
kind: builtin
---

# Schedule

Gives an agent a recurring instruction on a 5-field cron expression (minute hour day-of-month month day-of-week). Each firing starts a fresh task with those instructions.

## When to use it

- The user asks for something regular: a weekly report, a nightly check, a Monday digest.
- For anything that should watch for a condition rather than be asked each time.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `agent_name` | string | yes | The agent that runs on this schedule, by name. |
| `cron_expr` | string | yes | e.g. '0 9 * * 1' or '*/15 * * * *'. |
| `instructions` | string | yes | What to do on every firing, written to stand alone. |

## Example

```json
{
  "tool": "schedule_cron",
  "arguments": {
    "agent_name": "Researcher",
    "cron_expr": "0 9 * * 1",
    "instructions": "Collect this week's competitor prices, compare them with last week's, and message the user only if something changed."
  }
}
```

## Cautions

- Every firing is a fresh task with no memory of the last one — write the instructions standalone, and use `remember` for anything that must carry over.
- Frequent schedules cost money on every run. Prefer `0 9 * * 1` over `*/15 * * * *` unless the user really asked for it.
- Say what to do when there is nothing to report; otherwise the user gets a message every week saying nothing changed.

*Available to: administrator.*
