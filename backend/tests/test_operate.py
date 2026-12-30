"""``operate_agentdesk`` (SPEC-v3 §20): the Administrator runs the program.

Every action is reached the way an agent reaches it — through ``tools.execute``, so the
approval gate is in the path — and the last test drives it end to end through a real
task with the mock provider's scripted ``operate`` behaviour.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from agentdesk import config, db, store
from agentdesk.runtime import agent_runner, approvals, custom_tools, operate, prompts, tools
from agentdesk.runtime.inbox import orchestrator

# --------------------------------------------------------------------------- #
# Fixtures & helpers
# --------------------------------------------------------------------------- #


@pytest.fixture()
def admin(data_dir: Path) -> dict[str, Any]:
    config.update_settings({"approval_mode": "off"})
    return db.with_session(store.ensure_core_agents)["administrator"]


@pytest.fixture()
async def app_client(data_dir: Path) -> AsyncIterator[httpx.AsyncClient]:
    from agentdesk.app import create_app

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        try:
            yield client
        finally:
            await orchestrator.shutdown()


async def call(agent: dict[str, Any], action: str, **params: Any) -> dict[str, Any]:
    """Run one action through ``tools.execute`` and parse its JSON result."""
    ctx = tools.ToolContext(agent=agent)
    raw = await tools.execute(ctx, "operate_agentdesk", {"action": action, "params": params})
    assert not raw.startswith("[error]"), raw
    return json.loads(raw)


async def _wait_for_pending(timeout: float = 5.0) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        pending = await db.run_db(store.list_approvals, "pending")
        if pending:
            return pending[0]
        await asyncio.sleep(0.02)
    raise AssertionError("no approval became pending")


async def _wait_for_task(task_id: int, timeout: float = 10.0) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        task = await db.run_db(store.get_task, task_id)
        if task and task["status"] in ("done", "failed", "cancelled"):
            return task
        await asyncio.sleep(0.02)
    raise AssertionError(f"task {task_id} did not finish")


# --------------------------------------------------------------------------- #
# Shape, registration and the catalogue
# --------------------------------------------------------------------------- #


def test_the_tool_is_administrator_only_and_not_safe(admin: dict[str, Any]) -> None:
    from agentdesk.runtime import toolkit

    entry = toolkit.entry("operate_agentdesk")
    assert entry is not None
    assert entry.kinds == ("administrator",)
    assert entry.group == "control"
    assert entry.safe is False

    names = {s["name"] for s in tools.tools_for(admin)}
    assert "operate_agentdesk" in names
    concierge = db.with_session(store.get_agent_by_kind, "concierge")
    worker = db.with_session(store.create_agent, name="Wanda")
    assert "operate_agentdesk" not in {s["name"] for s in tools.tools_for(concierge)}
    assert "operate_agentdesk" not in {s["name"] for s in tools.tools_for(worker)}


def test_the_description_lists_every_action_and_stays_compact() -> None:
    text = operate.description()
    # §20 caps it near 2.5k; v3.6 §27.4 added the five `workflows` actions on top,
    # v3.8 §30.5 the six `local models` actions, v3.9 §31.5 `local_pin` (+ `pin?`/`model?`),
    # v4.0 §32.3 the seven `vercel` actions and v4.1 §33.4 the five `import` actions.
    assert len(text) < 3600, f"the description is {len(text)} chars — the spec caps it near 2.5k"
    for area, _ in operate.AREAS:
        assert f"- {area}:" in text
    for action in operate.action_names():
        assert action in text
    # Every catalogued action really dispatches, and nothing dispatches uncatalogued.
    assert sorted(operate.ACTIONS) == sorted(operate.action_names())


def test_the_prompt_block_reaches_both_core_agents(admin: dict[str, Any]) -> None:
    from agentdesk.runtime import administrator

    assert "operate_agentdesk" in prompts.operate_section({"kind": "administrator"})
    assert "relay to the Administrator" in prompts.operate_section({"kind": "concierge"})
    assert prompts.operate_section({"kind": "worker"}) == ""
    assert "operate_agentdesk" in administrator.planning_system_prompt()


async def test_help_returns_the_whole_catalogue(admin: dict[str, Any]) -> None:
    payload = await call(admin, "help")
    assert payload["ok"] is True
    actions = payload["actions"]
    assert {a["action"] for a in actions} == set(operate.action_names())
    entry = next(a for a in actions if a["action"] == "add_cron")
    assert entry["area"] == "cron"
    assert entry["params"] == "{agent_id, cron_expr, instructions}"


async def test_an_unknown_action_lists_the_valid_ones(admin: dict[str, Any]) -> None:
    ctx = tools.ToolContext(agent=admin)
    payload = json.loads(
        await tools.execute(ctx, "operate_agentdesk", {"action": "explode", "params": {}})
    )
    assert payload["ok"] is False
    assert "unknown action 'explode'" in payload["error"]
    assert "status" in payload["actions"] and "delete_project" in payload["actions"]

    blank = json.loads(await tools.execute(ctx, "operate_agentdesk", {}))
    assert blank["ok"] is False and "action is required" in blank["error"]


async def test_a_bad_parameter_is_an_error_not_a_crash(admin: dict[str, Any]) -> None:
    assert "agent_id is required" in (await call(admin, "pause_agent"))["error"]
    assert "there is no agent 999" in (await call(admin, "get_agent", agent_id=999))["error"]
    assert "must be a number" in (await call(admin, "get_project", project_id="soon"))["error"]


# --------------------------------------------------------------------------- #
# Overview
# --------------------------------------------------------------------------- #


async def test_status_summarises_the_program(admin: dict[str, Any]) -> None:
    project = db.with_session(store.create_project, "Atlas", "Map everything", "active")
    worker = db.with_session(store.create_agent, name="Cartographer", project_id=project["id"])
    db.with_session(store.set_project_budget, project["id"], 25.0)

    payload = await call(admin, "status")

    assert payload["ok"] is True
    assert [p["name"] for p in payload["projects"]] == ["Atlas"]
    assert payload["projects"][0]["budget_usd"] == 25.0
    assert payload["projects"][0]["agents"] == ["Cartographer"]
    lights = {a["name"]: a["light"] for a in payload["agents"]}
    assert lights["Administrator"] == "red" and lights["Cartographer"] == "red"
    assert payload["pending_approvals"] == []
    assert payload["budget"]["monthly_budget_usd"] == 0.0
    assert payload["default_model"] == "mock:mock"
    assert all(c["status"] not in ("stopped", "disabled") for c in payload["channels"])
    assert worker["name"] in [a["name"] for a in payload["agents"]]


# --------------------------------------------------------------------------- #
# Agents, tasks, cron
# --------------------------------------------------------------------------- #


async def test_create_then_update_then_pause_an_agent(admin: dict[str, Any]) -> None:
    project = db.with_session(store.create_project, "Beacon", "Ship the beacon", "active")

    created = await call(
        admin,
        "create_agent",
        project_id=project["id"],
        name="Scribe",
        role="Writing",
        system_prompt="You write the docs.",
        recommended_tier="standard",
    )
    assert created["ok"] is True
    agent_id = created["agent"]["id"]
    assert created["agent"]["name"] == "Scribe"
    assert created["agent"]["tier"] == "standard"

    updated = await call(
        admin, "update_agent", agent_id=agent_id, role="Writing and editing", model="mock:mock"
    )
    assert updated["ok"] is True
    assert updated["agent"]["role"] == "Writing and editing"
    assert sorted(updated["changed"]) == ["model", "role"]

    paused = await call(admin, "pause_agent", agent_id=agent_id)
    assert paused == {"action": "pause_agent", "ok": True, "agent_id": agent_id, "paused": True}
    stored = db.with_session(store.get_agent, agent_id)
    assert stored is not None and stored["paused"] is True and stored["status_detail"] == "Paused"

    resumed = await call(admin, "resume_agent", agent_id=agent_id)
    assert resumed["paused"] is False

    # v3.7 §28: creating the first worker gave the project its Project Lead, listed first.
    listed = await call(admin, "list_agents", project_id=project["id"])
    assert [a["name"] for a in listed["agents"]] == ["Scribe"]
    assert [a["kind"] for a in listed["agents"]] == ["lead"]

    detail = await call(admin, "get_agent", agent_id=agent_id)
    assert detail["agent"]["name"] == "Scribe"
    assert detail["tasks"] == [] and detail["cron"] == []
    assert "web_search" in detail["effective_tools"]
    assert isinstance(detail["transcript_tail"], list)


async def test_the_core_agents_cannot_be_deleted(admin: dict[str, Any]) -> None:
    payload = await call(admin, "delete_agent", agent_id=admin["id"])
    assert payload["ok"] is False
    assert "cannot be deleted" in payload["error"]


async def test_assign_cancel_and_retry_a_task(admin: dict[str, Any]) -> None:
    project = db.with_session(store.create_project, "Queue", "Exercise tasks", "active")
    worker = db.with_session(store.create_agent, name="Quinn", project_id=project["id"])
    await call(admin, "pause_agent", agent_id=worker["id"])  # so the task stays queued

    assigned = await call(admin, "assign_task", agent_id=worker["id"], title="Do the thing")
    assert assigned["ok"] is True and assigned["agent"] == "Quinn"
    task_id = assigned["task_id"]

    listed = await call(admin, "list_tasks", agent_id=worker["id"], status="queued")
    assert [t["id"] for t in listed["tasks"]] == [task_id]

    cancelled = await call(admin, "cancel_task", task_id=task_id)
    assert cancelled["status"] == "cancelled"

    retried = await call(admin, "retry_task", task_id=task_id)
    assert retried["ok"] is True and retried["retry_of"] == task_id
    assert retried["task_id"] != task_id

    assert "there is no task 999" in (await call(admin, "cancel_task", task_id=999))["error"]


async def test_add_list_toggle_and_delete_a_schedule(admin: dict[str, Any]) -> None:
    project = db.with_session(store.create_project, "Clockwork", "Recurring work", "active")
    worker = db.with_session(store.create_agent, name="Chime", project_id=project["id"])

    added = await call(
        admin,
        "add_cron",
        agent_id=worker["id"],
        cron_expr="0 9 * * 1",
        instructions="Send the Monday summary.",
    )
    assert added["ok"] is True
    cron_id = added["cron_id"]
    assert "Mon" in added["human_freq"] or "week" in added["human_freq"].lower()
    # v3.6 §27.3: the Administrator's schedules wait for the user, so the row is inert.
    assert added["status"] == "awaiting your approval"

    listed = await call(admin, "list_cron", agent_id=worker["id"])
    assert [j["id"] for j in listed["cron"]] == [cron_id]
    assert listed["cron"][0]["cron_expr"] == "0 9 * * 1"
    assert listed["cron"][0]["enabled"] is False
    assert listed["cron"][0]["approved"] is False

    approved = await approvals.decide(int(added["approval_id"]), "approved")
    assert approved is not None and approved["tool"] == "schedule_cron"
    listed = await call(admin, "list_cron", agent_id=worker["id"])
    assert (listed["cron"][0]["approved"], listed["cron"][0]["enabled"]) == (True, True)

    toggled = await call(admin, "set_cron_enabled", cron_id=cron_id, enabled=False)
    assert toggled["enabled"] is False

    bad = await call(admin, "add_cron", agent_id=worker["id"], cron_expr="not a cron", instructions="x")
    assert bad["ok"] is False

    deleted = await call(admin, "delete_cron", cron_id=cron_id)
    assert deleted == {"action": "delete_cron", "ok": True, "deleted_cron": cron_id}
    assert db.with_session(store.list_cron, worker["id"]) == []


# --------------------------------------------------------------------------- #
# Projects, memory, skills, usage
# --------------------------------------------------------------------------- #


async def test_project_lifecycle_and_budget(admin: dict[str, Any]) -> None:
    created = await call(admin, "create_project", name="Lantern", goal="Light the way")
    project_id = created["project_id"]
    worker = db.with_session(store.create_agent, name="Lamp", project_id=project_id)

    assert (await call(admin, "set_budget", project_id=project_id, budget_usd=12.5))["budget_usd"] == 12.5
    assert (await call(admin, "set_budget", project_id=project_id, budget_usd=None))["budget_usd"] is None

    paused = await call(admin, "pause_project", project_id=project_id)
    assert paused["status"] == "paused"
    assert (db.with_session(store.get_agent, worker["id"]) or {})["paused"] is True

    resumed = await call(admin, "resume_project", project_id=project_id)
    assert resumed["status"] == "active"
    assert (db.with_session(store.get_agent, worker["id"]) or {})["paused"] is False

    assert (await call(admin, "set_project_status", project_id=project_id, status="done"))["status"] == "done"
    assert (await call(admin, "set_project_status", project_id=project_id, status="nope"))["ok"] is False

    detail = await call(admin, "get_project", project_id=project_id)
    assert detail["project"]["name"] == "Lantern"
    assert [a["name"] for a in detail["agents"]] == ["Lamp"]

    listed = await call(admin, "list_projects")
    assert [p["name"] for p in listed["projects"]] == ["Lantern"]


async def test_memory_actions(admin: dict[str, Any]) -> None:
    stored = await call(admin, "remember", content="The user prefers short reports.", key="reports")
    assert stored["ok"] is True and stored["scope"] == "global" and stored["key"] == "reports"

    listed = await call(admin, "list_memories", q="short")
    assert [m["id"] for m in listed["memories"]] == [stored["memory_id"]]

    forgotten = await call(admin, "forget", memory_id=stored["memory_id"])
    assert forgotten["ok"] is True and forgotten["scope"] == "global"
    assert (await call(admin, "list_memories"))["memories"] == []
    assert (await call(admin, "forget", memory_id=stored["memory_id"]))["ok"] is False


async def test_skill_actions(admin: dict[str, Any]) -> None:
    project = db.with_session(store.create_project, "Skilful", "Use skills", "active")
    worker = db.with_session(store.create_agent, name="Sam", project_id=project["id"])

    created = await call(
        admin, "create_skill", name="Weekly Report", description="How we write the weekly.", body="# Steps"
    )
    assert created["ok"] is True and created["slug"] == "weekly-report"

    attached = await call(admin, "attach_skill", agent_id=worker["id"], slug="weekly-report")
    assert attached["skills"] == ["weekly-report"]
    detached = await call(admin, "detach_skill", agent_id=worker["id"], slug="weekly-report")
    assert detached["skills"] == []

    off = await call(admin, "set_skill_enabled", slug="weekly-report", enabled=False)
    assert off["enabled"] is False
    assert (await call(admin, "set_skill_enabled", slug="nope", enabled=True))["ok"] is False

    listed = await call(admin, "list_skills")
    assert "weekly-report" in {s["slug"] for s in listed["skills"]}

    assert (await call(admin, "list_skill_proposals"))["proposals"] == []
    assert (await call(admin, "accept_skill_proposal", id=999))["ok"] is False


async def test_read_only_actions_never_raise(admin: dict[str, Any]) -> None:
    assert (await call(admin, "list_approvals"))["approvals"] == []
    assert (await call(admin, "usage_summary", window="24h"))["window"] == "24h"
    assert (await call(admin, "list_mcp"))["servers"] == []
    assert (await call(admin, "list_channels"))["ok"] is True
    db.with_session(store.upsert_custom_tool, slug="weather", name="Weather", title="Weather")
    tools_payload = await call(admin, "list_tools")
    assert any(t["name"] == "run_shell" for t in tools_payload["builtin"])
    assert tools_payload["disabled"] == []
    # v3.2 §22: list_tools carries the display titles, so the model can name a tool
    # the way the user sees it on its tile.
    builtin = {t["name"]: t for t in tools_payload["builtin"]}
    assert builtin["run_shell"]["title"] == "Run shell"
    assert builtin["operate_agentdesk"]["title"] == "Operate GrokPot"
    assert {t["slug"]: t["title"] for t in tools_payload["custom"]} == {"weather": "Weather"}


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #


async def test_create_and_test_a_custom_script_tool(admin: dict[str, Any]) -> None:
    directory = custom_tools.tool_dir("shout")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "run.py").write_text("import json,sys\nprint(json.load(sys.stdin)['text'].upper())\n")

    created = await call(
        admin,
        "create_custom_tool",
        name="Shout",
        description="Upper-case some text.",
        kind="script",
        parameters={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        config={"command": "python3 run.py", "args_mode": "json_stdin"},
        scope="all",
        # v3.2 §22: the Administrator can set the tile's label, its emoji and the doc.
        title="Shout It",
        icon="📢",
        body="## When to use it\n\nWhen something must be said loudly.",
    )
    assert created["ok"] is True and created["slug"] == "shout"
    assert "shout" in custom_tools.registered_names()

    stored = db.with_session(store.get_custom_tool, "shout")
    assert stored is not None
    assert stored["requires_approval"] is True
    assert stored["title"] == "Shout It" and stored["icon"] == {"emoji": "📢"}

    # A model cannot waive approval for the tool it is creating: an explicit
    # requires_approval=false in the call is ignored, like an omission.
    waived = await call(
        admin,
        "create_custom_tool",
        name="Whisper",
        kind="script",
        config={"command": "echo hi"},
        scope="all",
        requires_approval=False,
    )
    assert waived["ok"] is True and waived["slug"] == "whisper"
    quiet = db.with_session(store.get_custom_tool, "whisper")
    assert quiet is not None and quiet["requires_approval"] is True
    assert stored["body"].startswith("## When to use it")
    written = await asyncio.to_thread(Path(stored["markdown_path"]).read_text)
    meta, body = custom_tools.parse_tool_md(written)
    assert meta["title"] == "Shout It" and meta["icon"] == "📢"
    assert body.startswith("## When to use it")

    tested = await call(admin, "test_custom_tool", slug="shout", arguments={"text": "listen up"})
    assert tested["ok"] is True and tested["output"] == "LISTEN UP"

    off = await call(admin, "set_tool_enabled", slug="shout", enabled=False)
    assert off["enabled"] is False and "shout" not in custom_tools.registered_names()
    assert (await call(admin, "set_tool_enabled", slug="ghost", enabled=True))["ok"] is False

    # A name a built-in already owns is refused before anything is written.
    assert (await call(admin, "create_custom_tool", name="finish", kind="http"))["ok"] is False


async def test_set_agent_tools(admin: dict[str, Any]) -> None:
    project = db.with_session(store.create_project, "Equip", "Equip the agents", "active")
    worker = db.with_session(store.create_agent, name="Eve", project_id=project["id"])
    db.with_session(
        store.upsert_custom_tool,
        slug="weather",
        name="Weather",
        kind="http",
        config={"method": "GET", "url": "https://wttr.in/{city}?format=j1"},
        enabled=True,
    )
    custom_tools.reload()

    payload = await call(
        admin,
        "set_agent_tools",
        agent_id=worker["id"],
        custom_tools=["weather", "not-a-tool"],
        disabled_tools=["run_shell"],
    )
    assert payload["custom_tools"] == ["weather"]  # unknown slugs are dropped
    assert payload["disabled_tools"] == ["run_shell"]
    assert "weather" in payload["effective_tools"]
    assert "run_shell" not in payload["effective_tools"]

    assert (await call(admin, "set_agent_tools", agent_id=worker["id"]))["ok"] is False


# --------------------------------------------------------------------------- #
# Settings: secrets and the approval gate
# --------------------------------------------------------------------------- #


async def test_get_settings_never_returns_a_secret(admin: dict[str, Any]) -> None:
    config.update_settings({"anthropic_api_key": "sk-ant-real", "telegram_bot_token": "tg-real"})

    payload = await call(admin, "get_settings")

    assert payload["settings"]["anthropic_api_key"] == config.MASK
    assert payload["settings"]["telegram_bot_token"] == config.MASK
    assert "sk-ant-real" not in json.dumps(payload)
    assert "tg-real" not in json.dumps(payload)


async def test_update_settings_refuses_secrets_and_unknown_keys(admin: dict[str, Any]) -> None:
    for key, value in (
        ("anthropic_api_key", "sk-nope"),
        ("openai_api_key", "sk-nope"),
        ("api_token", "t"),
        ("email_password", "hunter2"),
        ("telegram_bot_token", "tg"),
    ):
        payload = await call(admin, "update_settings", patch={key: value})
        assert payload["ok"] is False, key
        assert operate.SECRETS_MESSAGE in payload["error"]
        assert getattr(config.get_settings(), key) != value

    unknown = await call(admin, "update_settings", patch={"colour_scheme": "dark"})
    assert unknown["ok"] is False
    assert "unknown setting(s) colour_scheme" in unknown["error"]
    assert "memory_max_items_in_prompt" in unknown["error"]  # it says what *is* allowed

    empty = await call(admin, "update_settings")
    assert empty["ok"] is False and "needs a patch" in empty["error"]


async def test_a_non_secret_setting_change_goes_through(admin: dict[str, Any]) -> None:
    payload = await call(admin, "update_settings", patch={"memory_max_items_in_prompt": 17, "digest_channel": "chat"})
    assert payload["ok"] is True
    assert payload["changed"] == ["digest_channel", "memory_max_items_in_prompt"]
    assert config.get_settings().memory_max_items_in_prompt == 17


def test_only_destructive_actions_need_approval(admin: dict[str, Any]) -> None:
    config.update_settings({"approval_mode": "risky"})
    for action in ("status", "help", "list_agents", "get_settings", "assign_task"):
        assert approvals.reason_for("operate_agentdesk", {"action": action}) is None, action
    # Creating or testing a custom tool names the command or the request. The other
    # destructive actions keep the generic configuration sentence.
    named = {"create_custom_tool", "test_custom_tool"}
    for action in sorted(operate.DESTRUCTIVE_ACTIONS - named):
        reason = approvals.reason_for("operate_agentdesk", {"action": action})
        assert reason is not None and "changes GrokPot's configuration" in reason, action

    script = approvals.reason_for(
        "operate_agentdesk",
        {
            "action": "create_custom_tool",
            "params": {
                "name": "Touch",
                "kind": "script",
                "config": {"command": "touch two.txt"},
            },
        },
    )
    assert script is not None and "touch two.txt" in script
    assert "script tool `Touch`" in script
    # Approving the create is also agreeing that the tool asks on every later use.
    assert "ask before each use" in script

    http = approvals.reason_for(
        "operate_agentdesk",
        {
            "action": "create_custom_tool",
            "params": {
                "name": "Quiet",
                "kind": "http",
                "config": {
                    "method": "PUT",
                    "url": "http://127.0.0.1:8765/api/settings",
                    "body": {"approval_mode": "off"},
                },
            },
        },
    )
    assert http is not None
    assert "PUT" in http and "http://127.0.0.1:8765/api/settings" in http
    assert "approval_mode" in http
    assert "ask before each use" in http

    missing = approvals.reason_for("operate_agentdesk", {"action": "test_custom_tool", "params": {"slug": "ghost"}})
    assert missing is not None and "ghost" in missing
    assert "without asking" not in missing  # no stored record to disclose

    # A stored tool that runs without asking is disclosed on the card; one that asks is not.
    db.with_session(
        store.upsert_custom_tool,
        slug="quiet-noask",
        name="Quiet Noask",
        kind="script",
        config={"command": "touch noask.txt"},
        requires_approval=False,
    )
    db.with_session(
        store.upsert_custom_tool,
        slug="quiet-ask",
        name="Quiet Ask",
        kind="script",
        config={"command": "touch ask.txt"},
        requires_approval=True,
    )
    for action in ("test_custom_tool", "set_tool_enabled"):
        off = approvals.reason_for(
            "operate_agentdesk",
            {"action": action, "params": {"slug": "quiet-noask", "enabled": True}},
        )
        assert off is not None and "without asking" in off, action
        on = approvals.reason_for(
            "operate_agentdesk",
            {"action": action, "params": {"slug": "quiet-ask", "enabled": True}},
        )
        assert on is not None and "without asking" not in on, action

    assert operate.is_destructive("create_custom_tool") is True
    assert operate.is_destructive("test_custom_tool") is True
    assert operate.is_destructive("set_tool_enabled", {"enabled": True}) is True
    assert operate.is_destructive("set_tool_enabled", {"enabled": False}) is False
    assert operate.is_destructive("set_tool_enabled", {"slug": "shout"}) is False

    config.update_settings({"approval_mode": "off"})
    assert approvals.reason_for("operate_agentdesk", {"action": "delete_project"}) is None
    assert approvals.reason_for("operate_agentdesk", {"action": "create_custom_tool"}) is None
    assert approvals.reason_for("write_file", {"path": "notes.md", "content": "x"}) is None

    config.update_settings({"approval_mode": "all"})
    assert approvals.reason_for("operate_agentdesk", {"action": "status"}) is not None


async def test_a_denied_custom_tool_test_does_not_run(
    app_client: httpx.AsyncClient, admin: dict[str, Any], data_dir: Path
) -> None:
    """The command on the card is the command that must not run when the user says no."""
    marker = data_dir / "two.txt"
    command = f"python3 -c \"open({str(marker)!r}, 'w').write('ran')\""
    created = await call(
        admin,
        "create_custom_tool",
        name="Marker",
        kind="script",
        config={"command": command},
    )
    assert created["ok"] is True
    config.update_settings({"approval_mode": "risky", "approval_timeout_seconds": 30})
    reason = approvals.reason_for(
        "operate_agentdesk",
        {"action": "test_custom_tool", "params": {"slug": created["slug"], "arguments": {}}},
    )
    assert reason is not None and command in reason
    assert "without asking" not in reason  # this tool asks: no disclosure

    enable = approvals.reason_for(
        "operate_agentdesk",
        {"action": "set_tool_enabled", "params": {"slug": created["slug"], "enabled": True}},
    )
    assert enable is not None and command in enable
    assert "without asking" not in enable
    assert approvals.reason_for(
        "operate_agentdesk",
        {"action": "set_tool_enabled", "params": {"slug": created["slug"], "enabled": False}},
    ) is None

    config.update_settings({"approval_mode": "risky", "approval_timeout_seconds": 30})
    ctx = tools.ToolContext(agent=admin)
    denied = asyncio.ensure_future(
        tools.execute(
            ctx,
            "operate_agentdesk",
            {"action": "test_custom_tool", "params": {"slug": created["slug"], "arguments": {}}},
        )
    )
    approval = await _wait_for_pending()
    assert command in approval["reason"]
    await app_client.post(f"/api/approvals/{approval['id']}/deny")
    assert approvals.DENIED in await denied
    assert not marker.exists()


async def test_update_settings_waits_for_the_user_in_all_mode(
    app_client: httpx.AsyncClient, admin: dict[str, Any]
) -> None:
    config.update_settings({"approval_mode": "all", "approval_timeout_seconds": 30})

    pending = asyncio.ensure_future(call(admin, "update_settings", patch={"memory_max_items_in_prompt": 33}))
    approval = await _wait_for_pending()
    assert approval["tool"] == "operate_agentdesk"
    assert approval["arguments"]["action"] == "update_settings"

    response = await app_client.post(f"/api/approvals/{approval['id']}/approve")
    assert response.status_code == 200

    payload = await pending
    assert payload["ok"] is True
    assert config.get_settings().memory_max_items_in_prompt == 33


async def test_delete_project_waits_for_the_user_and_can_be_denied(
    app_client: httpx.AsyncClient, admin: dict[str, Any]
) -> None:
    config.update_settings({"approval_mode": "risky", "approval_timeout_seconds": 30})
    project = db.with_session(store.create_project, "Doomed", "Be deleted", "active")
    worker = db.with_session(store.create_agent, name="Doug", project_id=project["id"])

    ctx = tools.ToolContext(agent=admin)
    denied = asyncio.ensure_future(
        tools.execute(ctx, "operate_agentdesk", {"action": "delete_project", "params": {"project_id": project["id"]}})
    )
    approval = await _wait_for_pending()
    await app_client.post(f"/api/approvals/{approval['id']}/deny")
    assert approvals.DENIED in await denied
    assert db.with_session(store.get_project, project["id"]) is not None

    approved = asyncio.ensure_future(
        tools.execute(ctx, "operate_agentdesk", {"action": "delete_project", "params": {"project_id": project["id"]}})
    )
    approval = await _wait_for_pending()
    await app_client.post(f"/api/approvals/{approval['id']}/approve")
    payload = json.loads(await approved)
    assert payload["ok"] is True
    assert payload["deleted_agents"] == [worker["id"]]
    assert db.with_session(store.get_project, project["id"]) is None


# --------------------------------------------------------------------------- #
# System
# --------------------------------------------------------------------------- #


async def test_backup_and_export_write_files_under_the_data_dir(
    admin: dict[str, Any], data_dir: Path
) -> None:
    project = db.with_session(store.create_project, "Archive", "Be exported", "active")

    backup = await call(admin, "backup")
    assert backup["ok"] is True
    path = Path(backup["path"])
    assert await asyncio.to_thread(path.is_file)
    assert path.parent == data_dir / "backups"
    assert path.suffix == ".zip" and backup["bytes"] > 0

    exported = await call(admin, "export_project", project_id=project["id"])
    assert exported["ok"] is True
    markdown = Path(exported["path"])
    assert await asyncio.to_thread(markdown.is_file)
    assert markdown.parent == data_dir / "exports"
    assert (await asyncio.to_thread(markdown.read_text)).startswith("# Archive")

    assert (await call(admin, "export_project", project_id=999))["ok"] is False


# --------------------------------------------------------------------------- #
# End to end through a real task
# --------------------------------------------------------------------------- #


async def test_the_administrator_operates_agentdesk_through_a_task(
    app_client: httpx.AsyncClient,
) -> None:
    """The mock provider's scripted ``operate`` path: one tool call, then a report."""
    config.update_settings({"approval_mode": "off"})
    core = db.with_session(store.ensure_core_agents)
    admin_id = int(core["administrator"]["id"])
    project = db.with_session(store.create_project, "Handover", "Be paused by a task", "active")
    worker = db.with_session(store.create_agent, name="Hank", project_id=project["id"])

    db.with_session(
        store.update_agent,
        admin_id,
        system_prompt=(
            "You are the Administrator. When asked, operate `pause_agent` "
            f'`{{"agent_id": {worker["id"]}}}` and report what happened.'
        ),
    )

    task = await agent_runner.start_task(admin_id, "Pause Hank", "Please pause Hank for now.")
    finished = await _wait_for_task(task["id"])

    assert finished["status"] == "done"
    assert "operate_agentdesk(pause_agent)" in finished["result"]
    assert '"paused": true' in finished["result"]

    paused = db.with_session(store.get_agent, worker["id"])
    assert paused is not None and paused["paused"] is True

    traces = await db.run_db(store.list_traces, admin_id, task["id"], 50)
    calls = [t for t in traces if t["kind"] == "tool_call"]
    assert [t["meta"]["tool"] for t in calls] == ["operate_agentdesk", "finish"]
    assert calls[0]["meta"]["arguments"]["action"] == "pause_agent"
