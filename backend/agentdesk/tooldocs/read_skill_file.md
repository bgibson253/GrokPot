---
name: read_skill_file
title: Read skill file
icon: 📎
group: skills
kind: builtin
---

# Read skill file

Reads one of a skill's supporting files — a reference, a template, a script. Paths are relative to the skill's folder and cannot leave it. Up to 200 KB of text per file.

## When to use it

- `use_skill` listed a file that looks like the checklist, template or dataset you need.
- To read a script the skill ships before running it with `run_shell`.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `name` | string | yes | The skill's slug or name. |
| `path` | string | yes | Path relative to the skill folder. |

## Example

```json
{
  "tool": "read_skill_file",
  "arguments": {
    "name": "web-research",
    "path": "references/checklist.md"
  }
}
```

## Cautions

- Use the exact relative path `use_skill` listed; anything outside the skill folder is refused.
- Text only — an image in a skill folder needs `view_image`.

*Available to: worker, lead, administrator, concierge.*
