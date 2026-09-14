# Connected social providers

Verified against official documentation on 2026-09-14 UTC. These are implemented HTTP integrations using the existing async httpx client, encrypted social vault and mandatory public-action approval gate. Connecting verifies that a provider accepts the credentials and returns an account identifier; it does not certify the person's identity, guarantee write scopes, or authorize posting. No account is created at a provider.

| Provider | GrokPot actions | Connection and limits |
|---|---|---|
| X | Home timeline, mentions, text posts, replies, delete posts | Existing OAuth PKCE / API keys / user token. API access, scopes and usage limits apply. |
| Bluesky | Home timeline, mentions, text posts, replies, delete own posts | Existing app password; session renewal retained. No media upload. |
| Mastodon | Home timeline, mentions, text posts, replies, delete posts | Existing server + access token; server scopes and limits apply. |
| LinkedIn | Personal member text posts and delete posts | Paste an OAuth user access token from an app with OpenID Connect and Share on LinkedIn products, scopes `openid profile w_member_social`. Member id from `/v2/userinfo`; writes use REST Posts API version `202604`. No feed/mentions/replies, organization pages or media. The opaque member id is shown with display name; no fabricated profile link. |
| YouTube | Read recent top-level channel-related comments, reply to comments, delete comments the token may delete | Paste OAuth channel user access token. Enable YouTube Data API v3. `youtube.readonly` for reads or `youtube.force-ssl` for replies/deletion. `mine=true` identifies one channel. No video upload, mentions, community posts or standalone publishing. `read_timeline` explicitly means channel comments. |

New provider tokens are pasted through password inputs and encrypted in the same vault. They are not refreshed automatically; replace an expired token by removing and reconnecting the local account, then re-enable its agents. This does not delete the provider account. API keys alone cannot authenticate a YouTube channel. Provider error responses expose HTTP status and safe guidance, not arbitrary response bodies that may echo credentials. Unsupported actions fail before network access. Existing approval enforcement is unchanged, including when approval mode is off.

## Project creation

Content campaigns and Custom projects offer social connections automatically; every other starter has an opt-in social checkbox. Account setup is embedded in the dialog, preserving its draft. Accounts are unselected by default. Each checked account/agent pair grants access only to that newly created agent, preserving prior grants. The server validates the selected roster and accounts before creating a project, then writes all grants atomically before submitting first tasks. A vault lock/removal/storage failure between those steps returns a created project with an explicit setup warning and records the warning in its plan. It does not claim attachment or invite duplicate project creation.

Custom projects offer server-owned agent templates, let the user select and rename agents, and make the first selected agent the implementation lead. At least one unique name/key and a valid template are required. The existing six predefined teams and free-form Administrator planning API remain available.

## Official references

- [LinkedIn OpenID Connect and userinfo](https://learn.microsoft.com/en-us/linkedin/consumer/integrations/self-serve/sign-in-with-linkedin-v2)
- [LinkedIn API access and product scopes](https://learn.microsoft.com/en-us/linkedin/shared/authentication/getting-access)
- [LinkedIn REST Posts API](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/posts-api?view=li-lms-2026-04)
- [LinkedIn OAuth authorization code flow](https://learn.microsoft.com/en-us/linkedin/shared/authentication/authorization-code-flow)
- [YouTube channels.list, mine](https://developers.google.com/youtube/v3/docs/channels/list)
- [YouTube commentThreads.list](https://developers.google.com/youtube/v3/docs/commentThreads/list)
- [YouTube comments.insert](https://developers.google.com/youtube/v3/docs/comments/insert)
- [YouTube comments.delete](https://developers.google.com/youtube/v3/docs/comments/delete)
- [YouTube authentication](https://developers.google.com/youtube/v3/guides/authentication)

No new tool or dependencies were added. The existing `social_account` tool and httpx transport were extended; provider credentials remain backend-only. Provider integration tests use httpx.MockTransport, UI tests use a disposable in-process API and intercepted browser requests. No live provider credentials, posting or account creation were used for verification. LinkedIn API versions require maintenance before retirement; `202604` is a verified published version, not a dynamically guessed current month.
