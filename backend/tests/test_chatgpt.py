"""Sign in with ChatGPT (SPEC-v3 §34): the Codex app-server, the provider, the API.

Everything is offline and Codex is never installed here: ``codex_binary`` points at
``tests/fake_codex.py``, which speaks the app-server protocol on stdio (see its
docstring). The ``codex`` fixture kills whatever is left of it after every test — a fake
that lingered would answer the next one.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentdesk import __version__, config, db, store
from agentdesk.events import bus
from agentdesk.providers import catalog, pricing, registry, tiers
from agentdesk.providers.base import ProviderError
from agentdesk.providers.chatgpt_provider import PROMPT_CHARS, ChatGPTProvider, render_prompt
from agentdesk.routers import connect as connect_router
from agentdesk.runtime import agent_context, approvals, codexserver

SCRIPT = Path(__file__).with_name("fake_codex.py")
FAKE = f"{sys.executable} {SCRIPT}"

PING = [{"role": "user", "content": "ping"}]


# --------------------------------------------------------------------------- #
# Fixtures & helpers
# --------------------------------------------------------------------------- #


@pytest.fixture()
def codex(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A clean singleton with the fake Codex as ``codex_binary``; yields its request log.

    The fake's sign-in state starts empty (and lives in a file, like Codex's own store),
    so a test walks the same path a user does: missing → present but signed out → signed
    in. Every request it receives is appended to the yielded JSONL file — that is how the
    tests check what GrokPot actually sent.
    """
    codexserver.reset()
    log = data_dir / "codex-requests.jsonl"
    monkeypatch.delenv("FAKE_CODEX_SIGNED_IN", raising=False)
    monkeypatch.setenv("FAKE_CODEX_LOGIN_DELAY", "0.05")
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    monkeypatch.setenv("FAKE_CODEX_STATE", str(data_dir / "codex-state.json"))
    config.update_settings(
        {
            "codex_binary": FAKE,
            "codex_auto_start": True,
            "codex_network_access": False,
            "codex_effort": "",
            "approval_mode": "off",
            "default_model": "mock:mock",
        }
    )
    catalog.reset_cache()
    catalog.set_default_catalog("chatgpt", {})
    yield log
    left = pid()
    codexserver.reset()
    catalog.set_default_catalog("chatgpt", {})
    catalog.reset_cache()
    # §34.7: the fake always dies with the test — a survivor would answer the next one.
    assert not alive(left), f"the fake Codex (pid {left}) survived the test"


def pid() -> int | None:
    proc = codexserver._proc  # noqa: SLF001 - white-box on purpose
    return proc.pid if proc is not None else None


def alive(process_id: int | None) -> bool:
    if not process_id:
        return False
    try:
        os.kill(process_id, 0)
    except ProcessLookupError:
        return False
    return True


def drain(queue: asyncio.Queue[dict[str, Any]]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return events


async def wait_until(
    predicate: Callable[[], bool], timeout: float = 5.0, what: str = "condition"
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def requests_of(log: Path) -> list[dict[str, Any]]:
    """Every request the fake received, oldest first (from ``FAKE_CODEX_LOG``)."""
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]


def asked(log: Path) -> dict[str, Any]:
    """``{method: params}`` of the *last* request of each kind."""
    return {entry["method"]: entry["params"] for entry in requests_of(log)}


async def sign_in() -> dict[str, Any]:
    """Walk the browser flow to completion (what most tests need as a precondition)."""
    started = await codexserver.login_start()
    await wait_until(codexserver.signed_in, what="the sign-in to complete")
    return started


async def agent_row(name: str = "Codie", project: str = "Newsletter Bot") -> dict[str, Any]:
    await db.run_db(store.ensure_core_agents)
    row = await db.run_db(store.create_project, project, "Ship the newsletter")
    return await db.run_db(
        store.create_agent, name=name, role="Codex work", system_prompt="You are Codie.", project_id=row["id"]
    )


# --------------------------------------------------------------------------- #
# Discovery, version, status
# --------------------------------------------------------------------------- #


def test_desktop_codex_is_found_without_a_shell_path(
    codex: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled = tmp_path / "ChatGPT.app/Contents/Resources/codex"
    bundled.parent.mkdir(parents=True)
    bundled.write_text("#!/bin/sh\nexit 0\n")
    bundled.chmod(0o755)
    config.update_settings({"codex_binary": ""})
    monkeypatch.setattr(codexserver.sys, "platform", "darwin")
    monkeypatch.setattr(codexserver.shutil, "which", lambda _: None)
    monkeypatch.setattr(codexserver, "NPM_BIN_DIRS", ())
    monkeypatch.setattr(codexserver, "DESKTOP_BINARIES", (str(bundled),))
    found = codexserver.binary()
    assert found is not None and found.argv == [str(bundled)]
    assert found.source == "desktop"
    bundled.chmod(0o644)
    assert codexserver.binary() is None


async def test_api_key_login_is_not_a_chatgpt_subscription(
    codex: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_CODEX_SIGNED_IN", "1")
    monkeypatch.setenv("FAKE_CODEX_API_KEY_ACCOUNT", "1")
    status = await codexserver.status()
    assert status["auth_mode"] == "apiKey"
    assert status["signed_in"] is False
    assert not ChatGPTProvider().configured()
    with pytest.raises(codexserver.CodexError, match="Sign in with ChatGPT"):
        await codexserver.run_turn("do not charge the API", model="gpt-5.1-codex")
    assert "turn/start" not in asked(codex)


async def test_account_logout_notification_clears_subscription(codex: Path) -> None:
    await sign_in()
    await codexserver.models()
    codexserver._on_notification("account/updated", {"authMode": None, "planType": None})
    assert not codexserver.signed_in()
    assert codexserver.state()["auth_mode"] is None
    assert codexserver.model_ids() == []


async def test_notifications_and_approvals_stay_with_their_agent(codex: Path) -> None:
    left: asyncio.Queue[Any] = asyncio.Queue()
    right: asyncio.Queue[Any] = asyncio.Queue()
    codexserver._threads.update({"left": left, "right": right})
    codexserver._fan_out("item/agentMessage/delta", {"threadId": "gone", "delta": "private"})
    codexserver._fan_out("item/agentMessage/delta", {"delta": "ambiguous"})
    assert left.empty() and right.empty()
    codexserver._fan_out("item/agentMessage/delta", {"threadId": "left", "delta": "hello"})
    assert (await left.get())["params"]["delta"] == "hello"
    assert right.empty()
    async def approve(_: Any) -> str:
        return "accept"
    codexserver._approvers["left"] = approve
    assert codexserver._approver_for({"threadId": "gone"}) is None
    assert codexserver._approver_for({"threadId": "left"}) is approve


@pytest.mark.parametrize("start_delay", [0, 0.2])
async def test_cancelling_codex_work_interrupts_the_exact_turn(
    codex: Path, monkeypatch: pytest.MonkeyPatch, start_delay: float
) -> None:
    monkeypatch.setenv("FAKE_CODEX_TURN_START_DELAY", str(start_delay))
    await sign_in()
    turn = asyncio.create_task(codexserver.run_turn("hang please", model="gpt-5.1-codex"))
    await wait_until(lambda: "turn/start" in asked(codex))
    if not start_delay:
        await asyncio.sleep(0.05)
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(turn, 2)
    interrupted = asked(codex)["turn/interrupt"]
    assert interrupted == {"threadId": "thr_0001", "turnId": "turn_0001"}
    assert not codexserver._threads


def test_binary_discovery_and_version(codex: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codexserver, "DESKTOP_BINARIES", ())
    found = codexserver.binary()
    assert found is not None
    assert found.source == "setting" and found.argv == [sys.executable, str(SCRIPT)]
    assert codexserver.installed() is True
    assert codexserver.version() == "codex-cli 0.55.0"
    assert codexserver.INSTALL_COMMAND == "npm install -g @openai/codex"

    # A setting that names nothing is not silently replaced by a different Codex.
    config.update_settings({"codex_binary": "/nope/codex"})
    codexserver.forget_version()
    assert codexserver.binary() is None
    assert codexserver.version() is None

    # Nothing configured: PATH, then the global-npm spots.
    config.update_settings({"codex_binary": ""})
    monkeypatch.setattr(codexserver.shutil, "which", lambda name: "/usr/local/bin/codex")
    assert (codexserver.binary() or {}).argv == ["/usr/local/bin/codex"]
    monkeypatch.setattr(codexserver.shutil, "which", lambda name: None)
    assert codexserver.binary() is None
    assert codexserver.NPM_BIN_DIRS == ("~/.npm-global/bin", "/opt/homebrew/bin", "/usr/local/bin")


async def test_status_when_codex_is_missing(codex: Path) -> None:
    config.update_settings({"codex_binary": "/nope/codex"})
    codexserver.forget_version()
    status = await codexserver.status()
    assert status["installed"] is False
    assert status["signed_in"] is False and status["app_server"] is False
    assert status["version"] is None and status["binary"] is None
    assert status["models"] == 0 and status["default_model"] is None
    assert status["install_command"] == "npm install -g @openai/codex"
    assert "not an executable" in (status["error"] or "")
    assert status["signing_in"] is None and status["installing"] is False
    assert status["network_access"] is False
    assert set(status) == {
        "installed",
        "binary",
        "version",
        "app_server",
        "signed_in",
        "email",
        "plan",
        "auth_mode",
        "models",
        "default_model",
        "signing_in",
        "installing",
        "error",
        "install_command",
        "network_access",
        "rate_limits",
    }


async def test_status_signed_out_then_signed_in(codex: Path) -> None:
    status = await codexserver.status()
    assert status["installed"] is True and status["app_server"] is True
    assert status["version"] == "codex-cli 0.55.0"
    assert status["signed_in"] is False and status["email"] is None and status["plan"] is None
    assert status["error"] is None
    assert codexserver.account_status  # the module's own accessor exists
    read = await codexserver.account_status()
    assert read == {"account": None, "requires_openai_auth": True}

    await sign_in()
    status = await codexserver.status()
    assert status["signed_in"] is True
    assert status["email"] == "ben@example.com"
    assert status["plan"] == "pro"
    assert status["auth_mode"] == "chatgpt"
    assert codexserver.account() == {"type": "chatgpt", "email": "ben@example.com", "planType": "pro"}


async def test_auto_start_off_refuses_until_asked_explicitly(codex: Path) -> None:
    config.update_settings({"codex_auto_start": False})
    with pytest.raises(codexserver.CodexError) as refusal:
        await codexserver.account_status()
    assert refusal.value.status == 409
    assert "codex_auto_start" in str(refusal.value)
    # A status poll stays quiet about it: not running is not an error.
    assert (await codexserver.status())["error"] is None
    # Pressing a button starts it anyway.
    assert (await codexserver.login_start())["auth_url"]
    assert codexserver._ready is True  # noqa: SLF001


# --------------------------------------------------------------------------- #
# Sign-in
# --------------------------------------------------------------------------- #


async def test_the_sign_in_flow_end_to_end_publishes_status(codex: Path) -> None:
    bus.bind_loop(asyncio.get_running_loop())
    queue = bus.subscribe()
    try:
        started = await codexserver.login_start()
        assert started["login_id"].startswith("login-")
        assert started["auth_url"] == "https://auth.openai.com/oauth/authorize?fake=1"
        assert started["user_code"] is None and started["verification_url"] is None
        signing = codexserver.state()["signing_in"]
        assert signing is not None and signing["login_id"] == started["login_id"]

        await wait_until(codexserver.signed_in, what="account/login/completed")
        await asyncio.sleep(0.1)  # let the background account/read land
        events = [event for event in drain(queue) if event["type"] == "chatgpt_status"]
    finally:
        bus.unsubscribe(queue)

    assert events, "no chatgpt_status was published"
    assert any(event["signing_in"] and event["signing_in"]["auth_url"] for event in events)
    final = events[-1]
    assert final["signed_in"] is True and final["email"] == "ben@example.com"
    assert final["plan"] == "pro" and final["signing_in"] is None
    assert codexserver.state()["signing_in"] is None


async def test_the_device_code_flow(codex: Path) -> None:
    started = await codexserver.login_start(device=True)
    assert started["user_code"] == "WXYZ-1234"
    assert started["verification_url"] == "https://chatgpt.com/device"
    assert started["auth_url"] is None
    assert asked(codex)["account/login/start"] == {"type": "chatgptDeviceCode"}
    await wait_until(codexserver.signed_in, what="the device sign-in to complete")


async def test_the_browser_flow_sends_the_hosted_success_page_flag(codex: Path) -> None:
    await codexserver.login_start()
    sent = asked(codex)
    assert sent["account/login/start"] == {"type": "chatgpt", "useHostedLoginSuccessPage": True}
    assert sent["initialize"]["clientInfo"] == {"name": "GrokPot", "version": __version__}
    assert sent["initialize"]["capabilities"] == {"experimentalApi": True}


async def test_cancelling_a_sign_in(codex: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_LOGIN_DELAY", "5")
    started = await codexserver.login_start()
    assert (await codexserver.login_cancel(started["login_id"])) == {"ok": True}
    assert codexserver.state()["signing_in"] is None
    assert codexserver.signed_in() is False
    # Cancelling nothing is fine, and never starts anything.
    assert (await codexserver.login_cancel("")) == {"ok": True}


async def test_signing_out(codex: Path) -> None:
    await sign_in()
    await codexserver.models()
    assert codexserver.default_model() == "gpt-5.1-codex"
    status = await codexserver.logout()
    assert status["signed_in"] is False
    assert status["email"] is None and status["plan"] is None
    assert status["models"] == 0 and status["default_model"] is None
    assert catalog.DEFAULT_CATALOG["chatgpt"] == {}


async def test_a_version_without_logout_says_to_run_codex_logout(
    codex: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_CODEX_NO_LOGOUT", "1")
    await sign_in()
    with pytest.raises(codexserver.CodexError) as refusal:
        await codexserver.logout()
    assert refusal.value.status == 400
    assert "codex logout" in str(refusal.value)
    assert "npm install -g @openai/codex" in str(refusal.value)
    assert codexserver.signed_in() is True  # nothing was changed


async def test_a_version_without_login_start_degrades_readably(
    codex: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_CODEX_NO_LOGIN", "1")
    with pytest.raises(codexserver.CodexError) as refusal:
        await codexserver.login_start()
    message = str(refusal.value)
    assert "does not support `account/login/start`" in message
    assert "npm install -g @openai/codex" in message
    assert "Traceback" not in message


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #


async def test_model_list_drops_hidden_entries_and_remembers_the_default(codex: Path) -> None:
    await sign_in()
    models = await codexserver.models()
    assert [model["id"] for model in models] == ["gpt-5.1-codex", "gpt-5.1-codex-mini"]
    assert models[0]["label"] == "GPT-5.1 Codex"
    assert "default" in models[0]["tags"] and "codex" in models[0]["tags"]
    assert models[0]["vision"] is True and models[1]["vision"] is False
    assert models[0]["input_price_per_m"] == 0.0 and models[0]["output_price_per_m"] == 0.0
    assert codexserver.default_model() == "gpt-5.1-codex"
    assert codexserver.model_ids() == ["gpt-5.1-codex", "gpt-5.1-codex-mini"]
    assert codexserver.sees_images("gpt-5.1-codex") is True
    assert codexserver.sees_images("gpt-5.1-codex-mini") is False
    # §34.3: the tier defaults are derived from that, not hard-coded.
    assert catalog.DEFAULT_CATALOG["chatgpt"] == {
        "frontier": "gpt-5.1-codex",
        "standard": "gpt-5.1-codex",
        "fast": "gpt-5.1-codex",
    }
    assert catalog.is_vision_model("chatgpt", "gpt-5.1-codex") is True
    assert codexserver.effort_for("gpt-5.1-codex", "high") == "high"
    assert codexserver.effort_for("gpt-5.1-codex-mini", "high") == ""  # unsupported → dropped


async def test_provider_meta_pricing_and_order(codex: Path) -> None:
    meta = catalog.provider_meta("chatgpt")
    assert meta["name"] == "ChatGPT (Codex)"
    assert meta["kind"] == "cloud" and meta["connect"] == "signin"
    assert meta["needs"] is None and meta["key_field"] == "" and meta["free_tier"] is False
    assert meta["signup_url"] == "https://chatgpt.com"
    assert meta["docs_url"] == "https://developers.openai.com/codex/app-server"
    assert "no API key" in meta["notes"] and "approval settings" in meta["notes"]
    assert len(meta["steps"]) >= 3

    ids = catalog.provider_ids()
    assert ids[0] == "chatgpt" and ids.index("chatgpt") < ids.index("anthropic")
    assert tiers.CLOUD_PREFERENCE.index("chatgpt") == tiers.CLOUD_PREFERENCE.index("anthropic") + 1
    assert pricing.price_for("chatgpt", "gpt-5.1-codex") == (0.0, 0.0)
    assert pricing.estimate_cost("chatgpt", "gpt-5.1-codex", 5000, 5000) == 0.0
    # §34.5: the OpenAI card says the honest thing about OAuth.
    assert "no OAuth for API keys" in catalog.PROVIDER_META["openai"]["notes"]


async def test_the_registry_hands_back_one_instance(codex: Path) -> None:
    provider = registry.get_provider("chatgpt")
    assert isinstance(provider, ChatGPTProvider)
    assert provider.name == "chatgpt" and provider.label == "ChatGPT (Codex)"
    assert provider.requires_key is False and provider.api_key() == "" and provider.base_url() == ""
    assert registry.get_provider("chatgpt", "work") is provider  # accounts make no sense
    assert registry.account_ids("chatgpt") == ["default"]
    assert provider.configured() is False
    await sign_in()
    assert provider.configured() is True
    config.update_settings({"codex_binary": "/nope/codex"})
    assert provider.configured() is False  # no Codex, no provider


def test_models_endpoint_lists_chatgpt_and_resolves_a_spec(codex: Path, client: TestClient) -> None:
    payload = client.get("/api/models").json()
    providers = {entry["id"]: entry for entry in payload["providers"]}
    assert payload["providers"][0]["id"] == "chatgpt"
    chatgpt = providers["chatgpt"]
    assert chatgpt["name"] == "ChatGPT (Codex)" and chatgpt["connect"] == "signin"
    # Signed out: not configured, and the models list is whatever we could learn.
    assert chatgpt["configured"] is False

    assert client.post("/api/chatgpt/signin").status_code == 200
    for _attempt in range(100):
        if client.get("/api/chatgpt/status").json()["signed_in"]:
            break
        time.sleep(0.05)
    payload = client.post("/api/models/refresh").json()
    chatgpt = {entry["id"]: entry for entry in payload["providers"]}["chatgpt"]
    assert chatgpt["configured"] is True
    assert chatgpt["reachable"] is True and chatgpt["error"] is None
    assert [model["id"] for model in chatgpt["models"]] == ["gpt-5.1-codex", "gpt-5.1-codex-mini"]
    assert chatgpt["tiers"]["standard"] == "gpt-5.1-codex"
    provider_name, account, model, instance = registry.resolve_full("chatgpt:gpt-5.1-codex")
    assert (provider_name, account, model) == ("chatgpt", "default", "gpt-5.1-codex")
    assert isinstance(instance, ChatGPTProvider)


# --------------------------------------------------------------------------- #
# The prompt
# --------------------------------------------------------------------------- #


def test_the_conversation_is_rendered_into_one_prompt(codex: Path) -> None:
    prompt = render_prompt(
        "You are Codie.",
        [
            {"role": "user", "content": "add a test"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "name": "run_shell"}]},
            {"role": "tool", "tool_call_id": "1", "name": "run_shell", "content": "2 passed"},
            {"role": "assistant", "content": "done"},
            {"role": "user", "content": "now ship it"},
        ],
    )
    assert prompt.startswith("<instructions>\nYou are Codie.\n</instructions>")
    assert "user: add a test" in prompt
    assert "assistant: (used run_shell)" in prompt
    assert "[tool run_shell] 2 passed" in prompt
    assert prompt.rstrip().endswith("user: now ship it")

    # The cap drops the oldest turns and keeps the instructions.
    long_messages = [{"role": "user", "content": f"{index} " + "x" * 4000} for index in range(60)]
    capped = render_prompt("SYSTEM", long_messages)
    assert len(capped) <= PROMPT_CHARS
    assert capped.startswith("<instructions>\nSYSTEM\n</instructions>")
    assert "[earlier turns omitted]" in capped
    assert capped.rstrip().endswith("x" * 100)  # the newest turn survived
    assert "user: 0 " not in capped


# --------------------------------------------------------------------------- #
# A turn
# --------------------------------------------------------------------------- #


async def test_a_chat_round_trip_uses_the_workspace_and_the_sandbox(codex: Path, tmp_path: Path) -> None:
    await sign_in()
    agent = await agent_row()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    provider = registry.get_provider("chatgpt")
    with agent_context.calling(agent=agent, task_id=7, workspace=str(workspace)):
        reply = await provider.chat("gpt-5.1-codex", "You are Codie.", PING, [])

    assert reply.text == "done: user: ping"
    assert reply.tool_calls == []  # §34.3: the agent loop treats it as the final answer
    assert reply.usage == {"input_tokens": 41, "output_tokens": 7, "cached_tokens": 2}

    sent = asked(codex)
    assert sent["thread/start"] == {"model": "gpt-5.1-codex", "cwd": str(workspace)}
    turn = sent["turn/start"]
    assert turn["threadId"].startswith("thr_")
    assert turn["input"] == [{"type": "text", "text": render_prompt("You are Codie.", PING)}]
    assert turn["model"] == "gpt-5.1-codex" and turn["cwd"] == str(workspace)
    assert turn["approvalPolicy"] == "never"  # approval_mode is off in this fixture
    assert turn["sandboxPolicy"] == {
        "type": "workspaceWrite",
        "writableRoots": [str(workspace)],
        "networkAccess": False,
    }
    assert "effort" not in turn


async def test_effort_and_network_access_settings_reach_the_turn(codex: Path) -> None:
    await sign_in()
    await codexserver.models()  # so the effort can be validated against the model
    config.update_settings({"codex_effort": "high", "codex_network_access": True, "codex_workspace_only": True})
    await registry.get_provider("chatgpt").chat("gpt-5.1-codex", "sys", PING, [])
    turn = asked(codex)["turn/start"]
    assert turn["effort"] == "high"
    assert turn["sandboxPolicy"]["networkAccess"] is True
    # No agent in the context: the shared workspace, and it exists.
    assert turn["cwd"].endswith("shared") and Path(turn["cwd"]).is_dir()


async def test_a_failed_turn_becomes_a_provider_error(codex: Path) -> None:
    await sign_in()
    with pytest.raises(ProviderError) as failure:
        await registry.get_provider("chatgpt").chat(
            "gpt-5.1-codex", "sys", [{"role": "user", "content": "boom please"}], []
        )
    assert "Check the account and model" in str(failure.value)
    assert "the model exploded" not in str(failure.value)
    assert failure.value.kind == "unknown"
    assert "Traceback" not in str(failure.value)


async def test_deltas_stream_and_progress_items_are_surfaced(codex: Path) -> None:
    await sign_in()
    pieces: list[str] = []
    result = await codexserver.run_turn(
        "please run command now",
        model="gpt-5.1-codex",
        on_text=pieces.append,
        approvals=None,  # nobody to ask → declined, but the turn still finishes
    )
    assert "".join(pieces) == result.text
    assert result.text.endswith("(approval: decline)")
    assert result.status == "completed"
    assert any(item.startswith("commandExecution:") for item in result.items)
    assert result.thread_id.startswith("thr_") and result.turn_id.startswith("turn_")


async def test_a_turn_can_resume_a_thread_and_falls_back_when_it_cannot(codex: Path) -> None:
    await sign_in()
    resumed = await codexserver.run_turn("hello again", model="gpt-5.1-codex", thread_id="thr_earlier")
    assert resumed.thread_id == "thr_earlier"
    sent = asked(codex)
    assert sent["thread/resume"] == {"threadId": "thr_earlier"}
    assert "thread/start" not in sent
    # A thread Codex no longer has: start a fresh one rather than fail the turn.
    again = await codexserver.run_turn("hello once more", model="gpt-5.1-codex", thread_id="gone_thread")
    assert again.thread_id.startswith("thr_") and again.text.startswith("done:")
    assert asked(codex)["thread/start"]["model"] == "gpt-5.1-codex"


async def test_a_text_only_model_refuses_an_image(codex: Path) -> None:
    from agentdesk.providers.base import image_part, text_part

    await sign_in()
    messages = [{"role": "user", "content": [text_part("what is this?"), image_part("image/png", "AAA=")]}]
    with pytest.raises(ProviderError) as refusal:
        # Nothing has asked for the model list yet: the provider learns the modalities
        # before it judges, rather than refusing everything.
        await registry.get_provider("chatgpt").chat("gpt-5.1-codex-mini", "sys", messages, [])
    assert "not vision-capable" in str(refusal.value)
    assert codexserver.model_ids() == ["gpt-5.1-codex", "gpt-5.1-codex-mini"]


async def test_a_vision_model_gets_the_image_as_a_local_file(codex: Path) -> None:
    from base64 import b64encode

    from agentdesk.providers.base import image_part, text_part

    await sign_in()
    data = b64encode(b"\x89PNG\r\n\x1a\n fake").decode()
    messages = [{"role": "user", "content": [text_part("what is this?"), image_part("image/png", data)]}]
    reply = await registry.get_provider("chatgpt").chat("gpt-5.1-codex", "sys", messages, [])
    assert reply.text
    turn = asked(codex)["turn/start"]
    images = [item for item in turn["input"] if item["type"] == "localImage"]
    assert len(images) == 1 and images[0]["path"].endswith(".png")
    assert "[image attached]" in turn["input"][0]["text"]
    # The temp file is cleaned up once the turn is over.
    assert not Path(images[0]["path"]).exists()


# --------------------------------------------------------------------------- #
# The approval bridge (§34.2)
# --------------------------------------------------------------------------- #


async def _pending_approval(timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = await db.run_db(store.list_approvals, "pending")
        if rows:
            return rows[0]
        await asyncio.sleep(0.02)
    raise AssertionError("no approval became pending")


def test_codex_gating_rules(codex: Path) -> None:
    run = {"action": "run", "command": "npm test", "cwd": "/ws"}
    write = {"action": "write", "path": "notes.md", "cwd": "/ws"}
    for mode in ("risky", "all"):
        config.update_settings({"approval_mode": mode})
        reason = approvals.reason_for("codex", run, "Newsletter Bot")
        assert reason == "Codex wants to run `npm test` in Newsletter Bot."
        assert approvals.reason_for("codex", write) == "Codex wants to change `notes.md`."
    config.update_settings({"approval_mode": "off"})
    assert approvals.reason_for("codex", run, "Newsletter Bot") is None
    assert approvals.reason_for("codex", write) is None
    # Something Codex asks about that is neither: no rule, no gate.
    config.update_settings({"approval_mode": "all"})
    assert approvals.reason_for("codex", {"action": "read", "path": "x"}) is None
    assert approvals.GATED_CODEX_ACTIONS == {
        "run": "wants to run `{what}`",
        "write": "wants to change `{what}`",
    }


def _turn_as(agent: dict[str, Any], prompt: str) -> asyncio.Task[Any]:
    """One provider call as ``agent`` would make it (the runner's call context)."""

    async def run() -> Any:
        with agent_context.calling(agent=agent, task_id=None):
            return await registry.get_provider("chatgpt").chat(
                "gpt-5.1-codex", "sys", [{"role": "user", "content": prompt}], []
            )

    return asyncio.create_task(run())


async def test_an_approved_command_answers_accept(codex: Path) -> None:
    config.update_settings({"approval_mode": "risky", "approval_timeout_seconds": 30})
    await sign_in()
    agent = await agent_row()
    turn = _turn_as(agent, "please run command")
    try:
        pending = await _pending_approval()
        assert pending["tool"] == "codex"
        assert pending["reason"] == "Codex wants to run `npm test` in Newsletter Bot."
        assert pending["arguments"] == {"action": "run", "command": "npm test", "cwd": "/tmp"}
        assert pending["agent_id"] == agent["id"] and pending["project_id"] == agent["project_id"]
        refreshed = await db.run_db(store.get_agent, int(agent["id"]))
        assert refreshed["status"] == "yellow"
        await approvals.decide(int(pending["id"]), "approved")
        reply = await asyncio.wait_for(turn, 10)
    finally:
        turn.cancel()
    assert reply.text.endswith("(approval: accept)")
    settled = await db.run_db(store.get_agent, int(agent["id"]))
    assert settled["status"] == "green"


async def test_a_denied_file_change_answers_decline(codex: Path) -> None:
    config.update_settings({"approval_mode": "risky", "approval_timeout_seconds": 30})
    await sign_in()
    agent = await agent_row()
    turn = _turn_as(agent, "please write file")
    try:
        pending = await _pending_approval()
        assert pending["reason"] == "Codex wants to change `notes.md` in Newsletter Bot."
        assert pending["arguments"]["action"] == "write"
        await approvals.decide(int(pending["id"]), "denied")
        reply = await asyncio.wait_for(turn, 10)
    finally:
        turn.cancel()
    assert reply.text.endswith("(approval: decline)")


async def test_approval_mode_off_auto_accepts_without_a_row(codex: Path) -> None:
    config.update_settings({"approval_mode": "off"})
    await sign_in()
    agent = await agent_row()
    reply = await asyncio.wait_for(_turn_as(agent, "please run command"), 15)
    assert reply.text.endswith("(approval: accept)")
    assert await db.run_db(store.list_approvals, "pending") == []
    # §34.2: nothing was asked, and Codex was told not to bother asking either.
    assert asked(codex)["turn/start"]["approvalPolicy"] == "never"


# --------------------------------------------------------------------------- #
# Tolerance
# --------------------------------------------------------------------------- #


async def test_garbage_on_stdout_and_unknown_methods_are_ignored(
    codex: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_CODEX_GARBAGE", "1")
    await sign_in()
    assert (await codexserver.models())[0]["id"] == "gpt-5.1-codex"
    with pytest.raises(codexserver.CodexError) as refusal:
        await codexserver._request("nonsense/method", {})  # noqa: SLF001
    assert "does not support `nonsense/method`" in str(refusal.value)
    result = await codexserver.run_turn("hello", model="gpt-5.1-codex")
    assert result.text.startswith("done:")


async def test_a_server_that_dies_mid_turn_is_a_readable_error_and_restarts(codex: Path) -> None:
    await sign_in()
    first = pid()
    assert alive(first)
    turn = asyncio.create_task(codexserver.run_turn("please hang", model="gpt-5.1-codex"))
    await asyncio.sleep(0.3)
    os.kill(int(first or 0), signal.SIGKILL)
    with pytest.raises(codexserver.CodexError) as failure:
        await asyncio.wait_for(turn, 10)
    assert "exited" in str(failure.value) or "stopped mid-turn" in str(failure.value)
    assert "Traceback" not in str(failure.value)
    await wait_until(lambda: not alive(first), what="the fake to die")
    # The next call brings a fresh one up.
    read = await codexserver.account_status()
    assert read["account"] is not None
    second = pid()
    assert second and second != first and alive(second)


async def test_a_handshake_that_never_happens_is_reported_not_raised_as_a_traceback(
    codex: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_CODEX_NO_HANDSHAKE", "1")
    with pytest.raises(codexserver.CodexError) as refusal:
        await codexserver.account_status()
    assert "handshake" in str(refusal.value)
    status = await codexserver.status()
    assert status["installed"] is True and status["app_server"] is False
    assert "handshake" in (status["error"] or "")


async def test_a_version_without_account_read_shows_the_reason_on_the_card(
    codex: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise codexserver.CodexError("This Codex version does not support `account/read` — update it.")

    monkeypatch.setattr(codexserver, "account_status", refuse)
    status = await codexserver.status()
    assert status["installed"] is True and status["signed_in"] is False
    assert "does not support `account/read`" in (status["error"] or "")


async def test_restart_replaces_the_process(codex: Path) -> None:
    await sign_in()
    first = pid()
    # A turn in flight is woken with a readable error rather than left hanging.
    stuck = asyncio.create_task(codexserver.run_turn("please hang", model="gpt-5.1-codex"))
    await asyncio.sleep(0.3)
    status = await codexserver.restart()
    with pytest.raises(codexserver.CodexError) as failure:
        await asyncio.wait_for(stuck, 10)
    assert "stopped" in str(failure.value)
    second = pid()
    assert second and second != first
    assert not alive(first) and alive(second)
    assert status["app_server"] is True and status["signed_in"] is True


async def test_shutdown_kills_the_app_server(codex: Path) -> None:
    await codexserver.account_status()
    running = pid()
    assert alive(running)
    await codexserver.shutdown()
    await asyncio.sleep(0.05)
    assert not alive(running)
    assert codexserver.state()["app_server"] is True  # the build still speaks it
    assert codexserver._proc is None  # noqa: SLF001


# --------------------------------------------------------------------------- #
# The API (§34.4)
# --------------------------------------------------------------------------- #


def test_the_chatgpt_endpoints(codex: Path, client: TestClient) -> None:
    status = client.get("/api/chatgpt/status")
    assert status.status_code == 200
    assert status.json()["installed"] is True and status.json()["signed_in"] is False

    started = client.post("/api/chatgpt/signin", json={})
    assert started.status_code == 200
    body = started.json()
    assert body["login_id"] and body["auth_url"]

    cancelled = client.post("/api/chatgpt/signin/cancel", json={"login_id": body["login_id"]})
    assert cancelled.status_code == 200 and cancelled.json() == {"ok": True}

    device = client.post("/api/chatgpt/signin", json={"device": True}).json()
    assert device["user_code"] == "WXYZ-1234" and device["verification_url"]
    for _attempt in range(100):
        if client.get("/api/chatgpt/status").json()["signed_in"]:
            break
        time.sleep(0.05)

    signed = client.get("/api/chatgpt/status").json()
    assert signed["signed_in"] is True and signed["plan"] == "pro"

    models = client.get("/api/chatgpt/models")
    assert models.status_code == 200
    assert [model["id"] for model in models.json()] == ["gpt-5.1-codex", "gpt-5.1-codex-mini"]

    restarted = client.post("/api/chatgpt/restart")
    assert restarted.status_code == 200 and restarted.json()["app_server"] is True

    signed_out = client.post("/api/chatgpt/signout")
    assert signed_out.status_code == 200 and signed_out.json()["signed_in"] is False


def test_a_bare_model_ping_works_without_an_agent(codex: Path, client: TestClient) -> None:
    """§34.3: an unset call context is a normal, working case."""
    client.post("/api/chatgpt/signin", json={})
    for _attempt in range(100):
        if client.get("/api/chatgpt/status").json()["signed_in"]:
            break
        time.sleep(0.05)
    verdict = client.post("/api/models/test", json={"model": "chatgpt:gpt-5.1-codex"}).json()
    assert verdict["ok"] is True
    assert verdict["model"] == "chatgpt:gpt-5.1-codex" and verdict["account"] == "default"
    assert verdict["reply"].startswith("done:")
    assert verdict["usage"] == {"input_tokens": 41, "output_tokens": 7, "cached_tokens": 2}
    assert asked(codex)["turn/start"]["cwd"].endswith("shared")


def test_signout_without_support_is_a_400(codex: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_NO_LOGOUT", "1")
    monkeypatch.setenv("FAKE_CODEX_SIGNED_IN", "1")
    refused = client.post("/api/chatgpt/signout")
    assert refused.status_code == 400
    assert "codex logout" in refused.json()["detail"]


def test_the_models_endpoint_refuses_readably_without_codex(codex: Path, client: TestClient) -> None:
    config.update_settings({"codex_binary": "/nope/codex"})
    refused = client.get("/api/chatgpt/models")
    assert refused.status_code == 400
    assert "npm install -g @openai/codex" in refused.json()["detail"]


def test_install_refuses_without_npm(codex: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codexserver.shutil, "which", lambda name: None)
    refused = client.post("/api/chatgpt/install")
    assert refused.status_code == 400
    assert "npm" in refused.json()["detail"] and "nodejs.org" in refused.json()["detail"]


async def test_install_runs_in_the_background_and_streams_events(
    codex: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert codexserver.install_argv() == ["npm", "install", "-g", "@openai/codex"]
    monkeypatch.setattr(codexserver.shutil, "which", lambda name: "/usr/bin/true")
    bus.bind_loop(asyncio.get_running_loop())
    queue = bus.subscribe()
    try:
        assert await codexserver.install() == {"ok": True, "started": True}
        with pytest.raises(codexserver.CodexError) as refusal:
            await codexserver.install()
        assert refusal.value.status == 409
        await wait_until(lambda: not codexserver.installing(), what="the install to finish")
        await asyncio.sleep(0.05)
        events = [event for event in drain(queue) if event["type"] == "codex_install"]
    finally:
        bus.unsubscribe(queue)
    assert events and events[0]["status"] == "running"
    assert "npm install -g @openai/codex" in events[0]["line"]
    assert events[-1]["status"] in ("done", "error")


# --------------------------------------------------------------------------- #
# Keys already on this machine (§34.5)
# --------------------------------------------------------------------------- #


def test_found_keys_are_masked_and_never_returned_in_full(
    codex: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert client.get("/api/providers/openai/found-keys").json() == []

    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-abcdefghijklmnopqrstuvwxyz")
    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "auth.json").write_text(
        json.dumps(
            {
                "OPENAI_API_KEY": "sk-from-codex-0123456789zzzz",
                # The ChatGPT sign-in lives here too and must never be read.
                "tokens": {"access_token": "secret-access", "refresh_token": "secret-refresh"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(home))

    rows = client.get("/api/providers/openai/found-keys").json()
    assert [row["source"] for row in rows] == ["env", "codex"]
    assert rows[0] == {
        "source": "env",
        "label": "$OPENAI_API_KEY in GrokPot's environment",
        "masked": "sk-…wxyz",
        "env": "OPENAI_API_KEY",
    }
    assert rows[1]["label"] == "~/.codex/auth.json"
    assert rows[1]["masked"] == "sk-…zzzz" and rows[1]["env"] is None
    blob = json.dumps(rows)
    assert "abcdefghijklmnop" not in blob and "0123456789" not in blob
    assert "secret-access" not in blob and "secret-refresh" not in blob

    # Every provider with a documented env var works the same way.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-aaaaaaaaaaaabbbb")
    anthropic = client.get("/api/providers/anthropic/found-keys").json()
    assert [row["masked"] for row in anthropic] == ["sk-…bbbb"]
    assert client.get("/api/providers/ollama/found-keys").json() == []
    assert client.get("/api/providers/nope/found-keys").status_code == 404
    assert set(connect_router.PROVIDER_ENV_VARS) == {
        "openai",
        "anthropic",
        "gemini",
        "groq",
        "xai",
        "mistral",
        "deepseek",
        "openrouter",
    }


def test_use_found_key_stores_it_through_the_connect_path(
    codex: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "gsk_findmeonthismachine9999")
    adopted = client.post("/api/providers/groq/use-found-key", json={"source": "env"})
    assert adopted.status_code == 200
    assert adopted.json()["provider"] == "groq"
    assert config.get_settings().groq_api_key == "gsk_findmeonthismachine9999"
    assert "findmeonthismachine" not in json.dumps(adopted.json())
    # Nothing found for that source is a 404, not a 500.
    missing = client.post("/api/providers/xai/use-found-key", json={"source": "env"})
    assert missing.status_code == 404
    assert "Recheck" in missing.json()["detail"]


# --------------------------------------------------------------------------- #
# The call context (§34.3)
# --------------------------------------------------------------------------- #


def test_the_call_context_is_normal_when_unset(codex: Path) -> None:
    assert agent_context.get_call() == {}
    with agent_context.calling(agent={"id": 3, "name": "Codie", "project_id": 9}, task_id=4, workspace="/ws"):
        assert agent_context.get_call() == {
            "agent_id": 3,
            "agent_name": "Codie",
            "project_id": 9,
            "task_id": 4,
            "workspace": "/ws",
            "effort": "",
        }
    assert agent_context.get_call() == {}


def test_the_runner_sets_the_context_around_the_provider_call(codex: Path) -> None:
    from agentdesk.runtime import tools

    agent = db.with_session(store.create_agent, name="Codie", role="x", system_prompt="y")
    ctx = tools.ToolContext(agent=agent, task_id=11)
    resolved = agent_context.workspace_of(ctx)
    assert resolved == str(ctx.workspace()) and Path(resolved).is_dir()
    assert agent_context.workspace_of(object()) == ""


async def test_the_runner_calls_the_provider_inside_the_context(data_dir, monkeypatch) -> None:
    """Verify the active context at invocation, regardless of helper placement."""
    from unittest.mock import AsyncMock
    from agentdesk.providers.base import LLMReply
    from agentdesk.runtime import agent_runner

    agent = db.with_session(store.create_agent, name="Context", model="mock:mock")
    task = db.with_session(store.create_task, agent["id"], "Context", "test")
    monkeypatch.setattr(agent_runner, "_system_prompt", AsyncMock(return_value="system"))
    seen = []

    async def request(*args):
        call = agent_context.get_call()
        seen.append(call)
        assert call["agent_id"] == agent["id"] and call["task_id"] == task["id"]
        assert Path(call["workspace"]).is_dir()
        assert agent_context.get_tool_executor() is not None
        return LLMReply(text="Context preserved"), "default", None

    monkeypatch.setattr(agent_runner.failover, "chat_with_failover", request)
    assert await agent_runner.execute_task(task["id"], agent["id"]) == "Context preserved"
    assert len(seen) == 1
    assert agent_context.get_call() == {} and agent_context.get_tool_executor() is None


async def test_chatgpt_administrator_can_create_a_project_plan_and_lead(
    codex: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentdesk.runtime import agent_runner, tools

    calls = [
        {"tool": "agentdesk_create_project", "arguments": {"name": "Adapter test", "goal": "Verify tools"}},
        {"tool": "agentdesk_create_plan", "arguments": {"markdown": "A real stored plan"}},
        {"tool": "agentdesk_create_agent", "arguments": {"name": "Test Lead", "kind": "lead", "role": "Coordinate"}},
        {"tool": "agentdesk_finish", "arguments": {"result": "Project, plan and lead created."}},
    ]
    monkeypatch.setenv("FAKE_CODEX_DYNAMIC_CALLS", json.dumps(calls))
    await sign_in()
    core = await db.run_db(store.ensure_core_agents)
    admin = {**core["administrator"], "model": "chatgpt:gpt-5.1-codex"}
    task = await db.run_db(store.create_task, admin["id"], "Verify management tools")
    ctx = tools.ToolContext(agent=admin, task_id=task["id"])
    result = await agent_runner._run_loop(ctx, task)
    assert result == "Project, plan and lead created."
    projects = await db.run_db(store.list_projects)
    assert len(projects) == 1 and projects[0]["name"] == "Adapter test"
    plans = await db.run_db(store.list_plans, projects[0]["id"])
    assert len(plans) == 1 and plans[0]["markdown"] == "A real stored plan"
    agents = await db.run_db(store.list_agents, projects[0]["id"])
    assert len(agents) == 1 and agents[0]["name"] == "Test Lead"
    traces = await db.run_db(store.list_traces, admin["id"])
    assert [t["content"] for t in traces if t["kind"] == "tool_call"] == [
        "create_project", "create_plan", "create_agent", "finish"
    ]
    declared = asked(codex)["thread/start"]["dynamicTools"]
    assert any(t["name"] == "agentdesk_create_project" and t["inputSchema"]["type"] == "object" for t in declared)
    assert not codexserver._tool_sessions
    assert agent_context.get_tool_executor() is None


async def test_dynamic_tool_call_obeys_approval_denial(codex: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agentdesk.runtime import agent_runner, tools

    monkeypatch.setenv("FAKE_CODEX_DYNAMIC_CALLS", json.dumps([
        {"tool": "agentdesk_run_shell", "arguments": {"command": "touch forbidden.txt"}},
    ]))
    config.update_settings({"approval_mode": "risky", "shell_backend": "local"})
    await sign_in()
    agent = {**(await agent_row()), "model": "chatgpt:gpt-5.1-codex"}
    task = await db.run_db(store.create_task, agent["id"], "Test denial")
    ctx = tools.ToolContext(agent=agent, task_id=task["id"])
    running = asyncio.create_task(agent_runner._run_loop(ctx, task))
    try:
        pending = await _pending_approval()
        assert pending["tool"] == "run_shell" and pending["agent_id"] == agent["id"]
        await approvals.decide(pending["id"], "denied")
        await asyncio.wait_for(running, 5)
    finally:
        running.cancel()
    assert not (ctx.workspace() / "forbidden.txt").exists()
    response = asked(codex)["dynamic/result"]["result"]
    assert response["success"] is False and "denied" in response["contentItems"][0]["text"]


async def test_dynamic_tool_cancellation_stops_the_pending_handler(codex: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_DYNAMIC_CALLS", json.dumps([{"tool": "agentdesk_wait"}]))
    await sign_in()
    entered, stopped = asyncio.Event(), asyncio.Event()
    async def handler(params: dict[str, Any]) -> str:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        return "unreachable"
    running = asyncio.create_task(codexserver.run_turn(
        "use the tool", model="gpt-5.1-codex",
        dynamic_tools=[{"type": "function", "name": "agentdesk_wait", "description": "Wait",
                        "inputSchema": {"type": "object", "properties": {}}}], tool_callback=handler,
    ))
    await asyncio.wait_for(entered.wait(), 5)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, 2)
    assert stopped.is_set() and not codexserver._tool_sessions


async def test_dynamic_calls_reject_cross_agent_requests_and_replay_only_once(codex: Path) -> None:
    called = []
    async def handler(params: dict[str, Any]) -> str:
        called.append(params)
        assert agent_context.get_call()["agent_id"] == 17
        return "stored"
    with agent_context.calling(agent_id=17):
        codexserver._tool_sessions["owner"] = codexserver.ToolSession({"agentdesk_create_project"}, handler, turn_id="turn")
    request = {"threadId": "owner", "turnId": "turn", "callId": "once",
               "tool": "agentdesk_create_project", "arguments": {"name": "One project"}}
    for change in ({"threadId": "other"}, {"turnId": "other"}, {"tool": "agentdesk_run_shell"}, {"arguments": []}):
        assert not (await codexserver._answer_tool_call({**request, **change}))["success"]
    first, second = await asyncio.gather(codexserver._answer_tool_call(request), codexserver._answer_tool_call(request))
    assert first["success"] and first == second and len(called) == 1
    assert not (await codexserver._answer_tool_call({**request, "arguments": {"name": "Another"}}))["success"]
    assert len(called) == 1


async def test_chatgpt_never_silently_drops_requested_tools(codex: Path) -> None:
    with pytest.raises(ProviderError, match="tool execution context is missing"):
        await ChatGPTProvider().chat("gpt-5.1-codex", "sys", PING, [
            {"name": "create_project", "description": "Create", "parameters": {"type": "object"}}
        ])


@pytest.mark.parametrize('workspace_only,network', [(False, True), (True, True), (False, False), (True, False)])
@pytest.mark.parametrize('approval_mode', ['off', 'risky', 'all'])
async def test_native_access_follows_settings(codex: Path, workspace_only: bool, network: bool, approval_mode: str) -> None:
    await sign_in()
    config.update_settings({
        'codex_workspace_only': workspace_only,
        'codex_network_access': network,
        'approval_mode': approval_mode,
    })
    config.load_settings(force=True)
    await codexserver.run_turn('ping')
    turn = asked(codex)['turn/start']
    expected = {'type': 'dangerFullAccess'}
    if workspace_only or not network:
        expected = {'type': 'workspaceWrite', 'writableRoots': [turn['cwd']], 'networkAccess': network}
    assert turn['sandboxPolicy'] == expected
    assert turn['approvalPolicy'] == ('never' if approval_mode == 'off' else codexserver.POLICY_ASK)


def test_new_installation_has_no_native_access_restrictions() -> None:
    settings = config.Settings()
    assert settings.codex_workspace_only is False
    assert settings.codex_network_access is True


def test_native_access_settings_api_round_trip(client) -> None:
    response = client.put('/api/settings', json={'codex_workspace_only': True, 'codex_network_access': False})
    assert response.status_code == 200
    saved = config.load_settings(force=True)
    assert saved.codex_workspace_only is True
    assert saved.codex_network_access is False
    response = client.put('/api/settings', json={'codex_workspace_only': False, 'codex_network_access': True})
    assert response.status_code == 200
    saved = config.load_settings(force=True)
    assert saved.codex_workspace_only is False
    assert saved.codex_network_access is True
