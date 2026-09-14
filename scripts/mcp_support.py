#!/usr/bin/env python3
"""Explicit MCP stdio configuration validation and read-only conformance checks."""
from __future__ import annotations
import asyncio
import json
import os
from pathlib import Path
import re
import signal
import tempfile
import time
from jsonschema import Draft202012Validator

VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}

def validate(data):
    if not isinstance(data, dict) or not isinstance(data.get("servers"), list):
        raise ValueError("MCP input requires a servers array")
    seen = set()
    for server in data["servers"]:
        if not isinstance(server, dict):
            raise ValueError("MCP server must be an object")
        name = server.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name) or name in seen:
            raise ValueError("MCP server names must be unique safe identifiers")
        seen.add(name)
        if type(server.get("enabled", True)) is not bool:
            raise ValueError(f"{name}: enabled must be boolean")
        if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?", str(server.get("version", ""))):
            raise ValueError(f"{name}: an exact version is required (no latest/ranges)")
        if server.get("transport", "stdio") != "stdio":
            raise ValueError(f"{name}: export supports stdio; HTTP transports require Backend's authenticated contract")
        command = server.get("command")
        if not isinstance(command, str) or '\0' in command or not Path(command).is_absolute():
            raise ValueError(f"{name}: command must be an absolute executable path")
        if not isinstance(server.get("args", []), list) or any(not isinstance(x, str) or '\0' in x for x in server.get("args", [])):
            raise ValueError(f"{name}: args must be an array of strings")
        env = server.get("env", {})
        if not isinstance(env, dict) or any(not isinstance(k, str) or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", k) or not isinstance(v, str) or '\0' in v for k,v in env.items()):
            raise ValueError(f"{name}: invalid environment mapping")
        for key, value in env.items():
            if key in {"HOME", "PYTHONPATH", "NODE_OPTIONS", "PYTHONSTARTUP", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES"}:
                raise ValueError(f"{name}: environment override {key} is not supported")
            if re.search(r"TOKEN|SECRET|PASSWORD|API_KEY", key) and not re.fullmatch(r"\$\{[A-Z_][A-Z0-9_]*\}", value):
                raise ValueError(f"{name}: use an environment reference, never embed credentials")
        # npx/uvx must also pin the fetched distribution, not only a descriptive version.
        args = server.get("args", [])
        if Path(command).name in {"npx", "uvx"}:
            candidates = [v for v in args if not v.startswith("-")]
            suffix = "@"+server["version"] if Path(command).name == "npx" else "=="+server["version"]
            if not candidates or not candidates[0].endswith(suffix):
                raise ValueError(f"{name}: executable package must be pinned to the declared version")
    return data["servers"]

async def check_server(server, timeout=15, expected=()):
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="agentdesk-mcp-check-") as scratch:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": scratch,
               "AGENTDESK_DATA_DIR": scratch, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"}
        for key, value in server.get("env", {}).items():
            match = re.fullmatch(r"\$\{([A-Z_][A-Z0-9_]*)\}", value)
            if match:
                value = os.environ.get(match[1])
                if value is None:
                    raise ValueError("required MCP environment reference is unset")
            if key == "AGENTDESK_DATA_DIR":
                # Conformance probes always use fresh synthetic state.
                continue
            env[key] = value
        proc = await asyncio.create_subprocess_exec(server["command"], *server.get("args", []),
                    env=env, cwd=scratch, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL, limit=1024*1024, start_new_session=True)
        async def exchange(identifier, method, params):
            proc.stdin.write((json.dumps({"jsonrpc":"2.0","id":identifier,"method":method,"params":params})+"\n").encode())
            await proc.stdin.drain()
            for _ in range(100):
                raw = await proc.stdout.readline()
                if not raw:
                    raise ValueError("MCP server closed stdout before replying")
                reply = json.loads(raw)
                if reply.get("jsonrpc") != "2.0":
                    raise ValueError("MCP response is not JSON-RPC 2.0")
                if reply.get("id") == identifier:
                    if "error" in reply or not isinstance(reply.get("result"), dict):
                        raise ValueError(f"MCP {method} failed")
                    return reply["result"]
                if "id" in reply and "method" in reply:
                    proc.stdin.write((json.dumps({"jsonrpc":"2.0","id":reply["id"],"error":{"code":-32601,"message":"Method not supported by read-only conformance client"}})+"\n").encode())
                    await proc.stdin.drain()
            raise ValueError("MCP emitted too many unrelated messages")
        async def session():
            hello = await exchange(1, "initialize", {"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"agentdesk-check","version":"1.0.0"}})
            if hello.get("protocolVersion") not in VERSIONS or not isinstance(hello.get("capabilities"), dict) or "tools" not in hello["capabilities"]:
                raise ValueError("MCP initialize lacks a supported protocol/tools capability")
            proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            await proc.stdin.drain()
            names = set()
            cursor = None
            cursors = set()
            for page in range(100):
                result = await exchange(page+2, "tools/list", {} if cursor is None else {"cursor":cursor})
                if not isinstance(result.get("tools"), list):
                    raise ValueError("MCP tools/list lacks a tools array")
                for tool in result["tools"]:
                    if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"] or tool["name"] in names:
                        raise ValueError("MCP tool names must be nonempty and unique")
                    schema = tool.get("inputSchema")
                    if not isinstance(schema, dict) or schema.get("type") != "object":
                        raise ValueError("MCP tool inputSchema must describe an object")
                    Draft202012Validator.check_schema(schema)
                    names.add(tool["name"])
                cursor = result.get("nextCursor")
                if cursor is None:
                    break
                if not isinstance(cursor, str) or cursor in cursors:
                    raise ValueError("MCP pagination cursor repeated or invalid")
                cursors.add(cursor)
            else:
                raise ValueError("MCP tools/list exceeded 100 pages")
            if not set(expected) <= names:
                raise ValueError("MCP server lacks required tools: " + ", ".join(sorted(set(expected)-names)))
            return {"name":server["name"],"ok":True,"version":server["version"],"tool_count":len(names),
                    "latency_ms":round((time.monotonic()-started)*1000),"protocol":hello["protocolVersion"]}
        try:
            return await asyncio.wait_for(session(), timeout)
        finally:
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), 2)
                except asyncio.TimeoutError:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await proc.wait()
