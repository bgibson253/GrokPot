---
name: send_message_to_agent
title: Message an agent
icon: 💬
group: agents
kind: builtin
---

# Message an agent

Sends a message to another agent on this project (or to the Administrator) by name. With `wait_for_reply` — the default — you block until they answer and your status light shows that you are waiting on them; set it to false to leave a note and carry on.

## When to use it

- You need something only another agent knows: a decision they made, a schema they own, the shape of their output.
- To hand over a result they are waiting on, with `wait_for_reply: false`.
- When you want *work* done rather than an answer, use `delegate_task` instead.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `agent_name` | string | yes | The other agent's name, exactly as it appears on the project (or `Administrator`). |
| `message` | string | yes | What you are asking or telling them. One specific point. |
| `wait_for_reply` | boolean | no | Default true. |

## Example

```json
{
  "tool": "send_message_to_agent",
  "arguments": {
    "agent_name": "Researcher",
    "message": "Which pricing page did the $19 figure come from?",
    "wait_for_reply": true
  }
}
```

## Cautions

- `agent_name` must match an agent on this project (or the Administrator); a wrong name comes back as an error listing the real ones.
- A waiting call is a real block — two agents that each wait on the other both stall until the timeout.
- Ask one specific question. A vague message costs a full turn of theirs to interpret.

*Available to: worker, lead, administrator.*
