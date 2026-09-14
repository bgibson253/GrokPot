"""CLI adapters: real utilities plus sandbox, argument and failure boundaries."""
import json
import shutil
import wave

import pytest

from agentdesk import config
from agentdesk.runtime import cli_tools as cli, tools, toolkit


@pytest.fixture
def ctx(data_dir):
    config.update_settings({"approval_mode": "off", "shell_backend": "local"})
    return tools.ToolContext(agent={"id": 999, "name": "CLI test", "kind": "worker"})


async def call(ctx, name, args):
    return await toolkit.handler_for(name)(ctx, args)


@pytest.mark.skipif(not shutil.which("rg"), reason="ripgrep unavailable")
async def test_search_real(ctx):
    (ctx.workspace() / "notes.txt").write_text("Hello CLI\n--strange $(touch injected)\n")
    assert "notes.txt:1:Hello CLI" in await call(ctx, "search_files", {"pattern": "hello", "ignore_case": True})
    assert "No matches." == await call(ctx, "search_files", {"pattern": "missing"})
    assert "notes.txt:2:" in await call(ctx, "search_files", {"pattern": "--strange $(touch injected)", "literal": True})
    assert not (ctx.workspace() / "injected").exists()


@pytest.mark.skipif(not shutil.which("jq"), reason="jq unavailable")
async def test_json_real(ctx):
    assert json.loads(await call(ctx, "query_json", {"filter": ".a + 2", "data": {"a": 3}})) == 5
    (ctx.workspace() / "- input.json").write_text('{"a": [1, 2]}')
    assert json.loads(await call(ctx, "query_json", {"filter": ".a | length", "path": "- input.json"})) == 2
    assert await call(ctx, "query_json", {"filter": ".", "data": None}) == "null\n"
    assert "[error]" in await call(ctx, "query_json", {"filter": "[", "data": {}})


@pytest.mark.skipif(not shutil.which("ffprobe"), reason="ffprobe unavailable")
async def test_media_real(ctx):
    with wave.open(str(ctx.workspace() / "tone.wav"), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(b"\0\0" * 800)
    result = json.loads(await call(ctx, "media_info", {"path": "tone.wav"}))
    assert result["streams"][0]["sample_rate"] == "8000"


async def test_paths_and_input_rejected(ctx):
    outside = ctx.workspace().parent / "outside.json"
    outside.write_text("{}")
    (ctx.workspace() / "escape.json").symlink_to(outside)
    for path in ("../outside.json", str(outside), "escape.json", "https://example.com/a"):
        for name, args in (("search_files", {"pattern": "x"}), ("query_json", {"filter": "."}), ("media_info", {})):
            assert "[error]" in await call(ctx, name, {**args, "path": path})
    for args in ({"filter": "."}, {"filter": ".", "data": {}, "path": "x"}):
        assert "exactly one" in await call(ctx, "query_json", args)


async def test_runner_contract(ctx, monkeypatch):
    captured = []
    async def fake(argv, **kwargs):
        captured.append((argv, kwargs))
        return tools.CommandResult(exit_code=0, stdout="ok")
    monkeypatch.setattr(cli, "run_command", fake)
    await call(ctx, "query_json", {"filter": ".", "data": [1]})
    argv, kwargs = captured[0]
    assert isinstance(argv, list)
    assert kwargs["workspace_for_docker"] == ctx.workspace()
    assert kwargs["cwd"] == ctx.workspace()
    assert kwargs["stdin"] == "[1]"
    assert kwargs["timeout"] == 30
    (ctx.workspace() / "media").write_bytes(b"test")
    await call(ctx, "media_info", {"path": "media"})
    assert captured[-1][0][-1] == "./media"
    assert captured[-1][0][3:5] == ["-protocol_whitelist", "file"]


async def test_missing_and_status(ctx, monkeypatch):
    async def missing(*args, **kwargs):
        raise FileNotFoundError()
    monkeypatch.setattr(cli, "run_command", missing)
    result = json.loads(await call(ctx, "cli_status", {}))
    assert len(result["tools"]) == 3
    assert all(not row["available"] for row in result["tools"])
    assert "unavailable" in await call(ctx, "query_json", {"filter": ".", "data": {}})


def test_errors_and_limits():
    assert "killed" in cli._output(tools.CommandResult(timed_out=True), "jq")
    assert "sandbox unavailable" in cli._output(tools.CommandResult(error="sandbox unavailable"), "jq")
    assert "[error]" in cli._output(tools.CommandResult(exit_code=2, stderr="bad regex"), "rg", no_matches=True)
    assert "truncated" in cli._output(tools.CommandResult(exit_code=0, stdout="x" * 20000), "jq")


def test_registration_and_policy(ctx):
    names = {entry["name"] for entry in tools.tools_for(ctx.agent)}
    for name in ("cli_status", "search_files", "query_json", "media_info"):
        assert name in names
        assert not dict(toolkit.entries())[name].safe
    ctx.agent["disabled_tools"] = ["query_json"]
    assert "query_json" not in {entry["name"] for entry in tools.tools_for(ctx.agent)}


def test_cli_approval_policy(ctx):
    from agentdesk.runtime import approvals
    config.update_settings({"approval_mode": "risky"})
    for name in ("cli_status", "search_files", "query_json", "media_info"):
        assert approvals.reason_for(name, {}) is not None


def test_cli_catalogue(client):
    catalogue = {entry['name']: entry for entry in client.get('/api/tools').json()['builtin']}
    for name in ('cli_status', 'search_files', 'query_json', 'media_info'):
        assert catalogue[name]['doc'].startswith('# ')
        assert catalogue[name]['group'] == 'shell'
