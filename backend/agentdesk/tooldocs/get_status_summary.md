---
name: get_status_summary
title: Status summary
icon: 🚦
group: planning
kind: builtin
---

# Status summary

A short line per agent: its status light, what it is doing right now, and any schedules it has. The Concierge's answer to 'how are things going?'.

## When to use it

- The user asks what is happening, what everyone is up to, or whether something finished.
- Before relaying a request, to see whether the work is already under way.

## Parameters

Takes no parameters — call it with an empty `arguments` object.

## Example

```json
{
  "tool": "get_status_summary",
  "arguments": {}
}
```

## Cautions

- A summary, not a transcript. For what an agent actually did, relay to the Administrator.
- Read the lights before you answer: 🟡 usually means an agent is waiting on the *user*, not on the machine.

*Available to: lead, concierge.*
