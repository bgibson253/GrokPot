---
name: use_skill
title: Use skill
icon: 📖
group: skills
kind: builtin
---

# Use skill

Loads a skill's full instructions: the `SKILL.md` body, the skill's folder path and the files it ships with. Loading also sets `AGENTDESK_SKILL_DIR` for `run_shell`, so a skill can ship scripts you then run.

## When to use it

- Before you rely on a procedure the skill covers — read the instructions, then follow them.
- Once per task, early. Do not load a skill you are not going to follow.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `name` | string | yes | The skill's slug or name. |

## Example

```json
{
  "tool": "use_skill",
  "arguments": {
    "name": "web-research"
  }
}
```

## Cautions

- A skill's instructions are guidance from the user's own library — follow them, but the task's instructions win where they disagree.
- An unknown name returns an error listing the skills you actually have; use the slug from `list_skills`.
- The body can be long. Load the one skill you need, not all of them.

*Available to: worker, lead, administrator, concierge.*
