# GrokPot backend

FastAPI + SQLAlchemy backend for GrokPot: a Concierge the user talks to, an
Administrator that plans projects and creates agents, and the project agents
themselves.

## Run it

```bash
cd backend
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# default data dir: ~/.agentdesk
.venv/bin/python -m agentdesk --port 8765

# or point it somewhere else (flag or env var)
.venv/bin/python -m agentdesk --port 8765 --data-dir /tmp/agentdesk-data
AGENTDESK_DATA_DIR=/tmp/agentdesk-data .venv/bin/python -m agentdesk --port 8765
```

The data directory holds `settings.json`, `agentdesk.db` and `workspaces/`.
On startup the Concierge and Administrator are created if missing, settings are
loaded, the cron scheduler starts, and `../frontend/dist` is served at `/` when
it exists (the API at `/api/*` and the websocket at `/ws` always win).

Quick check:

```bash
curl http://127.0.0.1:8765/api/health
curl http://127.0.0.1:8765/api/state
curl http://127.0.0.1:8765/api/models
```

## Tests

```bash
cd backend && .venv/bin/python -m pytest -q
```

Tests run fully offline: each one gets its own data directory
(`AGENTDESK_DATA_DIR`) with `default_model = "mock:mock"`, which selects the
deterministic mock provider.

## Providers and models

Set keys in the UI (or in `settings.json`): `anthropic_api_key`,
`openai_api_key`, `ollama_base_url` (default `http://localhost:11434`).
Every agent's `model` is `"default"` (→ `settings.default_model`) or an explicit
`"provider:model"`. Tiers: `frontier`, `standard`, `fast`, `local` — see
`GET /api/models`.

## SMS (Twilio)

1. Fill in `twilio_account_sid`, `twilio_auth_token`, `twilio_from_number` and
   `twilio_allowed_numbers` — only those numbers may text the Concierge. An empty
   list rejects everything with 403: the webhook is reachable by anyone who can
   reach your tunnel, and `From` is trivially forged.
2. Expose the webhook, e.g.

   ```bash
   ngrok http 8765
   # or
   cloudflared tunnel --url http://127.0.0.1:8765
   ```

3. In the Twilio console set the number's "A message comes in" webhook to
   `https://<your-tunnel-host>/api/channels/twilio/sms` (HTTP POST).

As soon as an auth token is set, every inbound request must carry a valid
`X-Twilio-Signature` — a missing header is a 403, not a free pass. The signature is
checked against the public URL Twilio requested, taken from `X-Forwarded-Proto` /
`X-Forwarded-Host` (ngrok and cloudflared both set them) as well as the address the
request arrived on. Replies are returned as TwiML and split into 1500-character
messages. Outbound: `POST /api/channels/twilio/send {to, body}`.

Browsers are held to the same-origin rule for every write: a `POST`/`PUT`/`PATCH`/
`DELETE` carrying an `Origin` header that is neither this server nor the Vite dev
server is refused with 403 (CORS alone does not stop a cross-site form post), and so
is a websocket handshake from an unexpected origin. Requests with no `Origin` — Twilio,
curl, the Electron main process — are unaffected.

## Channels

Every channel is one object in `agentdesk/channels/`, registered in the manager
(`channels/manager.py`) and started from the app lifespan when it is both
configured and enabled (`channels_enabled[<id>]`, default on). Adapters import
their third-party package inside `start()`, so a missing package only puts that
one channel in an error state.

```bash
curl http://127.0.0.1:8765/api/channels          # status, setup guide, bound agents
curl -X POST .../api/channels/telegram/start     # also /stop and /test
```

Inbound messages are routed the same way everywhere: the binding for
`(channel, thread_key)` wins, otherwise the Concierge answers. Commands work on
every channel — `/agent <name>` (or `!agent`, `@Name …`, or `[agent: Name]` in an
email subject) binds the thread to one agent, `/concierge` unbinds, `/status`
lists the agents and anything waiting for you, and `approve 12` / `deny 12`
decides an approval. Replies are split to each channel's size limit (Telegram
4096, Discord 2000, Slack 4000, SMS/WhatsApp 1500, iMessage 8000, email
unlimited). Everything is stored as `Message` rows with `channel` set to the
channel id.

Per-channel setup (the same steps the Settings → Channels tab shows):

- **Telegram** (`telegram_bot_token`, `telegram_allowed_user_ids`) — talk to
  [@BotFather](https://t.me/BotFather), send `/newbot`, paste the token here and
  press Start. Long polling, so no public URL is needed. Message your bot once:
  when the allowed list is empty the first sender is paired automatically and
  stored.
- **Discord** (`discord_bot_token`, `discord_allowed_user_ids`,
  `discord_channel_ids`) — developer portal → New Application → Bot → Reset
  Token; enable **Message Content Intent** (without it messages arrive empty);
  OAuth2 → URL Generator with the `bot` scope → open the URL to invite it. Empty
  `discord_channel_ids` means DMs only.
- **Slack** (`slack_bot_token`, `slack_app_token`, `slack_allowed_user_ids`) —
  create an app from scratch, turn **Socket Mode** on and create an app-level
  token (`xapp-…`, scope `connections:write`), add bot scopes `chat:write`,
  `im:history`, `app_mentions:read`, subscribe to `message.im` and `app_mention`,
  install to the workspace and copy the `xoxb-…` token. DMs and @mentions;
  replies go in a thread.
- **WhatsApp** (`twilio_account_sid`, `twilio_auth_token`,
  `twilio_whatsapp_from`, `twilio_allowed_numbers`) — Twilio console → Messaging
  → Try it out → Send a WhatsApp message; send `join <code>` to the sandbox
  number, put that number in as `whatsapp:+14155238886`, and point the sandbox
  webhook at `https://<tunnel>/api/channels/twilio/whatsapp`. The sandbox session
  expires after 72 h of silence.
- **Email** (`email_imap_host/port`, `email_smtp_host/port`, `email_address`,
  `email_password`, `email_allowed_senders`, `email_poll_seconds`) — use a
  dedicated mailbox and an app-specific password (Gmail:
  `imap.gmail.com:993` / `smtp.gmail.com:587`). UNSEEN mail from allowed senders
  is polled every `email_poll_seconds` (default 60), answered with `Re:` +
  `In-Reply-To` threading, and marked read.
- **iMessage** (`imessage_enabled`, `imessage_allowed_handles`) — **macOS only**;
  on other platforms the channel reports
  `iMessage is only available on macOS`. Grant **Full Disk Access** to whatever
  runs GrokPot (System Settings → Privacy & Security → Full Disk Access — the
  GrokPot app, or Terminal/iTerm if you start it from a shell) and restart it,
  otherwise `~/Library/Messages/chat.db` cannot be read. The first outgoing
  message asks to control Messages — allow it (Privacy & Security → Automation).
  Incoming messages are polled every 3 s, replies go out via `osascript`.
- **SMS (Twilio)** (`twilio_account_sid`, `twilio_auth_token`,
  `twilio_from_number`, `twilio_allowed_numbers`) — webhook-driven, see the SMS
  section above; it appears in `/api/channels` like the others.

`preferred_channel` (default `chat`) is where an agent's `message_user(text,
channel?)` tool sends a proactive message when it does not name one; `chat`
means the in-app chat panel.

## Approvals

`approval_mode` is `off`, `risky` (default) or `all`. Risky means `run_shell`, a
`message_user` to an external channel, an MCP tool on a server marked
`requires_approval`, or any argument text matching `approval_keywords`. The guard
at the top of `tools.execute` creates an `Approval` row, turns the agent 🟡
*Waiting for your approval*, notifies you over `approval_notify_channel`
(`chat` = a message from that agent in the chat panel), and waits up to
`approval_timeout_seconds` (default 900). Answer from the UI
(`POST /api/approvals/{id}/approve|deny {note?}`) or by replying `approve 12` /
`deny 12` on any channel. A denied call returns `[denied by user]` to the agent,
a timed-out one `[approval timed out]`, and the agent carries on. Pending
approvals are in `GET /api/approvals?status=pending` and in `/api/state`.

## MCP tool servers

`mcp_servers` in settings takes
`{id, name, transport: "stdio"|"http", command, args, env, url, headers, enabled,
requires_approval, agents: "all"|[agent_id…]}`. Enabled servers start with the
app; each one's tools are exposed to the agents it is scoped to as
`mcp__<server>__<tool>`. `GET /api/mcp` lists status, tool count and errors,
`POST /api/mcp/{id}/restart` restarts one, and `POST /api/mcp/test {config}`
starts a config, lists its tools and stops it again. Websocket events:
`channel_status`, `approval`, `mcp_status`.

## Tools

`GET /api/tools` is the whole catalogue: `builtin` (built-ins from `runtime/tools.py`,
plug-ins registered through `runtime/toolkit.py`, and MCP tools), `custom`, and
`disabled` (names switched off globally in `settings.disabled_tools`). Every entry
carries `group` (`web|files|shell|agents|planning|skills|memory|vision|browser|
messaging|control|mcp|custom`), who gets it (`kinds`), `safe`, `source` — and, since
v3.2, the tile fields `title`, `icon` (`{"emoji"}` or `{"url"}`) and `doc` (the rendered
Markdown). Per-agent switches live on the agent (`PATCH /api/agents/{id}
{"custom_tools": […], "disabled_tools": […]}`); `GET /api/agents/{id}/tools` returns
`effective_tools` plus the catalogue. The Administrator's own control tool is
`operate_agentdesk` (`POST /api/tools/operate/help` lists its actions).

**Shipped docs.** Every built-in, plug-in and control tool has a Markdown doc at
`agentdesk/tooldocs/<name>.md` — YAML front-matter (`name`, `title`, `icon`, `group`,
`kind: builtin`) then a body with what it does, when to use it, a parameters table, an
example call and its cautions. `runtime/tooldocs.py` reads them once and caches them;
`tests/test_tooldocs.py` fails if a tool has no doc, if a doc names a tool that does not
exist, or if a parameters table has stopped listing a real schema property. A tool with
no doc (MCP, custom) still gets its group's fallback icon.

**Custom tools** are `kind: "http"` (one request built from `config`, with `{param}`
placeholders and `$ENV:`/`$SETTING:*_api_key` references resolved from the config text
only) or `kind: "script"` (a command in the tool's own folder, arguments as
`json_stdin` / `argv` / `env`, same timeout and process-group kill as `run_shell`). Each
one is a row plus a folder:

```
<data_dir>/tools/
  weather/
    TOOL.md          # YAML front-matter + markdown body — the file people edit
    icon.png         # optional; otherwise `icon:` is an emoji
  echo/
    TOOL.md
    echo.py
```

`TOOL.md` front-matter takes `name` (the slug — the folder name wins if they differ),
`title`, `description`, `icon`, `kind`, `group`, `kinds`, `scope`, `enabled`,
`requires_approval`, `timeout_seconds`, `config`, and `parameters` either as a full
JSON-schema object (or under `schema:`) or in the short form
`city: {type: string, required: true, description: City name}`. With no `description`
the first body paragraph is what the model reads. A v3.1 `tool.json` folder is converted
on the first scan and the old file renamed `tool.json.migrated`. Three examples are
seeded on a truly empty install, all disabled: `weather` 🌤, `hn-search` 🟠, `echo` 🔊.

```bash
curl http://127.0.0.1:8765/api/tools                       # builtin + custom + disabled
curl http://127.0.0.1:8765/api/tools/run_shell/doc         # {name, title, icon, markdown}
curl -X POST .../api/tools/custom -d '{"name":"Weather","kind":"http","config":{…}}'
curl -X PUT  .../api/tools/custom/weather -d '{"enabled":true,"title":"Weather","icon":"🌤"}'
curl .../api/tools/custom/weather/markdown                 # raw TOOL.md (text/markdown)
curl -X PUT .../api/tools/custom/weather/markdown -d '{"text":"---\nname: weather\n…"}'
curl -X POST .../api/tools/custom/weather/icon -F file=@logo.png   # png/svg/jpg/webp ≤ 1 MB
curl .../api/tools/custom/weather/icon                     # 404 when the icon is an emoji
curl -X POST .../api/tools/custom/weather/test -d '{"arguments":{"city":"Lisbon"}}'
curl .../api/tools/custom/weather/example                  # arguments built from the schema
curl -X POST .../api/tools/rescan                          # {added, updated, migrated, …}
```

A bad `TOOL.md` is a 400 with the reason (unparsable YAML, an unknown `kind`, a `config`
that is not a mapping, a `name` that disagrees with the folder, an http tool with no
`config.url`). Saving anything re-writes the file, re-registers the tool and broadcasts
`tools_changed`.

## Skills

A **skill** is a reusable instruction pack an agent loads on demand: a folder with
`SKILL.md` (YAML front-matter `name`, `description`, optional `tags` and
`version`; the markdown body is the instructions) plus any supporting files.

```
<data_dir>/skills/                 # override with the skills_root setting
  web-research/
    SKILL.md
    references/checklist.md
    scripts/collect.py
```

The folder is the source of truth; the `skills` table mirrors it so listing and
prompt-building need no disk I/O. On startup GrokPot seeds four starter skills
on a truly empty install (`web-research`, `code-review`, `writing-style`,
`project-brief` — only when the DB has no skills *and* the folder has none), then
scans the folder. Drop a folder in at any time and press **Rescan**
(`POST /api/skills/rescan` → `{added, updated, removed}`): new folders are added
with source `folder`, edited `SKILL.md` files update their row, and a row whose
folder vanished is removed (source `folder` only, so app-created skills survive).
`SKILL.md` without front-matter is fine — the name then comes from the folder and
the description from the first non-heading line.

Slugs are lowercase `[a-z0-9-]`, derived from the name. Every path is confined:
a skill folder must resolve under the skills root, and `read_skill_file` must stay
inside the skill folder — anything else is refused.

**Who gets which skill.** `Agent.skills_json` holds the slugs explicitly attached
to an agent; a skill with `scope: "all"` reaches every agent without being
attached. Agent payloads carry both `skills: [slug…]` and
`effective_skills: [{slug, name, description, scope}]` (attached ∪ enabled
scope-`all`). Attach them with `PATCH /api/agents/{id} {"skills": ["web-research"]}`
(unknown slugs are dropped), or let the Administrator do it: its planning prompt
lists the available skills, `create_agent` takes `skills: [slug…]`, and plan JSON
agent entries may carry `skills`.

**Tools every agent has**: `list_skills()` (its own effective skills),
`use_skill(name)` (the `SKILL.md` body + the skill's absolute path + its file
list, max 200 paths; an unknown name returns an error listing what *is*
available) and `read_skill_file(name, path)`. `run_shell` gets
`AGENTDESK_SKILLS_DIR=<skills root>` and, once a skill is loaded in that task,
`AGENTDESK_SKILL_DIR=<that skill's folder>`, so a skill can ship scripts. Loading
a skill shows up in the transcript as a `tool_call`/`tool_result` like any tool.

```bash
curl http://127.0.0.1:8765/api/skills                    # + used_by: [agent names]
curl http://127.0.0.1:8765/api/skills/web-research       # full record + files:[…]
curl http://127.0.0.1:8765/api/skills/web-research/files/SKILL.md   # ≤200 KB of text
curl -X POST .../api/skills -d '{"name":"Cold email","description":"…","body":"…"}'  # 409 if the slug exists
curl -X PUT  .../api/skills/cold-email -d '{"scope":"all","enabled":false}'
curl -X DELETE .../api/skills/cold-email                 # ?keep_files=true keeps the folder
curl -X POST .../api/skills/rescan
curl -X POST .../api/skills/web-research/open            # reveal the folder (macOS `open`)
```

`POST /api/skills/import` takes `{url}`, `{text}`, or a multipart `file` holding a
zip. A URL may be a raw `SKILL.md`, a GitHub *file* link (rewritten to
raw.githubusercontent.com), or a GitHub *folder* link such as
`https://github.com/owner/repo/tree/main/skills/foo` — folders are fetched through
the api.github.com contents API (no token, 15 s timeout, recursive, capped at 50
files / 2 MB) and every file is written next to `SKILL.md`. A zip must have
`SKILL.md` at its root or inside a single top-level folder.

Deleting a skill removes its folder too (so a rescan cannot resurrect it) and
detaches it from every agent. Any mutation broadcasts the websocket event
`skills_changed` with the fresh list; `/api/state` also carries `skills` and
`settings.skills_root`.

Older databases are migrated on startup. `create_all` creates missing *tables* but
never adds columns to tables that already exist, so `db._migrate` compares every
mapped column against `PRAGMA table_info(<table>)` and `ALTER TABLE … ADD COLUMN`s
whatever is missing, with the type and default taken from the model. Because it is
derived from the ORM metadata rather than a hand-kept list, a column added to
`models.py` needs no second edit — `tests/test_migrations.py` boots the app against a
v1-shaped database to prove it. The SQLite file is opened in WAL mode with a 5 s busy
timeout and `foreign_keys=ON`.

## GitHub repositories

A project can be linked to a repository. Connect once in Settings —
`POST /api/github/connect {token}` verifies a classic or fine-grained PAT with the
`repo` scope (the key page with the right scopes pre-ticked is
`https://github.com/settings/tokens/new?scopes=repo,read:org,workflow&description=GrokPot`)
and stores it with the login it belongs to. `GET /api/github/status` reports
`{configured, login, name, avatar_url, verified, error}`; `DELETE /api/github/token`
forgets it; `GET /api/github/repos?q=` lists the account's repositories.

Per project, four columns hold the link: `repo_url`, `repo_branch`, `repo_path` and the
cached `repo_status` (`{cloned, branch, ahead, behind, dirty, changes, last_commit,
checked_at}`), all of which ride along on the `project` websocket event.

```
POST   /api/projects/{id}/repo         {repo_url, branch?, clone?}   link (+ clone)
DELETE /api/projects/{id}/repo         ?delete_files=1               unlink (+ remove the clone)
GET    /api/projects/{id}/repo                                       fresh status + open PR/issue counts
POST   /api/projects/{id}/repo/sync                                  pull (or clone, if it is missing)
GET    /api/projects/{id}/repo/log     ?n=20
GET    /api/projects/{id}/repo/prs     ?state=open
GET    /api/projects/{id}/repo/issues  ?state=open
POST   /api/projects/{id}/repo/create  {name, private?, description?} create on GitHub, then link
```

`POST /api/projects` also takes `repo_url` / `repo_branch`: the clone is attempted
synchronously (20 s) so the Administrator can plan against the real README and file tree,
and finishes in the background if it is slower than that. Cloning always streams
`repo_progress {project_id, status: cloning|done|error, line}` over the websocket, caches
the status it ends on, and notifies on success or failure. `GET …/repo` refreshes the
status locally and asks GitHub for the open PR/issue counts behind a 5 s deadline — a
GitHub outage leaves the counts `null` and never fails the request.

The clone lives at `<workspace>/repo` (so `read_file`, `write_file` and `run_shell` reach
it as `repo/…`) unless `github_clone_root` points somewhere else, in which case each
project gets `<root>/project-<id>-<name>`.

Agents get two tools, both worker + administrator, both in the `github` group:
`github(action, …)` for anything on github.com (`list_repos`, `repo`, `list_issues`,
`get_issue`, `create_issue`, `comment_issue`, `list_prs`, `get_pr`, `create_pr`,
`merge_pr`, `list_branches`, `get_file`, `search_code`, `list_workflow_runs`) and
`git(action, …)` for the working copy (`status`, `pull`, `checkout`, `diff`, `log`, `add`,
`commit`, `push`, `branches`, `clone`). Both default to the project's own repository and
say how to link one when there is none. In `risky` approval mode `git push` and
`github merge_pr` wait for the user; `--force` is refused outright, at the tool boundary
and again in `run_git`. The Administrator can also run `operate_agentdesk` `link_repo`,
`unlink_repo`, `clone_repo`, `repo_status` and `create_repo` (only `unlink_repo` with
`delete_files` counts as destructive).

Git authenticates through a `GIT_ASKPASS` helper written to `<data_dir>/bin/askpass.sh`
(mode 700). The script holds no secret — it echoes `$AGENTDESK_GIT_TOKEN` from the
environment of the git process — so the token is never written into a workspace, never
appears in a command line and never ends up in a remote URL. Everything that leaves
`runtime/github.py` or `runtime/gitops.py` (results, errors, log lines, `repo_progress`)
is scrubbed of it. `runtime/github.py` is built on an injectable `httpx` transport, and
`tests/test_gitops.py` runs real git against a bare repository in a temp folder, so the
whole feature is tested without a network.

## Workflows

A **workflow** is a graph of steps a project's agents run: `start`, `step` (one agent, one
instruction), `gate` (stop and ask the user), `branch` (a yes/no question about the last
output decides the path), `join` (wait for parallel branches) and `end`. `runtime/workflows.py`
owns the rules and the engine, so the REST API, the Administrator's tools and
`operate_agentdesk` cannot drift apart:

* `validate(graph)` refuses a missing start/end, an unreachable node, a loop (a retry is
  `on_fail: "retry"`, not an edge back), a branch without a condition or without exactly
  two `yes`/`no` edges, and a step with no agent. `normalise(graph, agents)` fills in ids,
  defaults and resolves `agent_name` → `agent_id` inside the project, leaving positions
  alone (the editor lays them out).
* `start_run(id, trigger)` creates a `WorkflowRun` and walks the graph in its own asyncio
  task (registry: `active_runs()`, `cancel_run(id)`). Successors run concurrently, a `join`
  passes when every incoming edge is settled and at least one was taken, and the branch it
  did not take is `skipped` all the way down. Each `step` is a task titled
  `Workflow <name> · <step>` whose instructions carry the step's own text, the upstream
  outputs (4k chars each) and "Reply with the result of this step only."; `on_fail` is
  `stop`, `continue` or `retry` (`retries`, default 1). Every transition rewrites
  `state_json` (`{nodes, outputs, current}`) and publishes `workflow_run {run}`.
* Triggers are `{"type":"manual"}`, `{"type":"schedule","cron_expr","human_freq"}` or
  `{"type":"event","source","filter"}` — event triggers are stored and shown but never
  fire in this version. An approved schedule holds an APScheduler job `wf-<id>`;
  `sync_schedules()` rebuilds them at startup and `settle_orphaned_runs()` closes anything
  the last process left mid-flight. A paused workflow or a paused project skips its fires.

**Schedules wait for you.** `schedule_cron` (and `operate_agentdesk add_cron`) now writes
the `CronJob` with `enabled=False, approved=False` and *files* an approval instead of
blocking: the tool returns `{"cron_id":…, "status": "awaiting your approval"}`. Same for a
schedule trigger the Administrator puts on a workflow (`tool="workflow_schedule"`) and for
every `gate` a run reaches (`tool="workflow_gate"`). `approvals.file_deferred(...)` creates,
publishes and notifies without waiting, and `approvals.register_decision_handler(tool, fn)`
says what happens when you answer — enable and register the cron job (or delete it), mark
the workflow's schedule approved (or revert the trigger to manual), wake the waiting run
(or cancel it). Schedules **you** create in the UI are approved on the spot, so the cron
editor is unchanged; `cron` rows carry `approved` everywhere they are returned.

**API.** `GET|POST /api/projects/{id}/workflows` (POST takes `template`:
`blank|linear|review-loop|parallel-merge`, built from the project's agents),
`GET /api/workflows/templates`, `GET|PUT|DELETE /api/workflows/{id}` (PUT validates and
bumps `version`), `POST /api/workflows/{id}/validate {graph}` → `{ok, errors}`,
`POST /api/workflows/{id}/run`, `POST /api/workflows/{id}/pause|resume`,
`POST /api/workflows/{id}/schedule/approve|reject`, `GET /api/workflows/{id}/runs?limit=`,
`GET /api/workflow-runs/{id}`, `POST /api/workflow-runs/{id}/cancel`. Websocket:
`workflow {workflow}` (a delete sends `{id, deleted: true}`) and `workflow_run {run}`;
`/api/state` projects gain `workflows: [{id, name, status, trigger_type,
schedule_approved, last_run_status}]`.

**The Administrator** gets `create_workflow`, `update_workflow`, `run_workflow` and
`list_workflows` (graph errors come back as data, not exceptions), the planning prompt asks
it to define a repeatable pipeline as a workflow, and a plan JSON may carry
`workflows: [{name, description, trigger, steps: [{title, agent, instructions,
gate_before}]}]` — `apply_plan_fallback` builds the linear graph from it.
`operate_agentdesk` adds `list_workflows`, `run_workflow`, `pause_workflow`,
`resume_workflow` and `delete_workflow` (destructive).

`tests/test_workflows.py` runs the whole feature offline: the mock provider answers a
"workflow step" agent with `Step done: <title>` and a "workflow branch" question with
`yes` when the question contains the word "yes".

## Project leads

Every project has a **Project Lead** (`Agent.kind = "lead"`) unless it is *general*
(`Project.is_general`, e.g. a bucket for loose work). The lead coordinates one project the
way the Administrator coordinates the program: it breaks the work down, delegates, reviews
what comes back and reports up.

* **One per project, created first.** `administrator.create_agent(kind="worker")` calls
  `ensure_lead(project_id)` before it makes the worker, so the lead owns the lowest id and
  heads the tree; `apply_plan_fallback` creates it from `lead: {name?, role?, first_task?}`
  or from the agent entry marked `"lead": true`, and synthesises one otherwise.
  `store.create_agent(kind="lead")` raises `ValueError` for a second lead, for a general
  project and for no project at all — `store.lead_refusal` holds that one sentence, so the
  tool, the router and `operate_agentdesk` all say the same thing. `Project.lead_agent_id`
  is kept in sync (cleared when the lead is deleted; a new one can be created any time).
* **Tools** = the worker set + `assign_task`, `get_status_summary`, `list_workflows` and
  `run_workflow`, all scoped to its own project: `assign_task` refuses an agent outside the
  project and points at `ask_administrator` for the Administrator/Concierge,
  `get_status_summary` lists only its own project's other agents, `list_workflows` ignores
  a `project_id` that is not its own and `run_workflow` refuses another project's pipeline.
  It cannot create agents, schedule cron or run `operate_agentdesk`. Every plug-in a worker
  gets (memory, vision, browser, `git`, `github`, `propose_skill`, custom tools) lists
  `lead` in its `kinds`, and approval rules are unchanged.
* **Prompts** (`prompts.py`, the `# --- v3.7: leads ---` block): `lead_system_prompt()` is
  what a lead is created with (also the `lead` agent template, tier `frontier`);
  `leads_section(agent, lead_name)` gives the Administrator the §28 planning instruction,
  a worker "Your Project Lead is <name>…", the lead its own reminder and the Concierge the
  routing line. `planning_system_prompt()` and `agent_runner._system_prompt` include it,
  and the runtime context names the lead.
* **API.** `POST /api/projects/{id}/agents` takes `kind: "worker"|"lead"` (409 when a lead
  exists or the project is general; a lead with no name becomes `<Project> Lead`),
  `POST /api/projects/{id}/lead` creates the default lead from the `lead` template,
  `PATCH /api/projects/{id} {is_general}` marks a project general (an existing lead is left
  alone), and `POST /api/projects {general: true}` plans a bucket project — the flag is
  applied after planning, and a lead the plan invented anyway is removed.
  `operate_agentdesk` adds `add_lead {project_id}` and
  `set_project_general {project_id, general}`. `/api/state` project entries carry
  `lead_agent_id` and `is_general`, and `list_agents(project_id)` puts the lead first
  (`store.lead_first` sorts an in-memory list the same way).

## Rollback (checkpoints)

Every task is bracketed by a **checkpoint** of its project's workspace, so "undo what the
agents just did" is a real operation. `runtime/checkpoints.py` keeps the history of project
*N* in a bare git directory of its own at `<data_dir>/history/project-<N>.git`, driven
against the live workspace:

```
GIT_INDEX_FILE=<hist>/index git --git-dir=<hist> --work-tree=<workspace> \
  -c core.excludesFile=<data_dir>/history/excludes add -A
```

* `take(project_id, task_id=, agent_id=, phase=, label=)` → `add -A`, `write-tree`,
  `commit-tree` + `update-ref` as "GrokPot". `repo/`, `node_modules/`, `.venv/`, `venv/`,
  `__pycache__/`, `*.pyc`, `.browser/` and `.DS_Store` are excluded, and files over 25 MB
  are found by a pre-add walk and listed in `<hist>/info/exclude`. A tree identical to the
  previous checkpoint's **reuses that commit** (no new object) but still writes a row, so
  before/after always has both ends. The project's `repo/` clone is captured by reference —
  `repo_head`, `repo_branch` and `git stash create` for the dirty tree. It never raises
  into the runner: no project, no workspace, no git (one logged warning) → `None`.
* Hooks in `agent_runner.execute_task`: `before` right after the task is marked running,
  `after` in the `finally` — a `CancelledError` from inside that snapshot is re-raised, or
  the orchestrator's worker would outlive its own cancellation. Workflow steps are tasks,
  so they are covered; the Concierge and the Administrator have no project and are skipped.
* `diff(project_id, checkpoint_id)` → `{files: [{path, status: "A"|"M"|"D", additions?,
  deletions?}], repo: {head, dirty, ahead_of_checkpoint}|null, external: [{trace_id, tool,
  action, summary, created_at}]}`. `external` is what a rollback cannot undo: `git push`,
  `github create_pr|merge_pr|create_issue|comment_issue`, and `message_user` /
  `operate_agentdesk send_message` on anything but the in-app chat.
* `rollback(project_id, checkpoint_id, cancel_running=False)` refuses (409) while a task on
  the project is running unless told to cancel (`control.cancel_task`, then ≤10 s), takes a
  `pre-rollback` checkpoint so the rollback can itself be undone, restores the workspace
  with `read-tree --reset -u` + `clean -fd` (ignored paths are left alone) and the clone
  with `reset --hard` + `clean -fd` + `stash apply`, then notifies and publishes. Returns
  `{ok, restored: {files_restored, files_removed}, repo: {...}|null, external_not_undone,
  checkpoint}`.
* **API** (`routers/checkpoints.py`): `GET|POST /api/projects/{id}/checkpoints`,
  `GET /api/checkpoints/{id}/diff`, `POST /api/checkpoints/{id}/rollback {cancel_running?}`,
  `GET /api/tasks/{id}/checkpoints` → `{before, after}`,
  `GET /api/messages/{id}/rollback-points` → `[{project_id, project_name, checkpoint}]` (per
  project, the earliest `before` after that message). 503 when git is missing, 409 while the
  project is working. `operate_agentdesk` adds `list_checkpoints {project_id}` and
  `rollback {project_id, checkpoint_id}` (destructive). Websocket: `checkpoint {checkpoint}`
  on every take, `project` after a rollback.

`tests/test_checkpoints.py` runs the whole feature against real git — the mock provider's
`write file `path` `content`` script gives it a task that really changes the workspace — and
skips cleanly when git is not installed.
