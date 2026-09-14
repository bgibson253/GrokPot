---
name: query_json
title: Query JSON
icon: 🔢
group: shell
kind: plugin
---

# Query JSON

Filter, select and transform JSON with jq. Provide filter and exactly one of path (a workspace JSON file) or data (inline JSON, including null). jq expressions execute with the configured shell permissions. Install jq in the execution environment.

## When to use it

Filter, select and transform JSON with jq.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `filter` | string | yes | jq expression to evaluate. |
| `path` | string | no | Workspace JSON file; exclusive with data. |
| `data` | JSON | no | Inline JSON value; exclusive with path. |

## Example

```json
{
  "tool": "query_json",
  "arguments": {
    "filter": ".items | length",
    "data": {
      "items": [
        1,
        2
      ]
    }
  }
}
```

## Cautions

Uses GrokPot's configured host or Docker shell backend and normal tool approval policy. File paths must resolve inside the project workspace. Commands receive separate arguments, a 30-second timeout and cancellation cleanup. Returned output is truncated at 16,000 characters (truncated JSON may need a narrower query). Utilities are optional external installations, not bundled binaries. Use cli_status to diagnose availability. Available to worker, lead and administrator agents.
