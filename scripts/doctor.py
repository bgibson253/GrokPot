#!/usr/bin/env python3
"""Offline environment/config diagnostics; provider calls require --probe.

Does not import the backend, discover models, read implicit settings/auth stores,
or print credentials. Exit 0=checked scope OK, 1=environment, 2=config/auth,
3=incomplete, 4=quota/rate/capacity, 5=transport/service failure.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib import error, parse, request

TIERS = ("frontier", "standard", "fast", "local")
KEY_FIELDS = {p: p + "_api_key" for p in (
    "anthropic", "openai", "openrouter", "gemini", "groq", "xai", "mistral", "deepseek"
)}
KEY_FIELDS["vercel"] = "vercel_ai_gateway_api_key"
BUILTINS = set(KEY_FIELDS) | {"claude", "chatgpt", "local", "ollama", "lmstudio", "mock"}
SPEC = re.compile(r"^([a-z0-9_-]+)(?:@([a-z0-9-]{1,32}))?:([^\s]+)$")


def combine(codes):
    # Configuration faults take precedence over partial/remote checks.
    return next((n for n in (1, 2, 4, 5, 3) if n in codes), 0)


def say(status, subject, message):
    # Escape control characters from user-controlled identifiers, never secrets.
    subject = json.dumps(str(subject), ensure_ascii=True)[1:-1]
    print(f"[{status}] {subject}: {message}")


def environment(root):
    codes = []
    if sys.version_info < (3, 10):
        say("FAIL", "Python", "Python 3.10+ is required; select it with AGENTDESK_PYTHON.")
        codes.append(1)
    else:
        say("OK", "Python", sys.version.split()[0])
    for command, floor in (("node", (22, 12, 0)), ("npm", None)):
        try:
            proc = subprocess.run([command, "--version"], capture_output=True, text=True, timeout=10)
            version = proc.stdout.strip()
            valid = proc.returncode == 0 and re.fullmatch(r"v?\d+(?:\.\d+){1,2}(?:[-+][\w.-]+)?", version)
            parts = tuple(map(int, re.findall(r"\d+", version.split("-")[0].split("+")[0])))
            if not valid or (floor and (parts + (0,) * (3 - len(parts))) < floor):
                raise ValueError
            say("OK", command, version)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            say("FAIL", command, "Select Node 22.12+ with npm, then rerun setup. No system software is installed automatically.")
            codes.append(1)
    try:
        proc = subprocess.run([str(root / "backend/.venv/bin/python"), "-c",
                               "import sys; sys.exit(sys.version_info < (3, 10) or sys.prefix == sys.base_prefix)"],
                              capture_output=True, text=True, timeout=10)
        if proc.returncode != 0:
            raise ValueError
        say("OK", "backend environment", "Working Python 3.10+ virtual environment.")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        say("FAIL", "backend environment", "Missing or invalid backend/.venv; preserve any existing environment and rerun bash setup-mac.sh.")
        codes.append(1)
    return codes


def read_config(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        raise ValueError("Cannot read configuration JSON; provide an explicit readable settings-format file.") from None
    if not isinstance(data, dict):
        raise ValueError("Configuration must be a JSON object.")
    for key, kind in (("tier_models", dict), ("provider_accounts", dict), ("custom_providers", list)):
        if key in data and not isinstance(data[key], kind):
            raise ValueError(f"{key} must be a JSON {kind.__name__}.")
    return data


def inspect_config(data):
    codes, specs = [], []
    custom = {}
    for item in data.get("custom_providers", []):
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
            raise ValueError("Each custom provider needs an id and a base_url.")
        if item["id"] in custom or item["id"] in BUILTINS:
            raise ValueError("Custom provider ids must be unique and must not shadow a built-in provider.")
        custom[item["id"]] = item
    accounts = data.get("provider_accounts", {})
    for provider, entries in accounts.items():
        if not isinstance(entries, list):
            raise ValueError("Each provider_accounts value must be a list.")
        seen = set()
        for item in entries:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                    or not re.fullmatch(r"[a-z0-9-]{1,32}", item["id"])
                    or item["id"] == "default" or item["id"] in seen
                    or not isinstance(item.get("enabled", True), bool)):
                raise ValueError("Extra accounts need unique non-default ids and a boolean enabled value.")
            seen.add(item["id"])
    mappings = data.get("tier_models", {})
    for tier in mappings:
        if tier not in TIERS:
            say("FAIL", "tier mapping", "Unknown tier; use frontier, standard, fast or local.")
            codes.append(2)
    # Do not copy the backend's dynamic Auto selection algorithm into this CLI.
    targets = [("default", data.get("default_model"))] + [(t, mappings.get(t)) for t in TIERS]
    for tier, spec in targets:
        if spec is None or spec == "" or spec == "auto":
            say("NOT CHECKED", tier, "No explicit model; GrokPot resolves Auto at runtime. Select a model in Settings > Models to check this mapping offline.")
            codes.append(3)
            continue
        if spec == "default" and tier != "default":
            spec = data.get("default_model")
        match = SPEC.fullmatch(spec) if isinstance(spec, str) else None
        if not match:
            say("FAIL", tier, "Malformed model; use provider:model or provider@account:model in Settings > Models.")
            codes.append(2)
            continue
        provider, account, model = match.groups()
        account = account or "default"
        label = f"{tier} / {provider}@{account} / {model}"
        if provider not in BUILTINS and provider not in custom:
            say("FAIL", tier, "Unknown provider; choose a configured provider in Settings > Models.")
            codes.append(2)
            continue
        entry = None
        if account != "default":
            entry = next((a for a in accounts.get(provider, []) if a["id"] == account), None)
            if entry is None or not entry.get("enabled", True):
                say("FAIL", label, "Account is missing or disabled; enable it or change this mapping in Settings > Models.")
                codes.append(2)
                continue
        if provider in KEY_FIELDS:
            credential = entry.get("api_key") if entry is not None else data.get(KEY_FIELDS[provider])
            if not isinstance(credential, str) or not credential.strip():
                say("FAIL", label, "Missing credential; add an API key to this account in Settings > Models.")
                codes.append(2)
                continue
            if credential == "***":
                say("NOT CHECKED", label, "Credential is redacted; its presence and validity cannot be verified from this file.")
                codes.append(3)
                continue
        if provider in custom:
            url = (entry or {}).get("base_url") or custom[provider].get("base_url")
            try:
                parsed = parse.urlsplit(url) if isinstance(url, str) else None
                valid = parsed and parsed.scheme in ("http", "https") and parsed.hostname
            except ValueError:
                valid = False
            if not valid:
                say("FAIL", label, "Custom provider needs a valid http(s) base_url.")
                codes.append(2)
                continue
        if provider in {"chatgpt", "claude"}:
            say("NOT CHECKED", label, "Subscription sign-in is stored separately. Recheck the subscription in Settings > Models; an API key does not establish subscription access.")
            codes.append(3)
        elif provider in {"local", "ollama", "lmstudio"}:
            say("NOT CHECKED", label, "Local server/model availability has not been probed; check the provider in Settings > Models.")
            codes.append(3)
        else:
            say("OK", label, "Offline configuration is valid; authentication, model access and remaining credit are unverified." if provider != "mock" else "Mock provider; no external model calls.")
        specs.append(f"{provider}@{account}:{model}")
    return codes, list(dict.fromkeys(specs))


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def probe(api_url, spec, timeout):
    # Only the explicitly named loopback backend receives the optional API token.
    # Never follow a redirect carrying credentials to a different host.
    headers = {"Content-Type": "application/json"}
    token = os.environ.get("AGENTDESK_DOCTOR_API_TOKEN")
    if token:
        headers["Authorization"] = "Bearer " + token
    req = request.Request(api_url.rstrip("/") + "/api/models/test",
                          data=json.dumps({"model": spec}).encode(), headers=headers, method="POST")
    try:
        with request.build_opener(request.ProxyHandler({}), NoRedirect).open(req, timeout=timeout) as response:
            data = json.loads(response.read(1024 * 1024))
    except error.HTTPError as exc:
        return (2, "Backend rejected authentication; check AGENTDESK_DOCTOR_API_TOKEN.") if exc.code in (401, 403) else (5, "Backend request failed; check that GrokPot is running at the supplied URL.")
    except (OSError, ValueError):
        return 5, "No valid response from GrokPot; check the supplied URL and retry."
    if not isinstance(data, dict) or type(data.get("ok")) is not bool:
        return 5, "Backend returned an unexpected response; update the CLI and backend together."
    if data["ok"]:
        return 0, "Provider accepted the explicit test call."
    # New backend error_kind wins; support the existing text-only endpoint too.
    info = data.get("error_info")
    kind = data.get("error_kind") or (info.get("kind") if isinstance(info, dict) else None)
    if not isinstance(kind, str):
        kind = None
    message = str(data.get("error", "")).lower()
    if kind in {"quota", "rate_limit", "overloaded"} or re.search(r"credit|quota|usage.limit|rate.limit|capacity|overload|\b(?:402|429|529)\b", message):
        return 4, "Provider credit, quota or capacity is exhausted; check billing/usage, wait for reset, or choose another configured account."
    if kind == "auth" or re.search(r"unauth|invalid.api.key|authentication|\b(?:401|403)\b", message):
        return 2, "Provider rejected the credential or sign-in; reconnect this account in Settings > Models."
    return 5, "Provider test failed; check the model, account and endpoint in Settings > Models."


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="Explicit settings-format JSON; no implicit live settings are read")
    parser.add_argument("--environment-only", action="store_true", help="Check the toolchain only (setup/update default)")
    parser.add_argument("--probe", action="store_true", help="Opt in to real model test calls; may consume quota or bill tokens")
    preflight = parser.add_mutually_exclusive_group()
    preflight.add_argument("--preflight", type=Path, help="Explicit saved Backend preflight JSON; reads no live settings")
    preflight.add_argument("--backend-preflight", action="store_true", help="Opt in to cached backend preflight; never calls model providers")
    parser.add_argument("--api-url", help="Explicit loopback backend URL; required with --probe or --backend-preflight")
    parser.add_argument("--timeout", type=float, default=20, help="Per-probe timeout in seconds (1..120)")
    parser.add_argument("--catalog", type=Path, help="Explicit saved catalog JSON for model/price/context validation")
    parser.add_argument("--mcp-config", type=Path, help="Explicit pinned MCP server config; --mcp-probe starts commands")
    parser.add_argument("--mcp-probe", action="store_true", help="Opt in to MCP initialize/tools-list checks; never calls tools")
    args = parser.parse_args(argv)
    if args.environment_only and (args.config or args.probe or args.api_url or args.catalog or args.mcp_config or args.mcp_probe or args.preflight or args.backend_preflight):
        parser.error("--environment-only cannot be combined with config or probe options")
    if (args.preflight or args.backend_preflight) and (args.config or args.probe or args.catalog or args.mcp_config or args.mcp_probe):
        parser.error("preflight is a separate scope; do not combine it with config, catalog or probe options")
    if args.probe or args.backend_preflight:
        try:
            parsed = parse.urlsplit(args.api_url or "")
            valid = parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"} and not parsed.username and not parsed.password and parsed.path in ("", "/") and not parsed.query and not parsed.fragment and parsed.port is not None
        except ValueError:
            valid = False
        if (args.probe and not args.config) or not valid or not 1 <= args.timeout <= 120:
            parser.error("backend checks require an explicit http://loopback:port --api-url and timeout 1..120; --probe also requires --config")
    elif args.api_url:
        parser.error("--api-url requires --probe or --backend-preflight; no endpoint is contacted by default")
    if args.mcp_probe and not args.mcp_config:
        parser.error("--mcp-probe requires --mcp-config")
    if not 1 <= args.timeout <= 120:
        parser.error("timeout must be 1..120")
    codes = environment(Path(__file__).resolve().parent.parent)
    if args.environment_only:
        say("INFO", "scope", "Environment only; provider configuration, credentials and quota were not checked.")
        return combine(codes)
    if args.preflight or args.backend_preflight:
        import preflight_check
        if args.backend_preflight:
            data, failure = preflight_check.fetch(args.api_url, args.timeout)
            findings = [failure] if failure else preflight_check.inspect(data)
        else:
            try:
                with args.preflight.open("rb") as handle:
                    body = handle.read(preflight_check.MAX_RESPONSE + 1)
                if len(body) > preflight_check.MAX_RESPONSE:
                    raise ValueError("response size")
                findings = preflight_check.inspect(json.loads(body))
            except (OSError, ValueError):
                findings = [(2, "preflight", "Malformed or unreadable snapshot; supply saved Backend preflight JSON.")]
        for code, subject, message in findings:
            say("OK" if code == 0 else "NOT CHECKED" if code == 3 else "FAIL", subject, message)
            codes.append(code)
        say("INFO", "scope", "Cached preflight only; no provider calls, credential validation or credit checks.")
        return combine(codes)
    if not args.config:
        say("NOT CHECKED", "configuration", "Pass --config /path/to/settings-copy.json to check tiers and accounts. No live data or provider was accessed.")
        return combine(codes + [3])
    try:
        config = read_config(args.config)
        findings, specs = inspect_config(config)
    except ValueError as exc:
        say("FAIL", "configuration", str(exc))
        return combine(codes + [2])
    codes.extend(findings)
    if args.catalog:
        from catalog_check import inspect_catalog
        try:
            for code, subject, message in inspect_catalog(config, json.loads(args.catalog.read_text())):
                say("OK" if code == 0 else "WARN" if code == 3 else "FAIL", subject, message)
                codes.append(code)
        except (OSError, ValueError):
            say("FAIL", "catalog", "Malformed or unreadable catalog snapshot; supply models with provider, account, model, price and context_length.")
            codes.append(2)
    if args.mcp_config:
        import asyncio
        from mcp_support import validate, check_server
        try:
            servers = validate(json.loads(args.mcp_config.read_text()))
            for server in servers:
                if not server.get("enabled", True):
                    continue
                if not args.mcp_probe:
                    say("NOT CHECKED", server["name"], "Pinned MCP configuration valid; pass --mcp-probe to initialize/list tools.")
                    codes.append(3)
                    continue
                try:
                    result = asyncio.run(check_server(server, args.timeout))
                    say("OK", server["name"], f"{result['tool_count']} MCP tools; {result['latency_ms']} ms")
                except Exception:
                    say("FAIL", server["name"], "MCP initialize/tools-list failed or timed out; check its executable, environment and version.")
                    codes.append(5)
        except (OSError, ValueError):
            say("FAIL", "MCP", "Malformed or unreadable pinned server configuration.")
            codes.append(2)
    if args.probe and not any(n in codes for n in (1, 2)):
        say("INFO", "probe", "Explicit model calls enabled; these may consume quota or bill tokens. Backend account settings are authoritative for the probe.")
        for spec in specs:
            code, message = probe(args.api_url, spec, args.timeout)
            say("OK" if code == 0 else "FAIL", spec, message)
            codes.append(code)
    else:
        say("INFO", "probe", "No model calls made. Offline success does not verify credit, sign-in or model availability.")
    return combine(codes)


if __name__ == "__main__":
    sys.exit(main())
