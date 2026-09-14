---
name: ask_administrator
title: Ask the Administrator
icon: 🙋
group: agents
kind: builtin
---

# Ask the Administrator

Asks the Administrator a question about scope, priorities or the plan, and waits for the answer. Worker agents only — it is the escalation path when the instructions do not settle something.

## When to use it

- The instructions are ambiguous in a way that changes what you would produce.
- You have found something that makes the plan wrong, and want a decision before spending more.
- You are blocked on access, a missing input, or a conflict with another agent's work.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `question` | string | yes | The decision you need, with the options you can see and your recommendation. |

## Example

```json
{
  "tool": "ask_administrator",
  "arguments": {
    "question": "The spec asks for CSV export but the data has nested rows. Flatten them, or ship JSON instead?"
  }
}
```

## Cautions

- Ask once, with the options and your recommendation — not an open 'what should I do?'.
- It blocks, and the Administrator may itself be busy. Do not use it for anything you can settle by reading a file.
- Do not ask for approval to run a risky command; that is the approvals system's job, not the Administrator's.

*Available to: worker, lead.*
