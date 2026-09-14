---
name: email_account
title: Email account
icon: 📬
group: browser
kind: builtin
---

# Email account

Use email logins saved in the Emails tab without reading their passwords. Logins are encrypted on disk and filled directly into masked inputs on the provider's HTTPS site. The email creation agent can also manage unfinished signups and record verified completion.

## When to use it

Use `list` to find a completed account shared with or assigned to the current agent, open the returned provider login page with `browser`, and use `fill`. Accounts added manually can come from any provider; their saved `login_url` is the only HTTPS origin where credentials may be filled. The email creation agent also sees Proton and Gmail drafts, handles signup autonomously and reports unavoidable blockers.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `action` | string | yes | `list`, `fill`, `rename`, `blocked` (autonomous signup cannot continue), `complete`, or legacy `needs_user` (treated as `blocked`). |
| `account_id` | string | no | Saved record id from `list`; required except for `list`. |
| `username` | string | no | Replacement username for an unfinished signup; used by `rename`. Omit it to have GrokPot append a numeric suffix to the current name (the usual way to handle a "taken" username). |
| `reason` | string | no | For `blocked` or legacy `needs_user`: the exact blocker shown to the user (for example `CAPTCHA`, `phone verification`). |
| `verified_username` | string | no | Exact email address verified inside the signed-in inbox; required by `complete`. |
| `fields` | object | no | Map `username` (local part), `email` (full address), `password`, or `confirm_password` to unique CSS input selectors for `fill`. Inputs inside provider iframes are found by the same selector; only visible inputs count. |

## Example

```json
{"tool":"email_account","arguments":{"action":"list"}}
```

## Cautions

- The vault must be unlocked in Emails. Sharing can be revoked there. Other agents see only completed accounts shared with everyone or assigned specifically to them.
- Passwords are never returned. Do not use ordinary browser typing, logs, memory or files for passwords.
- Filling is restricted to `https://accounts.google.com` for created Gmail accounts, `https://account.proton.me` (plus its `account-api.proton.me` username iframe) for created Proton accounts, or the exact `login_url` saved with a manually added account. Password inputs must remain masked. Filling does not submit forms.
- Only the email creation agent can rename a draft, record a checkpoint or refusal, or complete a signup. `complete` is checked: the open page must be the provider inbox and must show the exact saved address, or it is refused. Until then the signup stays an unfinished attempt and never appears as an account.
- The browser runs headless: no window opens on the user's screen. Try the saved preferred username first. When the provider reports it is taken, call `rename` without a username to append a numeric suffix, fill it again and resubmit. Skip optional personal or recovery fields. Use only authorized resources for provider-supported verification. Record any CAPTCHA, phone/SMS, email-code, QR, 2FA, unavailable identity detail or provider refusal with `blocked` and a short `reason`, without requesting user input. Never bypass provider verification or invent identity details.
