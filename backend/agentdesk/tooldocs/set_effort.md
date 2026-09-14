---
name: set_effort
title: Set effort
icon: 🎚️
group: agents
kind: builtin
---

# Set effort

In Auto effort mode, picks the reasoning effort for the current task without changing the agent's saved Auto setting. Only agents whose effort is `auto` see this tool. Choosing a level returns control to the runner, which resumes the original task at that effort; a selection is never a task result.

## When to use it

- At the start of a task in Auto mode, after reading the assignment: choose the lowest level that can complete it reliably.
- Mid-task only when the work turns out to need noticeably more (or less) reasoning than first assessed. Repeated identical selections do nothing; the runner stops after four changes in one task.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `level` | string | yes | The effort level to run at: `low`, `medium`, `high`, `xhigh` or `max`. |
| `reason` | string | yes | One short sentence on why this level fits the task (up to 500 characters). |

## Example

```json
{
  "tool": "set_effort",
  "arguments": {"level": "medium", "reason": "Multi-file change with tests; no deep algorithmic work."}
}
```

## Cautions

- Follow the tool result: when it says to return control, end the turn without finishing the task; the runner resumes it automatically at the selected effort.
- Do not answer the task and select effort in the same reply, and do not call `finish` with the selection note as the result.
- Higher effort costs more tokens and time; increase it for difficult reasoning, not for routine work.

*Available to: worker, lead, administrator, concierge (Auto effort only).*
