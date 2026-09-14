---
name: wait_for_tasks
title: Wait for tasks
icon: ⏳
group: agents
kind: builtin
---

# Wait for tasks

Waits for submitted tasks and returns their current task objects. A timeout can return unfinished tasks; it does not cancel them.

## When to use it

- After `assign_task` returns task IDs, when their results are needed to continue.
- To collect several child results together while releasing the waiting task's scheduler slot.
- With `timeout: 0` to retrieve current task state without waiting.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `ids` | array of integer | yes | Between 1 and 100 task IDs accessible to the caller. Missing or inaccessible tasks are rejected. |
| `timeout` | number | no | Maximum wait in seconds; default 300. Clamped to 0–3,600 seconds. |

## Example

```json
{
  "tool": "wait_for_tasks",
  "arguments": {
    "ids": [41, 42],
    "timeout": 300
  }
}
```

Replace the example IDs with task IDs returned by successful submissions.

## Result

Returns a JSON string with the shape `{"tasks": [current task objects]}`. Inspect each task's status and available result before proceeding. Returned objects can include unfinished tasks when the timeout expires; the tool returning is not proof that all tasks succeeded.

## Cautions

- Waiting on the caller's own task or creating a dependency deadlock is rejected.
- The caller must have access to every requested task; missing and inaccessible tasks are errors.
- Timeout does not cancel child tasks. Wait again or inspect their state before assuming the work ended.
- This tool waits for existing tasks; it does not submit work or add dependency links.

*Available to: worker, lead, administrator.*
