---
name: list_files
title: List files
icon: 🗂️
group: files
kind: builtin
---

# List files

Lists one directory in the project workspace, one entry per line, prefixed `d` for a directory and `f` for a file. Folders come first, then files, both alphabetically.

## When to use it

- First thing in a task that continues someone else's work — see what is already there.
- To confirm a write landed where you meant it to.
- To find the name of a file you only half-remember, instead of guessing at `read_file`.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `path` | string | no | Directory relative to the workspace (default '.'). |

## Example

```json
{
  "tool": "list_files",
  "arguments": {
    "path": "reports"
  }
}
```

## Cautions

- One level only — it does not recurse. Call it again on a subfolder, or use `run_shell` with `find` for a deep listing.
- An empty folder returns `(empty)`; a path that is not a directory is an error.
- Sizes and modification times are not shown; `run_shell` with `ls -la` gives you those.

*Available to: worker, lead, administrator.*
