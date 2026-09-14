---
name: search_files
title: Search files
icon: 🔍
group: shell
kind: plugin
---

# Search files

Search workspace files with ripgrep using regular expressions or literal text. Optional ignore_case enables case-insensitive search. Respects ignore files and skips hidden files and directory symlinks. Limits each file to 100 matches, skips files larger than 2 MB, and limits line width to 500 columns. No matches is a successful empty result. Install ripgrep to provide rg.

## When to use it

Search workspace files with ripgrep using regular expressions or literal text.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `pattern` | string | yes | Regular expression or literal search text. |
| `path` | string | no | Workspace file or directory; defaults to dot. |
| `literal` | boolean | no | Match literal text instead of a regular expression. |
| `ignore_case` | boolean | no | Ignore letter case. |

## Example

```json
{
  "tool": "search_files",
  "arguments": {
    "pattern": "TODO",
    "path": ".",
    "literal": true
  }
}
```

## Cautions

Uses GrokPot's configured host or Docker shell backend and normal tool approval policy. File paths must resolve inside the project workspace. Commands receive separate arguments, a 30-second timeout and cancellation cleanup. Returned output is truncated at 16,000 characters (truncated JSON may need a narrower query). Utilities are optional external installations, not bundled binaries. Use cli_status to diagnose availability. Available to worker, lead and administrator agents.
