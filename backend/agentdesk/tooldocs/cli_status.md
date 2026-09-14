---
name: cli_status
title: CLI availability
icon: 🧰
group: shell
kind: plugin
---

# CLI availability

Check ripgrep, jq and ffprobe versions in the configured shell backend. Runs each version command with a 30-second timeout. Reports missing tools individually. A host installation does not make a utility available inside Docker.

## When to use it

Check ripgrep, jq and ffprobe versions in the configured shell backend.

## Parameters

Takes no parameters.

## Example

```json
{
  "tool": "cli_status",
  "arguments": {}
}
```

## Cautions

Uses GrokPot's configured host or Docker shell backend and normal tool approval policy. File paths must resolve inside the project workspace. Commands receive separate arguments, a 30-second timeout and cancellation cleanup. Returned output is truncated at 16,000 characters (truncated JSON may need a narrower query). Utilities are optional external installations, not bundled binaries. Use cli_status to diagnose availability. Available to worker, lead and administrator agents.
