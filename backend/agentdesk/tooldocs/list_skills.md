---
name: list_skills
title: List skills
icon: 🎓
group: skills
kind: builtin
---

# List skills

Lists the skills available to you — name, slug and one line on what each is for. It does not load any of them; `use_skill` does that.

## When to use it

- At the start of a task of a kind you might have a procedure for: research, review, writing, planning.
- Before `use_skill`, to get the right slug rather than guessing at a name.

## Parameters

Takes no parameters — call it with an empty `arguments` object.

## Example

```json
{
  "tool": "list_skills",
  "arguments": {}
}
```

## Cautions

- The descriptions are only a hint at when to use a skill — the actual instructions come from `use_skill`.
- It lists only what is attached to you plus the skills scoped to everyone; it is not the full library.

*Available to: worker, lead, administrator, concierge.*
