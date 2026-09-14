> Status: Design specification; implementation status requires release evidence.
> Authority: Later file wins on mentioned topics: SPEC-v3.md > SPEC-v2.md > SPEC.md.
> Index: See [SPEC-INDEX.md](SPEC-INDEX.md) for precedence and version history.

# GrokPot v2 — additions to SPEC.md

Everything in SPEC.md stays. This document adds: many more model providers with live discovery, "auto" tier mode, messaging channels with per-agent binding, approval gates, cost/token tracking, MCP tool servers, and UI changes. Backend work is split into two streams with disjoint file ownership (Stream A = providers/cost, Stream B = channels/approvals/MCP); shared files each stream may touch are listed explicitly.

## A. Providers & models (Stream A)

### A1. Provider list
| id | kind | base URL (default) | key setting | model discovery |
|---|---|---|---|---|
| anthropic | native SDK | — | `anthropic_api_key` | `GET https://api.anthropic.com/v1/models` |
| openai | native SDK | — | `openai_api_key` | `GET /v1/models` |
| openrouter | openai-compatible | `https://openrouter.ai/api/v1` | `openrouter_api_key` | `GET /models` (returns id, name, pricing, context_length) |
| gemini | openai-compatible | `https://generativelanguage.googleapis.com/v1beta/openai` | `gemini_api_key` | `GET /models` |
| groq | openai-compatible | `https://api.groq.com/openai/v1` | `groq_api_key` | `GET /models` |
| xai | openai-compatible | `https://api.x.ai/v1` | `xai_api_key` | `GET /models` |
| mistral | openai-compatible | `https://api.mistral.ai/v1` | `mistral_api_key` | `GET /models` |
| deepseek | openai-compatible | `https://api.deepseek.com/v1` | `deepseek_api_key` | `GET /models` |
| ollama | local, openai-compatible for chat | `http://localhost:11434` (`ollama_base_url`) | none | `GET /api/tags` |
| lmstudio | local, openai-compatible | `http://localhost:1234/v1` (`lmstudio_base_url`) | none | `GET /models` |
| custom | any openai-compatible | user-defined list `custom_providers: [{id, name, base_url, api_key}]` | per entry | `GET /models` (best effort) |
| mock | tests | — | — | static |

Implement ONE generic `OpenAICompatibleProvider(name, base_url_getter, api_key_getter, extra_headers)` in `providers/openai_compat.py` and instantiate it for openrouter/gemini/groq/xai/mistral/deepseek/lmstudio/custom (OpenRouter gets `HTTP-Referer: https://agentdesk.local` and `X-Title: GrokPot`). Keep the existing native Anthropic/OpenAI/Ollama providers. `registry.py` builds the provider map dynamically (custom providers are read from settings on each `get_provider` so adding one in Settings works without restart).

### A2. Settings additions (`config.py`, Stream A owns this file; Stream B appends its keys in a clearly marked block at the end of the class — coordinate by keeping fields alphabetised within each block)
```
openrouter_api_key, gemini_api_key, groq_api_key, xai_api_key, mistral_api_key, deepseek_api_key: str = ""
lmstudio_base_url: str = "http://localhost:1234/v1"
custom_providers: list[CustomProvider] = []      # {id (slug), name, base_url, api_key}
tier_models: dict[str, str] = {}                 # tier -> "provider:model", e.g. {"frontier":"anthropic:claude-opus-4-1", ...}
model_favorites: list[str] = []                  # "provider:model" pinned to the top of pickers
```
`redacted()` masks every `*_api_key` and custom provider keys. `PUT /api/settings` must accept the masked value `"***"` and keep the stored secret (do not overwrite with "***").

### A3. Live discovery + cache (`providers/catalog.py`)
- `async discover(provider_id, force=False) -> list[ModelInfo]` where `ModelInfo = {id, label, provider, context_length?, input_price_per_m?, output_price_per_m?, tags:[...]}`; per-provider 10-minute in-memory cache, persisted to `<data_dir>/models_cache.json` so the picker is instant on restart. Timeouts 5 s; unreachable → `[]` plus `error` string in the payload.
- Anthropic native listing; if it fails, fall back to a built-in static list. OpenAI listing filtered to chat-capable ids (exclude embeddings/tts/whisper/dall-e/moderation/realtime-audio-only).
- `GET /api/models` returns:
```
{ "default_model": str, "resolved_default": str, "tier_models": {...},
  "favorites": [...],
  "providers": [ { "id","name","kind":"cloud|local|custom","configured":bool,"reachable":bool|null,
                    "error":str|null, "needs":"api_key"|"base_url"|null, "signup_url":str|null,
                    "models":[ModelInfo...], "cached_at": iso|null } ... ] }
```
- `POST /api/models/refresh {provider?}` forces re-discovery. `POST /api/models/test {provider, model?}` sends a 1-token "ping" chat and returns `{ok, latency_ms, error?}`.
- `GET /api/providers/setup` returns a static setup guide per provider: `{id, name, signup_url, key_hint ("sk-ant-…"), steps:[...], free_tier: bool, notes}` — used by the Settings wizard.

### A4. Auto (tier) mode
- Agent `model` may be `"default"`, `"auto"`, or `"provider:model"`. `registry.resolve(spec, agent=None)`: `"auto"` → `settings.tier_models[agent.recommended_tier]`, falling back to `default_model` if the tier is unmapped. New agents created by the Administrator get `model="auto"` (was "default"). Agent payloads expose `resolved_model` accordingly and `model_mode: "auto"|"default"|"explicit"`.
- `settings.tier_models` defaults (used when empty): frontier → best configured provider's frontier, etc. Provide `providers/tiers.py` with `suggest_tier_models(models_payload) -> dict` that picks sensible defaults from configured providers (prefers anthropic, then openai, then openrouter; `local` prefers ollama's first model, then lmstudio).

### A5. Cost / token tracking (Stream A)
- `LLMReply` gains `usage: {input_tokens, output_tokens, cached_tokens?}` (each provider fills it when available; openai-compatible → `usage`, anthropic → `usage.input_tokens/output_tokens`).
- New ORM `Usage`: id, agent_id, project_id (nullable), task_id (nullable), provider, model, input_tokens, output_tokens, cost_usd (nullable), created_at. `agent_runner._run_loop` records one row per LLM call (owner: Stream A edits only the 3 lines around `provider.chat(...)` in agent_runner.py and adds a helper `runtime/usage.py: record(...)`).
- Pricing: `providers/pricing.py` with a static table `{ "provider:model": (input_per_m, output_per_m) }` for the known Anthropic/OpenAI/Groq/etc models plus OpenRouter's live `pricing` from discovery; unknown → cost null. Ollama/LM Studio → 0.
- Endpoints: `GET /api/usage/summary?window=24h|7d|30d|all` → `{total:{input,output,cost_usd,calls}, by_project:[{project_id,name,...}], by_agent:[{agent_id,name,project_id,...}], by_model:[...]}`; `GET /api/usage/agents/{id}?window=` and `GET /api/usage/projects/{id}?window=`. WS event `usage` `{agent_id, project_id, input_tokens, output_tokens, cost_usd}` after each call. `/api/state` agents include `usage_24h: {input, output, cost_usd}`.

## B. Channels, per-agent binding, approvals, MCP (Stream B)

### B1. Channel framework (`channels/base.py`, `channels/manager.py`)
```python
class Channel:  # one instance per configured channel account
    id: str            # "telegram", "discord", "slack", "whatsapp", "email", "imessage", "twilio_sms"
    label: str
    async def start(self) / stop(self)      # polling loops / gateway connections run as asyncio tasks in lifespan
    async def send(self, to: str, text: str) -> None
    status: "stopped|starting|running|error"; last_error: str|None
```
Inbound handling is common: `manager.handle_inbound(channel_id, sender_id, sender_name, text, thread_key)` → resolves the **binding** (see B2) → runs the target agent (Concierge by default via `concierge.handle_user_message(text, channel=channel_id)`; a bound worker agent via a task "Reply to <sender> via <channel>: <text>", the result is sent back) → `channel.send(reply)`. Long replies are split per channel limit (Telegram 4096, Discord 2000, Slack 4000, SMS 1500, iMessage 8000, email none). All inbound/outbound stored as `Message` rows with `channel` = channel id (extend `USER_CHANNELS` in `channels/chat.py` to include all channel ids — Stream B owns chat.py).

Channels:
- **telegram** (`python-telegram-bot` v21, long polling — no public URL needed). Settings: `telegram_bot_token`, `telegram_allowed_user_ids: list[str]` (empty = first user to message is auto-paired and stored; show pairing status). `/start` replies with the Concierge greeting; `/agent <name>` binds this chat to a project agent; `/concierge` unbinds; `/status` returns the status summary.
- **discord** (`discord.py`, gateway). Settings: `discord_bot_token`, `discord_allowed_user_ids`, `discord_channel_ids` (listen only there; empty = DMs only). Same slash-ish commands as text (`!agent`, `!concierge`, `!status`). Reply in thread/DM.
- **slack** (`slack_bolt` async with Socket Mode — no public URL). Settings: `slack_bot_token` (xoxb), `slack_app_token` (xapp), `slack_allowed_user_ids`. Responds to DMs and @mentions; replies in thread.
- **whatsapp** via Twilio: reuse `channels/twilio_sms.py` (`From` starts with `whatsapp:`), webhook `POST /api/channels/twilio/whatsapp`, settings `twilio_whatsapp_from` (e.g. `whatsapp:+14155238886` sandbox). Outbound via Twilio REST.
- **email** (`aioimaplib` or stdlib `imaplib` in a thread + `smtplib`): settings `email_imap_host, email_imap_port(993), email_smtp_host, email_smtp_port(587), email_address, email_password, email_allowed_senders, email_poll_seconds(60)`. Polls UNSEEN mail from allowed senders, replies with `Re:` threading (In-Reply-To), marks seen.
- **imessage** (macOS only): reads `~/Library/Messages/chat.db` (sqlite, read-only, poll every 3 s for `ROWID > last_seen` where `is_from_me=0`) and sends via `osascript -e 'tell application "Messages" to send "…" to buddy "<handle>" of (service 1 whose service type = iMessage)'`. Settings: `imessage_enabled`, `imessage_allowed_handles`. On non-macOS, `status="error", last_error="iMessage is only available on macOS"`. Note Full Disk Access is required for Terminal/Electron — the README and the UI hint must say so.
- Existing **twilio_sms** wrapped as a Channel too (webhook-driven; `start()` is a no-op) so it appears in the same list.

Endpoints: `GET /api/channels` → `[{id,label,configured,enabled,status,last_error,bound_agents:[{agent_id,name,thread_key}],setup:{steps:[...], needs:[field names], docs_url}}]`; `POST /api/channels/{id}/start|stop|test` (test sends "GrokPot test message" to the configured owner/first paired user); `PUT /api/settings` toggles `channels_enabled: dict[str,bool]`. Channel status changes broadcast WS `channel_status`. Add the channel packages to requirements.txt (`python-telegram-bot>=21`, `discord.py>=2.3`, `slack-bolt>=1.18`, `aiohttp` comes with slack/discord).

### B2. Per-agent channel binding
- New ORM `ChannelBinding`: id, channel_id (str), thread_key (str: chat id / user id / channel id / phone / email / handle), agent_id, created_at. Unique (channel_id, thread_key).
- Resolution order for an inbound message: binding for (channel, thread_key) → that agent; else Concierge. Commands (`/agent X`, `!agent X`, email subject `[agent: X]`, SMS/iMessage text starting `@X `) create/replace a binding; `/concierge` deletes it.
- Endpoints: `GET /api/agents/{id}/bindings`, `POST /api/agents/{id}/bindings {channel_id, thread_key}`, `DELETE /api/bindings/{id}`. Agent payloads include `bindings: [{id, channel_id, thread_key}]`.
- Agents (all kinds) get a tool `message_user(text, channel?)`: sends a proactive message to the user through the given channel or the user's **preferred channel** (`settings.preferred_channel`, default "chat" which surfaces in the in-app chat as an assistant message from that agent).

### B3. Approval gates
- Settings: `approval_mode: "off" | "risky" | "all"` (default `risky`), `approval_timeout_seconds` (default 900), `approval_notify_channel` (channel id or "chat").
- Risky = `run_shell`, `write_file` outside the workspace root (already blocked), any `message_user` to an external channel, any MCP tool whose server is marked `requires_approval`, and any tool call with argument text matching `settings.approval_keywords` (default: `["rm -rf", "sudo", "curl ", "wget ", "pip install", "npm install", "git push", "payment", "purchase", "buy "]`).
- Flow: in `tools.execute` (Stream B owns the ~10-line guard at the top of `execute`) → if approval required: create `Approval` row (id, agent_id, project_id, task_id, tool, arguments_json, reason, status `pending|approved|denied|expired`, created_at, decided_at, decided_via), set agent 🟡 with `status_detail="Waiting for your approval"`, `waiting_on_agent_id=None`, broadcast WS `approval` event, send a notification through `approval_notify_channel` ("<Agent> wants to run: <cmd>. Reply `approve 12` or `deny 12`"), await a future with timeout. Channels understand `approve <id>` / `deny <id>` replies. UI resolves via `POST /api/approvals/{id}/approve|deny {note?}`. Denied/expired → tool returns `[denied by user]` / `[approval timed out]` and the agent continues.
- Endpoints: `GET /api/approvals?status=pending`, `POST /api/approvals/{id}/approve`, `POST /api/approvals/{id}/deny`. `/api/state` includes `pending_approvals: [...]`.

### B4. MCP servers
- Settings: `mcp_servers: [{id, name, transport:"stdio"|"http", command?, args?:[], env?:{}, url?, headers?:{}, enabled, requires_approval, agents:"all"|[agent_id...]}]`.
- `runtime/mcp.py` using the official `mcp` Python package: manager starts enabled servers at startup (and on settings change), lists their tools, exposes each as `mcp__<server>__<tool>` in `tools_for(agent)` (Stream B adds a hook `extra_tools_for(agent)` that `tools_for` calls — Stream B owns that addition), and dispatches calls. Errors → `[error] mcp server X: ...`. Endpoints: `GET /api/mcp` → servers with `status, tools:[{name, description}], last_error`; `POST /api/mcp/{id}/restart`; `POST /api/mcp/test {config}` (starts, lists tools, stops). WS `mcp_status`.

## C. Frontend changes

1. **Tree/overview**: the overview (Back to overview) shows ONLY the project summary cards. The Concierge and Administrator detail cards appear only when that row is selected in the tree (selecting shows the same agent-card layout in the focus panel with: light, model picker, resolved model, usage, bindings, cron, system prompt, and for Administrator a "Planning history" list). Selection state persists in localStorage. Breadcrumb reflects selection.
2. **Model picker** (everywhere): search box; sections **Auto (tier: X → resolves to …)**, **Default (…)**, **★ Favorites**, then one group per configured provider with live models (label + context + price/M when known); unconfigured providers appear collapsed as "Set up <provider>…" linking to Settings; star to favourite; "Refresh models" button.
3. **Settings** becomes a tabbed modal: **Models** | **Channels** | **Approvals** | **MCP** | **General**.
   - Models tab: provider cards (logo-less, name + status pill configured/reachable/error + model count). Clicking a card opens an inline setup: key field with `key_hint`, "Get a key ↗" (signup_url), steps from `/api/providers/setup`, **Test** button (uses `/api/models/test`), Ollama/LM Studio show base URL + "detected N models". "+ Add custom OpenAI-compatible provider" form (name, base URL, key). Below: **Tier mapping** — four rows (frontier/standard/fast/local) each with a model picker, and a "Suggest" button that fills from `/api/models` suggestion; **Default model** picker.
   - Channels tab: one card per channel with status pill (running/stopped/error), enable toggle, fields from `setup.needs`, numbered `setup.steps`, Test and Start/Stop buttons, list of bound agents. iMessage card shows the Full Disk Access note. Preferred channel selector.
   - Approvals tab: mode (off/risky/all), timeout, notify channel, keyword list editor.
   - MCP tab: server list with status + tool count, add/edit form (stdio: command/args/env; http: url/headers), requires-approval toggle, agent scope, Test/Restart.
4. **Approvals inbox**: a bell in the header with pending count; a dropdown/panel listing pending approvals (agent, tool, arguments pretty-printed, reason, age) with Approve/Deny. Agent rows/cards in 🟡 "Waiting for your approval" state show an inline Approve/Deny.
5. **Usage**: a "Usage" chip in the header (24h cost) opening a panel with totals by project/agent/model and window selector; agent cards show 24h tokens/cost; project header shows project cost.
6. **Agent card additions**: bindings list ("Telegram chat 12345 → this agent") with a "Bind channel…" action (pick channel + thread key, with hint on how to find it), `message_user` visible in Activity.
7. Handle the new WS events: `usage`, `approval`, `channel_status`, `mcp_status`.

## D. Shared-file ownership (to avoid conflicts)
- Stream A owns: `providers/*`, `config.py` (add B's fields in a marked block at the END of Settings — Stream B adds them there in a separate edit after A finishes? No: A creates the block `# --- channels / approvals / mcp (Stream B) ---` with **all** of B's fields listed in this spec, so B never edits config.py), `runtime/usage.py`, `routers/models.py`, `routers/usage.py`, `models.py` (add `Usage`, `ChannelBinding`, `Approval` — A adds all three exactly as specified so B never edits models.py), `store.py` helpers for usage/bindings/approvals (A adds CRUD helpers named `add_usage, usage_summary, list_bindings, upsert_binding, delete_binding, create_approval, set_approval_status, list_approvals`), `agent_runner.py` (usage recording lines only), `schemas.py`.
- Stream B owns: `channels/*`, `runtime/approvals.py`, `runtime/mcp.py`, `routers/channels.py`, `routers/approvals.py`, `routers/mcp.py`, `runtime/tools.py` (approval guard, `message_user`, `extra_tools_for` hook), `runtime/concierge.py` (channel param passthrough), `app.py` lifespan (start/stop channel manager + MCP manager) and router registration for B's routers; Stream A registers its own routers by editing `app.py` **only** in the `include_router` list — both must re-read app.py before editing and keep edits minimal.
- Tests: A adds `tests/test_models_v2.py`, `tests/test_usage.py`; B adds `tests/test_channels.py` (manager + binding + approval flow with a fake channel), `tests/test_mcp.py` (optional, may be skipped if package unavailable).

## E. Skills (v2.1)

A **skill** is a reusable instruction pack an agent can load on demand — the same idea as Hermes/Claude skills: a folder with `SKILL.md` (YAML front-matter `name`, `description`, optional `tags`, `version`; markdown body = the instructions) plus optional files (`scripts/`, `references/`, templates). Skills live on disk at `<data_dir>/skills/<slug>/` so people can drop folders in, and are mirrored in the DB for fast listing.

### E1. Data
- ORM `Skill`: id, slug (unique), name, description, body (markdown, front-matter stripped), tags_json, version, source (`local|import|folder`), source_url (nullable), path (absolute dir), enabled (bool, default true), scope (`all|assigned`, default `assigned`), created_at, updated_at.
- `Agent.skills_json` (text, default `"[]"`): list of skill slugs explicitly attached. **Migration**: `db.py` must add the column with `ALTER TABLE agents ADD COLUMN skills_json TEXT DEFAULT '[]'` when `PRAGMA table_info(agents)` lacks it (create_all does not add columns). Agent payloads expose `skills: [slug...]` and `effective_skills: [{slug,name,description}]` (= attached ∪ every enabled skill with scope `all`).
- `store.py`: `list_skills`, `get_skill(slug|id)`, `upsert_skill`, `delete_skill`, `set_agent_skills(agent_id, slugs)`, `skills_for_agent(agent)`.

### E2. Files & sync (`runtime/skills.py`)
- `skills_root()` = `<data_dir>/skills` (settings key `skills_root` optional override).
- `parse_skill_md(text) -> (meta, body)`; `write_skill(slug, meta, body)` writes `SKILL.md`; `scan()` walks `skills_root` for `*/SKILL.md`, upserts DB rows (source `folder` for ones not created by the app), removes DB rows whose folder vanished (only for source `folder`).
- Import: `import_from_url(url)` — accepts a raw SKILL.md URL, a GitHub `blob` URL (rewritten to raw), or a GitHub *directory* URL (fetch via `https://api.github.com/repos/{o}/{r}/contents/{path}?ref=` and download every file recursively, cap 2 MB / 50 files); `import_from_zip(bytes)` (a zip containing SKILL.md at root or in one top folder); `import_from_text(text)`.
- Built-in starter skills created on first run (source `local`, scope `assigned`): `web-research` (how to search, cross-check, cite), `code-review` (checklist), `writing-style` (concise, structured deliverables), `project-brief` (how to write the plan/brief). Keep them short (≤40 lines each) but genuinely useful.

### E3. Runtime
- System prompt (`agent_runner._system_prompt`): if the agent has effective skills, append a "Skills" section listing `name — description` and: "Call `use_skill(name)` to load a skill's full instructions before relying on it. Skill files live under the path shown; read them with `read_skill_file` and run scripts with `run_shell`."
- Tools (all agents): `list_skills()`, `use_skill(name)` → returns the SKILL.md body + the skill's absolute path + file list; `read_skill_file(name, path)` (confined to the skill dir); `run_shell` gets env `AGENTDESK_SKILLS_DIR=<skills_root>` and the loaded skill's dir on `AGENTDESK_SKILL_DIR`.
- Administrator: `create_agent` gains `skills: [slug]`; the planning prompt lists available skills (`name — description`) so the plan can assign them; the plan JSON agents entries may carry `skills`. `PATCH /api/agents/{id}` accepts `skills`.
- Loading a skill is recorded in the transcript as a `tool_call`/`tool_result` like any tool (already automatic).

### E4. API
```
GET    /api/skills                     → [{id, slug, name, description, tags, version, source, source_url, path, enabled, scope, updated_at, used_by:[agent names]}]
POST   /api/skills {name, description, body, tags?, scope?}      (create; slug from name)
PUT    /api/skills/{slug} {name?, description?, body?, tags?, enabled?, scope?}
DELETE /api/skills/{slug}
GET    /api/skills/{slug}              → full record incl. body and files:[relative paths]
GET    /api/skills/{slug}/files/{path} → file text (≤200 KB)
POST   /api/skills/import {url} | {text} | multipart zip file        → the created skill
POST   /api/skills/rescan              → scan() result {added, updated, removed}
POST   /api/skills/{slug}/open         → reveal the folder in Finder (`open <dir>` on macOS)
PATCH  /api/agents/{id} {skills:[...]}
```
WS event `skills_changed` after any mutation (UI reloads the list).

### E5. UI
- Settings gets a **Skills** tab: list (name, description, tags, scope pill `all agents`/`assigned`, enabled toggle, "used by N agents"), **+ New skill** (name, description, instructions editor with a SKILL.md template, tags, scope), **Import** (URL field with hint: "raw SKILL.md, a GitHub file or folder link" + zip file picker), **Rescan folder**, per-skill **Edit** (same form), **Open folder**, **Delete**. Top hint shows the skills folder path.
- Agent card & agent focus: a **Skills** row with chips of effective skills (chips from scope `all` are dimmed/labelled "all"); **Edit skills…** opens a checkbox list of every enabled skill; saves via PATCH.
- Plan view: show each planned agent's skills if present.
- Tree rows: no change.
