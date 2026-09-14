---
name: social_account
title: Social account
icon: 📡
group: messaging
kind: builtin
---

# Social account

Read and act through the social-media accounts the user connected in Settings → Connected Accounts — X (Twitter), Bluesky, Mastodon, LinkedIn and YouTube behind one interface. Credentials stay encrypted in the social vault and are never returned; the tool only sees the accounts the user enabled for you. Reads run immediately. Posting, replying and deleting are public and irreversible, so every one of them waits for the user's approval before it runs, whatever the approval mode.

## When to use it

Use `list_accounts` first to learn the enabled accounts and their ids, inspect each account’s `actions` and `limitations`, then use only its supported actions. Draft the text yourself, then call `post` or `reply`; the user sees the exact text in the approval and may deny it. Use `delete_post` only for this account's own posts. Do not retry a denied or timed-out action without new instructions.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `action` | string | yes | `list_accounts`, `read_timeline`, `read_mentions`, `post`, `reply` or `delete_post`. |
| `account_id` | string | no | Connected account id from `list_accounts`; required for every action except `list_accounts`. |
| `text` | string | no | The post or reply text; required for `post` and `reply`. Respect the network's length limit (X 280, Bluesky 300, Mastodon usually 500). |
| `post_id` | string | no | The post to reply to or delete, as returned by reads or `post`: an X tweet id, a Bluesky `at://` URI, a Mastodon status id, a LinkedIn post URN, or a YouTube comment id. |
| `limit` | integer | no | How many recent posts to read (default 20). |

## Example

```json
{"tool":"social_account","arguments":{"action":"post","account_id":"3f9c1a2b7d4e5f60a1b2c3d4","text":"Release notes for v0.5 are up."}}
```

## Cautions

- The vault must be unlocked in Settings → Connected Accounts, and the account must be enabled for you there; otherwise the call fails.
- `post`, `reply` and `delete_post` always create an approval and wait for the user, even when approvals are switched off. A denied call returns `[denied by user]`; do not repeat it.
- Posts are public under the user's name. Never post credentials, private data or anything the task did not authorize.
- `delete_post` removes the post at the provider permanently; Bluesky only deletes this account's own `at://` posts.
- X API access and usage limits apply; provider errors report HTTP status and safe guidance without echoing provider response bodies.


## Provider capabilities

- LinkedIn: `post` publishes a personal member text post; `delete_post` deletes a post by its returned URN. No feed reads, mentions, replies, organization posting or media. Requires the provider app’s OpenID Connect + Share on LinkedIn products and `openid profile w_member_social` scopes. Pasted tokens are not automatically refreshed.
- YouTube: `read_timeline` returns recent top-level comments associated with the authenticated channel, **not videos or a home feed**. `reply` answers a top-level comment id; `delete_post` deletes a comment allowed by the token’s permissions. No mentions, standalone post, video upload or community publishing. Replies/deletion require `youtube.force-ssl`; pasted tokens are not automatically refreshed.
- Existing X, Bluesky and Mastodon support the five read/write actions with their original scopes and limits. Media uploads are not implemented.
- Enabled actions describe the implemented adapter, not a promise that the current token has every scope. A successful account connection does not authorize public actions. See `docs/connected-social-providers.md` for official references and setup.
