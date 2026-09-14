---
name: github
title: GitHub
icon: 🐙
group: github
kind: builtin
---

# GitHub

Talks to github.com over the REST API: list repositories, read and write issues, list and open pull requests, read a file at any ref, search code and check workflow runs. Every action except `list_repos` works on the repository linked to your project, so you normally pass only the action and its own parameters — supply `owner` and `name` when you need a different repository. Results come back as compact JSON with the fields that matter, not the raw API payload.

## When to use it

- Anything that lives on github.com rather than in the working copy: issues, pull requests, reviews, CI runs, the repository's own metadata.
- Open a pull request after `git` has pushed your branch: `create_pr` with `head` set to that branch.
- Read a file from another branch or another repository without cloning it (`get_file` with `ref`).
- For branches, commits, diffs and pushes in your own checkout, use `git` instead — it is faster and needs no network round trip.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `action` | string | yes | What to do: `list_repos`, `repo`, `list_issues`, `get_issue`, `create_issue`, `comment_issue`, `list_prs`, `get_pr`, `create_pr`, `merge_pr`, `list_branches`, `get_file`, `search_code`, `list_workflow_runs`. |
| `owner` | string | no | Repository owner. Defaults to the project's linked repository. |
| `name` | string | no | Repository name. Defaults to the project's linked repository. |
| `number` | integer | no | The issue or pull request number. |
| `title` | string | no | For `create_issue` / `create_pr`: the title. |
| `body` | string | no | Issue body, pull request description or comment text. |
| `labels` | array | no | For `create_issue`: labels to set. For `list_issues`: a label filter. |
| `state` | string | no | For `list_issues` / `list_prs`: `open` (default), `closed` or `all`. |
| `head` | string | no | For `create_pr`: the branch that holds your commits. |
| `base` | string | no | For `create_pr`: the target branch (default: the repository's own). |
| `draft` | boolean | no | For `create_pr`: open it as a draft. |
| `method` | string | no | For `merge_pr`: `merge` (default), `squash` or `rebase`. |
| `path` | string | no | For `get_file`: the path inside the repository. |
| `ref` | string | no | For `get_file`: a branch, tag or commit. |
| `query` | string | no | For `list_repos`: a name/description filter. For `search_code`: the search itself. |
| `limit` | integer | no | How many rows to return (10-50 depending on the action, 100 max). |

## Example

```json
{
  "tool": "github",
  "arguments": {
    "action": "create_pr",
    "title": "Cache the importer's schema lookups",
    "body": "Cuts a 40 s import to 6 s. Tests added in tests/test_importer.py.",
    "head": "perf/importer-cache"
  }
}
```

## Cautions

- `merge_pr` asks the user for approval and cannot be undone by another tool call — open the pull request and let a person merge it unless you were explicitly told to merge.
- Issues and comments are public in a public repository, and they notify people. Write them as if a stranger will read them, and never paste secrets, tokens or customer data.
- The token is the user's, with `repo` scope: everything you do is attributed to them. Only touch repositories the task is about.
- `get_file` refuses anything over 200 KB and returns text, not binaries; clone the repository and use `read_file` for anything larger.
- Requires a GitHub token in Settings. Without one the tool is not offered at all, and the project's repository has to be linked before the defaults work.

*Available to: worker, lead, administrator.*
