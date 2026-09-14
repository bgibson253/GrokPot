---
name: media_info
title: Media information
icon: 🎞️
group: shell
kind: plugin
---

# Media information

Inspect media format, duration, codecs and streams using ffprobe. Accepts a local workspace file. Returns JSON metadata. Network protocols are disabled; complex media may reference other local files under the shell backend permissions. Install FFmpeg to provide ffprobe.

## When to use it

Inspect media format, duration, codecs and streams using ffprobe.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `path` | string | yes | Workspace media file to inspect. |

## Example

```json
{
  "tool": "media_info",
  "arguments": {
    "path": "recording.wav"
  }
}
```

## Cautions

Uses GrokPot's configured host or Docker shell backend and normal tool approval policy. File paths must resolve inside the project workspace. Commands receive separate arguments, a 30-second timeout and cancellation cleanup. Returned output is truncated at 16,000 characters (truncated JSON may need a narrower query). Utilities are optional external installations, not bundled binaries. Use cli_status to diagnose availability. Available to worker, lead and administrator agents.
