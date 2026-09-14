---
name: delegate_task
title: Delegate a task
icon: 🤝
group: agents
kind: builtin
---

# Delegate a task

Gives another agent a task with a title and instructions, then waits for its result. Your status light shows that you are waiting on them. The delegated task appears in the UI like any other task, with its own transcript.

## When to use it

- A piece of the work belongs to someone else's specialism or ownership.
- You need a self-contained result — a file, a list, an answer — not a conversation.
- For a quick question, `send_message_to_agent` is cheaper.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `agent_name` | string | yes | The agent to give the task to, by name. |
| `title` | string | yes | Short title for the task, as it will appear in the UI. |
| `instructions` | string | yes | The whole brief: inputs with paths, the output, and the test for done. |

## Example

```json
{
  "tool": "delegate_task",
  "arguments": {
    "agent_name": "Writer",
    "title": "Draft the release notes",
    "instructions": "Read reports/changes.md and write reports/release-notes.md: one section per change, user-facing wording, no bullet longer than two lines."
  }
}
```

## Cautions

- The instructions are all they get — name the inputs (with paths), the output, and how you will judge it done.
- This blocks until they finish. Do not delegate something you could do in one step yourself.
- Do not delegate a task you were told to do yourself, and never delegate in a loop back to the agent that asked you.

*Available to: worker, lead, administrator.*
