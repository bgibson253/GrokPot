---
name: git
title: Git
icon: 🌿
group: github
kind: builtin
---

# Git

Runs git on your project's working copy, which is cloned at `repo/` inside the workspace. One action per call: `status`, `pull`, `checkout`, `diff`, `log`, `add`, `commit`, `push`, `branches` and `clone`. Because the clone sits in the workspace, `read_file`, `write_file` and `run_shell` already reach the same files as `repo/src/...` — this tool is for the version control around them, and it returns compact JSON (branch, ahead/behind, dirty flag, last commit) rather than raw git output.

## When to use it

- Start work: `checkout` with `create: true` for a branch named after the task, never straight onto the default branch.
- Finish a piece of work: `add`, then `commit` with a message that says why, then `push`, then open a pull request with the `github` tool.
- Check where you are before and after editing: `status` for the branch and the dirty flag, `diff` to see exactly what you changed, `log` for what came before.
- `clone` when the repository has not landed yet (the link was just made, or the background clone failed).

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `action` | string | yes | What to do: `status`, `pull`, `checkout`, `diff`, `log`, `add`, `commit`, `push`, `branches`, `clone`. |
| `branch` | string | no | For `checkout` (and `clone`): the branch name. |
| `create` | boolean | no | For `checkout`: create the branch instead of switching to an existing one. |
| `staged` | boolean | no | For `diff`: show what is staged rather than the working tree. |
| `path` | string | no | For `diff`: limit it to one file or folder. |
| `paths` | array | no | For `add`: the paths to stage (`["."]` for everything). |
| `message` | string | no | For `commit`: the commit message. |
| `n` | integer | no | For `log`: how many commits (default 20, max 100). |
| `set_upstream` | boolean | no | For `push`: also set origin as this branch's upstream (default true). |
| `url` | string | no | For `clone`: the repository to clone (default: the project's linked one). |

## Example

```json
{
  "tool": "git",
  "arguments": {
    "action": "commit",
    "message": "Cache schema lookups in the importer\n\nThe per-row round trip dominated a 40 s import."
  }
}
```

## Cautions

- `push` waits for the user's approval in `risky` mode, and force pushing is refused outright — history on the remote is never rewritten.
- Commit small and often, and push only when the task asks for it or the user says so. A branch nobody asked for is cheap; a surprise push is not.
- `pull` only fast-forwards. If the branch has diverged it fails and says so rather than quietly making a merge commit.
- Commits are attributed to "GrokPot" with the connected account's no-reply address unless the repository already has an identity configured.
- The project must have a repository linked. If it does not, the error says so — ask the user to link one from the project's Repo tab.
- Never commit generated junk, dependency folders or anything with a credential in it. Check `status` before `add`.

*Available to: worker, lead, administrator.*
