---
name: run_workflow
title: Run workflow
icon: ▶️
group: planning
kind: builtin
---

# Run workflow

Starts one run of a workflow now and returns its run id. The run happens in the background: each step becomes a task for its agent, gates stop and ask the user, and the run's progress shows up live in the project's Workflows tab. This does not wait for the pipeline to finish.

## When to use it

- The user asks for the pipeline to run now, out of schedule.
- You have just defined a workflow and want to prove it works end to end.
- A run failed on something you have since fixed, and the whole pipeline should go again.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `workflow_id` | integer | yes | The workflow to start. |

## Example

```json
{
  "tool": "run_workflow",
  "arguments": {"workflow_id": 7}
}
```

## Cautions

- It returns as soon as the run is queued, so do not report the outcome — report that it started, and where the user can watch it.
- Each run spends money on every step. Do not start one to "check" a workflow you have already run.
- A run that reaches a gate sits there until the user answers; a paused agent holds its step in the queue.

*Available to: lead, administrator.*
