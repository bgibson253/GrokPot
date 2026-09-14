---
name: write_file
title: Write file
icon: ✍️
group: files
kind: builtin
---

# Write file

Creates or overwrites a UTF-8 text file in the project workspace, making any missing parent folders on the way. Returns how many characters it wrote and where.

## When to use it

- For every deliverable. A file in the workspace outlives the task; text in your final report does not.
- To save intermediate work before a long step, so a retry does not start from nothing.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `path` | string | yes | Path relative to the project workspace. |
| `content` | string | yes | Full file content. |

## Example

```json
{
  "tool": "write_file",
  "arguments": {
    "path": "reports/week-12.md",
    "content": "# Week 12\n\nShipped the importer.\n"
  }
}
```

## Cautions

- It **overwrites** without warning and there is no undo. `read_file` first when the file may already exist.
- `content` is the whole file, not a patch — include the parts you are keeping.
- Writes stay inside the project workspace; an absolute path or `..` is refused.

*Available to: worker, lead, administrator.*
