> Status: Design specification; implementation status requires release evidence.
> Authority: Later file wins on mentioned topics: SPEC-v3.md > SPEC-v2.md > SPEC.md.
> Index: See [SPEC-INDEX.md](SPEC-INDEX.md) for precedence and version history.

# GrokPot — Architecture Spec

A desktop multi-agent program (Electron + Python/FastAPI backend + React UI), similar in spirit to Hermes Desktop but with a strict hierarchy:

```
Main Agent ("Concierge")  ← the user talks to this one (voice / in-app chat / SMS)
  └── Administrator       ← receives everything from Concierge; plans projects, creates agents
        ├── Project A
        │     ├── Agent A1
        │     └── Agent A2
        └── Project B
              └── Agent B1
```

## 1. Repo layout

```
agentdesk/
  SPEC.md
  README.md
  package.json               # root: electron + scripts (dev, build, dist)
  electron/
    main.js                  # spawns backend, waits for /api/health, loads UI
    preload.js
  backend/
    pyproject.toml / requirements.txt
    agentdesk/
      __main__.py            # `python -m agentdesk` → uvicorn on 127.0.0.1:8765
      app.py                 # FastAPI app, routers, websocket, startup
      config.py              # settings persisted to ~/.agentdesk/settings.json
      db.py                  # SQLAlchemy (sqlite at ~/.agentdesk/agentdesk.db)
      models.py              # ORM models
      schemas.py             # pydantic I/O models
      events.py              # in-process event bus → websocket broadcast
      providers/
        base.py              # LLMProvider interface: chat(messages, tools) -> reply(text, tool_calls)
        anthropic_provider.py
        openai_provider.py
        ollama_provider.py   # uses Ollama's OpenAI-compatible /v1 endpoint
        mock_provider.py     # deterministic, used by tests and offline demo
        catalog.py           # model tiers + default catalog, live Ollama listing
        registry.py          # resolve "provider:model" or "default" → provider instance
      runtime/
        agent_runner.py      # the agent loop (LLM ↔ tools), status light transitions
        tools.py             # tool implementations + JSON schemas
        administrator.py     # planning prompt, plan parsing, project/agent creation
        concierge.py         # main agent prompt, relay to Administrator
        scheduler.py         # APScheduler cron jobs → purple light
        inbox.py             # inter-agent messaging (yellow = waiting on another agent)
      channels/
        chat.py              # REST/WS chat channel
        twilio_sms.py        # Twilio inbound webhook + outbound reply
      routers/
        state.py, projects.py, agents.py, chat.py, settings.py, cron.py, channels.py
    tests/
      test_planning.py, test_status.py, test_api.py   (pytest, use mock provider)
  frontend/
    package.json (Vite + React + TypeScript)
    index.html, src/...
```

## 2. Data model (SQLite via SQLAlchemy)

- **Settings** (json file, not DB): `default_model` ("anthropic:claude-sonnet-4-5" etc.), provider keys (`anthropic_api_key`, `openai_api_key`, `ollama_base_url` default `http://localhost:11434`), `twilio_account_sid`, `twilio_auth_token`, `twilio_from_number`, `twilio_allowed_numbers` (list), `workspace_root` (default `~/.agentdesk/workspaces`).
- **Project**: id, name, goal (text), status (`planning|active|paused|done`), created_at, workspace_path.
- **Plan**: id, project_id, version, markdown (full human-readable plan), json (structured: summary, phases[], agents[{name, role, responsibilities, recommended_tier, rationale, tools[]}]), created_at. All versions kept; newest is "current". Always viewable from the project.
- **Agent**: id, project_id (nullable — Concierge and Administrator have project_id NULL and `kind` = `concierge|administrator|worker`), name, role, system_prompt, model (`"default"` or `"provider:model"`), recommended_tier (`frontier|standard|fast|local`), status (`green|yellow|red`), status_detail (text, e.g. "Waiting on Researcher"), waiting_on_agent_id (nullable), created_at.
- **Task**: id, project_id, agent_id, title, instructions, status (`queued|running|blocked|done|failed`), result (text), created_at, finished_at.
- **Message**: id, project_id (nullable), from_agent_id (nullable = user), to_agent_id (nullable = user), channel (`chat|voice|sms|internal`), role (`user|assistant|system|tool`), content, created_at.
- **CronJob**: id, agent_id, cron_expr, human_freq (e.g. "every day at 9:00"), instructions, enabled, last_run_at, next_run_at.

## 3. Status lights (exact semantics)

Each agent shows ONE main light plus an optional purple badge:

| Light | Meaning | Set when |
|---|---|---|
| 🟢 green | performing a task | the runner is inside the LLM/tool loop for that agent |
| 🟡 yellow | waiting on another agent | agent called `send_message_to_agent(..., wait_for_reply=true)` or `delegate_task` and the reply/task isn't finished; `status_detail` = "Waiting on <name>"; `waiting_on_agent_id` set |
| 🔴 red | idle | no running or blocked task |
| 🟣 purple badge | has a cron job | ≥1 enabled CronJob; badge text = human frequency (e.g. "every 15 min", "daily 09:00"). Shown in addition to the main light. |

Transitions are broadcast over the websocket as `{"type":"agent_status","agent_id":..,"status":..,"status_detail":..,"waiting_on_agent_id":..}`. Cron changes broadcast `{"type":"agent_cron", "agent_id":.., "cron": [...]}`.

## 4. Model tiers & catalog (`providers/catalog.py`)

Tiers: `frontier` (hardest reasoning/planning), `standard` (most work), `fast` (cheap/high-volume), `local` (Ollama, privacy/offline).

Default catalog (editable in settings UI):
```
anthropic: frontier=claude-opus-4-1, standard=claude-sonnet-4-5, fast=claude-haiku-4-5
openai:    frontier=gpt-5, standard=gpt-5-mini, fast=gpt-5-nano
ollama:    local=<whatever `GET /api/tags` returns; first is default>
```
- Every agent has `model = "default"` unless overridden. `registry.resolve(agent)`:
  `default` → settings.default_model; else parse `provider:model`.
- `GET /api/models` returns all providers, whether each is configured (key present / Ollama reachable), tier map, and a live list of Ollama models.
- The Administrator's plan includes `recommended_tier` per agent + one-line rationale. The agent is created with that tier stored; the UI shows the tier under the agent name and in the plan. Changing the agent's model never changes the plan's recommendation (the plan is a record).

## 5. Provider interface (`providers/base.py`)

```python
@dataclass
class ToolCall: id: str; name: str; arguments: dict
@dataclass
class LLMReply: text: str; tool_calls: list[ToolCall]; raw: Any = None

class LLMProvider:
    async def chat(self, model: str, system: str, messages: list[dict], tools: list[dict]) -> LLMReply
```
`messages` use a neutral format: `{"role":"user|assistant|tool","content":str, "tool_calls":[...]?, "tool_call_id":str?}`; each provider converts. Tool schemas are neutral JSON-schema `{name, description, parameters}`.
- Anthropic: `anthropic` SDK, tools → `input_schema`.
- OpenAI: `openai` SDK chat.completions with `tools`.
- Ollama: `openai` SDK pointed at `{ollama_base_url}/v1` (tool calling works on tool-capable models; if the model rejects tools, retry without tools and note it).
- Mock: scripted responses keyed by substrings of the last user message; used in tests. Can return tool calls.

## 6. Agent runtime (`runtime/agent_runner.py`)

`run_task(task_id)`:
1. set agent 🟢, task `running`, broadcast.
2. loop ≤ N=25 iterations: build messages (system prompt + task instructions + prior conversation for the task) → provider.chat → if tool_calls: execute each tool, append tool results, continue; else final answer.
3. `send_message_to_agent(wait_for_reply=true)` / `delegate_task` → set 🟡 with `waiting_on_agent_id`, await the reply future (with timeout), then back to 🟢.
4. On finish: task `done` with result, agent 🔴 (unless another task queued for it → start it). On exception: task `failed`, 🔴, `status_detail` = error.
Each agent has an asyncio queue; one task runs per agent at a time.

Tools (`runtime/tools.py`), all agents unless noted:
- `web_search(query)` — DuckDuckGo via `ddgs` package; returns top results.
- `web_fetch(url)` — httpx GET, HTML → readable text (trafilatura, fallback BeautifulSoup), truncated to ~12k chars.
- `read_file(path)`, `write_file(path, content)`, `list_files(path=".")` — confined to the project workspace directory (`workspace_root/<project-id>`); path traversal rejected.
- `run_shell(command, timeout=60)` — subprocess in the workspace; returns stdout/stderr/exit code; truncated.
- `send_message_to_agent(agent_name, message, wait_for_reply=true)` — same project (or Administrator). Receiver gets an internal task "Reply to <sender>: <message>". Sender goes 🟡 while waiting.
- `delegate_task(agent_name, title, instructions)` — creates a Task for another agent, waits for it (🟡).
- `ask_administrator(question)` — worker → Administrator (🟡).
- `finish(result)` — optional explicit finish.
- Administrator-only: `create_project(name, goal)`, `create_plan(project_id, markdown, json)`, `create_agent(project_id, name, role, system_prompt, recommended_tier, rationale)`, `assign_task(agent_name, title, instructions)`, `schedule_cron(agent_name, cron_expr, instructions)`, `set_project_status(project_id, status)`.
- Concierge-only: `relay_to_administrator(request)` (🟡 while waiting), `list_projects()`, `get_status_summary()`.

## 7. Concierge & Administrator behaviour

- **Concierge** (Main agent): friendly, short answers suited to voice. It never does project work itself; it either answers status questions from state or relays to the Administrator and waits (🟡 "Waiting on Administrator"). Its reply is returned to the originating channel (chat/voice/SMS).
- **Administrator**: on "start a new project"-type requests it MUST: (1) `create_project`, (2) write a plan (markdown + json) via `create_plan` including: summary, phases, agents with `recommended_tier` and rationale, and a risks section, (3) `create_agent` for each planned agent, (4) `assign_task` initial tasks, (5) reply to Concierge with a concise summary. For status questions it reads state. If the model isn't tool-capable, `administrator.py` has a fallback that parses a fenced ```json plan block from plain text and performs the same steps deterministically.
- Both are created automatically on first startup (`kind=concierge`, `kind=administrator`, `model="default"`).

## 8. Channels

- **Chat**: `POST /api/chat {text, channel: "chat"|"voice"}` → creates user Message, runs Concierge task, returns `{reply, message_id}`; also streams `{"type":"message", ...}` over WS.
- **Voice**: handled in the browser (Web Speech API for STT, `speechSynthesis` for TTS); it posts to `/api/chat` with `channel:"voice"`. Backend needs nothing extra.
- **SMS (Twilio)**: `POST /api/channels/twilio/sms` (form-encoded `From`, `Body`). Validates signature with `twilio.request_validator` when auth token set; only numbers in `twilio_allowed_numbers` are accepted. Runs Concierge with `channel:"sms"`; responds with TwiML `<Response><Message>reply</Message></Response>`; long replies split at 1500 chars. Outbound proactive SMS: `POST /api/channels/twilio/send {to, body}` via Twilio REST. README explains exposing the webhook (ngrok / cloudflared).

## 9. REST / WS API

```
GET  /api/health
GET  /api/state                    → {concierge, administrator, projects:[{..., agents:[...], current_plan, tasks_summary}], cron:[...]}
WS   /ws                           → events: state_snapshot (on connect), agent_status, agent_cron, message, task, project, plan
POST /api/chat                     {text, channel}
GET  /api/messages?project_id=&agent_id=&limit=
GET  /api/projects ; POST /api/projects {name, goal} (→ routes through Administrator planning) ; GET /api/projects/{id} ; PATCH ; DELETE
GET  /api/projects/{id}/plans      (all versions) ; GET /api/projects/{id}/plan (current)
GET  /api/agents ; GET /api/agents/{id} ; PATCH /api/agents/{id} {model, name, role, system_prompt} ; DELETE
POST /api/agents/{id}/tasks        {title, instructions}   ; GET /api/agents/{id}/tasks
GET  /api/agents/{id}/cron ; POST /api/agents/{id}/cron {cron_expr, instructions} ; PATCH /api/cron/{id} {enabled} ; DELETE /api/cron/{id}
GET  /api/models ; GET /api/settings ; PUT /api/settings
POST /api/channels/twilio/sms ; POST /api/channels/twilio/send
```
CORS enabled for `http://localhost:5173` (Vite dev). Backend serves the built frontend from `frontend/dist` at `/` when it exists.

## 10. Frontend (Vite + React + TS, single-page)

Layout: left **Agent Tree**, center **Focus panel**, right **Chat/Voice panel**.
- **Agent Tree**: Concierge (root) → Administrator → Projects (collapsible, remembers collapsed state in localStorage) → agents. Each row: status light (green/yellow/red, yellow row shows "→ waiting on X"), name, tier chip, purple badge with cron frequency text if any. Clicking a project "takes it to the main screen": the Focus panel shows that project's agents as cards (larger, with light, current task, model picker, cron list, "assign task" button) and tabs **Agents | Plan | Tasks | Activity**. The **Plan** tab renders the current plan markdown plus a table of planned agents with recommended tier & rationale, and a version selector for older plans. "Back to overview" returns to the global view (all projects summarised).
- **Agent card / drawer**: model select (options: Default (`shows resolved model`), then grouped by provider incl. live Ollama models), recommended tier + rationale, status light + detail, tasks, cron jobs (add/enable/disable/delete with a cron expression helper: presets every 5/15/60 min, daily HH:MM, weekly), edit system prompt.
- **Chat/Voice panel**: message list with the Concierge; text input; mic button (Web Speech API, continuous=false, auto-send on final result); "Speak replies" toggle (speechSynthesis). Shows channel icon per message (chat/voice/sms).
- **Settings modal**: provider keys, Ollama URL, default model picker, Twilio fields + webhook URL hint, "test provider" buttons.
- Live updates via WS; reconnect with backoff. Theme: dark, compact, status lights with subtle glow; purple badge.

## 11. Electron

`electron/main.js`: finds Python (`AGENTDESK_PYTHON` env, else `backend/.venv/bin/python`, else `python3`), spawns `python -m agentdesk --port 8765`, polls `/api/health`, then loads `http://127.0.0.1:8765` (or `http://localhost:5173` when `AGENTDESK_DEV=1`). Kills backend on quit. `package.json` scripts: `dev` (concurrently: backend, vite, electron), `build` (vite build), `dist` (electron-builder mac arm64 dmg). Node 20+.

## 12. Tests (pytest, mock provider, no network)

- Planning: POST /api/projects → Administrator (mock returns a tool-call sequence or a fenced JSON plan) → project, plan v1 with ≥2 agents each with recommended_tier, agents created, tasks assigned.
- Status: run a task where agent A delegates to agent B: A goes 🟡 with waiting_on=B, B 🟢, then both 🔴; websocket events recorded.
- Cron: create cron job → purple badge data present in /api/state with human_freq; delete → gone.
- Channels: /api/chat returns Concierge reply; Twilio webhook with allowed number returns TwiML.
