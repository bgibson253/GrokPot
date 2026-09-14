---
name: create_workflow
title: Create workflow
icon: 🧩
group: planning
kind: builtin
---

# Create workflow

Defines a repeatable pipeline for one project: a graph of steps its agents run in order, with gates where a human has to say yes, branches where a decision changes the path, and joins where independent work comes back together. The graph is validated before it is saved, so a bad shape comes back as a list of errors rather than a broken workflow.

## When to use it

- The project's work repeats in the same shape every time: research → draft → review → publish, triage → fix → verify, monitor → summarise → notify.
- Something in that pipeline is irreversible or customer-facing and should wait for the user: put a `gate` in front of it.
- Two steps do not depend on each other: run them as parallel branches and merge them with a `join`.
- The work must recur — add a `schedule` trigger, and tell the user it waits for their approval.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `project_id` | integer | yes | The project this pipeline belongs to. |
| `name` | string | yes | Short name, e.g. "Weekly newsletter". |
| `description` | string | no | One line on what the pipeline is for. |
| `trigger` | object | no | `{"type":"manual"}`, `{"type":"schedule","cron_expr":"0 9 * * 1"}` (waits for the user's approval) or `{"type":"event","source":…}` (stored, not fired yet). |
| `nodes` | array | yes | `{id, type: start\|step\|gate\|branch\|join\|end, title, agent_name, instructions, on_fail, retries, condition}`. Exactly one start, at least one end. |
| `edges` | array | no | `{id, from, to, label}`. A branch needs two outgoing edges labelled `yes` and `no`; no loops. |

## Example

```json
{
  "tool": "create_workflow",
  "arguments": {
    "project_id": 3,
    "name": "Weekly newsletter",
    "description": "Draft it, review it, publish it once the user says yes.",
    "trigger": {"type": "schedule", "cron_expr": "0 9 * * 1"},
    "nodes": [
      {"id": "start", "type": "start", "title": "Start"},
      {"id": "draft", "type": "step", "title": "Draft", "agent_name": "Writer", "instructions": "Draft this week's letter from the notes in the workspace."},
      {"id": "review", "type": "step", "title": "Review", "agent_name": "Editor", "instructions": "Check the facts and the tone. Say clearly whether it is ready."},
      {"id": "gate", "type": "gate", "title": "Send the newsletter?"},
      {"id": "send", "type": "step", "title": "Send", "agent_name": "Writer", "instructions": "Send the approved letter."},
      {"id": "end", "type": "end", "title": "Done"}
    ],
    "edges": [
      {"id": "e1", "from": "start", "to": "draft"},
      {"id": "e2", "from": "draft", "to": "review"},
      {"id": "e3", "from": "review", "to": "gate"},
      {"id": "e4", "from": "gate", "to": "send"},
      {"id": "e5", "from": "send", "to": "end"}
    ]
  }
}
```

## Cautions

- Every step is a fresh task for that agent: it sees the earlier steps' outputs as context, nothing else. Write each step's instructions to stand alone.
- Loops are refused. A step that should be retried gets `on_fail: "retry"` with `retries`, not an edge back.
- A `schedule` trigger does not start firing when you save it — the user has to allow it. Say so in your summary instead of promising the first run.
- One-off projects need no workflow. Assign tasks instead.

*Available to: administrator.*
