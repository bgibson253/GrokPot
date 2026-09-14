---
name: finish
title: Finish
icon: ✅
group: agents
kind: builtin
---

# Finish

Ends the current task and records `result` as its outcome. Optional — a plain text answer with no tool call finishes the task just the same. This tool can never be switched off: without it an agent could not stop.

## When to use it

- The task is done, or you have established that it cannot be done.
- As the last call of a task, once every file you promised has actually been written.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `result` | string | yes | Your final report. |

## Example

```json
{
  "tool": "finish",
  "arguments": {
    "result": "Wrote reports/week-12.md. Shipped the importer (3 of 4 sources); Salesforce is blocked on credentials."
  }
}
```

## Cautions

- The result is what the user and the Administrator read — lead with the outcome, name every file you created by path, then the open items.
- Do not finish with a promise. Anything you said you would produce must exist before you call this.
- Say plainly when you failed, with the reason and what you tried. A confident-sounding empty result is worse than an honest failure.

*Available to: worker, lead, administrator, concierge.*
