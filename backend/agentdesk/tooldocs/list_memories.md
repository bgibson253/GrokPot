---
name: list_memories
title: List memories
icon: 🗒️
group: memory
kind: builtin
---

# List memories

Lists the memories available to you — global, your project's and your own — with their ids, scopes and keys. Optionally filtered to one scope.

## When to use it

- To see everything you are carrying, when a search term is not obvious.
- To audit before a clean-up, so `forget` gets the right ids.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `scope` | string | no | Optional scope filter. |

## Example

```json
{
  "tool": "list_memories",
  "arguments": {
    "scope": "project"
  }
}
```

## Cautions

- It can be long; `recall` with a query is usually the cheaper way in.
- Listing is read-only — nothing here changes what is in your prompt.

*Available to: worker, lead, administrator, concierge.*
