"""Claude subscription sign-in through the Claude Code CLI (the ``claude`` provider).

Anthropic's Pro/Max subscriptions are not usable with an API key: the one sanctioned
way for another program to run on them is the **Claude Code CLI** (``claude``) and
its Agent SDK, which own the OAuth sign-in. So, exactly like ``chatgpt`` rides on
OpenAI's Codex, this module rides on Claude Code:

* ``claude`` is found on PATH (or ``settings.claude_binary``), its version read, and
  whether somebody is signed in is inferred from ``claude auth status`` when that
  build has it, else from ``~/.claude.json``'s ``oauthAccount`` — never from a
  credential (those stay in the macOS Keychain);
* a pasted long-lived token (``claude setup-token`` → ``settings.claude_oauth_token``)
  is the alternative for headless machines: it is passed to the CLI as
  ``CLAUDE_CODE_OAUTH_TOKEN`` and nothing else;
* one agent turn is one :func:`run_turn`: the Python ``claude-agent-sdk`` drives the
  CLI, GrokPot's tools are offered as an in-process MCP server, and every
  built-in tool (Bash, Edit, …) asks :func:`approvals` through ``can_use_tool``.

Nothing here raises into an agent loop except :class:`ClaudeError`, which carries the
HTTP status the router should answer with.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import config
from ..events import bus

log = logging.getLogger("agentdesk.claudecode")

INSTALL_COMMAND = "npm install -g @anthropic-ai/claude-code"
SDK_INSTALL_COMMAND = "backend/.venv/bin/pip install claude-agent-sdk"
SIGNIN_COMMAND = "claude"  # then `/login` inside it — the CLI's own browser sign-in
TOKEN_COMMAND = "claude setup-token"
DOCS_URL = "https://docs.claude.com/en/docs/claude-code/overview"

#: Where the CLI may live when it is not on the backend's PATH (Homebrew, npm
#: prefixes, the native installer).
CANDIDATE_PATHS: tuple[str, ...] = (
    "/opt/homebrew/bin/claude",
    "/usr/local/bin/claude",
    "~/.claude/local/claude",
    "~/.local/bin/claude",
    "~/.npm-global/bin/claude",
    "~/.volta/bin/claude",
)

#: The subscription's models, as Claude Code's own aliases (they always point at the
#: newest model of that family) plus the ids the CLI accepts spelled out.
MODELS: tuple[dict[str, Any], ...] = (
    {"id": "opus", "label": "Claude Opus (latest)", "tier": "frontier"},
    {"id": "sonnet", "label": "Claude Sonnet (latest)", "tier": "standard"},
    {"id": "haiku", "label": "Claude Haiku (latest)", "tier": "fast"},
    {"id": "fable", "label": "Claude Fable (latest) — longest tasks, deep investigation"},
    {"id": "claude-fable-5-1", "label": "Claude Fable 5.1"},
    {"id": "best", "label": "Best available (Fable when offered, else Opus)"},
    {"id": "opusplan", "label": "Opus to plan, Sonnet to execute"},
    {"id": "opus[1m]", "label": "Claude Opus · 1M context"},
    {"id": "sonnet[1m]", "label": "Claude Sonnet · 1M context"},
)
DEFAULT_MODEL = "sonnet"

#: Built-in Claude Code tools that only read — never worth an approval row.
READ_ONLY_TOOLS = frozenset({"Read", "Glob", "Grep", "LS", "TodoWrite", "TodoRead", "Task", "WebSearch", "WebFetch", "NotebookRead"})
#: Built-in tools that change files (the approval reads "wants to change `path`").
WRITE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
#: Built-in tools that run things (the approval reads "wants to run `command`").
RUN_TOOLS = frozenset({"Bash", "BashOutput", "KillBash"})

#: Approval answers a bridge returns.
ACCEPT = "accept"
DECLINE = "decline"

#: Version cache, so the card does not spawn the CLI on every poll.
VERSION_TTL = 300.0

ApprovalCallback = Callable[[dict[str, Any]], Awaitable[str]]
ToolCallback = Callable[[dict[str, Any]], Awaitable[str]]


class ClaudeError(RuntimeError):
    """A refusal with the HTTP status it should become (400 config, 409 busy, 502 CLI)."""

    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class TurnResult:
    text: str = ""
    session_id: str = ""
    items: list[str] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    is_error: bool = False


# --------------------------------------------------------------------------- #
# The binary
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Binary:
    argv: tuple[str, ...]
    display: str


def binary() -> Binary | None:
    """The ``claude`` CLI: ``settings.claude_binary`` (a path or a command line) or PATH."""
    configured = str(config.get_settings().claude_binary or "").strip()
    if configured:
        expanded = os.path.expanduser(configured)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return Binary((expanded,), expanded)
        parts = configured.split()
        found = shutil.which(os.path.expanduser(parts[0])) if parts else None
        if found:
            return Binary((found, *parts[1:]), configured)
        return None
    found = shutil.which("claude")
    if found:
        return Binary((found,), found)
    for candidate in CANDIDATE_PATHS:
        path = os.path.expanduser(candidate)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return Binary((path,), path)
    bundled = _bundled_cli()
    if bundled:
        return Binary((bundled,), f"{bundled} (bundled with claude-agent-sdk)")
    return None


def _bundled_cli() -> str | None:
    """The CLI the ``claude-agent-sdk`` wheel ships (``_bundled/claude``), if importable."""
    try:
        import claude_agent_sdk
    except Exception:  # noqa: BLE001
        return None
    base = Path(getattr(claude_agent_sdk, "__file__", "") or "").parent
    for name in ("claude", "claude.exe"):
        path = base / "_bundled" / name
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def installed() -> bool:
    return binary() is not None


_version: tuple[float, str | None] = (0.0, None)


def version() -> str | None:
    """``claude --version`` (cached for :data:`VERSION_TTL`), or ``None``."""
    global _version
    stamp, cached = _version
    if cached is not None and time.monotonic() - stamp < VERSION_TTL:
        return cached
    found = binary()
    if found is None:
        _version = (time.monotonic(), None)
        return None
    try:
        out = subprocess.run(
            [*found.argv, "--version"], capture_output=True, text=True, timeout=15, check=False
        )
        text = (out.stdout or out.stderr or "").strip().splitlines()
        value = text[0].strip() if text else None
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("claude --version failed: %s", exc)
        value = None
    _version = (time.monotonic(), value)
    return value


def forget_version() -> None:
    global _version
    _version = (0.0, None)


def sdk_installed() -> bool:
    try:
        import claude_agent_sdk  # noqa: F401
    except Exception:  # noqa: BLE001 - any import failure means "not usable"
        return False
    return True


# --------------------------------------------------------------------------- #
# Sign-in state
# --------------------------------------------------------------------------- #


def claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def _config_json() -> Path:
    """``~/.claude.json`` — the CLI's per-user config, where ``oauthAccount`` lives."""
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(override) / ".claude.json" if override else Path.home() / ".claude.json"


def token() -> str:
    """The pasted long-lived token (``claude setup-token``), or ``""``. Never logged."""
    return str(config.get_settings().claude_oauth_token or "").strip()


_account_cache: tuple[float, dict[str, Any] | None] = (0.0, None)
ACCOUNT_TTL = 60.0


def _read_account_file() -> dict[str, Any] | None:
    """``oauthAccount`` from ``~/.claude.json`` (email, org, subscription), if any."""
    try:
        raw = json.loads(_config_json().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    account = raw.get("oauthAccount") if isinstance(raw, dict) else None
    return dict(account) if isinstance(account, dict) and account else None


def _auth_status_cli(found: Binary) -> dict[str, Any] | None:
    """``claude auth status`` (JSON by default; exit 1 = signed out); ``None`` on old builds."""
    try:
        out = subprocess.run(
            [*found.argv, "auth", "status"],
            capture_output=True, text=True, timeout=15, check=False,
            env={**os.environ, "ANTHROPIC_API_KEY": ""},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = (out.stdout or "").strip()
    if not text:
        # An old build prints usage to stderr and exits non-zero; a new one answers.
        return {"loggedIn": False} if out.returncode == 1 and not (out.stderr or "").strip() else None
    try:
        data = json.loads(text)
    except ValueError:
        # Some builds print prose: "Logged in as x@y (Max)" / "Not logged in".
        lowered = text.lower()
        if "not logged in" in lowered or "not authenticated" in lowered:
            return {"loggedIn": False}
        if "logged in" in lowered:
            email = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", text)
            return {"loggedIn": True, "email": email.group(0) if email else None}
        return None
    return data if isinstance(data, dict) else None


def account(refresh: bool = False) -> dict[str, Any] | None:
    """``{email, organization, plan, method}`` for the sign-in in effect, or ``None``.

    ``method`` is ``token`` (a pasted setup-token), ``machine`` (the CLI's own
    sign-in on this computer) — the token wins because it is what the turn will use.
    Cached for :data:`ACCOUNT_TTL`; ``refresh`` re-reads.
    """
    global _account_cache
    stamp, cached = _account_cache
    if not refresh and time.monotonic() - stamp < ACCOUNT_TTL:
        return dict(cached) if cached else None
    found = binary()
    result: dict[str, Any] | None = None
    if token():
        result = {"method": "token", "email": None, "organization": None, "plan": None}
        file_account = _read_account_file() or {}
        result["email"] = file_account.get("emailAddress")
        result["organization"] = file_account.get("organizationName")
    elif found is not None:
        status = _auth_status_cli(found)
        logged_in = None
        if status is not None:
            for key in ("loggedIn", "logged_in", "isLoggedIn", "authenticated"):
                if key in status:
                    logged_in = bool(status[key])
                    break
        file_account = _read_account_file()
        if logged_in is None:
            logged_in = file_account is not None
        if logged_in:
            src = {**(file_account or {}), **(status or {})}
            result = {
                "method": "machine",
                "email": src.get("email") or src.get("emailAddress"),
                "organization": src.get("organization") or src.get("organizationName"),
                "plan": src.get("subscriptionType") or src.get("plan") or src.get("planType"),
                "auth_method": src.get("authMethod"),
            }
    _account_cache = (time.monotonic(), result)
    return dict(result) if result else None


def signed_in() -> bool:
    """Cheap, cached: what ``configured()`` reads."""
    return account() is not None


def forget_account() -> None:
    global _account_cache
    _account_cache = (0.0, None)


# --------------------------------------------------------------------------- #
# Status (the card) + models
# --------------------------------------------------------------------------- #

_last_published: dict[str, Any] | None = None
_error: str | None = None


def snapshot() -> dict[str, Any]:
    found = binary()
    settings = config.get_settings()
    error = _error
    if error is None and found is None and str(settings.claude_binary or "").strip():
        error = f"claude_binary points at '{settings.claude_binary}', which is not an executable."
    acct = account()
    return {
        "installed": found is not None,
        "binary": found.display if found else None,
        "version": _version[1],
        "sdk_installed": sdk_installed(),
        "signed_in": acct is not None,
        "method": (acct or {}).get("method"),
        "email": (acct or {}).get("email"),
        "organization": (acct or {}).get("organization"),
        "plan": (acct or {}).get("plan"),
        "has_token": bool(token()),
        "default_model": DEFAULT_MODEL,
        "models": len(MODELS),
        "error": error,
        "install_command": INSTALL_COMMAND,
        "sdk_install_command": SDK_INSTALL_COMMAND,
        "signin_command": SIGNIN_COMMAND,
        "token_command": TOKEN_COMMAND,
        "docs_url": DOCS_URL,
        "installing": installing(),
        "signing_in": dict(_login) if _login else None,
    }


def publish(force: bool = False) -> None:
    global _last_published
    payload = snapshot()
    if not force and payload == _last_published:
        return
    _last_published = payload
    bus.publish("claude_status", **payload)


async def status(refresh: bool = False) -> dict[str, Any]:
    """The card's state. Never raises."""
    if refresh:
        forget_version()
        forget_account()
    await asyncio.to_thread(version)
    await asyncio.to_thread(account, refresh)
    publish()
    return snapshot()


def state() -> dict[str, Any]:
    return snapshot()


def models() -> list[dict[str, Any]]:
    """``ModelInfo`` rows for the subscription (what ``catalog._fetch("claude")`` returns)."""
    from ..providers import catalog

    if not installed():
        raise ClaudeError(f"Claude Code is not installed on this machine — run `{INSTALL_COMMAND}`.", 400)
    if not signed_in():
        raise ClaudeError("Not signed in to Claude — run `claude` in a terminal and `/login`, or paste a setup-token.", 400)
    out = []
    for entry in MODELS:
        tags = ["claude-code", "subscription"]
        if entry["id"] == DEFAULT_MODEL:
            tags.append("default")
        if entry.get("tier"):
            tags.append(str(entry["tier"]))
        out.append(
            catalog.model_info(
                "claude", str(entry["id"]), label=str(entry["label"]),
                input_price_per_m=0.0, output_price_per_m=0.0, tags=tags,
            )
        )
    return out


async def diagnose() -> dict[str, Any]:
    """Everything the card needs to say *why* it is not working, raw.

    Runs ``claude --version`` and ``claude auth status`` (stdout, stderr, exit code)
    and then one tool-less turn asking for the word OK — the error text of whichever
    step fails is the answer, unedited.
    """
    found = binary()
    out: dict[str, Any] = {
        "binary": found.display if found else None,
        "sdk_installed": sdk_installed(),
        "has_token": bool(token()),
        "config_json": str(_config_json()),
        "config_json_exists": _config_json().exists(),
        "oauth_account": bool(_read_account_file()),
    }
    if found is None:
        out["error"] = f"No `claude` binary found. Run `{INSTALL_COMMAND}` or `{SDK_INSTALL_COMMAND}`."
        return out

    def run(*args: str) -> dict[str, Any]:
        try:
            proc = subprocess.run(
                [*found.argv, *args], capture_output=True, text=True, timeout=30, check=False,
                env={**os.environ, "ANTHROPIC_API_KEY": "", **({"CLAUDE_CODE_OAUTH_TOKEN": token()} if token() else {})},
            )
            return {"exit": proc.returncode, "stdout": (proc.stdout or "")[-2000:], "stderr": (proc.stderr or "")[-2000:]}
        except (OSError, subprocess.SubprocessError) as exc:
            return {"exit": None, "error": str(exc)}

    out["version"] = await asyncio.to_thread(run, "--version")
    out["auth_status"] = await asyncio.to_thread(run, "auth", "status")
    forget_account()
    out["signed_in"] = signed_in()
    out["account"] = account()
    try:
        result = await run_turn("Reply with the single word OK.", model=DEFAULT_MODEL, cwd="", timeout=120)
        out["turn"] = {"ok": True, "text": result.text[:200], "usage": result.usage}
    except ClaudeError as exc:
        out["turn"] = {"ok": False, "status": exc.status, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - this is the diagnostic; show it
        out["turn"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return out


# --------------------------------------------------------------------------- #
# Sign-in (the "Sign in with Claude" button)
# --------------------------------------------------------------------------- #

_login_proc: asyncio.subprocess.Process | None = None
_login_task: asyncio.Task[Any] | None = None
_login: dict[str, Any] | None = None
URL_WAIT = 20.0
URL_RE = re.compile(r"https?://[^\s'\"<>]+")


def signing_in() -> bool:
    return _login_task is not None and not _login_task.done()


async def login_start() -> dict[str, Any]:
    """Start Claude Code's own sign-in and hand back what to open.

    First try: ``claude auth login`` headless — it prints the authorization URL and
    waits for the browser to come back to its local callback, exactly like Codex.
    ``{mode: "browser", auth_url}`` then. If the CLI prints no URL (an older build
    that needs a terminal), a Terminal window is opened on this Mac running the
    command instead: ``{mode: "terminal"}``. Completion arrives as ``claude_status``
    once the poller sees the sign-in.
    """
    global _login_proc, _login_task, _login
    found = binary()
    if found is None:
        raise ClaudeError(f"Claude Code is not installed — run `{INSTALL_COMMAND}`.", 400)
    if signing_in():
        return dict(_login or {"mode": "browser", "pending": True})
    env = {**os.environ, "ANTHROPIC_API_KEY": "", "BROWSER": "echo", "CI": "1", "NO_COLOR": "1", "TERM": "dumb"}
    try:
        proc = await asyncio.create_subprocess_exec(
            *found.argv, "auth", "login",
            # stdin stays open: the browser page hands back a code the CLI wants
            # pasted, and ``login_code`` writes it here.
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, env=env,
        )
    except OSError as exc:
        raise ClaudeError(f"Could not start `claude auth login`: {exc}", 502) from exc
    _login_proc = proc
    lines: list[str] = []
    url = ""
    assert proc.stdout is not None
    deadline = time.monotonic() + URL_WAIT
    while time.monotonic() < deadline and proc.returncode is None:
        try:
            raw = await asyncio.wait_for(proc.stdout.readline(), max(0.1, deadline - time.monotonic()))
        except (asyncio.TimeoutError, TimeoutError):
            break
        if not raw:
            break
        line = raw.decode("utf-8", "replace").strip()
        if line:
            lines.append(line)
            match = URL_RE.search(line)
            if match and ("oauth" in match.group(0) or "authorize" in match.group(0) or "login" in match.group(0)):
                url = match.group(0).rstrip(".,)")
                break
    if url:
        _login = {"mode": "browser", "auth_url": url, "pending": True, "wants_code": True, "output": lines[-6:]}
        _login_task = asyncio.get_running_loop().create_task(_await_login(proc))
        publish(force=True)
        return dict(_login)
    # No URL: this build wants a terminal. Stop the headless attempt and open one.
    with suppress(ProcessLookupError):
        proc.kill()
    _login_proc = None
    log.info("claude auth login printed no URL (%s) — opening Terminal", " / ".join(lines[-3:]) or "no output")
    opened = await _open_terminal(f"{_shell_quote(found.argv)} auth login")
    if not opened:
        raise ClaudeError(
            "Claude Code needs a terminal for its sign-in and one could not be opened. Run "
            "`claude auth login` yourself, then press Recheck.",
            502,
        )
    _login = {"mode": "terminal", "pending": True}
    _login_task = asyncio.get_running_loop().create_task(_poll_signed_in())
    publish(force=True)
    return dict(_login)


def _shell_quote(argv: tuple[str, ...]) -> str:
    import shlex

    return " ".join(shlex.quote(part) for part in argv)


async def _open_terminal(command: str) -> bool:
    """Open Terminal.app (macOS) running ``command``; False when that is not possible."""
    if not shutil.which("osascript"):
        return False
    script = f'tell application "Terminal"\n activate\n do script "{command.replace(chr(34), chr(92) + chr(34))}"\nend tell'
    try:
        proc = await asyncio.create_subprocess_exec("osascript", "-e", script, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await asyncio.wait_for(proc.communicate(), 15)
    except (OSError, asyncio.TimeoutError, TimeoutError) as exc:
        log.warning("could not open Terminal: %s", exc)
        return False
    if proc.returncode != 0:
        log.warning("osascript refused: %s", err.decode("utf-8", "replace").strip())
        return False
    return True


async def _await_login(proc: asyncio.subprocess.Process) -> None:
    """Wait for the headless login to finish (keeping its output), then re-read the account."""
    global _login, _login_proc
    tail: list[str] = list((_login or {}).get("output") or [])

    async def drain() -> None:
        assert proc.stdout is not None
        async for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if line:
                tail.append(line)
                del tail[:-12]
                if _login and _login.get("pending"):
                    _login["output"] = list(tail)

    try:
        await asyncio.wait_for(asyncio.gather(drain(), proc.wait()), 600)
    except (asyncio.TimeoutError, TimeoutError):
        with suppress(ProcessLookupError):
            proc.kill()
    except asyncio.CancelledError:
        raise
    finally:
        _login_proc = None
        forget_account()
        await asyncio.to_thread(account, True)
        if signed_in():
            _login = None
        else:
            why = " / ".join(tail[-4:]) or "The sign-in did not complete."
            _login = {"mode": "browser", "pending": False, "error": why}
        publish(force=True)


async def login_code(code: str) -> dict[str, Any]:
    """Hand the code from the browser page to the waiting ``claude auth login``."""
    value = str(code or "").strip()
    if not value:
        raise ClaudeError("Paste the code first.", 400)
    proc = _login_proc
    if proc is None or proc.returncode is not None or proc.stdin is None:
        raise ClaudeError("No sign-in is waiting for a code — press Sign in with Claude again.", 409)
    try:
        proc.stdin.write((value + "\n").encode("utf-8"))
        await proc.stdin.drain()
    except (OSError, ConnectionError) as exc:
        raise ClaudeError(f"Could not hand the code to Claude Code: {exc}", 502) from exc
    if _login:
        _login["code_sent"] = True
        _login["wants_code"] = False
    publish(force=True)
    # Give the CLI a moment to exchange the code so the answer already says "signed in".
    for _ in range(20):
        await asyncio.sleep(0.5)
        if proc.returncode is not None or signed_in():
            break
    return snapshot()


async def _poll_signed_in() -> None:
    """After opening a Terminal: look for the sign-in every few seconds, up to 10 min."""
    global _login
    for _ in range(120):
        await asyncio.sleep(5)
        forget_account()
        await asyncio.to_thread(account, True)
        if signed_in():
            _login = None
            publish(force=True)
            return
    _login = {"mode": "terminal", "pending": False, "error": "No sign-in seen after 10 minutes — press Recheck once you have finished."}
    publish(force=True)


async def login_cancel() -> dict[str, Any]:
    global _login, _login_proc, _login_task
    if _login_proc is not None:
        with suppress(ProcessLookupError):
            _login_proc.kill()
        _login_proc = None
    if _login_task is not None and not _login_task.done():
        _login_task.cancel()
    _login_task = None
    _login = None
    publish(force=True)
    return {"ok": True}


async def logout() -> dict[str, Any]:
    """``claude auth logout`` → the fresh status (a pasted token is left alone)."""
    found = binary()
    if found is None:
        raise ClaudeError("Claude Code is not installed.", 400)
    try:
        proc = await asyncio.create_subprocess_exec(*found.argv, "auth", "logout", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        await asyncio.wait_for(proc.communicate(), 30)
    except (OSError, asyncio.TimeoutError, TimeoutError) as exc:
        raise ClaudeError(f"`claude auth logout` failed: {exc}", 502) from exc
    forget_account()
    return await status(refresh=True)


# --------------------------------------------------------------------------- #
# Install (npm) — streams `claude_install {status, line}` like the Codex one
# --------------------------------------------------------------------------- #

_install_task: asyncio.Task[Any] | None = None


def installing() -> bool:
    return _install_task is not None and not _install_task.done()


async def install() -> dict[str, Any]:
    global _install_task
    if installing():
        raise ClaudeError("A Claude Code install is already running.", 409)
    npm = shutil.which("npm")
    if not npm:
        raise ClaudeError(
            "npm is not on PATH, so GrokPot cannot install Claude Code for you. Install "
            f"Node.js from nodejs.org and press Install again, or run `{INSTALL_COMMAND}` in a terminal.",
            400,
        )
    _install_task = asyncio.get_running_loop().create_task(_run_install(npm))
    publish(force=True)
    return {"ok": True, "started": True}


async def _run_install(npm: str) -> None:
    global _error
    bus.publish("claude_install", status="started", line=f"$ {INSTALL_COMMAND}")
    try:
        proc = await asyncio.create_subprocess_exec(
            npm, "install", "-g", "@anthropic-ai/claude-code",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        assert proc.stdout is not None
        async for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                bus.publish("claude_install", status="running", line=line)
        code = await proc.wait()
    except OSError as exc:
        _error = f"Could not run npm: {exc}"
        bus.publish("claude_install", status="failed", line=str(exc))
        publish(force=True)
        return
    forget_version()
    if code == 0:
        _error = None
        bus.publish("claude_install", status="done", line="Claude Code installed.")
    else:
        _error = f"`{INSTALL_COMMAND}` exited with {code}."
        bus.publish("claude_install", status="failed", line=_error)
    await asyncio.to_thread(version)
    publish(force=True)


# --------------------------------------------------------------------------- #
# One turn (the provider calls this)
# --------------------------------------------------------------------------- #


def _sdk() -> Any:
    try:
        import claude_agent_sdk as sdk
    except ImportError as exc:
        raise ClaudeError(
            "The Python package `claude-agent-sdk` is not installed in the backend — run "
            f"`{SDK_INSTALL_COMMAND}` (or bash update-mac.sh) and restart GrokPot.",
            400,
        ) from exc
    return sdk


def _env() -> dict[str, str]:
    env: dict[str, str] = {
        # Never let a metered API key in the backend's environment hijack a
        # subscription turn: the CLI prefers ANTHROPIC_API_KEY when it is set.
        "ANTHROPIC_API_KEY": "",
        # No interactive prompts, no telemetry chatter in the transcript.
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }
    if token():
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token()
    return env


def _effort_env() -> dict[str, str]:
    """``CLAUDE_CODE_EFFORT_LEVEL`` for the calling agent's effort, when it set one."""
    from ..providers import effort

    level = effort.for_claude_code(effort.current())
    return {"CLAUDE_CODE_EFFORT_LEVEL": level} if level else {}


def _mcp_tools(sdk: Any, specs: list[dict[str, Any]], callback: ToolCallback | None) -> tuple[Any, list[str]]:
    """GrokPot's tools as one in-process MCP server; returns (server, allowed names)."""
    if not specs or callback is None:
        return None, []
    tools = []
    names: list[str] = []
    for spec in specs:
        name = str(spec.get("name") or "").strip()
        if not name:
            continue
        schema = spec.get("parameters") or {"type": "object", "properties": {}}

        def make(tool_name: str) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
            async def handler(args: dict[str, Any]) -> dict[str, Any]:
                call_id = f"{tool_name}-{int(time.time() * 1000)}"
                try:
                    output = await callback({"tool": tool_name, "arguments": dict(args or {}), "callId": call_id})
                except Exception as exc:  # noqa: BLE001 - the model gets the error text
                    return {"content": [{"type": "text", "text": f"[error] {exc}"}], "is_error": True}
                return {"content": [{"type": "text", "text": str(output)}]}

            return handler

        tools.append(sdk.tool(name, str(spec.get("description") or name), schema)(make(name)))
        names.append(f"mcp__agentdesk__{name}")
    if not tools:
        return None, []
    return sdk.create_sdk_mcp_server(name="agentdesk", version="1.0.0", tools=tools), names


def _describe(tool_name: str, payload: dict[str, Any]) -> str:
    if tool_name in RUN_TOOLS:
        return f"Bash: {str(payload.get('command') or '')[:120]}"
    if tool_name in WRITE_TOOLS:
        return f"{tool_name}: {payload.get('file_path') or payload.get('notebook_path') or ''}"
    return tool_name


async def run_turn(
    prompt: str,
    *,
    model: str,
    cwd: str,
    system: str = "",
    tools: list[dict[str, Any]] | None = None,
    tool_callback: ToolCallback | None = None,
    approvals: ApprovalCallback | None = None,
    timeout: float | None = None,
) -> TurnResult:
    """One Claude Code turn in ``cwd`` without an application-imposed step cap."""
    sdk = _sdk()
    found = binary()
    if found is None:
        raise ClaudeError(f"Claude Code is not installed — run `{INSTALL_COMMAND}`.", 400)
    if not signed_in():
        raise ClaudeError(
            "Not signed in to Claude. Run `claude` in a terminal and `/login`, or paste a "
            "setup-token on the Claude card in Settings ▸ Models.",
            400,
        )
    server, mcp_names = _mcp_tools(sdk, tools or [], tool_callback)
    # Only the read-only tools and GrokPot's own are pre-approved: anything in
    # ``allowed_tools`` never reaches ``can_use_tool``, and Bash/Edit/Write must.
    allowed = sorted(READ_ONLY_TOOLS) + mcp_names

    async def can_use_tool(tool_name: str, payload: dict[str, Any], _context: Any) -> Any:
        # GrokPot tools gate themselves inside the executor (same as every provider).
        if tool_name.startswith("mcp__agentdesk__") or tool_name in READ_ONLY_TOOLS or approvals is None:
            return sdk.PermissionResultAllow(updated_input=payload)
        action = "run" if tool_name in RUN_TOOLS else "write" if tool_name in WRITE_TOOLS else "other"
        request = {
            "tool": tool_name,
            "action": action,
            "command": payload.get("command"),
            "path": payload.get("file_path") or payload.get("notebook_path"),
            "cwd": cwd,
            "description": payload.get("description"),
        }
        verdict = await approvals(request)
        if verdict == ACCEPT:
            return sdk.PermissionResultAllow(updated_input=payload)
        return sdk.PermissionResultDeny(message="The user declined this action in GrokPot.")

    stderr_lines: list[str] = []

    def on_stderr(line: str) -> None:
        if line.strip():
            stderr_lines.append(line.rstrip())
            del stderr_lines[:-30]

    options_kwargs: dict[str, Any] = {
        "stderr": on_stderr,
        "model": model or DEFAULT_MODEL,
        "cwd": cwd or None,
        "system_prompt": system or None,
        "allowed_tools": allowed,
        "permission_mode": "default",
        "can_use_tool": can_use_tool,
        "env": {**_env(), **_effort_env()},
        # The agent is GrokPot's, not the user's terminal persona: skip ~/.claude
        # CLAUDE.md and hooks; keep the project's own CLAUDE.md, which is about the code.
        "setting_sources": ["project"],
        # Project settings are loaded for CLAUDE.md, and that same file can register
        # hooks. A hook is a shell command that never reaches can_use_tool. Flag
        # settings outrank project settings, so this turns those hooks off. File
        # edits and Bash still ask through can_use_tool.
        "settings": json.dumps({"disableAllHooks": True}),
    }
    if server is not None:
        options_kwargs["mcp_servers"] = {"agentdesk": server}
    if found.argv and found.argv[0] != shutil.which("claude"):
        options_kwargs["cli_path"] = found.argv[0]
    try:
        options = sdk.ClaudeAgentOptions(**options_kwargs)
    except TypeError as exc:
        # An older/newer SDK without one of these keywords: drop it and try again.
        missing = re.search(r"'(\w+)'", str(exc))
        key = missing.group(1) if missing else None
        if key and key in options_kwargs:
            options_kwargs.pop(key)
            options = sdk.ClaudeAgentOptions(**options_kwargs)
        else:
            raise ClaudeError(f"claude-agent-sdk refused the options: {exc}", 500) from exc

    result = TurnResult()
    texts: list[str] = []
    subtypes: list[str] = []

    async def drive() -> None:
        async with sdk.ClaudeSDKClient(options=options) as client:
            await client.query(prompt)
            async for message in client.receive_response():
                kind = type(message).__name__
                if kind == "AssistantMessage":
                    texts.clear()  # the last assistant message is the reply
                    for block in getattr(message, "content", []) or []:
                        bname = type(block).__name__
                        if bname == "TextBlock":
                            texts.append(str(getattr(block, "text", "") or ""))
                        elif bname == "ToolUseBlock":
                            result.items.append(_describe(str(getattr(block, "name", "")), dict(getattr(block, "input", {}) or {})))
                elif kind == "ResultMessage":
                    result.session_id = str(getattr(message, "session_id", "") or "")
                    result.is_error = bool(getattr(message, "is_error", False))
                    subtypes.append(str(getattr(message, "subtype", "") or ""))
                    final = getattr(message, "result", None)
                    if isinstance(final, str) and final.strip():
                        texts[:] = [final]
                    usage = getattr(message, "usage", None) or {}
                    if isinstance(usage, dict):
                        result.usage = {
                            "input_tokens": int(usage.get("input_tokens") or 0),
                            "output_tokens": int(usage.get("output_tokens") or 0),
                            "cached_tokens": int(usage.get("cache_read_input_tokens") or 0),
                        }

    try:
        if timeout:
            await asyncio.wait_for(drive(), timeout)
        else:
            await drive()
    except asyncio.TimeoutError as exc:
        raise ClaudeError(f"Claude Code did not finish the turn within {int(timeout or 0)} s.", 504) from exc
    except ClaudeError:
        raise
    except Exception as exc:  # noqa: BLE001 - every SDK/CLI failure becomes one readable error
        name = type(exc).__name__
        text = str(exc) or name
        if stderr_lines:
            text += " | claude stderr: " + " / ".join(stderr_lines[-8:])
        if "CLINotFound" in name:
            raise ClaudeError(f"Claude Code is not installed — run `{INSTALL_COMMAND}`.", 400) from exc
        lowered = text.lower()
        if "not logged in" in lowered or "authentication" in lowered or "oauth" in lowered or "401" in lowered:
            forget_account()
            raise ClaudeError(f"Claude Code is not signed in: {text}", 401) from exc
        raise ClaudeError(f"Claude Code failed: {text}", 502) from exc

    result.text = "\n".join(t for t in texts if t).strip()
    if result.is_error and not result.text:
        if any("max_turns" in s for s in subtypes):
            raise ClaudeError(
                "Claude Code reported a turn limit before finishing. "
                "GrokPot does not set a turn limit; inspect the Claude Code provider configuration.", 502)
        raise ClaudeError("Claude Code reported an error and no reply.", 502)
    with suppress(Exception):
        publish()
    return result
