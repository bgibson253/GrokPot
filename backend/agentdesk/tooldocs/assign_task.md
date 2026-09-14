---
name: assign_task
title: Assign task
icon: 📌
group: planning
kind: builtin
---

# Assign task

Submits a task to an agent by name and returns immediately. The task runs in the background when its dependencies, scheduler capacity and budget permit.

## When to use it

- To submit concrete work after the plan and agents exist.
- To order tasks with dependencies or group child tasks under a parent.
- To collect submitted results later, call `wait_for_tasks` with their task IDs. For a single delegated task that waits for its result, use `delegate_task`.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `agent_name` | string | yes | The agent receiving the task, by name. |
| `title` | string | yes | Short title for the task. |
| `instructions` | string | yes | The complete brief: inputs with paths, expected output, ownership and acceptance checks. |
| `depends_on` | array of integer | no | Task IDs that must finish before dispatch; default is empty. At most 100 unique IDs, all existing in the same project. Dependencies must not form a cycle. |
| `parent_task_id` | integer | no | Parent task in the same project. The caller task becomes the implicit parent only within the same project. A parent link alone does not impose an execution dependency. Cancelling a parent cancels its descendants. |
| `priority` | integer | no | Scheduling priority from -100 through 100; default 0. Lower values run first, then task ID. |
| `on_failure` | string | no | Dependency failure policy: `fail` (default) or `continue`. `continue` permits dispatch after failed or cancelled dependencies. |
| `budget_usd` | number | no | Nonnegative task dollar cap. Omitted inherits configured defaults at task creation; zero is an explicit zero budget. |
| `budget_tokens` | integer | no | Nonnegative task token cap. Omitted inherits configured defaults at task creation; zero is an explicit zero budget. |

## Example

```json
{
  "tool": "assign_task",
  "arguments": {
    "agent_name": "Researcher",
    "title": "Summarize collected prices",
    "instructions": "Read data/prices.csv after collection completes. Write a cited comparison to reports/prices.md. Verify each quoted price against the input and note missing values.",
    "depends_on": [41],
    "parent_task_id": 40,
    "priority": 0,
    "on_failure": "fail",
    "budget_usd": 2,
    "budget_tokens": 20000
  }
}
```

Here task 41 and parent task 40 must already exist in the receiving agent's project.

## Result

Returns a JSON string containing `task_id`, `agent` and `status: "started"`. The status means submitted; inspect task state or use `wait_for_tasks` to determine whether execution has begun or finished. Task state exposes `depends_on`, `parent_task_id` and computed `blocked_on`, along with priority and budget fields.

## Cautions

- Independent tasks can run concurrently. Assign one editor per file and make dependency ordering explicit.
- A parent link and a dependency serve different purposes; use `depends_on` when child work must wait.
- Budgets are captured at creation. Approval gates and scheduler limits can delay execution after submission.
- Unknown pricing can prevent calls with dollar caps. Native subscription turns with task caps are refused when their internal calls cannot honor the output bound.

*Available to: lead, administrator.*
