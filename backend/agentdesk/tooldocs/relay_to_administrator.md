---
name: relay_to_administrator
title: Relay to the Administrator
icon: 📨
group: agents
kind: builtin
---

# Relay to the Administrator

The Concierge's one way to get work done: hand the user's request to the Administrator, restated faithfully, and wait for the answer to pass back to the user.

## When to use it

- Anything that needs work done, planned, changed or configured.
- Any question you cannot answer from what is already in front of you.
- Not for small talk or for something `get_status_summary` and `list_projects` already answer.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `request` | string | yes | The user's request, restated faithfully. |

## Example

```json
{
  "tool": "relay_to_administrator",
  "arguments": {
    "request": "The user wants a weekly competitor price report every Monday morning, emailed to them."
  }
}
```

## Cautions

- Restate the request, do not reinterpret it. Keep the user's own words for anything specific — names, numbers, deadlines.
- Include the context the Administrator cannot see, such as what the user said earlier in the conversation.
- It blocks while the Administrator works. Tell the user you are on it before a long relay.

*Available to: concierge.*
