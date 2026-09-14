---
name: recall
title: Recall
icon: 💡
group: memory
kind: builtin
---

# Recall

Searches your memories — the user's global ones, your project's, and your own — and returns the best matches with their ids.

## When to use it

- At the start of a task, on the nouns in it: the client, the site, the file, the format.
- Before asking the user something you may already have been told.
- Before `remember`, to check whether you are about to store a duplicate.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `query` | string | yes | Words to look for. |
| `scope` | string | no | 'all' (default), 'global', 'project' or 'agent'. |
| `limit` | integer | no | How many to return (default 8). |

## Example

```json
{
  "tool": "recall",
  "arguments": {
    "query": "acme pricing page",
    "scope": "all",
    "limit": 8
  }
}
```

## Cautions

- It is a word search, not a question answerer — search the terms that would appear in the memory, not your whole question.
- Nothing found is a real answer: it means nobody told you, so ask or find out rather than inventing.
- The ids it returns are what `forget` takes.

*Available to: worker, lead, administrator, concierge.*
