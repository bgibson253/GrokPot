---
name: create_agent
title: Create agent
icon: 🧑‍💻
group: planning
kind: builtin
---

# Create agent

Creates an agent on a project with its role, system prompt, recommended model tier and a one-line rationale for that tier. `skills` attaches skill slugs at the same time. The first agent in a non-general project also serves as lead, retaining its implementation duties and configuration. No separate lead is required. `kind: "lead"` explicitly creates a lead only when the project has none; users can instead designate an existing agent from its right-click menu.

## When to use it

- Once the plan names a role with its own ownership and enough work to justify an agent.
- Default to one capable implementation agent. Add agents only for independent work that improves delivery; avoid creating a separate coordinator.
- Prefer few clear agents over many narrow ones — every extra agent is another prompt, another budget and another hand-off.

For every coder-requested helper, pass `parent_agent_id` with the owning coder's ID, including when the Administrator creates it on the coder's behalf.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `parent_agent_id` | integer | no | Owning coder ID for a subagent, in the same project. |
| `project_id` | integer | yes | The project to create the agent on. |
| `name` | string | yes | Short, distinct agent name — it is how other agents address it. |
| `role` | string | yes | One line: what this agent owns. |
| `kind` | string | no | `worker` (default) or `lead` for the Project Lead. |
| `system_prompt` | string | no | The agent's standing instructions: what it owns, what it must not touch, who it asks when blocked. |
| `recommended_tier` | string | yes | One of `frontier`, `standard`, `fast`, `local`. |
| `rationale` | string | yes | One line: why this tier. |
| `effort` | string | no | Reasoning effort: `low`, `medium`, `high`, `xhigh`, `max`, or empty for the model default. |
| `skills` | array of string | no | Slugs of the skills this agent should have (see your Skills list). |

## Example

```json
{
  "tool": "create_agent",
  "arguments": {
    "project_id": 3,
    "name": "Researcher",
    "role": "Collects competitor prices from published pages",
    "system_prompt": "You collect published prices. Always cite the URL and the date you saw it. Write data/prices.csv.",
    "recommended_tier": "standard",
    "rationale": "Routine extraction with cross-checking; no deep reasoning needed.",
    "skills": [
      "web-research"
    ]
  }
}
```

## Cautions

- The system prompt is the agent's whole identity — say what it owns, what it must not touch, and who it asks when blocked.
- `recommended_tier` is one of `frontier`, `standard`, `fast`, `local`; the rationale is shown to the user, so make it a real reason.
- Unknown skill slugs are dropped silently — check `list_skills` for the real ones first.
- A second `lead` on the same project, or any lead on a general project, is refused — the error says which.

*Available to: administrator.*
