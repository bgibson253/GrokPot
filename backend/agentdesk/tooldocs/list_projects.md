---
name: list_projects
title: List projects
icon: 📋
group: planning
kind: builtin
---

# List projects

Lists every project with its status and the agents on it. Read-only and cheap, and the only way to get the `project_id` that most other planning tools need.

## When to use it

- First, when asked anything about 'the projects' — you need the ids before you can act on one.
- To find the project or agent a request is really about before changing anything.

## Parameters

Takes no parameters — call it with an empty `arguments` object.

## Example

```json
{
  "tool": "list_projects",
  "arguments": {}
}
```

## Cautions

- It is a summary: no plans, tasks or spend. Use `operate_agentdesk` with `get_project` for the detail.
- It is a snapshot; a long task may have moved on since you called it.

*Available to: administrator, concierge.*
