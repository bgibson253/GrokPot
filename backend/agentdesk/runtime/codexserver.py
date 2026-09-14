"""Sign in with ChatGPT (SPEC-v3 §34.2): OpenAI's Codex **app-server**, driven over stdio.

OpenAI has no OAuth flow that mints a Platform API key for a third-party app, but
``codex app-server`` — the documented embedding interface — *owns* the ChatGPT sign-in:
it opens the browser flow, keeps the credentials in Codex's own store
(``~/.codex/auth.json``) and then answers turns on the user's Plus/Pro/Business
subscription. This module is the client: one module-level singleton (the same shape as
:mod:`agentdesk.runtime.localengine`) behind the ``chatgpt`` provider and
``/api/chatgpt``.

GrokPot **never reads, copies or logs those credentials**. It only drives the flow:
"start a login", "is somebody signed in", "run this turn", "sign out".

Everything here is *best effort*. The protocol is young and field names differ between
Codex versions, so:

* an unknown method or an error response becomes a readable :class:`CodexError`
  ("this Codex version does not support ``account/login/start`` — update it with
  ``npm install -g @openai/codex``"), never a traceback;
* unknown notifications and unknown fields are ignored, missing fields defaulted;
* a garbage line on stdout is dropped, not fatal;
* the process dying mid-turn is a readable error and the next call starts a fresh one.

Framing is newline-delimited JSON-RPC 2.0: requests ``{"method", "id", "params"}``,
responses ``{"id", "result"|"error"}``, notifications without an ``id``. A reader thread
(like llama-server's) hands every line to the event loop, where responses resolve
futures by id, notifications fan out to the running turns and the status publisher, and
server-initiated ``*/requestApproval`` requests are answered by the approval bridge.
Every state change publishes ``chatgpt_status``; nothing in a background task raises.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from contextlib import suppress
from contextvars import Context, copy_context
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import __version__, config
from ..events import bus

log = logging.getLogger("agentdesk.codexserver")

#: What the UI shows, and what the install endpoint runs.
INSTALL_COMMAND = "npm install -g @openai/codex"
DOCS_URL = "https://developers.openai.com/codex/app-server"
CLIENT_NAME = "GrokPot"

BINARY_NAME = "codex"
APP_SERVER_ARG = "app-server"

#: Where a global ``npm install -g`` puts binaries when they are not on this process's
#: ``PATH`` (a GUI app started from Finder inherits a very short one).
NPM_BIN_DIRS: tuple[str, ...] = ("~/.npm-global/bin", "/opt/homebrew/bin", "/usr/local/bin")
DESKTOP_BINARIES: tuple[str, ...] = tuple(
    f"{root}/{app}.app/Contents/Resources/codex"
    for root in ("/Applications", "~/Applications")
    for app in ("ChatGPT", "Codex")
)

# --- JSON-RPC methods (all optional: a version that lacks one degrades) ------ #
M_INITIALIZE = "initialize"
M_INITIALIZED = "initialized"
M_ACCOUNT_READ = "account/read"
M_LOGIN_START = "account/login/start"
M_LOGIN_CANCEL = "account/login/cancel"
M_LOGOUT = "account/logout"
M_MODEL_LIST = "model/list"
M_THREAD_START = "thread/start"
M_THREAD_RESUME = "thread/resume"
M_TURN_START = "turn/start"
M_TURN_INTERRUPT = "turn/interrupt"
M_TOOL_CALL = "item/tool/call"

# --- notifications ---------------------------------------------------------- #
N_LOGIN_COMPLETED = "account/login/completed"
N_ACCOUNT_UPDATED = "account/updated"
N_TURN_COMPLETED = "turn/completed"
N_ITEM_DELTA = "item/agentMessage/delta"
N_ITEM_COMPLETED = "item/completed"
N_ITEM_STARTED = "item/started"
N_TOKEN_USAGE = "thread/tokenUsage/updated"
#: Subscription usage: the app-server answers ``account/rateLimits/read`` with the
#: plan's 5-hour and weekly windows, and pushes updates as it meters turns.
M_RATE_LIMITS_READ = "account/rateLimits/read"
N_RATE_LIMITS_UPDATED = "account/rateLimits/updated"

#: Server-initiated requests that end in this are approval questions (command
#: execution, file changes, and whatever a later version adds).
APPROVAL_SUFFIX = "/requestApproval"
#: The decisions the app-server understands; anything else is coerced to ``decline``.
DECISIONS: tuple[str, ...] = ("accept", "acceptForSession", "decline", "cancel")
ACCEPT, DECLINE = "accept", "decline"

#: ``approvalPolicy`` for a turn: ask us about every command, or never ask.
POLICY_ASK = "on-request"
POLICY_NEVER = "never"
SANDBOX_WORKSPACE = "workspaceWrite"

#: ``codex --version`` must be quick; the handshake may compile a JIT cache on first run.
VERSION_TIMEOUT = 2.0
HANDSHAKE_TIMEOUT = 30.0
#: A plain request (``account/read``, ``model/list``, ``thread/start``).
REQUEST_TIMEOUT = 30.0
#: Native turns run until completion or cancellation, without an elapsed-time cap.
TURN_TIMEOUT = None
#: SIGTERM, then SIGKILL after this many seconds.
STOP_GRACE = 5.0
#: How many stderr lines to keep for the error messages.
LOG_LINES = 200
#: How many ``model/list`` pages to follow before giving up on the cursor.
MAX_MODEL_PAGES = 5

#: What the UI is told when the CLI is missing.
NOT_INSTALLED = (
    "OpenAI's Codex CLI was not found on this machine. Sign in with ChatGPT needs it — "
    f"install it with `{INSTALL_COMMAND}`."
)


class CodexError(RuntimeError):
    """A refusal with the HTTP status the router hands straight through."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class CodexTurnTimeout(CodexError):
    """A whole agent turn timed out after it may already have performed actions."""


#: The provider's answer to a ``*/requestApproval`` request: a coroutine that takes the
#: request's ``params`` and returns one of :data:`DECISIONS`.
ApprovalCallback = Callable[[dict[str, Any]], Awaitable[str]]
ToolCallback = Callable[[dict[str, Any]], Awaitable[str]]


@dataclass
class ToolSession:
    names: set[str]
    callback: ToolCallback
    context: Context = field(default_factory=copy_context)
    turn_id: str = ""
    calls: dict[str, tuple[str, asyncio.Task[str]]] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

_background: set[asyncio.Task[Any]] = set()


def _spawn(coro: Any, name: str) -> asyncio.Task[Any]:
    """A fire-and-forget task kept alive by a strong reference (see ``localengine._spawn``)."""
    task = asyncio.create_task(coro, name=name)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


def _text(value: Any) -> str:
    return str(value or "").strip()


def _dict(value: Any) -> dict[str, Any]:
    """``value`` as a dict — every payload read goes through here, so a list or a
    string where a later Codex version returns an object is ignored, not a crash."""
    return value if isinstance(value, dict) else {}


def _first(payload: dict[str, Any], *keys: str) -> Any:
    """The first present key — the field-name tolerance the whole module relies on."""
    for key in keys:
        if payload.get(key) not in (None, ""):
            return payload[key]
    return None


def _short(text: str, limit: int = 300) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _unsupported(method: str, detail: str = "") -> CodexError:
    """The one message every missing method turns into (§34.2)."""
    extra = f" ({_short(detail, 160)})" if detail else ""
    return CodexError(
        f"This Codex version does not support `{method}`{extra} — update it with `{INSTALL_COMMAND}`."
    )


# --------------------------------------------------------------------------- #
# Finding Codex
# --------------------------------------------------------------------------- #


@dataclass
class Binary:
    """A usable ``codex``: how to invoke it and where it came from."""

    argv: list[str]
    source: str  # setting | path | npm
    display: str


def _from_setting(value: str) -> Binary | None:
    """``codex_binary``: a path, or a full command line (``/usr/bin/node /x/codex.js``)."""
    candidate = Path(value).expanduser()
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return Binary([str(candidate)], "setting", str(candidate))
    try:
        argv = shlex.split(value, posix=os.name != "nt")
    except ValueError:
        argv = [value]
    if argv:
        argv[0] = os.path.expanduser(argv[0])
    if argv and shutil.which(argv[0]):
        return Binary(argv, "setting", value)
    return None


def binary() -> Binary | None:
    """The ``codex`` GrokPot would run: the setting, then ``PATH``, then the npm spots."""
    value = _text(config.get_settings().codex_binary)
    if value:
        # A setting that points at nothing is reported through `status().error`, but it
        # must not make GrokPot silently use a different Codex than the user named.
        return _from_setting(value)
    found = shutil.which(BINARY_NAME)
    if found:
        return Binary([found], "path", found)
    for folder in NPM_BIN_DIRS:
        candidate = Path(folder).expanduser() / BINARY_NAME
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return Binary([str(candidate)], "npm", str(candidate))
    if sys.platform == "darwin":
        for location in DESKTOP_BINARIES:
            candidate = Path(location).expanduser()
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return Binary([str(candidate)], "desktop", str(candidate))
    return None


def installed() -> bool:
    return binary() is not None


#: ``(argv tuple, version)`` — ``codex --version`` is a subprocess, so it is asked once.
_version_cache: tuple[tuple[str, ...], str | None] | None = None


def version() -> str | None:
    """``<codex> --version``, cached per command line (2 s; ``None`` when it cannot run)."""
    global _version_cache
    found = binary()
    if found is None:
        _version_cache = None
        return None
    key = tuple(found.argv)
    if _version_cache is not None and _version_cache[0] == key:
        return _version_cache[1]
    text: str | None = None
    try:
        done = subprocess.run(  # noqa: S603 - argv from settings/PATH, no shell
            [*found.argv, "--version"],
            capture_output=True,
            text=True,
            timeout=VERSION_TIMEOUT,
            check=False,
        )
        raw = (done.stdout or done.stderr or "").strip().splitlines()
        text = _short(raw[0], 80) if raw else None
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("could not read the codex version: %s", exc)
    _version_cache = (key, text)
    return text


def _cached_version() -> str | None:
    found = binary()
    if found is None or _version_cache is None or _version_cache[0] != tuple(found.argv):
        return None
    return _version_cache[1]


def forget_version() -> None:
    """Drop the cached version (after an install, or when a test changes the world)."""
    global _version_cache
    _version_cache = None


def codex_home() -> Path:
    """``~/.codex`` — Codex's own store, honouring ``CODEX_HOME`` and the import override.

    Read for exactly one thing (``auth.json``'s ``OPENAI_API_KEY``, §34.5) and never
    written: the ChatGPT credentials next to it are Codex's business, not GrokPot's.
    """
    from .importers import codex as codex_importer

    return codex_importer.home()


# --------------------------------------------------------------------------- #
# Module state
# --------------------------------------------------------------------------- #

_proc: subprocess.Popen[str] | None = None
#: The loop the live process's futures and queues belong to (tests run one per test).
_loop: asyncio.AbstractEventLoop | None = None
#: The handshake finished for the *current* process.
_ready = False
#: A handshake has succeeded at least once — "this Codex build speaks the protocol".
_app_server = False
_server_info: dict[str, Any] = {}
_capabilities: dict[str, Any] = {}
_stderr: deque[str] = deque(maxlen=LOG_LINES)
#: request id -> (method, future). Responses resolve these.
_pending: dict[int, tuple[str, asyncio.Future[Any]]] = {}
_next_id = 0

#: Cached account state — ``configured()`` is synchronous and reads only this.
_account: dict[str, Any] | None = None
_requires_auth = False
_auth_mode = ""
_plan = ""
#: The sign-in in flight (``ChatGPTSignin``), or ``None``.
_login: dict[str, Any] | None = None

_models: list[dict[str, Any]] = []
_default_model = ""
#: model id -> its ``inputModalities`` (what makes a model vision-capable, §34.3).
_modalities: dict[str, list[str]] = {}
#: model id -> its ``supportedReasoningEfforts`` (a bad ``codex_effort`` is dropped).
_efforts: dict[str, list[str]] = {}

_error: str | None = None
_install_task: asyncio.Task[Any] | None = None

#: thread id -> the notifications of the turn running on it.
_threads: dict[str, asyncio.Queue[dict[str, Any]]] = {}
#: thread id -> how to answer its approval requests.
_approvers: dict[str, ApprovalCallback] = {}
_tool_sessions: dict[str, ToolSession] = {}

_lock_state: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None
_last_published: dict[str, Any] | None = None
#: Last known subscription windows (``rate_limits()``), as reported by Codex.
_rate_limits: dict[str, Any] | None = None

#: Sentinel notification: the process went away while a turn was waiting for it.
EXIT_EVENT = "__exit__"


def _start_lock() -> asyncio.Lock:
    """The one start/stop lock for the *current* loop (see ``localengine._pool_lock``)."""
    global _lock_state
    loop = asyncio.get_running_loop()
    if _lock_state is None or _lock_state[0] is not loop:
        _lock_state = (loop, asyncio.Lock())
    return _lock_state[1]


def _alive() -> bool:
    return _proc is not None and _proc.poll() is None


def _tail(lines: int = 5) -> str:
    return _short(" / ".join(list(_stderr)[-lines:]), 400)


# --------------------------------------------------------------------------- #
# Status
# --------------------------------------------------------------------------- #


def _snapshot() -> dict[str, Any]:
    """``ChatGPTStatus`` (§34.4) from cached state only — no subprocess, no I/O to speak of."""
    found = binary()
    settings = config.get_settings()
    error = _error
    if error is None and found is None and _text(settings.codex_binary):
        error = f"codex_binary points at '{_text(settings.codex_binary)}', which is not an executable."
    account = _account or {}
    return {
        "installed": found is not None,
        "binary": found.display if found else None,
        "version": _cached_version(),
        "app_server": bool(_app_server),
        "signed_in": signed_in(),
        "email": _text(account.get("email")) or None,
        "plan": _text(account.get("planType")) or _text(_plan) or None,
        "auth_mode": _text(_auth_mode) or _text(account.get("type")) or None,
        "models": len(_models),
        "default_model": _default_model or None,
        "signing_in": dict(_login) if _login else None,
        "installing": installing(),
        "error": error,
        "install_command": INSTALL_COMMAND,
        "network_access": bool(settings.codex_network_access),
        "rate_limits": dict(_rate_limits) if _rate_limits else None,
    }


def _publish(force: bool = False) -> None:
    """Publish ``chatgpt_status`` — on every *change* (§34.2), or unconditionally."""
    global _last_published
    payload = _snapshot()
    if not force and payload == _last_published:
        return
    _last_published = payload
    bus.publish("chatgpt_status", **payload)


async def status() -> dict[str, Any]:
    """``ChatGPTStatus``: the version, and the account when the app-server can be reached.

    Never raises: a Codex that cannot start, or a version that lacks ``account/read``,
    is reported in ``error`` — that is the whole point of the card.
    """
    global _error
    if installed():
        await asyncio.to_thread(version)
        try:
            await account_status()
        except CodexError as exc:
            # 409 is "not running, and ``codex_auto_start`` is off" — a state the card
            # shows anyway (``app_server: false``), not a fault worth an error line.
            if exc.status != 409:
                _error = str(exc)
    _publish()
    return _snapshot()


def state() -> dict[str, Any]:
    """The cached ``ChatGPTStatus`` without touching Codex (for synchronous callers)."""
    return _snapshot()


def signed_in() -> bool:
    """Whether the *cached* account says somebody is signed in (``configured()`` reads this)."""
    return bool(_account) and _text(_first(_account, "type", "authMode")).lower() in (
        "chatgpt", "chatgptauthtokens"
    )


def account() -> dict[str, Any] | None:
    return dict(_account) if _account else None


def default_model() -> str:
    """The ``isDefault`` model of the last ``model/list`` ("" when unknown)."""
    return _default_model


def model_ids() -> list[str]:
    return [_text(entry.get("id")) for entry in _models if entry.get("id")]


def sees_images(model_id: str) -> bool:
    """Whether ``model/list`` said this model's ``inputModalities`` include images (§34.3)."""
    return "image" in _modalities.get(_text(model_id), [])


def log_lines() -> list[str]:
    """The app-server's stderr ring buffer (what an error message quotes)."""
    return list(_stderr)


# --------------------------------------------------------------------------- #
# The process
# --------------------------------------------------------------------------- #


def _terminate_group(proc: subprocess.Popen[str], sig: int | None) -> None:
    if os.name == "nt":  # pragma: no cover - not exercised on the build machine
        proc.terminate() if sig == signal.SIGTERM else proc.kill()
        return
    if sig is None:
        sig = signal.SIGKILL
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:  # pragma: no cover - not our group after all
        with suppress(ProcessLookupError):
            proc.send_signal(sig)


def _reader(proc: subprocess.Popen[str], loop: asyncio.AbstractEventLoop) -> None:
    """Thread: hand every stdout line to the loop, then report the exit."""
    stream = proc.stdout
    try:
        if stream is not None:
            for raw in stream:
                line = raw.strip()
                if line:
                    loop.call_soon_threadsafe(_on_line, proc, line)
    except Exception as exc:  # noqa: BLE001 - the pipe went away
        log.debug("codex app-server reader stopped: %s", exc)
    finally:
        with suppress(Exception):
            if stream is not None:
                stream.close()
        with suppress(RuntimeError):  # the loop may already be closed (a test ended)
            loop.call_soon_threadsafe(_on_exit, proc)


def _stderr_reader(proc: subprocess.Popen[str]) -> None:
    """Thread: Codex's diagnostics into the ring buffer, published while it starts.

    ``bus.publish`` is safe to call from any thread, and nothing in here may raise: this
    thread closing the pipe early would kill Codex with a broken stderr.
    """
    stream = proc.stderr
    try:
        if stream is not None:
            for raw in stream:
                line = _short(raw.rstrip("\r\n"), 400)
                if not line:
                    continue
                _stderr.append(line)
                if not _ready:  # §34.2: only the startup chatter is interesting live
                    with suppress(Exception):
                        bus.publish("codex_log", line=line)
    except Exception as exc:  # noqa: BLE001 - the pipe went away
        log.debug("codex app-server stderr reader stopped: %s", exc)
    finally:
        with suppress(Exception):
            if stream is not None:
                stream.close()


def _write(message: dict[str, Any]) -> None:
    """Write one JSON-RPC line. Blocking (an 80 000-character prompt fills the pipe)."""
    proc = _proc
    if proc is None or proc.stdin is None or proc.poll() is not None:
        raise CodexError("The Codex app-server is not running.", 409)
    try:
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}, default=str) + "\n")
        proc.stdin.flush()
    except (OSError, ValueError) as exc:
        raise CodexError(f"The Codex app-server closed its input ({exc}). {_tail()}", 502) from exc


def _notify(method: str, params: dict[str, Any] | None = None) -> None:
    """Send a notification (no id, no answer). Never raises: it is fire-and-forget."""
    try:
        _write({"method": method, "params": params or {}})
    except CodexError as exc:
        log.debug("could not send the %s notification: %s", method, exc)


async def _call(method: str, params: dict[str, Any] | None = None, *, timeout: float = REQUEST_TIMEOUT) -> Any:
    """One request/response round trip on a *running* server."""
    global _next_id
    _next_id += 1
    request_id = _next_id
    future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    # A call whose awaiter has gone (a cancelled turn, shutdown) must not leave an
    # unretrieved exception behind for asyncio to complain about at GC time.
    future.add_done_callback(lambda done: done.cancelled() or done.exception())
    _pending[request_id] = (method, future)
    try:
        await asyncio.to_thread(_write, {"id": request_id, "method": method, "params": params or {}})
        return await asyncio.wait_for(future, timeout)
    except (asyncio.TimeoutError, TimeoutError) as exc:
        raise CodexError(f"Codex did not answer `{method}` within {int(timeout)} s.", 504) from exc
    finally:
        _pending.pop(request_id, None)


async def _request(
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: float = REQUEST_TIMEOUT,
    explicit: bool = False,
) -> Any:
    """Start the app-server if needed, then make one request."""
    await _ensure_started(explicit=explicit)
    return await _call(method, params, timeout=timeout)


def _error_for(method: str, error: dict[str, Any]) -> CodexError:
    """An ``{"error": …}`` response as a readable refusal (§34.2)."""
    message = _text(error.get("message"))
    try:
        code = int(error.get("code"))
    except (TypeError, ValueError):
        code = 0
    lowered = message.lower()
    if code in (-32601, -32602) or "method not found" in lowered or "unknown method" in lowered:
        return _unsupported(method, message)
    return CodexError(f"Codex refused `{method}`: {message or f'error {code}'}", 502)


def _on_line(proc: subprocess.Popen[str], line: str) -> None:
    """Dispatch one stdout line. Tolerant by design: anything odd is dropped."""
    if proc is not _proc:
        return
    try:
        message = json.loads(line)
    except ValueError:
        # Codex (or a wrapper script) printing a banner on stdout is not an error.
        log.debug("ignoring a non-JSON app-server line: %s", _short(line, 120))
        return
    if not isinstance(message, dict):
        return
    method = _text(message.get("method"))
    has_id = message.get("id") is not None
    if has_id and not method:
        _resolve(message)
        return
    if has_id and method:
        _spawn(_answer_request(message["id"], method, _dict(message.get("params")), source_proc=proc), f"codex-answer-{method}")
        return
    if method:
        _on_notification(method, _dict(message.get("params")))


def _resolve(message: dict[str, Any]) -> None:
    try:
        request_id = int(message["id"])
    except (TypeError, ValueError):
        return
    entry = _pending.pop(request_id, None)
    if entry is None:
        return
    method, future = entry
    if future.done():
        return
    error = message.get("error")
    if error is not None:
        future.set_exception(_error_for(method, _dict(error)))
    else:
        future.set_result(message.get("result"))


def _fail_pending(message: str) -> None:
    for method, future in list(_pending.values()):
        if not future.done():
            future.set_exception(CodexError(f"`{method}` did not finish: {message}", 502))
    _pending.clear()


def _abort_turns(message: str) -> None:
    """Wake every turn still waiting for notifications — the server will not answer."""
    for queue in list(_threads.values()):
        with suppress(asyncio.QueueFull):
            queue.put_nowait({"method": EXIT_EVENT, "params": {"error": message}})


def _on_exit(proc: subprocess.Popen[str]) -> None:
    """The app-server went away: fail what was waiting, say so, and let the next call restart it."""
    global _proc, _ready, _error
    if proc is not _proc:
        return
    code = proc.poll()
    _proc = None
    _ready = False
    message = f"The Codex app-server exited (code {code}). {_tail()}".strip()
    log.warning("%s", message)
    _error = message
    _fail_pending(message)
    _abort_turns(message)
    _publish()


async def _stop() -> None:
    """SIGTERM the process group, then SIGKILL; leaves the state ready for a restart."""
    global _proc, _ready
    proc, _proc = _proc, None
    _ready = False
    if proc is None:
        return
    # ``_on_exit`` will not fire for a process we detached from, so wake the callers here.
    _fail_pending("the app-server was stopped")
    _abort_turns("The Codex app-server was stopped.")
    if proc.poll() is None:
        _terminate_group(proc, signal.SIGTERM)
        try:
            await asyncio.to_thread(proc.wait, STOP_GRACE)
        except subprocess.TimeoutExpired:
            log.warning("the Codex app-server (pid %s) ignored SIGTERM — killing it", proc.pid)
            _terminate_group(proc, None)
            with suppress(subprocess.TimeoutExpired):
                await asyncio.to_thread(proc.wait, 2)
    log.info("stopped the Codex app-server (pid %s)", proc.pid)


async def _start() -> None:
    """Spawn ``codex app-server`` and finish the handshake. Raises a :class:`CodexError`."""
    global _proc, _loop, _ready, _app_server, _server_info, _capabilities, _error
    found = binary()
    if found is None:
        raise CodexError(NOT_INSTALLED, 400)
    argv = [*found.argv, APP_SERVER_ARG]
    _stderr.clear()
    try:
        proc = subprocess.Popen(  # noqa: S603 - argv from settings/PATH, no shell
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=os.name != "nt",
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0,
        )
    except OSError as exc:
        message = f"Could not start `{' '.join(argv)}`: {exc}"
        _error = message
        _publish()
        raise CodexError(message, 500) from exc
    loop = asyncio.get_running_loop()
    _proc, _loop, _ready = proc, loop, False
    threading.Thread(target=_reader, args=(proc, loop), daemon=True, name="codex-app-server").start()
    threading.Thread(target=_stderr_reader, args=(proc,), daemon=True, name="codex-app-server-log").start()
    log.info("started the Codex app-server: %s (pid %s)", " ".join(argv), proc.pid)
    try:
        result = _dict(
            await _call(
                M_INITIALIZE,
                {
                    "clientInfo": {"name": CLIENT_NAME, "version": __version__},
                    "capabilities": {"experimentalApi": True},
                },
                timeout=HANDSHAKE_TIMEOUT,
            )
        )
    except CodexError as exc:
        await _stop()
        _error = f"The Codex app-server did not complete the handshake: {exc}"
        _publish()
        raise CodexError(_error, 502) from exc
    _server_info = _dict(_first(result, "serverInfo", "server_info"))
    _capabilities = _dict(result.get("capabilities"))
    _ready = True
    _app_server = True
    _error = None
    # §34.2: the handshake is only finished once the server has been told so.
    _notify(M_INITIALIZED, {})
    _publish()


async def _ensure_started(explicit: bool = False) -> None:
    """The app-server, running and handshaken, on *this* loop.

    ``explicit`` is the user pressing a button: it starts the server even when
    ``codex_auto_start`` is off (that setting only governs starting it behind their back).
    """
    if _alive() and _ready and _loop is asyncio.get_running_loop():
        return
    async with _start_lock():
        if _alive() and _ready and _loop is asyncio.get_running_loop():
            return
        if _proc is not None and (_loop is not asyncio.get_running_loop() or not _ready):
            # A process whose futures belong to a finished loop can never answer us.
            await _stop()
        if not explicit and not config.get_settings().codex_auto_start:
            raise CodexError(
                "The Codex app-server is not running and codex_auto_start is off — "
                "start it from Settings → Models → ChatGPT.",
                409,
            )
        await _start()


async def restart() -> dict[str, Any]:
    """Respawn the app-server (after a Codex update) and return the fresh status."""
    forget_version()
    async with _start_lock():
        await _stop()
    _reset_session()
    await _ensure_started(explicit=True)
    with suppress(CodexError):
        await account_status()
    _publish(force=True)
    return _snapshot()


def _reset_session() -> None:
    """Forget what the *old* process told us (the account survives: it is Codex's, on disk)."""
    global _server_info, _capabilities, _error
    _server_info, _capabilities, _error = {}, {}, None
    _threads.clear()
    _approvers.clear()
    for session in _tool_sessions.values():
        for _, task in session.calls.values():
            if not task.done():
                task.cancel()
    _tool_sessions.clear()


async def shutdown() -> None:
    """Stop the install task and the app-server (``app.lifespan``'s finally block)."""
    global _install_task
    task, _install_task = _install_task, None
    if task is not None and not task.done():
        task.cancel()
        with suppress(BaseException):  # draining on shutdown
            await task
    await _stop()


def reset() -> None:
    """Forget every in-memory state (tests): kills the app-server synchronously."""
    global _proc, _loop, _ready, _app_server, _account, _requires_auth, _auth_mode, _plan
    global _login, _models, _default_model, _error, _install_task, _lock_state, _last_published
    proc, _proc = _proc, None
    if proc is not None and proc.poll() is None:
        _terminate_group(proc, None)
        with suppress(subprocess.TimeoutExpired):
            proc.wait(5)
    for _method, future in list(_pending.values()):
        if not future.done():
            future.cancel()
    _pending.clear()
    _loop, _ready, _app_server = None, False, False
    _account, _requires_auth, _auth_mode, _plan, _login = None, False, "", "", None
    _models, _default_model = [], ""
    _modalities.clear()
    _efforts.clear()
    _threads.clear()
    _approvers.clear()
    _stderr.clear()
    _reset_session()
    _error, _install_task, _lock_state, _last_published = None, None, None, None
    forget_version()


# --------------------------------------------------------------------------- #
# Notifications
# --------------------------------------------------------------------------- #


def _on_notification(method: str, params: dict[str, Any]) -> None:
    """Account news updates the card; everything thread-shaped goes to the turns."""
    global _account, _auth_mode, _plan, _login, _error
    if method == N_LOGIN_COMPLETED:
        login_id = _text(_first(params, "loginId", "login_id"))
        current = _text((_login or {}).get("login_id"))
        if current and login_id and login_id != current:
            return  # a stale login we already cancelled
        if bool(params.get("success")):
            _login = None
            _error = None
            log.info("the ChatGPT sign-in completed")
            _spawn(_refresh_account(), "codex-account-refresh")
        else:
            _login = None
            _error = _text(params.get("error")) or "The ChatGPT sign-in did not complete."
        _publish()
        return
    if method == N_RATE_LIMITS_UPDATED:
        _remember_rate_limits(params)
        _publish()
        return
    if method == N_TOKEN_USAGE:
        # Newer app-servers piggyback the windows on every token-usage update.
        if _remember_rate_limits(params):
            _publish()
        # fall through: the turn that owns the thread still needs the counts
    if method == N_ACCOUNT_UPDATED:
        _auth_mode = _text(_first(params, "authMode", "auth_mode"))
        _plan = _text(_first(params, "planType", "plan_type", "plan"))
        if not _auth_mode:
            _account = None
            _models.clear()
            _modalities.clear()
            _efforts.clear()
            _forget_models()
        elif _account is not None:
            _account["type"] = _auth_mode
        if _account is not None and _plan:
            _account["planType"] = _plan
        _publish()
        return
    _fan_out(method, params)


def _fan_out(method: str, params: dict[str, Any]) -> None:
    """Queue a turn notification. Without a ``threadId`` every waiting turn sees it."""
    if not _threads:
        log.debug("no turn is listening for %s", method)
        return
    thread_id = _text(_first(params, "threadId", "thread_id"))
    # A delayed notification for a finished thread must never leak into another
    # agent's conversation. Legacy unscoped events are safe only with one listener.
    if thread_id:
        queues = [_threads[thread_id]] if thread_id in _threads else []
    else:
        queues = list(_threads.values()) if len(_threads) == 1 else []
    for queue in queues:
        with suppress(asyncio.QueueFull):
            queue.put_nowait({"method": method, "params": params})


def _window_of(raw: Any) -> dict[str, Any] | None:
    """One rate-limit window in GrokPot's shape, whatever the server called the fields."""
    data = _dict(raw)
    if not data:
        return None
    used = _first(data, "usedPercent", "used_percent", "percentUsed", "usage_percent")
    try:
        used_percent = max(0.0, min(100.0, float(used)))
    except (TypeError, ValueError):
        return None
    minutes = _first(data, "windowDurationMins", "windowMinutes", "window_minutes", "windowDurationMinutes")
    try:
        window_minutes = int(minutes) if minutes is not None else None
    except (TypeError, ValueError):
        window_minutes = None
    resets_at = _first(data, "resetsAt", "resets_at")
    resets_in = _first(data, "resetsInSeconds", "resets_in_seconds", "resetsIn")
    iso: str | None = None
    try:
        if isinstance(resets_at, (int, float)):
            iso = datetime.fromtimestamp(float(resets_at), tz=timezone.utc).isoformat()
        elif resets_at:
            iso = str(resets_at)
        elif resets_in is not None:
            iso = (datetime.now(timezone.utc) + timedelta(seconds=float(resets_in))).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        iso = None
    return {"used_percent": round(used_percent, 1), "window_minutes": window_minutes, "resets_at": iso}


def _remember_rate_limits(params: dict[str, Any]) -> bool:
    """Cache the subscription windows from any payload that carries them; True when changed."""
    global _rate_limits
    raw = _dict(_first(params, "rateLimits", "rate_limits")) or (
        params if _first(params, "primary", "secondary") is not None else {}
    )
    if not raw:
        return False
    primary = _window_of(_first(raw, "primary", "primaryWindow", "primary_window"))
    secondary = _window_of(_first(raw, "secondary", "secondaryWindow", "secondary_window"))
    if primary is None and secondary is None:
        return False
    limits = {
        "plan": _text(_first(raw, "planType", "plan_type", "plan")) or _text(_plan) or None,
        "primary": primary,
        "secondary": secondary,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
    changed = limits != _rate_limits
    _rate_limits = limits
    return changed


def rate_limits() -> dict[str, Any] | None:
    """The cached subscription windows (no I/O)."""
    return dict(_rate_limits) if _rate_limits else None


async def read_rate_limits(explicit: bool = False) -> dict[str, Any] | None:
    """Ask Codex for the subscription windows; ``None`` when it cannot say.

    Never raises: an older app-server without the method, or one that is not
    running, simply leaves the last known windows in place.
    """
    if not signed_in():
        return rate_limits()
    try:
        result = _dict(await _request(M_RATE_LIMITS_READ, {}, explicit=explicit))
    except CodexError as exc:
        log.debug("could not read the ChatGPT rate limits: %s", exc)
        return rate_limits()
    except Exception as exc:  # noqa: BLE001 - never breaks a usage read
        log.warning("reading the ChatGPT rate limits failed: %s", exc)
        return rate_limits()
    if _remember_rate_limits(result):
        _publish()
    return rate_limits()


async def _refresh_account() -> None:
    """Background: re-read the account after a sign-in. Never raises."""
    try:
        await account_status()
        await read_rate_limits()
    except CodexError as exc:
        log.info("could not re-read the Codex account: %s", exc)
    except Exception as exc:  # noqa: BLE001 - a background task never raises
        log.warning("reading the Codex account failed: %s", exc)


# --------------------------------------------------------------------------- #
# The approval bridge (§34.2)
# --------------------------------------------------------------------------- #


def _approver_for(params: dict[str, Any]) -> ApprovalCallback | None:
    """The callback of the turn this request belongs to (the only one, in practice)."""
    thread_id = _text(_first(params, "threadId", "thread_id"))
    if thread_id:
        return _approvers.get(thread_id)
    if len(_approvers) == 1:
        return next(iter(_approvers.values()))
    return None


def _clean_decision(value: Any) -> str:
    decision = _text(value)
    return decision if decision in DECISIONS else DECLINE


async def _answer_request(
    request_id: Any, method: str, params: dict[str, Any],
    *, source_proc: subprocess.Popen[str] | None = None,
) -> None:
    """Answer a server-initiated request. Never raises, always answers.

    Codex blocks its turn until it hears back, so a bug here must still produce a
    reply — a refusal — rather than a hang.
    """
    source_proc = source_proc or _proc
    if source_proc is not _proc:
        return
    if method == M_TOOL_CALL:
        result = await _answer_tool_call(params)
        if source_proc is _proc:
            with suppress(CodexError):
                _write({"id": request_id, "result": result})
        return
    if not method.endswith(APPROVAL_SUFFIX):
        log.debug("declining an unknown server request: %s", method)
        with suppress(CodexError):
            _write({"id": request_id, "error": {"code": -32601, "message": f"{method} is not supported"}})
        return
    decision = DECLINE
    try:
        callback = _approver_for(params)
        if callback is None:
            log.warning("%s arrived with no turn to ask — declining", method)
        else:
            decision = _clean_decision(await callback({"method": method, **params}))
    except asyncio.CancelledError:
        decision = "cancel"
    except Exception as exc:  # noqa: BLE001 - a broken bridge must not hang the turn
        log.warning("the approval bridge failed for %s: %s", method, exc)
    log.info("%s → %s", method, decision)
    if source_proc is _proc:
        with suppress(CodexError):
            _write({"id": request_id, "result": {"decision": decision}})


async def _answer_tool_call(params: dict[str, Any]) -> dict[str, Any]:
    """Execute only tools offered to this turn, and deliver each side effect once."""
    output = "[error] This GrokPot tool is not available for this turn."
    session = _tool_sessions.get(_text(params.get("threadId")))
    name, call_id, turn_id = (_text(params.get(key)) for key in ("tool", "callId", "turnId"))
    if (session is not None and name in session.names and call_id and turn_id
            and not params.get("namespace")
            and (not session.turn_id or session.turn_id == turn_id)):
        if not isinstance(params.get("arguments"), dict):
            output = "[error] GrokPot tool arguments must be a JSON object."
        else:
            session.turn_id = turn_id
            signature = json.dumps([name, params["arguments"]], sort_keys=True)
            existing = session.calls.get(call_id)
            if existing is not None and existing[0] != signature:
                output = "[error] This tool call ID was already used with different arguments."
            else:
                if existing is None:
                    task = session.context.copy().run(asyncio.create_task, session.callback(params))
                    session.calls[call_id] = (signature, task)
                else:
                    task = existing[1]
                try:
                    output = str(await asyncio.shield(task))
                except asyncio.CancelledError:
                    output = "[error] The GrokPot tool call was cancelled."
                except Exception as exc:
                    output = f"[error] GrokPot tool failed: {exc}"
    return {"contentItems": [{"type": "inputText", "text": output}],
            "success": not output.startswith(("[error]", "[denied", "[approval"))}


# --------------------------------------------------------------------------- #
# Account
# --------------------------------------------------------------------------- #


async def account_status(explicit: bool = False) -> dict[str, Any]:
    """``account/read`` → ``{account, requires_openai_auth}``, and the cached state with it."""
    global _account, _requires_auth, _auth_mode, _plan
    result = _dict(await _request(M_ACCOUNT_READ, {}, explicit=explicit))
    raw = _first(result, "account", "chatgptAccount")
    found = _dict(raw) if raw else None
    _account = found or None
    _requires_auth = bool(_first(result, "requiresOpenaiAuth", "requires_openai_auth") or False)
    if _account:
        _auth_mode = _text(_first(_account, "type", "authMode")) or _auth_mode
        _plan = _text(_first(_account, "planType", "plan_type", "plan")) or _plan
    else:
        _auth_mode, _plan = "", ""
    _publish()
    return {"account": dict(_account) if _account else None, "requires_openai_auth": _requires_auth}


async def login_start(device: bool = False) -> dict[str, Any]:
    """Begin the ChatGPT sign-in; returns at once, completion arrives over the websocket.

    The browser flow returns an ``auth_url`` to open; ``device=True`` returns a
    ``user_code`` and the URL to type it into (for a machine with no browser).
    """
    global _login, _error
    params: dict[str, Any] = (
        {"type": "chatgptDeviceCode"} if device else {"type": "chatgpt", "useHostedLoginSuccessPage": True}
    )
    result = _dict(await _request(M_LOGIN_START, params, explicit=True))
    login_id = _text(_first(result, "loginId", "login_id", "id"))
    if not login_id:
        raise CodexError(
            f"Codex did not return a login id for `{M_LOGIN_START}` — update it with `{INSTALL_COMMAND}`.",
            502,
        )
    payload: dict[str, Any] = {
        "login_id": login_id,
        "auth_url": _text(_first(result, "authUrl", "auth_url", "url")) or None,
        "verification_url": _text(_first(result, "verificationUrl", "verification_url", "verificationUri")) or None,
        "user_code": _text(_first(result, "userCode", "user_code")) or None,
    }
    if not payload["auth_url"] and not payload["verification_url"]:
        raise CodexError(
            "Codex started a sign-in but gave no URL to open — "
            f"sign in with `codex login` instead, or update Codex with `{INSTALL_COMMAND}`.",
            502,
        )
    _login = payload
    _error = None
    _publish()
    log.info("a ChatGPT sign-in started (%s flow)", "device" if device else "browser")
    return dict(payload)


async def login_cancel(login_id: str = "") -> dict[str, Any]:
    """Cancel the sign-in in flight. Forgets it locally even when Codex cannot cancel."""
    global _login
    wanted = _text(login_id) or _text((_login or {}).get("login_id"))
    if not wanted:
        return {"ok": True}
    try:
        await _request(M_LOGIN_CANCEL, {"loginId": wanted})
        ok = True
    except CodexError as exc:
        # The user pressed Cancel: the card must stop saying "signing in" either way.
        log.info("Codex could not cancel the sign-in: %s", exc)
        ok = False
    if _text((_login or {}).get("login_id")) == wanted:
        _login = None
    _publish()
    return {"ok": ok}


async def logout() -> dict[str, Any]:
    """``account/logout``, or a refusal naming ``codex logout`` when unsupported."""
    global _account, _auth_mode, _plan, _login
    try:
        await _request(M_LOGOUT, {}, explicit=True)
    except CodexError as exc:
        if f"`{M_LOGOUT}`" in str(exc):
            raise CodexError(
                "This Codex version cannot sign out from here — run `codex logout` in a "
                f"terminal, or update Codex with `{INSTALL_COMMAND}`.",
                400,
            ) from exc
        raise
    _account, _auth_mode, _plan, _login = None, "", "", None
    _models.clear()
    _modalities.clear()
    _efforts.clear()
    _forget_models()
    with suppress(CodexError):
        await account_status()
    _publish(force=True)
    return _snapshot()


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #


def _forget_models() -> None:
    """Drop the discovered model list from the catalog too (a sign-out, a fresh server)."""
    global _default_model
    _default_model = ""
    try:
        from ..providers import catalog

        catalog.set_default_catalog("chatgpt", {})
        catalog.reset_cache()
    except Exception as exc:  # noqa: BLE001 - cosmetic: the list refreshes on the next discovery
        log.debug("could not reset the model cache: %s", exc)


async def models() -> list[dict[str, Any]]:
    """``model/list`` → ``ModelInfo`` rows (what ``catalog._fetch("chatgpt")`` returns).

    Hidden entries are dropped and ``isDefault`` is remembered as the default model —
    which is also where ``DEFAULT_CATALOG["chatgpt"]`` comes from (§34.3).
    """
    global _models, _default_model
    from ..providers import catalog

    rows: list[dict[str, Any]] = []
    cursor = ""
    for _page in range(MAX_MODEL_PAGES):
        params = {"cursor": cursor} if cursor else {}
        result = await _request(M_MODEL_LIST, params)
        payload = _dict(result) if isinstance(result, dict) else {}
        data = payload.get("data") if payload else result
        rows += [entry for entry in (data or []) if isinstance(entry, dict) and entry.get("id")]
        cursor = _text(_first(payload, "nextCursor", "next_cursor"))
        if not cursor:
            break
    visible = [entry for entry in rows if not entry.get("hidden")]
    _models = visible
    _modalities.clear()
    _efforts.clear()
    for entry in visible:
        model_id = _text(entry.get("id"))
        modalities = _first(entry, "inputModalities", "input_modalities") or []
        _modalities[model_id] = [_text(item).lower() for item in modalities if _text(item)]
        efforts = _first(entry, "supportedReasoningEfforts", "supported_reasoning_efforts") or []
        _efforts[model_id] = [
            value for item in efforts
            if (value := _text(item.get("reasoningEffort") if isinstance(item, dict) else item).lower())
        ]
    chosen = next((_text(entry["id"]) for entry in visible if entry.get("isDefault")), "")
    _default_model = chosen or (_text(visible[0]["id"]) if visible else "")
    # §34.3: the tier defaults are derived from that, never hard-coded — Codex only
    # ever advertises one default model.
    catalog.set_default_catalog(
        "chatgpt",
        {tier: _default_model for tier in ("frontier", "standard", "fast")} if _default_model else {},
    )
    # The account is what `configured()` reads, and a caller that got a model list has
    # a working server — so keep the two in step.
    with suppress(CodexError):
        await account_status()
    out: list[dict[str, Any]] = []
    for entry in visible:
        model_id = _text(entry.get("id"))
        tags = ["codex"]
        if model_id == _default_model:
            tags.append("default")
        effort = _text(_first(entry, "defaultReasoningEffort", "default_reasoning_effort"))
        if effort:
            tags.append(effort)
        out.append(
            catalog.model_info(
                "chatgpt",
                model_id,
                label=_text(_first(entry, "displayName", "display_name")) or model_id,
                input_price_per_m=0.0,
                output_price_per_m=0.0,
                tags=tags,
            )
        )
    _publish()
    return out


def effort_for(model_id: str, wanted: str = "") -> str:
    """``codex_effort`` when this model supports it (a typo is dropped, not an error)."""
    effort = _text(wanted or config.get_settings().codex_effort).lower()
    if not effort:
        return ""
    supported = _efforts.get(_text(model_id)) or []
    if supported and effort == "low" and effort not in supported:
        order = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
        return next((level for level in order if level in supported), "")
    if supported and effort not in supported:
        log.info(
            "ignoring codex_effort=%r: %s supports %s", effort, model_id or "this model", ", ".join(supported)
        )
        return ""
    return effort


# --------------------------------------------------------------------------- #
# Turns
# --------------------------------------------------------------------------- #


@dataclass
class TurnResult:
    """What one Codex turn produced."""

    text: str = ""
    thread_id: str = ""
    turn_id: str = ""
    status: str = "completed"
    #: The commands and file changes Codex did on the way — progress, for the transcript.
    items: list[str] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)


def _usage_of(payload: dict[str, Any]) -> dict[str, int]:
    """Token counts from a turn payload, in GrokPot's shape ("{}" when absent)."""
    raw = _dict(_first(payload, "usage", "tokenUsage", "token_usage", "tokens"))
    raw = _dict(raw.get("last")) or raw
    if not raw:
        return {}

    def count(*keys: str) -> int:
        value = _first(raw, *keys)
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 0

    out = {
        "input_tokens": count("inputTokens", "input_tokens", "promptTokens", "prompt_tokens"),
        "output_tokens": count("outputTokens", "output_tokens", "completionTokens", "completion_tokens"),
        "cached_tokens": count("cachedInputTokens", "cached_input_tokens", "cachedTokens", "cached_tokens"),
    }
    return out if any(out.values()) else {}


def _item_label(item: dict[str, Any]) -> str:
    """A one-line description of a non-message item (a command, a file change)."""
    kind = _text(_first(item, "type", "itemType")) or "item"
    command = _first(item, "command", "commandLine", "cmd")
    if isinstance(command, list):
        command = " ".join(_text(part) for part in command)
    target = _text(command) or _text(_first(item, "path", "file", "filePath"))
    return f"{kind}: {_short(target, 200)}" if target else kind


def _input_items(prompt: str, images: list[str] | None) -> list[dict[str, Any]]:
    """The turn's ``input``: the rendered conversation, plus any images as local files."""
    items: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for path in images or []:
        items.append({"type": "localImage", "path": str(path)})
    return items


async def _start_thread(
    model: str, workdir: str, thread_id: str, dynamic_tools: list[dict[str, Any]] | None = None,
) -> str:
    """Resume ``thread_id`` when given and possible, else start a fresh thread."""
    if thread_id:
        try:
            result = _dict(await _call(M_THREAD_RESUME, {"threadId": thread_id}))
            resumed = _text(_first(_dict(result.get("thread")), "id", "threadId")) or _text(
                _first(result, "threadId", "id")
            )
            return resumed or thread_id
        except CodexError as exc:
            log.info("could not resume the Codex thread %s (%s) — starting a new one", thread_id, exc)
    params: dict[str, Any] = {"model": model, "cwd": workdir}
    if dynamic_tools:
        params["dynamicTools"] = dynamic_tools
    result = _dict(await _call(M_THREAD_START, params))
    started = _text(_first(_dict(result.get("thread")), "id", "threadId")) or _text(
        _first(result, "threadId", "id")
    )
    if not started:
        raise CodexError(
            f"Codex did not return a thread id for `{M_THREAD_START}` — update it with `{INSTALL_COMMAND}`.",
            502,
        )
    return started


async def run_turn(
    prompt: str,
    *,
    model: str = "",
    cwd: str = "",
    effort: str = "",
    images: list[str] | None = None,
    on_text: Callable[[str], None] | None = None,
    approvals: ApprovalCallback | None = None,
    dynamic_tools: list[dict[str, Any]] | None = None,
    tool_callback: ToolCallback | None = None,
    thread_id: str = "",
    timeout: float | None = TURN_TIMEOUT,
) -> TurnResult:
    """Run one Codex turn and return its final agent message.

    ``cwd`` is the project workspace: Codex works *there*, with its own shell and file
    tools. Workspace confinement is opt-in via ``codex_workspace_only``; disabling
    ``codex_network_access`` also requires the workspace sandbox. Otherwise Codex
    uses full access subject to host permissions. Approval settings apply separately.
    """
    await _ensure_started()
    await account_status()
    if not signed_in():
        raise CodexError(
            "Sign in with ChatGPT in Settings → Models → ChatGPT before running a subscription model. "
            "A Codex API-key login does not use your ChatGPT subscription.",
            401,
        )
    settings = config.get_settings()
    workdir = _text(cwd) or str(_shared_workspace())
    with suppress(OSError):
        Path(workdir).mkdir(parents=True, exist_ok=True)
    wanted_effort = effort_for(model, effort)
    policy = POLICY_NEVER if _text(settings.approval_mode).lower() == "off" else POLICY_ASK

    if dynamic_tools and (tool_callback is None or thread_id):
        raise CodexError("GrokPot tools require a new Codex thread and a tool execution callback.")
    thread = await _start_thread(_text(model), workdir, _text(thread_id), dynamic_tools)
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    _threads[thread] = queue
    if approvals is not None:
        _approvers[thread] = approvals
    if dynamic_tools and tool_callback is not None:
        _tool_sessions[thread] = ToolSession(
            names={_text(spec.get("name")) for spec in dynamic_tools}, callback=tool_callback,
        )
    # Codex's network-off policy requires its workspace sandbox. Honor saved
    # network restrictions even when workspace confinement was not selected.
    sandbox_policy: dict[str, Any] = {"type": "dangerFullAccess"}
    if settings.codex_workspace_only or not settings.codex_network_access:
        sandbox_policy = {
            "type": SANDBOX_WORKSPACE,
            "writableRoots": [workdir],
            "networkAccess": bool(settings.codex_network_access),
        }
    params: dict[str, Any] = {
        "threadId": thread,
        "input": _input_items(prompt, images),
        "cwd": workdir,
        "approvalPolicy": policy,
        "sandboxPolicy": sandbox_policy,
    }
    if _text(model):
        params["model"] = _text(model)
    if wanted_effort:
        params["effort"] = wanted_effort
    turn_id = ""
    start_task = asyncio.create_task(_call(M_TURN_START, params))
    try:
        started = _dict(await asyncio.shield(start_task))
        turn_id = _text(_first(_dict(started.get("turn")), "id", "turnId")) or _text(
            _first(started, "turnId", "id")
        )
        if thread in _tool_sessions:
            _tool_sessions[thread].turn_id = turn_id
        return await _collect_turn(queue, thread, turn_id, on_text, timeout)
    except asyncio.CancelledError:
        # The agent's task was cancelled: tell Codex to stop working before we leave.
        # Keep the start response long enough to obtain its required turnId, even
        # when cancellation arrives while turn/start is still being acknowledged.
        with suppress(Exception):
            if not turn_id:
                started = _dict(await asyncio.shield(asyncio.wait_for(start_task, REQUEST_TIMEOUT)))
                turn_id = _text(_dict(started.get("turn")).get("id"))
            await asyncio.shield(_interrupt(thread, turn_id))
        raise
    finally:
        session = _tool_sessions.pop(thread, None)
        if session is not None:
            tasks = [entry[1] for entry in session.calls.values()]
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        _threads.pop(thread, None)
        _approvers.pop(thread, None)


async def _interrupt(thread: str, turn_id: str) -> None:
    """``turn/interrupt``, best effort: the turn is already over for us either way."""
    if not _alive() or not turn_id:
        return
    params = {"threadId": thread, "turnId": turn_id}
    try:
        await _call(M_TURN_INTERRUPT, params, timeout=5.0)
    except CodexError as exc:
        log.debug("could not interrupt the Codex turn: %s", exc)


async def _collect_turn(
    queue: asyncio.Queue[dict[str, Any]],
    thread: str,
    turn_id: str,
    on_text: Callable[[str], None] | None,
    timeout: float | None,
) -> TurnResult:
    """Read notifications until ``turn/completed``; the agent message is the reply."""
    result = TurnResult(thread_id=thread, turn_id=turn_id)
    deltas: list[str] = []
    final = ""
    deadline = time.monotonic() + max(5.0, timeout) if timeout is not None else None
    while True:
        remaining = deadline - time.monotonic() if deadline is not None else None
        if remaining is not None and remaining <= 0:
            await _interrupt(thread, result.turn_id)
            raise CodexTurnTimeout(f"Codex did not finish the turn within {int(timeout)} s.", 504)
        try:
            event = await asyncio.wait_for(queue.get(), remaining)
        except (asyncio.TimeoutError, TimeoutError):
            continue
        method = _text(event.get("method"))
        params = _dict(event.get("params"))
        if method == EXIT_EVENT:
            raise CodexError(_text(params.get("error")) or "The Codex app-server stopped mid-turn.", 502)
        event_turn = _text(_first(params, "turnId", "turn_id")) or _text(_first(_dict(params.get("turn")), "id"))
        if result.turn_id and event_turn and event_turn != result.turn_id:
            continue  # another turn on this thread (shouldn't happen; cheap to be sure)
        if not result.turn_id and event_turn:
            result.turn_id = event_turn
        if method == N_TOKEN_USAGE:
            result.usage = _usage_of(params) or result.usage
            continue
        if method == N_ITEM_DELTA:
            # Never stripped: a fragment's leading space is part of the sentence.
            piece = str(_first(params, "delta", "text") or "")
            if piece:
                deltas.append(piece)
                if on_text is not None:
                    with suppress(Exception):  # a noisy callback must not fail the turn
                        on_text(piece)
            continue
        if method in (N_ITEM_COMPLETED, N_ITEM_STARTED):
            item = _dict(params.get("item"))
            kind = _text(_first(item, "type", "itemType"))
            if kind in ("agentMessage", "assistantMessage", "message"):
                if method == N_ITEM_COMPLETED:
                    final = str(_first(item, "text", "content") or "") or final
            elif method == N_ITEM_STARTED and item:
                label = _item_label(item)
                result.items.append(label)
                log.info("codex %s", label)
            continue
        if method == N_TURN_COMPLETED:
            turn = _dict(params.get("turn")) or params
            result.status = _text(_first(turn, "status", "state")) or "completed"
            result.usage = _usage_of(turn) or result.usage
            result.text = final or "".join(deltas)
            if result.status == "completed":
                return result
            detail = _turn_error(turn)
            if result.status == "interrupted":
                raise CodexError(f"Codex stopped the turn before it finished.{detail}", 409)
            raise CodexError(f"Codex could not finish the turn.{detail}", 502)


def _turn_error(turn: dict[str, Any]) -> str:
    raw = _first(turn, "error", "failure", "message")
    if isinstance(raw, dict):
        raw = _first(raw, "message", "detail", "code")
    text = _short(_text(raw), 300)
    return f" {text}" if text else ""


def _shared_workspace() -> Path:
    """The fallback ``cwd``: the shared workspace (a model ping has no project)."""
    root = config.get_settings().resolved_workspace_root() / "shared"
    with suppress(OSError):
        root.mkdir(parents=True, exist_ok=True)
    return root


# --------------------------------------------------------------------------- #
# Install (§34.2): npm install -g @openai/codex
# --------------------------------------------------------------------------- #


def installing() -> bool:
    return _install_task is not None and not _install_task.done()


def install_argv() -> list[str]:
    """``npm install -g @openai/codex``, as argv (never a shell line)."""
    return ["npm", "install", "-g", "@openai/codex"]


def _publish_install(status_name: str, line: str = "") -> None:
    bus.publish("codex_install", status=status_name, line=line)


def _install_blocking(npm: str) -> bool:
    """Run the install, publishing every output line. Never raises."""
    argv = [npm, *install_argv()[1:]]
    _publish_install("running", "$ " + " ".join(install_argv()))
    try:
        process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except OSError as exc:
        _publish_install("error", f"npm could not start: {exc}")
        return False
    if process.stdout is not None:
        for raw in process.stdout:
            line = raw.rstrip()
            if line:
                _publish_install("running", _short(line, 400))
        with suppress(Exception):
            process.stdout.close()
    code = process.wait()
    if code != 0:
        _publish_install("error", f"`{' '.join(install_argv())}` exited with {code}")
        return False
    return True


async def _run_install(npm: str) -> None:
    """Background task: install Codex, then re-probe. Nothing raises out of here."""
    try:
        ok = await asyncio.to_thread(_install_blocking, npm)
        forget_version()
        if ok and installed():
            await asyncio.to_thread(version)
            _publish_install("done", f"Codex {_cached_version() or ''}".strip() + " is ready.")
        elif ok:
            _publish_install("error", "The install finished but `codex` is still not on PATH.")
    except asyncio.CancelledError:
        _publish_install("error", "The install was cancelled.")
        raise
    except Exception as exc:  # noqa: BLE001 - recorded, never raised out of the task
        log.warning("the Codex install failed: %s", exc)
        _publish_install("error", _short(str(exc) or type(exc).__name__))
    finally:
        _publish(force=True)


async def install() -> dict[str, Any]:
    """Install Codex in the background (``codex_install`` events); returns at once."""
    global _install_task
    if installing():
        raise CodexError("A Codex install is already running.", 409)
    npm = shutil.which("npm")
    if not npm:
        raise CodexError(
            "npm is not on PATH, so GrokPot cannot install Codex for you. Install Node.js "
            f"from nodejs.org and press Install again, or run `{INSTALL_COMMAND}` in a terminal.",
            400,
        )
    _install_task = _spawn(_run_install(npm), "codex-install")
    _publish(force=True)
    return {"ok": True, "started": True}
