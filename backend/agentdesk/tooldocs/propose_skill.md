---
name: propose_skill
title: Propose skill
icon: 🧪
group: skills
kind: builtin
---

# Propose skill

Proposes a reusable skill after a task that needed a non-obvious repeatable procedure. The user reviews it before any agent gets it (unless they turned on auto-accept), so this is a suggestion, not a write.

## When to use it

- You worked out a procedure that would take someone else an hour to rediscover, and it will recur.
- At the *end* of the task, once the procedure has actually worked.
- Never for a one-off, or for something the model already knows how to do.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `name` | string | yes | Short skill name, e.g. 'Release checklist'. |
| `description` | string | yes | One line: when to use it. |
| `body` | string | yes | The SKILL.md body in markdown: when to use this, how to do it step by step, and a short checklist. |
| `rationale` | string | no | One line: why this is worth keeping. |

## Example

```json
{
  "tool": "propose_skill",
  "arguments": {
    "name": "Competitor price extraction",
    "description": "How to pull a comparable price out of any of the five tracked pricing pages.",
    "body": "## When to use this\n...\n## How to do it\n1. ...\n## Checklist\n- [ ] ...",
    "rationale": "Each site hides its real price differently; this took three attempts to get right."
  }
}
```

## Cautions

- The body is a `SKILL.md`: when to use it, numbered steps, then a short checklist. Write it for a stranger.
- One proposal per task at most. A pile of thin skills makes the library useless.
- Do not put secrets, URLs behind a login, or project-specific ids in a skill — those belong in `remember`.

*Available to: worker, lead, administrator, concierge.*
