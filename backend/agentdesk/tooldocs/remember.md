---
name: remember
title: Remember
icon: 🧠
group: memory
kind: builtin
---

# Remember

Stores a durable fact, preference or lesson so later tasks — including tasks in other sessions — can use it. Memories are injected into the prompt of the agents in their scope, and `pinned` ones go to the top.

## When to use it

- The user states a preference or a constraint that will still be true next week.
- You learned something non-obvious the hard way: a site that needs the browser, a rate limit, the real name of a column.
- Re-use a `key` to correct something you stored earlier instead of adding a second, contradictory entry.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `content` | string | yes | The fact, in one or two sentences. |
| `key` | string | no | Optional short label; re-using it replaces that entry. |
| `scope` | string | no | Where to store it: 'auto' (default — your own agent scope, or global for the Concierge/Administrator), 'global' for the user's own preferences, 'project' for a fact about this project, or an explicit 'agent:<id>' / 'project:<id>'. |
| `tags` | array of string | no | Optional labels to make it easier to find with `recall`. |
| `pinned` | boolean | no | Pin it to the top of every prompt. |

## Example

```json
{
  "tool": "remember",
  "arguments": {
    "content": "The Acme pricing page needs the browser tool — web_fetch returns an empty shell.",
    "key": "acme-pricing-fetch",
    "scope": "project",
    "tags": [
      "scraping"
    ],
    "pinned": false
  }
}
```

## Cautions

- One or two sentences. A memory is in every future prompt, so long ones cost tokens forever.
- Nothing secret, and nothing that will be stale tomorrow — no passwords, no 'the build is currently red'.
- Pick the narrowest scope that is true: `project` for a project fact, `global` only for the user's own standing preferences.
- `pinned` is for the handful of things that must never be missed. Pinning everything pins nothing.

*Available to: worker, lead, administrator, concierge.*
