---
name: run_shell
title: Run shell
icon: 🖥️
group: shell
kind: builtin
---

# Run shell

Runs a shell command with the project workspace as the working directory and returns the exit code, stdout and stderr. The command gets its own process group, so a timeout kills the whole tree — nothing is left running in the background. Depending on `shell_backend` it runs on the host or inside a throwaway Docker container with only the workspace mounted.

## When to use it

- Real work on files: `git`, `grep`, `python3`, a build, a test run, a one-off script.
- Anything the file tools cannot express — recursive search, a diff, a bulk rename.
- `AGENTDESK_WORKSPACE` and `AGENTDESK_SKILLS_DIR` are in the environment, plus `AGENTDESK_SKILL_DIR` once a skill is loaded in this task.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `command` | string | yes | Shell command to run. |
| `timeout` | integer | no | Seconds before the command is killed (default 60). |

## Example

```json
{
  "tool": "run_shell",
  "arguments": {
    "command": "python3 -m pytest -q tests/test_importer.py",
    "timeout": 300
  }
}
```

## Cautions

- This is the sharpest tool in the box. In `risky` approval mode every call waits for the user, and they see the command.
- The default timeout is 60 seconds; raise it explicitly for a build or a test suite rather than letting it be killed.
- Output is truncated at about 8,000 characters — pipe noisy commands through `tail` or redirect to a file and read it.
- It is not a session: each call starts fresh, so `cd` and exported variables do not carry over. Chain with `&&` in one command.
- Never put a secret in the command line, and do not read credentials out of the environment.

*Available to: worker, lead, administrator.*
