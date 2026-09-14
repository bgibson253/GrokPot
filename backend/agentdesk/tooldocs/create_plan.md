---
name: create_plan
title: Create plan
icon: 🗺️
group: planning
kind: builtin
---

# Create plan

Records a plan version for a project: readable markdown for the user, plus structured JSON the app renders (summary, phases, agents with `recommended_tier` and a rationale, risks). Each call adds a version rather than replacing the last one.

## When to use it

- Right after `create_project`, before creating any agents.
- Again whenever the goal, the phases or the roster genuinely change — the history is the point.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `project_id` | integer | yes | The project this plan version belongs to. |
| `markdown` | string | yes | The plan as the user reads it: goal, out of scope, phases, roster, risks. |
| `json` | object | yes | Structured plan payload. |

## Example

```json
{
  "tool": "create_plan",
  "arguments": {
    "project_id": 3,
    "markdown": "## Goal\nTrack competitor prices weekly.\n\n## Phases\n1. Collect ...",
    "json": {
      "summary": "Weekly competitor price tracking.",
      "phases": [
        {
          "name": "Collect",
          "deliverables": [
            "data/prices.csv"
          ],
          "owner": "Researcher"
        }
      ],
      "agents": [
        {
          "name": "Researcher",
          "role": "Collects prices",
          "recommended_tier": "standard",
          "rationale": "Routine extraction, no deep reasoning."
        }
      ],
      "risks": [
        {
          "risk": "A site blocks us",
          "signal": "empty fetches",
          "fallback": "browser tool"
        }
      ]
    }
  }
}
```

## Cautions

- Every deliverable must be something you can point at — a file, an endpoint, a decision. Never 'work on X'.
- The markdown and the JSON must agree; the user reads one and the app renders the other.
- Give each agent exactly one owner-level responsibility, and keep the ownership from overlapping.

*Available to: administrator.*
