---
name: list_workflows
title: List workflows
icon: 🧾
group: planning
kind: builtin
---

# List workflows

Lists the pipelines that exist, with each one's trigger, status, whether its schedule has been approved, how many times it has run and how the last run ended. This is how you find a workflow's id before running, updating or reporting on it, and how you answer "what runs automatically around here?".

## When to use it

- Before `update_workflow` or `run_workflow`, to get the right id.
- The user asks what pipelines a project has, or which of them are waiting for their approval.
- You are about to define a new workflow and want to check the project does not already have one that does the job.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `project_id` | integer | no | Only this project's workflows. Omit for every project. |

## Example

```json
{
  "tool": "list_workflows",
  "arguments": {"project_id": 3}
}
```

## Cautions

- `schedule_approved: false` means the schedule is not running yet — the user has to allow it. Say that plainly rather than implying the pipeline is live.
- The last run's status is a summary, not a report: read the run itself before telling the user why something failed.

*Available to: lead, administrator.*
