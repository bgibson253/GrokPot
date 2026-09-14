"""Import from other agent tools (SPEC-v3 §33): adapters, orchestrator, endpoints, operate.

Every source gets a synthetic home built in ``tmp_path`` — no real tool is installed
here — and the adapters are pointed at them through ``settings.import_paths``. The
``run`` tests drive the real orchestrator (project, lead, agents, skills, memory,
messages, transcripts, cron + approvals, MCP, markers) and the endpoint tests go
through the app so the router's 400/404 mapping is covered too.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentdesk import config, db, store
from agentdesk.events import bus
from agentdesk.runtime import administrator, approvals, importer, importers, operate, prompts, scheduler, tools
from agentdesk.runtime.importers import base, claude_code, codex, hermes
from agentdesk.runtime.inbox import orchestrator

# --------------------------------------------------------------------------- #
# Fixture homes
# --------------------------------------------------------------------------- #


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _jsonl(path: Path, lines: list[Any], trailer: str = "", mtime: float | None = None) -> Path:
    body = "\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines) + "\n" + trailer
    _write(path, body)
    if mtime is not None:  # the adapters sort session files by mtime: make the order explicit
        os.utime(path, (mtime, mtime))
    return path


def _git_repo(path: Path, remote: str = "https://github.com/acme/widget.git") -> None:
    """A real git working copy with an origin (falls back to hand-written files without git)."""
    try:
        subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True, capture_output=True, timeout=20)
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True, capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        _write(path / ".git" / "HEAD", "ref: refs/heads/main\n")
        _write(path / ".git" / "config", f'[core]\n\trepositoryformatversion = 0\n[remote "origin"]\n\turl = {remote}\n')


def make_claude_home(root: Path) -> dict[str, Path]:
    """``~/.claude`` + ``~/.claude.json`` with one project (two sessions), a personal
    subagent and skill, plus the project directory itself (a git repo with a GitHub remote)."""
    home = root / "claude" / ".claude"
    project = root / "proj" / "widget"
    project.mkdir(parents=True)
    _write(
        root / "claude" / ".claude.json",
        json.dumps(
            {
                "oauthAccount": {"accessToken": "SECRET-TOKEN-NEVER-READ", "emailAddress": "ben@example.com"},
                "projects": {
                    str(project): {
                        "allowedTools": ["Bash"],
                        "history": [{"display": "fix the login bug", "pastedContents": {}}],
                        "mcpServers": {"cfgsrv": {"command": "npx", "args": ["-y", "cfg-mcp"], "env": {"CFG_API_KEY": "user-owned"}}},
                        "lastSessionId": "bbbb",
                    }
                },
            }
        ),
    )
    encoded = home / "projects" / claude_code.encode_path(str(project))
    _write(encoded / "memory" / "MEMORY.md", "# Memory\n\n## Deploys\nUse `make deploy`; never push to main.\n\n## Style\nBlack formatting, 110 columns.\n")
    _write(encoded / "memory" / "release-notes.md", "Release notes live in CHANGELOG.md.\n")
    old_session = [
        {"type": "user", "message": {"role": "user", "content": "Add a README"}, "uuid": "u1", "parentUuid": None, "sessionId": "aaaa", "cwd": str(project), "timestamp": "2026-09-09T09:00:00Z", "isSidechain": False, "version": "1.0"},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Done — README added."}], "model": "claude-sonnet-4-5"}, "uuid": "a1", "timestamp": "2026-09-09T09:00:05Z"},
    ]
    new_session = [
        {"type": "summary", "summary": "Fixing the login bug", "leafUuid": "a9"},
        {"type": "file-history-snapshot", "snapshot": {}},
        {"type": "user", "message": {"role": "user", "content": "Please fix the login bug"}, "uuid": "u2", "sessionId": "bbbb", "cwd": str(project), "timestamp": "2026-09-10T10:00:00Z", "isSidechain": False},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Looking at auth.py."}, {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "auth.py"}}], "model": "claude-opus-4-1"}, "timestamp": "2026-09-10T10:00:05Z"},
        {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "def login(): ..."}]}, "timestamp": "2026-09-10T10:00:06Z"},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Fixed: the token check was inverted."}]}, "timestamp": "2026-09-10T10:00:10Z"},
        {"type": "user", "message": {"role": "user", "content": "Thanks, now add a test"}, "timestamp": "2026-09-10T10:01:00Z", "isSidechain": False},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Test added."}]}, "timestamp": "2026-09-10T10:01:30Z"},
        {"type": "user", "message": {"role": "user", "content": "a sidechain line"}, "isSidechain": True, "timestamp": "2026-09-10T10:02:00Z"},
        {"type": "progress", "data": {"type": "hook"}},
        {"type": "queue-operation", "operation": "enqueue", "content": "later"},
        {"type": "attachment", "attachment": {}},
    ]
    _jsonl(encoded / "aaaa.jsonl", old_session, mtime=1_757_400_000)
    _jsonl(encoded / "bbbb.jsonl", new_session, trailer="{this is not json\n[1, 2]\n", mtime=1_757_500_000)
    # A leftover folder that decodes to nothing on this machine.
    (home / "projects" / "-Users-nobody-gone-project").mkdir(parents=True)
    # Personal (opt-in) subagent and skill.
    _write(home / "agents" / "helper.md", "---\nname: helper\ndescription: A personal helper\nmodel: haiku\n---\nYou help with everything.\n")
    _write(home / "skills" / "personal-notes" / "SKILL.md", "---\nname: Personal notes\ndescription: How I take notes\n---\n## Steps\n1. Write it down.\n")
    # The project directory.
    _write(project / "CLAUDE.md", "# Widget\n\nA widget that widgets things, built in Python.\n\n## Rules\n- Run the tests before every commit.\n")
    _write(project / ".claude" / "CLAUDE.md", "## Team conventions\nUse conventional commits.\n")
    _write(project / "CLAUDE.local.md", "Local: the staging URL is http://localhost:9000.\n")
    _write(project / ".claude" / "agents" / "reviewer.md", "---\nname: reviewer\ndescription: Reviews every change for defects\nmodel: opus\ntools: Read, Grep, Bash\n---\nYou review code. Use the x skill for the checklist and report findings by severity.\n")
    _write(project / ".claude" / "agents" / "scribe.md", "---\nname: scribe\ndescription: Writes docs\nmodel: haiku\nmemory: project\n---\nYou write documentation.\n")
    _write(project / ".claude" / "agent-memory" / "reviewer" / "MEMORY.md", "## Hot spots\nauth.py breaks often.\n")
    _write(project / ".claude" / "skills" / "x" / "SKILL.md", "---\nname: X skill\ndescription: The x checklist\n---\n## Checklist\n- [ ] x\n")
    _write(project / ".claude" / "skills" / "x" / "scripts" / "run.sh", "#!/bin/sh\necho x\n")
    _write(project / ".claude" / "commands" / "fix.md", "Fix the bug described in $ARGUMENTS, then run the tests.\n")
    _write(project / ".mcp.json", json.dumps({"mcpServers": {"docs": {"command": "npx", "args": ["-y", "docs-mcp"]}, "web": {"url": "https://mcp.example.com/sse", "type": "sse", "headers": {"X-Token": "abc"}}}}))
    _write(project / "src" / "app.py", "print('hi')\n")
    _write(project / "README.md", "# widget\n")
    _write(project / "node_modules" / "left-pad" / "index.js", "module.exports = 1\n")
    (project / "big.bin").write_bytes(b"\x00" * (1024 * 1024 + 10))  # over a 1 MB per-file limit
    _git_repo(project)
    return {"home": home, "project": project, "encoded": encoded}


def make_codex_home(root: Path) -> dict[str, Path]:
    home = root / "codex"
    project = root / "proj2" / "gadget"
    project.mkdir(parents=True)
    _write(
        home / "config.toml",
        f'model = "gpt-5-codex"\nmodel_provider = "openai"\n\n[projects."{project}"]\ntrust_level = "trusted"\n\n'
        '[projects."/nonexistent/old-project"]\ntrust_level = "trusted"\n\n'
        '[mcp_servers.docs]\ncommand = "npx"\nargs = ["-y", "docs-mcp"]\n\n[mcp_servers.remote]\nurl = "https://mcp.example.com/sse"\n\n'
        '[profiles.fast]\nmodel = "gpt-5-mini"\n',
    )
    _write(home / "AGENTS.md", "Always answer in British English.\n")
    _write(home / "memories" / "MEMORY.md", "## Preferences\nThe user likes short answers.\n")
    _write(home / "memories" / "projects" / "gadget.md", "gadget ships weekly.\n")
    _write(home / "skills" / "personal-deploy" / "SKILL.md", "---\nname: Personal deploy\ndescription: My deploy routine\n---\n1. Deploy.\n")
    _write(project / "AGENTS.md", "# Gadget\n\nA gadget that gadgets, written in Go.\n\n## Testing\nRun `go test ./...`.\n")
    _write(project / "AGENTS.override.md", "Override: never touch vendor/.\n")
    _write(project / ".codex" / "skills" / "lint" / "SKILL.md", "---\nname: Lint\ndescription: Run the linters\n---\n1. golangci-lint run\n")
    _write(project / ".agents" / "skills" / "deploy" / "SKILL.md", "---\nname: Deploy\ndescription: Ship it\n---\n1. make deploy\n")
    sessions = home / "sessions"
    first = [
        {"timestamp": "2026-09-09T08:00:00Z", "type": "session_meta", "payload": {"id": "s-old", "timestamp": "2026-09-09T08:00:00Z", "cwd": str(project), "originator": "codex_cli_rs", "cli_version": "0.40.0", "instructions": "# Gadget\n\nA gadget", "source": "cli"}},
        {"timestamp": "2026-09-09T08:00:01Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<user_instructions>\n# Gadget\n</user_instructions>"}]}},
        {"timestamp": "2026-09-09T08:00:02Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Refactor the config loader"}]}},
        {"timestamp": "2026-09-09T08:00:03Z", "type": "response_item", "payload": {"type": "reasoning", "summary": [{"type": "summary_text", "text": "thinking"}]}},
        {"timestamp": "2026-09-09T08:00:04Z", "type": "response_item", "payload": {"type": "function_call", "name": "shell", "arguments": "{\"cmd\": [\"ls\"]}", "call_id": "c1"}},
        {"timestamp": "2026-09-09T08:00:05Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1", "output": "main.go"}},
        {"timestamp": "2026-09-09T08:00:06Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Refactored the loader into config.go."}]}},
        {"timestamp": "2026-09-09T08:00:07Z", "type": "turn_context", "payload": {"cwd": str(project), "model": "gpt-5-codex"}},
    ]
    second = [
        '{"record_type": "state", "state": {"foo": 1}}',  # an older file shape: skipped
        {"timestamp": "2026-09-10T12:00:00Z", "type": "session_meta", "payload": {"id": "s-new", "timestamp": "2026-09-10T12:00:00Z", "cwd": str(project), "originator": "codex_cli_rs", "cli_version": "0.41.0", "instructions": None, "source": "vscode"}},
        {"timestamp": "2026-09-10T12:00:01Z", "type": "response_item", "payload": {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "system-ish"}]}},
        {"timestamp": "2026-09-10T12:00:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": "Add retries to the client"}},
        {"timestamp": "2026-09-10T12:00:03Z", "type": "event_msg", "payload": {"type": "agent_message", "message": "Added exponential backoff."}},
        {"timestamp": "2026-09-10T12:00:04Z", "type": "event_msg", "payload": {"type": "token_count", "info": {}}},
        {"timestamp": "2026-09-10T12:00:05Z", "type": "compacted", "payload": {"message": "compacted"}},
    ]
    elsewhere = [
        {"timestamp": "2026-09-11T12:00:00Z", "type": "session_meta", "payload": {"id": "s-gone", "cwd": "/nonexistent/old-project", "instructions": None}},
        {"timestamp": "2026-09-11T12:00:01Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hello"}]}},
    ]
    _jsonl(sessions / "2026" / "09" / "09" / "rollout-2026-09-09T08-00-00-11111111-1111-1111-1111-111111111111.jsonl", first, mtime=1_757_400_000)
    _jsonl(sessions / "2026" / "09" / "10" / "rollout-2026-09-10T12-00-00-22222222-2222-2222-2222-222222222222.jsonl", second, trailer="garbage line\n", mtime=1_757_500_000)
    _jsonl(sessions / "2026" / "09" / "11" / "rollout-2026-09-11T12-00-00-33333333-3333-3333-3333-333333333333.jsonl", elsewhere, mtime=1_757_600_000)
    _jsonl(home / "history.jsonl", [{"session_id": "s-new", "ts": 1757505600, "text": "Add retries to the client"}])
    return {"home": home, "project": project}


def make_openclaw_home(root: Path) -> dict[str, Path]:
    home = root / "openclaw"
    workspace = home / "workspace"
    scout = home / "workspace-scout"
    _write(
        home / "openclaw.json",
        "{\n"
        "  // the gateway config\n"
        "  agents: {\n"
        f'    defaults: {{ workspace: "{workspace}", }},\n'
        "    entries: [\n"
        '      { id: "main", name: "Atlas", model: "anthropic/claude-opus-4-1", identity: { name: "Atlas", emoji: "🧭" }, },\n'
        f'      {{ id: "scout", name: "Scout", workspace: "{scout}", model: {{ primary: "openai/gpt-5-mini", fallbacks: [] }} }},\n'
        "    ],\n"
        "  },\n"
        "  /* channels */\n"
        '  bindings: [ { agentId: "main", match: { channel: "telegram", accountId: "a" } }, { agentId: "main", match: { channel: "whatsapp" } }, ],\n'
        '  gateway: { auth: { token: "SECRET-GATEWAY-TOKEN" } },\n'
        "}\n",
    )
    _write(workspace / "SOUL.md", "# Atlas\n\nYou are Atlas, a calm assistant who plans the day.\n\n## Voice\nWarm, short.\n")
    _write(workspace / "IDENTITY.md", "---\nname: Atlas\n---\nAtlas keeps the household running.\n")
    _write(workspace / "AGENTS.md", "## Rules\n- Confirm before spending money.\n")
    _write(workspace / "USER.md", "The user is Ben, in Lisbon (UTC+1).\n")
    _write(workspace / "MEMORY.md", "# Memory\n\n## Family\nTwo kids, school run at 8.\n\n## Preferences\nCoffee, not tea.\n")
    _write(workspace / "memory" / "2026-09-10.md", "Booked the dentist for Friday.\n")
    _write(workspace / "skills" / "grocery" / "SKILL.md", "---\nname: Grocery run\ndescription: Weekly groceries\n---\n1. Check the fridge.\n")
    _write(workspace / "HEARTBEAT.md", "Every hour: check the calendar.\n")
    _write(workspace / "TOOLS.md", "Tools: calendar, email.\n")
    _write(workspace / "notes.txt", "plain text note\n")
    (workspace / "photo.bin").write_bytes(b"\x00\x01" * 100)
    _write(workspace / "node_modules" / "x" / "index.js", "1\n")
    _write(scout / "SOUL.md", "You are Scout, a news scout.\n")
    _write(home / "skills" / "shared-web" / "SKILL.md", "---\nname: Shared web\ndescription: Shared browsing routine\n---\n1. Open the page.\n")
    sessions = home / "agents" / "main" / "sessions"
    _write(
        sessions / "sessions.json",
        json.dumps(
            {
                "agent:main:telegram:1": {"sessionId": "sess-1", "sessionFile": "sess-1.jsonl", "updatedAt": 1757500000000, "label": "Morning plan", "channel": "telegram"},
                "agent:main:web:2": {"sessionId": "sess-missing", "updatedAt": 1757400000000},
            }
        ),
    )
    _jsonl(
        sessions / "sess-1.jsonl",
        [
            {"type": "session", "id": "sess-1", "version": 1},
            {"type": "message", "role": "user", "content": "Plan my morning", "timestamp": "2026-09-10T07:00:00Z"},
            {"type": "message", "role": "assistant", "content": [{"type": "text", "text": "School run at 8, then the dentist."}], "timestamp": "2026-09-10T07:00:03Z"},
            {"type": "event", "name": "tool", "content": "ignored"},
        ],
        trailer="{bad json\n",
    )
    _jsonl(
        sessions / "sess-2.jsonl",
        [
            {"message": {"role": "user", "content": "Any news?"}, "timestamp": "2026-09-08T07:00:00Z"},
            {"message": {"role": "assistant", "content": "Nothing new."}, "timestamp": "2026-09-08T07:00:02Z"},
        ],
    )
    db_path = home / "agents" / "main" / "agent" / "openclaw-agent.sqlite"
    db_path.parent.mkdir(parents=True)
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT, created_at TEXT)")
        connection.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, created_at TEXT)")
        connection.execute("INSERT INTO sessions VALUES ('db-1', 'Dinner ideas', '2026-09-11T18:00:00Z')")
        connection.executemany(
            "INSERT INTO messages (session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            [
                ("db-1", "user", "What's for dinner?", "2026-09-11T18:00:00Z"),
                ("db-1", "assistant", json.dumps([{"type": "text", "text": "Pasta."}]), "2026-09-11T18:00:02Z"),
                ("db-1", "system", "ignored", "2026-09-11T18:00:03Z"),
            ],
        )
    odd = home / "agents" / "scout" / "agent" / "openclaw-agent.sqlite"
    odd.parent.mkdir(parents=True)
    with sqlite3.connect(odd) as connection:
        connection.execute("CREATE TABLE kv (k TEXT, v TEXT)")
    _write(
        home / "cron" / "jobs.json",
        json.dumps(
            {
                "jobs": [
                    {"id": "j1", "name": "Morning brief", "enabled": True, "agentId": "main", "schedule": "0 8 * * *", "payload": {"kind": "agentTurn", "message": "Summarise the calendar and the news."}},
                    {"id": "j2", "name": "Quarter check", "enabled": False, "agentId": "main", "schedule": {"kind": "every", "everyMs": 900000}, "payload": {"kind": "systemEvent", "text": "Check the inbox."}},
                    {"id": "j3", "name": "Odd interval", "enabled": True, "agentId": "main", "schedule": {"kind": "every", "everyMs": 5400000}, "payload": {"kind": "agentTurn", "prompt": "Every 90 minutes."}},
                    {"id": "j4", "name": "Feeds", "enabled": True, "agentId": "scout", "schedule": {"kind": "cron", "expr": "30 7 * * 1-5"}, "payload": {"kind": "agentTurn", "prompt": "Scout the feeds."}},
                    "not a job",
                ]
            }
        ),
    )
    return {"home": home, "workspace": workspace, "scout": scout}


def make_hermes_home(root: Path) -> dict[str, Path]:
    home = root / "hermes"
    _write(home / "config.yaml", "model: claude-sonnet-4-5\nprovider: anthropic\n")
    _write(home / "SOUL.md", "# Hermes\n\nHermes is a research companion that keeps track of papers.\n")
    _write(home / "memories" / "MEMORY.md", "## Reading list\n- Attention is all you need\n\n## Habits\nReads in the morning.\n")
    _write(home / "memories" / "USER.md", "The user is a PhD student.\n")
    _write(home / "skills" / "research" / "SKILL.md", "---\nname: Research\ndescription: How to research a paper\n---\n1. Read the abstract.\n")
    _write(
        home / "cron" / "jobs.json",
        json.dumps(
            [
                {"id": "h1", "name": "Daily digest", "schedule": "daily 09:00", "prompt": "Summarise new arXiv papers.", "enabled": True, "deliver": "telegram"},
                {"id": "h2", "name": "Half-hourly", "schedule": "*/30 * * * *", "prompt": "Check the inbox.", "enabled": True},
                {"id": "h3", "name": "Fuzzy", "schedule": "whenever it rains", "prompt": "Bring an umbrella.", "enabled": True},
            ]
        ),
    )
    db_path = home / "state.db"
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, title TEXT, started_at TEXT, ended_at TEXT, cwd TEXT, model TEXT, message_count INTEGER)")
        connection.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, timestamp TEXT, tool_calls TEXT, tool_name TEXT)")
        connection.execute("INSERT INTO sessions VALUES ('hs-1', 'cli', 'Paper triage', '2026-09-10T09:00:00Z', '2026-09-10T09:30:00Z', '/home/ben', 'claude-sonnet-4-5', 4)")
        connection.execute("INSERT INTO sessions VALUES ('hs-2', 'telegram', NULL, '2026-09-11T09:00:00Z', NULL, '', '', 2)")
        connection.executemany(
            "INSERT INTO messages (session_id, role, content, timestamp, tool_calls, tool_name) VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("hs-1", "user", "Triage today's papers", "2026-09-10T09:00:00Z", None, None),
                ("hs-1", "assistant", "Searching arXiv.", "2026-09-10T09:00:02Z", json.dumps([{"name": "web_search", "arguments": {}}]), None),
                ("hs-1", "tool", "[results]", "2026-09-10T09:00:03Z", None, "web_search"),
                ("hs-1", "assistant", "Three papers worth reading.", "2026-09-10T09:00:10Z", None, None),
                ("hs-2", "user", "Remind me to read", "2026-09-11T09:00:00Z", None, None),
                ("hs-2", "tool", "{\"ok\": true}", "2026-09-11T09:00:01Z", None, "set_reminder"),
                ("hs-2", "assistant", "Noted.", "2026-09-11T09:00:02Z", None, None),
            ],
        )
    profile = home / "profiles" / "work"
    _write(profile / "config.yaml", "model:\n  default: gpt-5-mini\nprovider: openai\n")
    _write(profile / "SOUL.md", "Work Hermes handles tickets.\n")
    _write(profile / "memories" / "MEMORY.md", "## Team\nAlice is the lead.\n")
    with sqlite3.connect(profile / "state.db") as connection:
        connection.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
    return {"home": home, "profile": profile}


def point_at(**homes: Path | str) -> None:
    """Point the adapters at fixture homes through ``settings.import_paths``."""
    config.update_settings({"import_paths": {key: str(value) for key, value in homes.items()}})


@pytest.fixture()
def homes(data_dir: Path, tmp_path: Path) -> dict[str, dict[str, Path]]:
    """Every fixture home, with the four tool adapters pointed at them."""
    built = {
        "claude_code": make_claude_home(tmp_path),
        "codex": make_codex_home(tmp_path),
        "openclaw": make_openclaw_home(tmp_path),
        "hermes": make_hermes_home(tmp_path),
    }
    point_at(**{key: value["home"] for key, value in built.items()})
    importer.reset()
    return built


@pytest.fixture()
def nowhere(data_dir: Path, tmp_path: Path) -> Path:
    """Every home override points at a folder that does not exist."""
    missing = tmp_path / "missing"
    point_at(claude_code=missing / "claude", codex=missing / "codex", openclaw=missing / "openclaw", hermes=missing / "hermes")
    importer.reset()
    return missing


@pytest.fixture()
async def running(homes: dict[str, dict[str, Path]]) -> AsyncIterator[dict[str, dict[str, Path]]]:
    """The fixture homes plus a bound event bus, core agents and an orchestrator that is shut down after."""
    bus.bind_loop(asyncio.get_running_loop())
    await db.run_db(store.ensure_core_agents)
    try:
        yield homes
    finally:
        await importer.shutdown()
        await orchestrator.shutdown()


async def run_import(source: str, candidate_ids: list[str], options: dict[str, Any] | None = None, path: str = "") -> dict[str, Any]:
    job_id = await importer.run(source, candidate_ids, options or {}, path)
    record = await importer.wait(job_id, timeout=60)
    assert record is not None and record["status"] == "done", record
    return record


def _project_of(record: dict[str, Any], index: int = 0) -> dict[str, Any]:
    project = db.with_session(store.get_project, int(record["projects"][index]["id"]))
    assert project is not None
    return project


# --------------------------------------------------------------------------- #
# Sources and scans
# --------------------------------------------------------------------------- #


def test_sources_report_found_and_not_found_with_the_paths(homes: dict[str, dict[str, Path]], tmp_path: Path) -> None:
    point_at(claude_code=homes["claude_code"]["home"], codex=tmp_path / "missing-codex", openclaw=homes["openclaw"]["home"], hermes=tmp_path / "missing-hermes")
    listing = {entry["id"]: entry for entry in importer.sources()}
    assert list(listing) == ["claude_code", "codex", "openclaw", "hermes", "folder", "describe"]
    assert listing["claude_code"]["found"] is True
    assert listing["claude_code"]["home"] == str(homes["claude_code"]["home"])
    assert listing["claude_code"]["candidates"] == 1  # the project; the undecodable leftover folder is not a candidate
    assert listing["codex"]["found"] is False
    assert listing["codex"]["home"] == str(tmp_path / "missing-codex")
    assert "Not found" in listing["codex"]["note"]
    assert listing["openclaw"]["found"] is True and listing["openclaw"]["candidates"] == 2
    assert listing["hermes"]["found"] is False
    assert listing["folder"]["found"] is False and listing["folder"]["candidates"] is None
    assert listing["describe"]["found"] is True and listing["describe"]["note"] == "Paste a description"
    for entry in listing.values():
        assert entry["name"] and entry["blurb"]
    assert listing["claude_code"]["default_workspace"] == "link"
    assert listing["openclaw"]["default_workspace"] == "copy"


def test_home_resolution_prefers_settings_then_env_then_default(nowhere: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert claude_code.home() == nowhere / "claude"
    config.update_settings({"import_paths": {}})
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "env-hermes"))
    assert hermes.home() == tmp_path / "env-hermes"
    monkeypatch.delenv("HERMES_HOME")
    assert hermes.home() == Path.home() / ".hermes"
    assert codex.home("/tmp/explicit") == Path("/tmp/explicit")
    assert importers.folder.home() is None and importers.describe.home() is None


def test_scan_claude_code(homes: dict[str, dict[str, Path]]) -> None:
    result = importer.scan("claude_code")
    assert result["found"] is True and result["home"] == str(homes["claude_code"]["home"])
    assert len(result["candidates"]) == 1
    candidate = result["candidates"][0]
    project = homes["claude_code"]["project"]
    assert candidate["id"] == str(project) and candidate["path"] == str(project)
    assert candidate["name"] == "widget" and candidate["kind"] == "project"
    assert candidate["counts"] == {"sessions": 2, "agents": 2, "skills": 2, "memories": 3, "cron": 0, "mcp": 3}
    assert candidate["already_imported"] is None
    assert candidate["updated_at"]
    assert any("could not decode" in w and "-Users-nobody-gone-project" in w for w in result["warnings"])
    assert "SECRET" not in json.dumps(result)


def test_claude_folder_encoding_and_decoding(tmp_path: Path) -> None:
    assert claude_code.encode_path("/Users/example/code/my.app") == "-Users-example-code-my-app"
    assert claude_code.encode_path_spec("/Users/example/code/my_app") == "-Users-example-code-my_app"
    known = {"-Users-example-code-my-app": "/Users/example/code/my.app"}
    assert claude_code.decode_folder("-Users-example-code-my-app", known) == "/Users/example/code/my.app"
    real = tmp_path / "real" / "dir"
    real.mkdir(parents=True)
    assert claude_code.decode_folder(claude_code.encode_path(str(real)), {}) == str(real)
    assert claude_code.decode_folder("-no-such-dir-anywhere-here", {}) == ""
    assert claude_code.decode_folder("plain", {}) == ""


def test_scan_codex(homes: dict[str, dict[str, Path]]) -> None:
    result = importer.scan("codex")
    assert result["found"] is True
    assert [c["name"] for c in result["candidates"]] == ["gadget"]
    candidate = result["candidates"][0]
    assert candidate["id"] == str(homes["codex"]["project"])
    assert candidate["counts"] == {"sessions": 2, "agents": 0, "skills": 2, "memories": 2, "cron": 0, "mcp": 2}
    assert candidate["note"] == "from config.toml"
    assert any("/nonexistent/old-project" in w for w in result["warnings"])


def test_scan_openclaw(homes: dict[str, dict[str, Path]]) -> None:
    result = importer.scan("openclaw")
    assert result["found"] is True
    by_id = {c["id"]: c for c in result["candidates"]}
    assert set(by_id) == {"main", "scout"}
    atlas = by_id["main"]
    assert atlas["name"] == "Atlas" and atlas["kind"] == "agent"
    assert atlas["path"] == str(homes["openclaw"]["workspace"])
    # two legacy JSONL files + one SQLite session; one workspace skill + one shared; MEMORY.md + memory/*.md
    assert atlas["counts"] == {"sessions": 3, "agents": 1, "skills": 2, "memories": 2, "cron": 3, "mcp": 0}
    assert "channels: telegram, whatsapp" in atlas["note"]
    scout = by_id["scout"]
    assert scout["name"] == "Scout" and scout["path"] == str(homes["openclaw"]["scout"])
    assert scout["counts"]["cron"] == 1 and scout["counts"]["skills"] == 1
    assert "SECRET" not in json.dumps(result)


def test_openclaw_falls_back_to_the_default_agent_when_the_config_is_broken(data_dir: Path, tmp_path: Path) -> None:
    home = tmp_path / "oc"
    _write(home / "openclaw.json", "{ this is: not json5 at all ]")
    _write(home / "workspace" / "SOUL.md", "Default soul.\n")
    point_at(openclaw=home)
    result = importer.scan("openclaw")
    assert result["found"] is True
    assert [c["id"] for c in result["candidates"]] == ["main"]
    assert result["candidates"][0]["path"] == str(home / "workspace")
    assert any("openclaw.json could not be parsed" in w for w in result["warnings"])


def test_scan_hermes(homes: dict[str, dict[str, Path]]) -> None:
    result = importer.scan("hermes")
    assert result["found"] is True
    by_id = {c["id"]: c for c in result["candidates"]}
    assert set(by_id) == {"main", "profile:work"}
    main = by_id["main"]
    assert main["name"] == "Hermes" and main["kind"] == "profile"
    assert main["counts"] == {"sessions": 2, "agents": 1, "skills": 1, "memories": 2, "cron": 3, "mcp": 0}
    work = by_id["profile:work"]
    assert work["name"] == "Hermes · work" and work["path"] == str(homes["hermes"]["profile"])
    assert work["counts"]["sessions"] == 0 and "no sessions table" in work["note"]


def test_scan_folder_and_its_manifest(data_dir: Path, tmp_path: Path) -> None:
    folder = tmp_path / "any" / "notes-app"
    _write(folder / "README.md", "# Notes app\n\nA notes app for the terminal.\n")
    _write(folder / "skills" / "tidy" / "SKILL.md", "---\nname: Tidy\ndescription: Tidy up\n---\n1. Tidy.\n")
    _write(folder / "MEMORY.md", "## Facts\nIt uses SQLite.\n")
    _write(folder / "memory" / "2026-09-01.md", "Started the project.\n")
    _write(folder / ".mcp.json", json.dumps({"mcpServers": {"fs": {"command": "mcp-fs", "args": []}}}))
    result = importer.scan("folder", str(folder))
    assert result["found"] is True and result["home"] == str(folder)
    candidate = result["candidates"][0]
    assert candidate["id"] == str(folder) and candidate["name"] == "notes-app"
    assert candidate["counts"] == {"sessions": 0, "agents": 0, "skills": 1, "memories": 2, "cron": 0, "mcp": 1}
    assert candidate["note"] == "README.md"
    manifest = importer.preview("folder", str(folder))
    assert manifest["goal"] == "A notes app for the terminal."
    assert manifest["instructions_from"] == ["README.md"]
    assert [s["slug"] for s in manifest["skills"]] == ["tidy"]
    assert manifest["memories"] == 2 and manifest["mcp"] == [{"id": "folder-fs", "transport": "stdio"}]
    assert manifest["workspace_default"] == "link"
    # A path that is not a folder is "not found", never an error.
    missing = importer.scan("folder", str(tmp_path / "nope"))
    assert missing["found"] is False and missing["candidates"] == []
    with pytest.raises(importer.ImporterError):
        importer.scan("folder", "")
    with pytest.raises(importer.ImporterError):
        importer.scan("describe")
    with pytest.raises(importer.ImporterError):
        importer.scan("grok")


# --------------------------------------------------------------------------- #
# Manifests
# --------------------------------------------------------------------------- #


def test_manifest_claude_code(homes: dict[str, dict[str, Path]]) -> None:
    project = homes["claude_code"]["project"]
    manifest = importer.preview("claude_code", str(project))
    assert manifest["source"] == "claude_code" and manifest["candidate_id"] == str(project)
    assert manifest["name"] == "widget" and manifest["path"] == str(project)
    assert manifest["goal"] == "A widget that widgets things, built in Python."
    assert manifest["instructions_from"] == ["CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md"]
    assert 0 < manifest["instructions_chars"] <= base.MAX_INSTRUCTIONS
    agents = {a["name"]: a for a in manifest["agents"]}
    assert set(agents) == {"reviewer", "scribe"}
    assert agents["reviewer"]["tier"] == "frontier" and agents["reviewer"]["role"] == "Reviews every change for defects"
    assert agents["reviewer"]["source_file"] == ".claude/agents/reviewer.md" and agents["reviewer"]["prompt_chars"] > 0
    assert agents["scribe"]["tier"] == "fast"
    assert [(s["slug"], s["name"]) for s in manifest["skills"]] == [("x", "x"), ("fix", "fix")]
    assert manifest["memories"] == 4  # two MEMORY.md sections, one topic file, one agent-memory section
    sessions = manifest["sessions"]
    assert [s["id"] for s in sessions] == ["bbbb", "aaaa"]  # newest first (file mtime)
    assert sessions[0]["title"] == "Fixing the login bug" and sessions[0]["messages"] == 4
    assert sessions[0]["updated_at"].startswith("2026-09-10T10:01:30")
    assert sessions[1]["title"] == "Add a README" and sessions[1]["messages"] == 2
    assert manifest["sessions_total"] == 2
    assert manifest["cron"] == []
    assert {m["id"] for m in manifest["mcp"]} == {"claude_code-docs", "claude_code-web", "claude_code-cfgsrv"}
    assert next(m for m in manifest["mcp"] if m["id"] == "claude_code-web")["transport"] == "http"
    assert manifest["workspace"]["path"] == str(project) and manifest["workspace"]["files"] >= 8
    assert any("bbbb.jsonl" in w and "skipped 2 line(s)" in w for w in manifest["warnings"])
    assert manifest["already_imported"] is None
    assert "SECRET" not in json.dumps(manifest)


def test_claude_sessions_fold_tool_blocks_and_skip_sidechains(homes: dict[str, dict[str, Path]]) -> None:
    bundle = claude_code.load(str(homes["claude_code"]["project"]))
    assert bundle is not None
    session = next(s for s in bundle.sessions if s.id == "bbbb")
    assert [m["role"] for m in session.messages] == ["user", "assistant", "user", "assistant"]
    assert session.messages[1]["content"] == "Looking at auth.py.\n[tool: Read]\nFixed: the token check was inverted."
    assert all("sidechain" not in m["content"] for m in session.messages)
    assert session.model == "claude-opus-4-1" and session.cwd == str(homes["claude_code"]["project"])
    # Subagent prompts carry the tools note; the personal ones only when asked for.
    reviewer = next(a for a in bundle.agents if a.name == "reviewer")
    assert reviewer.tools == ["Read", "Grep", "Bash"] and "these tools: Read, Grep, Bash" in reviewer.prompt
    assert reviewer.model == "opus"
    assert {a.name for a in bundle.agents} == {"reviewer", "scribe"}
    personal = claude_code.load(str(homes["claude_code"]["project"]), importers.Options(personal=True))
    assert personal is not None
    assert {a.name for a in personal.agents} == {"reviewer", "scribe", "helper"}
    assert next(a for a in personal.agents if a.name == "helper").tier == "fast"
    assert [s.name for s in personal.skills] == ["x", "fix", "personal-notes"]
    memory_keys = {m.key: m for m in bundle.memories}
    assert memory_keys["Deploys"].pinned and memory_keys["release-notes"].pinned is False
    assert memory_keys["reviewer: Hot spots"].content == "auth.py breaks often."


def test_manifest_codex(homes: dict[str, dict[str, Path]]) -> None:
    project = homes["codex"]["project"]
    manifest = importer.preview("codex", str(project))
    assert manifest["name"] == "gadget" and manifest["goal"] == "A gadget that gadgets, written in Go."
    assert manifest["instructions_from"] == ["AGENTS.md", "AGENTS.override.md", "~/.codex/AGENTS.md (global instructions)"]
    assert manifest["model"] == "gpt-5-codex"
    assert manifest["agents"] == []
    assert [s["slug"] for s in manifest["skills"]] == ["lint", "deploy"]
    assert manifest["memories"] == 2
    sessions = manifest["sessions"]
    assert [s["id"] for s in sessions] == ["s-new", "s-old"]
    assert sessions[0]["title"] == "Add retries to the client" and sessions[0]["messages"] == 2
    assert sessions[1]["title"] == "Refactor the config loader" and sessions[1]["messages"] == 2
    assert manifest["sessions_total"] == 2  # the rollout in another cwd is not this project's
    assert {m["id"]: m["transport"] for m in manifest["mcp"]} == {"codex-docs": "stdio", "codex-remote": "http"}
    assert any("garbage" in w or "skipped" in w for w in manifest["warnings"])
    bundle = codex.load(str(project))
    assert bundle is not None
    old = next(s for s in bundle.sessions if s.id == "s-old")
    assert old.messages[0]["content"] == "Refactor the config loader"
    assert old.messages[1]["content"] == "[tool: shell]\nRefactored the loader into config.go."
    assert bundle.tier == "frontier"
    personal = codex.load(str(project), importers.Options(personal=True))
    assert personal is not None and [s.name for s in personal.skills] == ["lint", "deploy", "personal-deploy"]


def test_manifest_openclaw(homes: dict[str, dict[str, Path]]) -> None:
    manifest = importer.preview("openclaw", "main")
    assert manifest["name"] == "Atlas" and manifest["kind"] == "agent"
    assert manifest["goal"] == "Atlas keeps the household running."
    assert manifest["instructions_from"] == ["SOUL.md", "IDENTITY.md", "AGENTS.md", "USER.md", "TOOLS.md", "HEARTBEAT.md"]
    assert manifest["model"] == "anthropic/claude-opus-4-1"
    assert [s["slug"] for s in manifest["skills"]] == ["grocery", "shared-web"]
    assert manifest["memories"] == 3
    sessions = {s["id"]: s for s in manifest["sessions"]}
    assert set(sessions) == {"sess-1", "sess-2", "db-1"}
    assert sessions["sess-1"]["title"] == "Morning plan (telegram)" and sessions["sess-1"]["messages"] == 2
    assert sessions["db-1"]["title"] == "Dinner ideas" and sessions["db-1"]["messages"] == 2
    assert sessions["sess-2"]["title"] == "Any news?"
    assert [s["id"] for s in manifest["sessions"]][0] == "db-1"  # newest first
    cron = {c["name"]: c for c in manifest["cron"]}
    assert set(cron) == {"Morning brief", "Quarter check", "Odd interval"}
    assert cron["Morning brief"]["schedule"] == "0 8 * * *" and cron["Morning brief"]["prompt"] == "Summarise the calendar and the news."
    assert cron["Quarter check"]["schedule"] == "*/15 * * * *" and cron["Quarter check"]["enabled"] is False
    assert cron["Odd interval"]["schedule"] == "every 90 min" and cron["Odd interval"]["note"]
    assert manifest["note"] == "channels: telegram, whatsapp"
    assert any("sess-1.jsonl" in w and "skipped 1 line" in w for w in manifest["warnings"])
    assert "SECRET" not in json.dumps(manifest)
    scout = importer.preview("openclaw", "scout")
    assert scout["name"] == "Scout" and scout["model"] == "openai/gpt-5-mini"
    assert scout["cron"][0]["schedule"] == "30 7 * * 1-5"
    assert any("no table with role/content" in w for w in scout["warnings"])
    assert scout["sessions"] == []


def test_manifest_hermes(homes: dict[str, dict[str, Path]]) -> None:
    manifest = importer.preview("hermes", "main")
    assert manifest["name"] == "Hermes" and manifest["kind"] == "profile"
    assert manifest["goal"] == "Hermes is a research companion that keeps track of papers."
    assert manifest["instructions_from"] == ["SOUL.md", "memories/USER.md"]
    assert manifest["model"] == "anthropic:claude-sonnet-4-5"
    assert [s["slug"] for s in manifest["skills"]] == ["research"]
    assert manifest["memories"] == 2
    sessions = {s["id"]: s for s in manifest["sessions"]}
    assert sessions["hs-1"]["title"] == "Paper triage (cli)" and sessions["hs-1"]["messages"] == 2
    assert sessions["hs-2"]["title"] == "Remind me to read (telegram)"
    cron = {c["name"]: c for c in manifest["cron"]}
    assert cron["Daily digest"]["schedule"] == "0 9 * * *"
    assert cron["Half-hourly"]["schedule"] == "*/30 * * * *"
    assert cron["Fuzzy"]["schedule"] == "whenever it rains" and "could not convert" in cron["Fuzzy"]["note"]
    bundle = hermes.load("main")
    assert bundle is not None
    triage = next(s for s in bundle.sessions if s.id == "hs-1")
    assert triage.messages[1]["content"] == "Searching arXiv.\n[tool: web_search]\nThree papers worth reading."
    assert triage.model == "claude-sonnet-4-5" and triage.cwd == "/home/ben"
    reminder = next(s for s in bundle.sessions if s.id == "hs-2")
    assert [m["content"] for m in reminder.messages] == ["Remind me to read", "[tool: set_reminder]\nNoted."]
    work = importer.preview("hermes", "profile:work")
    assert work["name"] == "Hermes · work" and work["model"] == "openai:gpt-5-mini"
    assert work["sessions"] == [] and any("no messages table" in w for w in work["warnings"])
    with pytest.raises(importer.ImporterError):
        importer.preview("hermes", "profile:../escape")
    with pytest.raises(importer.ImporterError):
        importer.preview("claude_code", "/no/such/project")


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #


def test_schedule_conversion() -> None:
    convert = importers.cron_from_schedule
    assert convert("0 9 * * 1-5") == ("0 9 * * 1-5", "")
    assert convert({"kind": "cron", "expr": "15 7 * * *"}) == ("15 7 * * *", "")
    assert convert({"kind": "every", "everyMs": 1_800_000}) == ("*/30 * * * *", "")
    assert convert({"kind": "every", "everyMs": 3_600_000}) == ("0 * * * *", "")
    assert convert({"kind": "every", "everyMs": 7_200_000}) == ("0 */2 * * *", "")
    assert convert({"kind": "every", "everyMs": 5_400_000})[0] == ""  # 90 minutes: warn
    assert convert("every 30m") == ("*/30 * * * *", "")
    assert convert("every 2h") == ("0 */2 * * *", "")
    assert convert("hourly") == ("0 * * * *", "")
    assert convert("daily 09:00") == ("0 9 * * *", "")
    assert convert("daily 6:30pm") == ("30 18 * * *", "")
    assert convert("weekly mon 09:00") == ("0 9 * * 1", "")
    assert convert("weekdays 8am") == ("0 8 * * 1-5", "")
    assert convert("every monday at 9") == ("0 9 * * 1", "")
    assert convert("")[0] == "" and convert("sometimes")[0] == ""
    assert convert({"kind": "at", "at": "2026-10-01T09:00:00Z"})[0] == ""


def test_json5_first_paragraph_and_tiers() -> None:
    parsed = importers.json5_loads('{ // c\n a: 1, "b": [1, 2,], c: \'it\\\'s\', /* x */ d: { e: "f", }, }')
    assert parsed == {"a": 1, "b": [1, 2], "c": "it's", "d": {"e": "f"}}
    with pytest.raises(ValueError):
        importers.json5_loads("{ nope ]")
    text = "---\nname: x\n---\n# Title\n\n<!-- hidden -->\n```\ncode\n```\nThis is **the** first\nparagraph with a [link](http://x).\n\nSecond.\n"
    assert importers.first_paragraph(text) == "This is the first paragraph with a link."
    assert importers.first_paragraph("- only a list\n- item") == "only a list"
    assert importers.first_paragraph("") == ""
    assert importers.sections("intro\n\n## A\none\n\n## B\ntwo\n") == [("", "intro"), ("A", "one"), ("B", "two")]
    tiers = importers.tier_for_model
    assert tiers("opus") == "frontier" and tiers("claude-sonnet-4-5") == "standard" and tiers("haiku") == "fast"
    assert tiers("gpt-5-mini") == "fast" and tiers("gpt-5-codex") == "frontier" and tiers("ollama:llama3.1-8b") == "local"
    assert tiers("") == "standard" and tiers("inherit") == "standard" and tiers("mistral-large") == "frontier"
    assert importers.text_of_content([{"type": "text", "text": "hi"}, {"type": "tool_use", "name": "Bash"}, {"type": "image"}]) == "hi\n[tool: Bash]\n[image]"
    meta, body = importers.parse_frontmatter("---\nname: A\ntools: [x, y]\n---\nbody\n")
    assert meta == {"name": "A", "tools": ["x", "y"]} and body == "body"


def test_jsonl_sqlite_and_git_helpers_never_raise(tmp_path: Path) -> None:
    warnings: list[str] = []
    assert list(importers.iter_jsonl(tmp_path / "missing.jsonl", warnings)) == []
    _write(tmp_path / "mixed.jsonl", '{"a": 1}\n\nnot json\n[1]\n{"b": 2}\n')
    assert list(importers.iter_jsonl(tmp_path / "mixed.jsonl", warnings)) == [{"a": 1}, {"b": 2}]
    assert len(warnings) == 1 and "skipped 2 line(s)" in warnings[0]
    assert importers.sqlite_tables(tmp_path / "nope.db", warnings) == {}
    _write(tmp_path / "text.db", "this is not a database")
    assert importers.sqlite_tables(tmp_path / "text.db", warnings) == {}
    assert importers.sqlite_rows(tmp_path / "text.db", "SELECT * FROM nothing", (), warnings) == []
    assert any("text.db" in w for w in warnings)
    assert importers.git_remote(tmp_path) == {"remote": "", "branch": "", "github_url": ""}
    repo = tmp_path / "repo"
    repo.mkdir()
    _write(repo / ".git" / "HEAD", "ref: refs/heads/feature\n")
    _write(repo / ".git" / "config", '[remote "origin"]\n\turl = git@github.com:acme/thing.git\n')
    remote = importers.git_remote(repo)
    assert remote == {"remote": "git@github.com:acme/thing.git", "branch": "feature", "github_url": "https://github.com/acme/thing"}
    _write(repo / ".git" / "config", '[remote "origin"]\n\turl = https://gitlab.com/acme/thing.git\n')
    assert importers.git_remote(repo)["github_url"] == ""
    assert importers.read_json(tmp_path / "nope.json") is None
    _write(tmp_path / "bad.json", "{oops")
    assert importers.read_json(tmp_path / "bad.json", warnings) is None
    stats = importers.folder_stats(repo)
    assert stats["files"] == 0 and stats["bytes"] == 0  # .git is skipped


def test_read_text_warns_about_files_too_large_to_be_instructions(homes: dict[str, dict[str, Path]], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(base, "MAX_TEXT_BYTES", 40)
    manifest = importer.preview("claude_code", str(homes["claude_code"]["project"]))
    assert any("CLAUDE.md" in w and "too large" in w for w in manifest["warnings"])
    assert manifest["instructions_chars"] == 0 or manifest["instructions_chars"] <= 40 * 3


def test_markers_round_trip(data_dir: Path) -> None:
    assert importers.read_markers() == []
    importers.add_marker("hermes", "main", 7, "Hermes")
    importers.add_marker("hermes", "main", 9, "Hermes again")
    marker = importers.marker_for("hermes", "main")
    assert marker is not None and marker["project_id"] == 9 and marker["name"] == "Hermes again" and marker["at"]
    assert importers.marker_for("hermes", "profile:x") is None
    assert importer.history()[0]["project_id"] == 9
    assert importer.forget(7) is True and importer.forget(7) is False
    assert [row["project_id"] for row in importers.read_markers()] == [9]
    (data_dir / base.MARKERS_FILE).write_text("{not json")
    assert importers.read_markers() == []


# --------------------------------------------------------------------------- #
# Runs
# --------------------------------------------------------------------------- #


async def test_run_claude_code_creates_everything(running: dict[str, dict[str, Path]]) -> None:
    project_dir = running["claude_code"]["project"]
    queue = bus.subscribe()
    try:
        record = await run_import("claude_code", [str(project_dir)], {"sessions": 20, "messages_per_session": 3})
    finally:
        bus.unsubscribe(queue)
    assert record["projects"][0]["source"] == "claude_code" and record["projects"][0]["candidate_id"] == str(project_dir)
    assert record["error"] is None and record["done"] == record["total"] == len(importer.STEPS)

    project = _project_of(record)
    assert project["name"] == "widget" and project["status"] == "active"
    assert project["goal"] == "A widget that widgets things, built in Python."
    # link (the default for claude_code): the workspace *is* the folder, the repo is linked in place
    assert project["workspace_path"] == str(project_dir)
    assert project["repo_url"] == "https://github.com/acme/widget" and project["repo_branch"] == "main"
    assert project["repo_path"] == str(project_dir)

    agents = db.with_session(store.list_agents, project["id"])
    lead = agents[0]
    assert lead["kind"] == "lead" and lead["name"] == "widget Lead" and project["lead_agent_id"] == lead["id"]
    assert lead["system_prompt"].startswith("Imported from Claude Code — instructions from CLAUDE.md, .claude/CLAUDE.md, CLAUDE.local.md.")
    assert "Run the tests before every commit." in lead["system_prompt"]
    assert "the staging URL is http://localhost:9000" in lead["system_prompt"]
    assert prompts.LEAD_HINT in lead["system_prompt"]
    assert lead["recommended_tier"] == "standard" and lead["model"] == "auto"
    workers = {a["name"]: a for a in agents[1:]}
    assert set(workers) == {"reviewer", "scribe"}
    assert workers["reviewer"]["recommended_tier"] == "frontier" and workers["scribe"]["recommended_tier"] == "fast"
    assert workers["reviewer"]["role"] == "Reviews every change for defects"
    assert workers["reviewer"]["rationale"] == "imported from .claude/agents/reviewer.md (model opus)"
    assert workers["reviewer"]["system_prompt"].startswith("Imported from Claude Code (.claude/agents/reviewer.md).")
    assert "these tools: Read, Grep, Bash" in workers["reviewer"]["system_prompt"]
    assert "Your Project Lead is widget Lead" in workers["reviewer"]["system_prompt"]

    # skills: copied under unique slugs, attached to the lead, and to the subagent that names one
    skills = {s["slug"]: s for s in db.with_session(store.list_skills)}
    assert {"x", "fix"} <= set(skills)
    assert skills["x"]["source"] == "import" and skills["x"]["name"] == "X skill"
    assert (Path(skills["x"]["path"]) / "scripts" / "run.sh").is_file()
    assert skills["fix"]["body"].startswith("Fix the bug described in $ARGUMENTS")
    assert sorted(lead["skills"]) == ["fix", "x"]
    assert workers["reviewer"]["skills"] == ["x"] and workers["scribe"]["skills"] == []

    # memory in the project scope
    memories = {m["key"]: m for m in db.with_session(store.list_memories, f"project:{project['id']}")}
    assert set(memories) == {"Deploys", "Style", "release-notes", "reviewer: Hot spots"}
    assert memories["Deploys"]["pinned"] is True and memories["release-notes"]["pinned"] is False
    assert memories["Deploys"]["source"] == "import:claude_code" and "import" in memories["Deploys"]["tags"]

    # sessions: a system note per session, then at most messages_per_session rows from the end
    messages = db.with_session(store.list_messages, project["id"], None, 100)
    imported = [m for m in messages if m["channel"] == "import"]
    assert imported and all(m["channel"] == "import" for m in imported)
    assert imported[0]["role"] == "system" and imported[0]["content"] == "Imported from Claude Code: Add a README (2026-09-09)"
    notes = [m["content"] for m in imported if m["role"] == "system"]
    assert notes == ["Imported from Claude Code: Add a README (2026-09-09)", "Imported from Claude Code: Fixing the login bug (2026-09-10)"]
    login = imported[imported.index(next(m for m in imported if "Fixing" in m["content"])) + 1 :]
    assert [m["role"] for m in login] == ["assistant", "user", "assistant"]  # the last 3 of 4
    assert login[-1]["content"] == "Test added."
    # the full transcripts are on disk, in the (linked) workspace, kept out of git
    transcripts = project_dir / "imported" / "claude_code"
    assert sorted(p.name for p in transcripts.iterdir()) == ["aaaa.md", "bbbb.md"]
    text = (transcripts / "bbbb.md").read_text()
    assert text.startswith("# Fixing the login bug") and "[tool: Read]" in text and "Test added." in text
    assert (project_dir / "imported" / ".gitignore").read_text() == "*\n"

    # MCP servers: appended switched off, unique ids
    servers = {s.id: s for s in config.get_settings().mcp_servers}
    assert {"claude_code-docs", "claude_code-web", "claude_code-cfgsrv"} <= set(servers)
    assert all(not s.enabled for s in servers.values())
    assert servers["claude_code-web"].transport == "http" and servers["claude_code-web"].url == "https://mcp.example.com/sse"
    assert servers["claude_code-cfgsrv"].env == {"CFG_API_KEY": "user-owned"}

    # the plan, the marker, the events
    plan = db.with_session(store.current_plan, project["id"])
    assert plan["version"] == 1 and plan["markdown"].startswith("# Imported from Claude Code")
    assert "| reviewer | Reviews every change for defects | frontier | imported from .claude/agents/reviewer.md" in plan["markdown"]
    assert plan["json"]["agents"][0]["kind"] == "lead" and plan["json"]["imported"]["sessions"] == 2
    markers = json.loads((config.data_dir() / "imports.json").read_text())
    assert markers == [{"source": "claude_code", "candidate_id": str(project_dir), "project_id": project["id"], "name": "widget", "imported_at": markers[0]["imported_at"]}]
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    progress = [e for e in events if e["type"] == "import_progress"]
    assert progress[0]["status"] == "running" and progress[0]["job_id"] == record["job_id"]
    assert [e["step"] for e in progress][1:-1] == list(importer.STEPS)
    assert progress[-1]["status"] == "done" and progress[-1]["project_id"] == project["id"]
    assert all(e["total"] == len(importer.STEPS) for e in progress)
    kinds = {e["type"] for e in events}
    assert {"project", "agent", "plan", "skills_changed", "state_snapshot", "notify"} <= kinds
    toast = next(e for e in events if e["type"] == "notify")
    assert toast["title"] == "Imported 1 project from Claude Code" and toast["link"] == {"type": "project", "id": project["id"]}
    # the source tool was not modified
    assert (running["claude_code"]["encoded"] / "bbbb.jsonl").read_text().endswith("[1, 2]\n")


async def test_linked_workspace_is_where_the_file_tools_work(running: dict[str, dict[str, Path]]) -> None:
    project_dir = running["claude_code"]["project"]
    record = await run_import("claude_code", [str(project_dir)], {"sessions": 0})
    project = _project_of(record)
    lead = db.with_session(store.get_lead, project["id"])
    ctx = tools.ToolContext(agent=lead)
    assert ctx.workspace() == project_dir
    assert await tools.execute(ctx, "read_file", {"path": "src/app.py"}) == "print('hi')\n"
    assert "f CLAUDE.md" in await tools.execute(ctx, "list_files", {})
    # a project with the default workspace keeps working exactly as before
    plain = db.with_session(store.create_project, "Plain", "", "active")
    worker = db.with_session(store.create_agent, name="W", project_id=plain["id"])
    assert tools.ToolContext(agent=worker).workspace() == Path(plain["workspace_path"])
    # sessions=0 imported no messages but still wrote no transcript folder
    assert not (project_dir / "imported").exists()
    assert [m for m in db.with_session(store.list_messages, project["id"]) if m["channel"] == "import"] == []


async def test_deleting_a_linked_project_never_touches_the_users_folder(running: dict[str, dict[str, Path]]) -> None:
    from agentdesk.routers.projects import _remove_workspace

    project_dir = running["claude_code"]["project"]
    record = await run_import("claude_code", [str(project_dir)], {"sessions": 0})
    project = _project_of(record)
    assert _remove_workspace(project["workspace_path"]) is False
    assert project_dir.is_dir() and (project_dir / "CLAUDE.md").is_file()
    # a linked folder that disappears later: the file tools fall back to the default folder
    lead = db.with_session(store.get_lead, project["id"])
    db.with_session(store.update_project, project["id"], workspace_path=str(project_dir / "gone"))
    assert tools.ToolContext(agent=lead).workspace() == config.get_settings().resolved_workspace_root() / f"project-{project['id']}"


async def test_copy_mode_copies_only_the_allowed_files(running: dict[str, dict[str, Path]]) -> None:
    workspace = running["openclaw"]["workspace"]
    record = await run_import("openclaw", ["main"])
    project = _project_of(record)
    target = Path(project["workspace_path"])
    assert target != workspace and target.parent == config.get_settings().resolved_workspace_root()
    copied = sorted(p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file())
    assert "SOUL.md" in copied and "memory/2026-09-10.md" in copied and "skills/grocery/SKILL.md" in copied
    assert "notes.txt" in copied  # small text
    # every file comes along (a workspace's images and PDFs matter) — only dependency
    # folders, symlinks and files above the per-file limit stay behind
    assert "photo.bin" in copied and not any(p.startswith("node_modules") for p in copied)
    assert (target / "SOUL.md").read_text() == (workspace / "SOUL.md").read_text()
    assert project["repo_url"] == ""
    # the lead carries the OpenClaw agent's own name and its SOUL/IDENTITY/AGENTS/USER text
    lead = db.with_session(store.get_lead, project["id"])
    assert lead["name"] == "Atlas" and lead["recommended_tier"] == "frontier"
    assert "You are Atlas, a calm assistant" in lead["system_prompt"]
    assert lead["system_prompt"].index("<!-- SOUL.md -->") < lead["system_prompt"].index("<!-- IDENTITY.md -->") < lead["system_prompt"].index("<!-- USER.md -->")
    assert lead["rationale"] == "imported from SOUL.md, IDENTITY.md, AGENTS.md, USER.md, TOOLS.md, HEARTBEAT.md (model anthropic/claude-opus-4-1)"
    # transcripts land in the copied workspace
    assert sorted(p.name for p in (target / "imported" / "openclaw").iterdir()) == ["db-1.md", "sess-1.md", "sess-2.md"]
    assert project["goal"] == "Atlas keeps the household running."
    memories = {m["key"] for m in db.with_session(store.list_memories, f"project:{project['id']}")}
    assert memories == {"Family", "Preferences", "2026-09-10"}
    # a `copy` of a Claude Code project respects the same rules; the per-file limit is a
    # setting (1 MB here so the fixture's big.bin is over it)
    config.update_settings({"import_copy_max_file_mb": 1})
    claude_dir = running["claude_code"]["project"]
    stats = base.folder_stats(claude_dir)
    assert stats["large_files"] == 1 and stats["exceeds_copy_limits"] is True
    assert stats["limits"]["file_bytes"] == 1024 * 1024
    record = await run_import("claude_code", [str(claude_dir)], {"workspace": "copy", "sessions": 0})
    other = _project_of(record)
    files = sorted(p.relative_to(other["workspace_path"]).as_posix() for p in Path(other["workspace_path"]).rglob("*") if p.is_file())
    assert "CLAUDE.md" in files and "src/app.py" in files and ".claude/agents/reviewer.md" in files
    assert "big.bin" not in files and not any(p.startswith("node_modules") for p in files) and not any(p.startswith(".git/") for p in files)
    assert other["repo_url"] == "https://github.com/acme/widget" and other["repo_path"] == str(claude_dir)
    assert any("1 file(s) larger than 1 MB were not copied (largest: big.bin" in w for w in record["warnings"])
    # the total-size limit stops the copy and says which limit it hit and what to do
    config.update_settings({"import_copy_max_file_mb": 100, "import_copy_max_total_mb": 1})
    base_size = sum(p.stat().st_size for p in claude_dir.rglob("*") if p.is_file() and "node_modules" not in p.parts and ".git" not in p.parts)
    assert base_size > 1024 * 1024  # big.bin alone is over 1 MB
    capped = await run_import("claude_code", [str(claude_dir)], {"workspace": "copy", "sessions": 0})
    assert any("total-size limit was reached" in w and "Use the folder in place" in w for w in capped["warnings"])
    config.update_settings({"import_copy_max_file_mb": 100, "import_copy_max_total_mb": 2048})


async def test_cron_jobs_are_disabled_until_approved(running: dict[str, dict[str, Path]]) -> None:
    record = await run_import("openclaw", ["main"])
    project = _project_of(record)
    lead = db.with_session(store.get_lead, project["id"])
    jobs = db.with_session(store.list_cron, lead["id"])
    assert len(jobs) == 2  # the 90-minute one could not be converted
    by_freq = {job["cron_expr"]: job for job in jobs}
    assert set(by_freq) == {"0 8 * * *", "*/15 * * * *"}
    assert all(job["enabled"] is False and job["approved"] is False for job in jobs)
    assert by_freq["0 8 * * *"]["instructions"].startswith("Summarise the calendar and the news.")
    assert "Imported from OpenClaw: 'Morning brief'" in by_freq["0 8 * * *"]["instructions"]
    assert "(it was disabled there)" in by_freq["*/15 * * * *"]["instructions"]
    pending = db.with_session(store.list_approvals, "pending")
    assert len(pending) == 2 and all(a["tool"] == "schedule_cron" for a in pending)
    assert {a["arguments"]["cron_id"] for a in pending} == {job["id"] for job in jobs}
    assert all(a["agent_id"] == lead["id"] and a["project_id"] == project["id"] for a in pending)
    assert any("Odd interval" in w and "skipped" in w for w in record["warnings"])
    # approving one from the bell enables it, exactly like an Administrator-scheduled job
    approval = next(a for a in pending if a["arguments"]["cron_expr"] == "0 8 * * *")
    await approvals.decide(approval["id"], "approved")
    job = db.with_session(store.get_cron, approval["arguments"]["cron_id"])
    assert job["enabled"] is True and job["approved"] is True
    other = next(a for a in pending if a is not approval)
    await approvals.decide(other["id"], "denied")
    assert db.with_session(store.get_cron, other["arguments"]["cron_id"]) is None
    # switching cron off imports none
    again = await run_import("openclaw", ["main"], {"cron": False, "sessions": 0, "skills": False, "memory": False})
    lead2 = db.with_session(store.get_lead, _project_of(again)["id"])
    assert db.with_session(store.list_cron, lead2["id"]) == [] and lead2["skills"] == []
    assert db.with_session(store.list_memories, f"project:{_project_of(again)['id']}") == []


async def test_hermes_import_and_the_profile(running: dict[str, dict[str, Path]]) -> None:
    record = await run_import("hermes", ["main", "profile:work"])
    assert [p["name"] for p in record["projects"]] == ["Hermes", "Hermes · work"]
    main = _project_of(record, 0)
    lead = db.with_session(store.get_lead, main["id"])
    assert lead["name"] == "Hermes" and lead["recommended_tier"] == "standard"
    assert "Hermes is a research companion" in lead["system_prompt"] and "The user is a PhD student." in lead["system_prompt"]
    jobs = db.with_session(store.list_cron, lead["id"])
    assert {j["cron_expr"] for j in jobs} == {"0 9 * * *", "*/30 * * * *"}
    assert any("Fuzzy" in w for w in record["warnings"])
    messages = [m for m in db.with_session(store.list_messages, main["id"]) if m["channel"] == "import"]
    assert any("[tool: web_search]" in m["content"] for m in messages)
    memories = {m["key"]: m for m in db.with_session(store.list_memories, f"project:{main['id']}")}
    assert set(memories) == {"Reading list", "Habits"} and memories["Habits"]["pinned"]
    skills = {s["slug"] for s in db.with_session(store.list_skills)}
    assert "research" in skills and lead["skills"] == ["research"]
    work = _project_of(record, 1)
    work_lead = db.with_session(store.get_lead, work["id"])
    assert work_lead["name"] == "Hermes · work" and work_lead["recommended_tier"] == "fast"
    assert any("no messages table" in w for w in record["warnings"])


async def test_codex_import(running: dict[str, dict[str, Path]]) -> None:
    project_dir = running["codex"]["project"]
    record = await run_import("codex", [str(project_dir)], {"personal": True})
    project = _project_of(record)
    assert project["workspace_path"] == str(project_dir) and project["repo_url"] == ""
    lead = db.with_session(store.get_lead, project["id"])
    assert lead["name"] == "gadget Lead" and lead["recommended_tier"] == "frontier"
    assert "Override: never touch vendor/." in lead["system_prompt"]
    assert "global instructions (~/.codex/AGENTS.md)" in lead["system_prompt"]
    assert sorted(lead["skills"]) == ["deploy", "lint", "personal-deploy"]
    servers = {s.id for s in config.get_settings().mcp_servers}
    assert {"codex-docs", "codex-remote"} <= servers
    messages = [m for m in db.with_session(store.list_messages, project["id"]) if m["channel"] == "import"]
    notes = [m["content"] for m in messages if m["role"] == "system"]
    assert notes == ["Imported from Codex: Refactor the config loader (2026-09-09)", "Imported from Codex: Add retries to the client (2026-09-10)"]
    assert (project_dir / "imported" / "codex" / "s-old.md").is_file()


async def test_a_second_import_reuses_identical_skills_and_skips_known_mcp_servers(running: dict[str, dict[str, Path]]) -> None:
    project_dir = running["claude_code"]["project"]
    first = await run_import("claude_code", [str(project_dir)], {"sessions": 0})
    # the same skill again: attach only; a different skill with the same slug: a new slug
    other = running["codex"]["project"]
    _write(other / ".codex" / "skills" / "x" / "SKILL.md", "---\nname: X skill\ndescription: A different x\n---\nOther body.\n")
    second = await run_import("claude_code", [str(project_dir)], {"sessions": 0})
    third = await run_import("codex", [str(other)], {"sessions": 0})
    slugs = {s["slug"] for s in db.with_session(store.list_skills)}
    assert "x" in slugs and "x-2" in slugs and "x-3" not in slugs
    lead2 = db.with_session(store.get_lead, _project_of(second)["id"])
    lead3 = db.with_session(store.get_lead, _project_of(third)["id"])
    assert "x" in lead2["skills"] and "x-2" in lead3["skills"] and "x" not in lead3["skills"]
    assert len([s for s in config.get_settings().mcp_servers if s.id.startswith("claude_code-")]) == 3
    assert any("already configured" in w for w in second["warnings"])
    # both imports are on record; the candidate shows as already imported
    assert [row["project_id"] for row in importer.history()][:2] == [_project_of(third)["id"], _project_of(second)["id"]]
    scan = importer.scan("claude_code")
    marker = scan["candidates"][0]["already_imported"]
    assert marker["project_id"] == _project_of(second)["id"] and marker["at"]
    assert importer.preview("claude_code", str(project_dir))["already_imported"]["project_id"] == marker["project_id"]
    assert importer.forget(_project_of(second)["id"]) is True
    assert importer.scan("claude_code")["candidates"][0]["already_imported"]["project_id"] == _project_of(first)["id"]


async def test_a_failing_candidate_is_a_warning_and_the_job_carries_on(running: dict[str, dict[str, Path]], monkeypatch: pytest.MonkeyPatch) -> None:
    project_dir = running["claude_code"]["project"]
    record = await run_import("claude_code", ["/no/such/project", str(project_dir)], {"sessions": 0})
    assert record["status"] == "done" and len(record["projects"]) == 1
    assert any(w.startswith("/no/such/project:") and "no candidate" in w for w in record["warnings"])
    # an adapter that blows up mid-way keeps the project it created and records where it stopped
    original = importer._import_memories

    async def explode(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(importer, "_import_memories", explode)
    record = await run_import("claude_code", [str(project_dir)], {"sessions": 0})
    monkeypatch.setattr(importer, "_import_memories", original)
    assert record["status"] == "done" and len(record["projects"]) == 1
    assert any("stopped at step 'memory'" in w and "disk on fire" in w for w in record["warnings"])
    assert db.with_session(store.get_project, record["projects"][0]["id"]) is not None
    assert importer.job("nope") is None
    with pytest.raises(importer.ImporterError):
        await importer.run("claude_code", [])
    with pytest.raises(importer.ImporterError):
        await importer.run("describe", ["x"])


async def test_import_channel_is_hidden_from_the_chat_but_searchable(running: dict[str, dict[str, Path]]) -> None:
    from agentdesk.channels import chat as chat_channel

    record = await run_import("hermes", ["main"])
    project = _project_of(record)
    history = await chat_channel.history()
    assert all(m["channel"] != "import" for m in history)
    rows = db.with_session(store.list_messages, project["id"])
    assert any(m["channel"] == "import" and m["role"] == "user" for m in rows)
    hits = db.with_session(store.search_all, "arXiv", 20, ["messages"])
    assert any(hit["type"] == "message" and hit["project_id"] == project["id"] for hit in hits)


async def test_describe_hands_the_administrator_a_planning_task(running: dict[str, dict[str, Path]]) -> None:
    text = "Grok bots:\n- Newsbot: summarises tech news every morning at 8.\n- Planner: keeps my calendar tidy.\n"
    result = await importer.describe(text, "")
    # The ordinary new-project path: the Administrator created and planned it (the
    # mock provider does exactly what a real one would), and only one project exists.
    assert result["name"] == "Grok bots"
    projects = db.with_session(store.list_projects)
    assert [p["name"] for p in projects] == ["Grok bots"]
    project = db.with_session(store.get_project, result["project_id"])
    assert "Imported from a description (Grok Bot or similar): Grok bots:" in project["goal"]
    task = db.with_session(store.get_task, result["task_id"])
    admin = db.with_session(store.get_agent_by_kind, "administrator")
    assert task["agent_id"] == admin["id"] and task["status"] == "done"
    assert task["instructions"].startswith("Start a new project called Grok bots. Goal: Imported from a description")
    assert text.strip() in task["instructions"] and "schedule_cron" in task["instructions"]
    agents = db.with_session(store.list_agents, project["id"])
    assert agents and any(a["kind"] == "lead" for a in agents)
    assert importer.history()[0]["source"] == "describe"
    named = await importer.describe("Just one bot that waters the plants.", "Plant bot")
    assert named["name"] == "Plant bot"
    with pytest.raises(importer.ImporterError):
        await importer.describe("   ")


async def test_operate_actions(running: dict[str, dict[str, Path]]) -> None:
    config.update_settings({"approval_mode": "off"})
    admin = db.with_session(store.get_agent_by_kind, "administrator")
    ctx = tools.ToolContext(agent=admin)

    async def call(action: str, **params: Any) -> dict[str, Any]:
        raw = await tools.execute(ctx, "operate_agentdesk", {"action": action, "params": params})
        return json.loads(raw)

    listing = await call("import_sources")
    assert listing["ok"] is True and {s["id"] for s in listing["sources"]} == set(importers.SOURCES)
    scanned = await call("import_scan", source="openclaw")
    assert scanned["ok"] is True and {c["id"] for c in scanned["candidates"]} == {"main", "scout"}
    assert scanned["candidates_total"] == 2 and scanned["candidates"][0]["already_imported"] is None
    previewed = await call("import_preview", source="openclaw", candidate_id="main")
    assert previewed["ok"] is True and previewed["manifest"]["name"] == "Atlas"
    assert {s["id"] for s in previewed["manifest"]["sessions"]} == {"sess-1", "sess-2", "db-1"}
    started = await call("import_run", source="openclaw", candidate_ids=["scout"], options={"sessions": 0})
    assert started["ok"] is True and started["job_id"]
    record = await importer.wait(started["job_id"])
    assert record["status"] == "done" and record["projects"][0]["name"] == "Scout"
    described = await call("import_describe", text="A bot called Gardener that waters plants daily at 7.", name="Garden")
    assert described["ok"] is True and described["name"] == "Garden" and described["task_id"]
    for action in ("import_sources", "import_scan", "import_preview", "import_run", "import_describe"):
        assert action in operate.action_names() and not operate.is_destructive(action)
        assert approvals.reason_for("operate_agentdesk", {"action": action}) is None
    bad = await call("import_scan", source="grok")
    assert bad["ok"] is False and "unknown import source" in bad["error"]
    assert (await call("import_preview", source="hermes", candidate_id="profile:nope"))["ok"] is False
    assert (await call("import_run", source="hermes", candidate_ids=[]))["ok"] is False
    assert (await call("import_describe", text=""))["ok"] is False
    # the prompt block reaches both core agents
    assert "import_scan" in prompts.import_section({"kind": "administrator"})
    assert "Grok Bot" in prompts.import_section({"kind": "concierge"})
    assert prompts.import_section({"kind": "worker"}) == "" and prompts.import_section({"kind": "lead"}) == ""
    assert "import_describe" in administrator.planning_system_prompt()
    doc = operate_doc()
    assert "`import_run`" in doc and "`import_describe`" in doc


def operate_doc() -> str:
    from agentdesk.runtime import tooldocs

    tooldocs.reset_cache()
    return tooldocs.markdown_for("operate_agentdesk")


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #


def _wait_for_job(client: TestClient, job_id: str, timeout: float = 30.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get(f"/api/import/jobs/{job_id}")
        assert response.status_code == 200
        record = response.json()
        if record["status"] != "running":
            return record
        time.sleep(0.05)
    raise AssertionError(f"import job {job_id} did not finish")


def test_every_endpoint(client: TestClient, homes: dict[str, dict[str, Path]], tmp_path: Path) -> None:
    listing = client.get("/api/import/sources").json()
    assert [s["id"] for s in listing] == ["claude_code", "codex", "openclaw", "hermes", "folder", "describe"]
    assert all(s["found"] for s in listing if s["id"] in ("claude_code", "codex", "openclaw", "hermes"))

    # scan: a home override is saved to settings.import_paths when it is a real folder
    config.update_settings({"import_paths": {}})
    response = client.post("/api/import/scan", json={"source": "hermes", "path": str(homes["hermes"]["home"])})
    assert response.status_code == 200
    body = response.json()
    assert body["found"] is True and {c["id"] for c in body["candidates"]} == {"main", "profile:work"}
    assert config.get_settings().import_paths["hermes"] == str(homes["hermes"]["home"])
    assert client.get("/api/settings").json()["import_paths"]["hermes"] == str(homes["hermes"]["home"])
    missing = client.post("/api/import/scan", json={"source": "codex", "path": str(tmp_path / "nope")})
    assert missing.status_code == 200 and missing.json()["found"] is False
    assert "codex" not in config.get_settings().import_paths
    assert client.post("/api/import/scan", json={"source": "grok"}).status_code == 400
    assert client.post("/api/import/scan", json={"source": "describe"}).status_code == 400
    assert client.post("/api/import/scan", json={"source": "folder"}).status_code == 400
    folder = client.post("/api/import/scan", json={"source": "folder", "path": str(homes["codex"]["project"])})
    assert folder.status_code == 200 and folder.json()["candidates"][0]["name"] == "gadget"

    # preview
    preview = client.post("/api/import/preview", json={"source": "hermes", "candidate_id": "main"})
    assert preview.status_code == 200 and preview.json()["name"] == "Hermes"
    assert client.post("/api/import/preview", json={"source": "hermes", "candidate_id": "profile:zzz"}).status_code == 400
    assert client.post("/api/import/preview", json={"source": "nope", "candidate_id": "x"}).status_code == 400
    assert client.post("/api/import/preview", json={"source": "describe", "candidate_id": "x"}).status_code == 400
    by_path = client.post("/api/import/preview", json={"source": "folder", "path": str(homes["codex"]["project"])})
    assert by_path.status_code == 200 and by_path.json()["name"] == "gadget"

    # run + jobs
    assert client.post("/api/import/run", json={"source": "hermes", "candidate_ids": []}).status_code == 400
    assert client.post("/api/import/run", json={"source": "describe", "candidate_ids": ["x"]}).status_code == 400
    assert client.post("/api/import/run", json={"source": "zzz", "candidate_ids": ["x"]}).status_code == 400
    started = client.post(
        "/api/import/run",
        json={"source": "hermes", "candidate_ids": ["main"], "options": {"sessions": 1, "messages_per_session": 1, "mcp": False}},
    )
    assert started.status_code == 200
    job_id = started.json()["job_id"]
    record = _wait_for_job(client, job_id)
    assert record["status"] == "done" and record["job_id"] == job_id
    assert record["projects"][0]["name"] == "Hermes" and record["options"]["sessions"] == 1
    project_id = record["projects"][0]["id"]
    detail = client.get(f"/api/projects/{project_id}").json()
    assert detail["status"] == "active" and detail["plan"]["markdown"].startswith("# Imported from Hermes")
    assert detail["agents"][0]["kind"] == "lead" and detail["agents"][0]["name"] == "Hermes"
    messages = client.get(f"/api/messages?project_id={project_id}").json()
    imported = [m for m in messages if m["channel"] == "import"]
    assert [m["role"] for m in imported] == ["system", "assistant"]  # one session, one message from the end
    assert client.get("/api/chat/history").json() == [] or all(m["channel"] != "import" for m in client.get("/api/chat/history").json())
    assert client.get("/api/import/jobs/does-not-exist").status_code == 404
    folder_run = client.post("/api/import/run", json={"source": "folder", "candidate_ids": [], "path": str(homes["codex"]["project"])})
    assert folder_run.status_code == 200
    assert _wait_for_job(client, folder_run.json()["job_id"])["projects"][0]["name"] == "gadget"

    # history + forget
    history = client.get("/api/import/history").json()
    assert history[0]["source"] == "folder" and history[1] == {
        "source": "hermes",
        "candidate_id": "main",
        "project_id": project_id,
        "name": "Hermes",
        "imported_at": history[1]["imported_at"],
    }
    assert client.delete(f"/api/import/history/{project_id}").json() == {"ok": True, "project_id": project_id}
    assert client.delete(f"/api/import/history/{project_id}").json()["ok"] is False
    assert [row["project_id"] for row in client.get("/api/import/history").json()] != [project_id]
    assert client.get(f"/api/projects/{project_id}").status_code == 200  # only the marker went

    # describe
    assert client.post("/api/import/describe", json={"text": "  "}).status_code == 400
    described = client.post("/api/import/describe", json={"text": "Bot A does X. Bot B does Y every Monday.", "name": "Bots"})
    assert described.status_code == 200
    body = described.json()
    assert body["name"] == "Bots" and body["project_id"] and body["task_id"]
    assert client.get(f"/api/projects/{body['project_id']}").json()["goal"].startswith("Imported from a description (Grok Bot or similar): Bot A")
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        task = client.get("/api/tasks").json() if False else db.with_session(store.get_task, body["task_id"])
        if task and task["status"] in ("done", "failed"):
            break
        time.sleep(0.05)
    assert task["status"] == "done"


def test_scans_never_500_on_garbage(client: TestClient, data_dir: Path, tmp_path: Path) -> None:
    """A home full of junk: unparsable configs, a binary JSONL, an empty SQLite file."""
    home = tmp_path / "junk"
    _write(home / ".claude.json", "{not json")
    (home / ".claude" / "projects" / "-tmp-junk-proj").mkdir(parents=True)
    (tmp_path / "junk" / "proj").mkdir()
    (home / ".claude" / "projects" / "-tmp-junk-proj" / "x.jsonl").write_bytes(b"\x00\xff\xfe binary\n{}\n")
    point_at(claude_code=home / ".claude", codex=home, openclaw=home, hermes=home)
    _write(home / "config.toml", "this = = not toml")
    _write(home / "openclaw.json", "[1, 2")
    _write(home / "cron" / "jobs.json", "{\"jobs\": \"nope\"}")
    _write(home / "config.yaml", ": : not yaml : [")
    (home / "state.db").write_bytes(b"garbage")
    for source in ("claude_code", "codex", "openclaw", "hermes"):
        response = client.post("/api/import/scan", json={"source": source})
        assert response.status_code == 200, (source, response.text)
        body = response.json()
        assert body["found"] is True
        for candidate in body["candidates"]:
            preview = client.post("/api/import/preview", json={"source": source, "candidate_id": candidate["id"]})
            assert preview.status_code == 200, (source, preview.text)
    hermes_scan = client.post("/api/import/scan", json={"source": "hermes"}).json()
    assert any("state.db" in w for w in hermes_scan["warnings"])
    codex_scan = client.post("/api/import/scan", json={"source": "codex"}).json()
    assert any("config.toml" in w for w in codex_scan["warnings"])
    # and the sources listing keeps working with the junk in place
    assert client.get("/api/import/sources").status_code == 200


def test_tool_registration_and_the_app_shutdown_hook(client: TestClient) -> None:
    from agentdesk import app as app_module

    assert hasattr(app_module, "importer_runtime")
    assert sorted(operate.ACTIONS) == sorted(operate.action_names())


def test_scheduler_knows_nothing_about_unapproved_imports(data_dir: Path) -> None:
    """The cron rows an import creates get no timer until the user approves (v3.6 §27.3)."""
    worker = db.with_session(store.create_agent, name="Timerless")
    job = db.with_session(store.create_cron, worker["id"], "0 8 * * *", "x", "daily at 08:00", None, False, False)
    scheduler.service.register(job)
    assert not scheduler.service.running or scheduler.service._scheduler.get_job(f"cron-{job['id']}") is None
