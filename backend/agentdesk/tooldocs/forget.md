---
name: forget
title: Forget
icon: 🗑️
group: memory
kind: builtin
---

# Forget

Deletes one memory by the id that `recall` or `list_memories` showed. Immediate and permanent.

## When to use it

- A memory has become false — the site changed, the preference was reversed, the constraint is gone.
- You stored a duplicate or something too trivial to carry.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `memory_id` | integer | yes | The id `recall` or `list_memories` showed for that memory. |

## Example

```json
{
  "tool": "forget",
  "arguments": {
    "memory_id": 42
  }
}
```

## Cautions

- There is no undo, and no confirmation. Check the id with `recall` or `list_memories` immediately before.
- Do not delete a memory just because it is inconvenient for the current task, or one the user clearly asked for.
- When a fact merely changed, `remember` with the same `key` is better — it replaces the entry and keeps the history tidy.

*Available to: worker, lead, administrator, concierge.*
