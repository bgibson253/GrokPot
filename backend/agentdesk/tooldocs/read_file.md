---
name: read_file
title: Read file
icon: 📄
group: files
kind: builtin
---

# Read file

Reads a UTF-8 text file from the project workspace and returns its content, truncated at about 40,000 characters. Paths are relative to the workspace and cannot climb out of it.

## When to use it

- Before editing anything: read the file, then write it back whole.
- To check what a previous task or another agent left behind.
- For a picture rather than text — a screenshot, a chart, a scan — use `view_image`.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `path` | string | yes | Path relative to the project workspace. |

## Example

```json
{
  "tool": "read_file",
  "arguments": {
    "path": "notes/findings.md"
  }
}
```

## Cautions

- There is no partial read. A very large file arrives truncated, so split big outputs into several files when you write them.
- Binary files come back as replacement characters, not bytes.
- A path with `..` that would leave the workspace is refused.

*Available to: worker, lead, administrator.*
