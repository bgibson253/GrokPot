#!/usr/bin/env python3
"""A stand-in for OpenAI's ``codex`` CLI, used by ``tests/test_chatgpt.py`` (SPEC-v3 §34.7).

Invoked exactly the way :mod:`agentdesk.runtime.codexserver` invokes the real thing —
``<python> fake_codex.py --version`` and ``<python> fake_codex.py app-server`` — and
speaks just enough of the app-server protocol (newline-delimited JSON-RPC 2.0 on stdio):

* ``initialize`` / the ``initialized`` notification — the handshake;
* ``account/read`` — signed out until a login completes, then
  ``{"type": "chatgpt", "email": …, "planType": "pro"}``;
* ``account/login/start`` — returns an ``authUrl`` (or a ``userCode`` +
  ``verificationUrl`` for ``chatgptDeviceCode``), then notifies
  ``account/login/completed`` + ``account/updated`` after :data:`LOGIN_DELAY`;
* ``account/login/cancel``, ``account/logout``;
* ``model/list`` — two visible models (one ``isDefault``, one vision) and one hidden;
* ``thread/start`` / ``thread/resume``;
* ``turn/start`` — streams ``item/agentMessage/delta`` fragments, then ``item/completed``
  and ``turn/completed`` with token counts. A prompt containing ``run command`` first
  asks ``item/commandExecution/requestApproval`` and honours the decision; ``write file``
  asks the file-change variant; ``boom`` fails the turn; ``hang`` never answers;
* ``turn/interrupt``;
* anything else → a JSON-RPC ``-32601`` error, which is what an older Codex would do.

``FAKE_CODEX_STATE`` points at the JSON file that stands in for ``~/.codex/auth.json``:
the sign-in survives a restart of the fake, the way the real one survives on disk.
``FAKE_CODEX_LOG`` collects every request as JSONL, which is how the tests check what
GrokPot actually sent.

Environment switches let one script cover the tolerance tests: ``FAKE_CODEX_NO_LOGIN``
(no ``account/login/start``), ``FAKE_CODEX_NO_LOGOUT``, ``FAKE_CODEX_GARBAGE`` (print
junk on stdout before answering), ``FAKE_CODEX_NO_HANDSHAKE`` (exit at once),
``FAKE_CODEX_SIGNED_IN`` (start signed in), ``FAKE_CODEX_VERSION``.

It exits when stdin closes and on SIGTERM, so it always dies with the parent — the tests
kill the process group in teardown, and a fake that lingered would answer the next test.
"""

from __future__ import annotations

import json
import os
import re
import signal
import sys
import threading
import time
from typing import Any

VERSION = os.environ.get("FAKE_CODEX_VERSION") or "codex-cli 0.55.0"
#: How long the browser flow "takes" before it completes (§34.7 asks for ~0.2 s).
LOGIN_DELAY = float(os.environ.get("FAKE_CODEX_LOGIN_DELAY") or 0.2)
EMAIL = os.environ.get("FAKE_CODEX_EMAIL") or "ben@example.com"
PLAN = os.environ.get("FAKE_CODEX_PLAN") or "pro"
#: The browser flow's URL. ``FAKE_CODEX_AUTH_URL`` overrides it so a browser-driven
#: end-to-end run can point the sign-in at something local instead of the real host.
AUTH_URL = os.environ.get("FAKE_CODEX_AUTH_URL") or "https://auth.openai.com/oauth/authorize?fake=1"
VERIFICATION_URL = os.environ.get("FAKE_CODEX_VERIFICATION_URL") or "https://chatgpt.com/device"
USER_CODE = "WXYZ-1234"

MODELS: list[dict[str, Any]] = [
    {
        "id": "gpt-5.1-codex",
        "displayName": "GPT-5.1 Codex",
        "hidden": False,
        "isDefault": True,
        "inputModalities": ["text", "image"],
        "defaultReasoningEffort": "medium",
        "supportedReasoningEfforts": [
            {"reasoningEffort": effort, "description": effort} for effort in ("low", "medium", "high")
        ],
    },
    {
        "id": "gpt-5.1-codex-mini",
        "displayName": "GPT-5.1 Codex mini",
        "hidden": False,
        "isDefault": False,
        "inputModalities": ["text"],
        "defaultReasoningEffort": "low",
        "supportedReasoningEfforts": ["low", "medium"],
    },
    {
        "id": "codex-internal-preview",
        "displayName": "Internal preview",
        "hidden": True,
        "isDefault": False,
        "inputModalities": ["text"],
    },
]

#: Stands in for ``~/.codex/auth.json``: whether somebody is signed in outlives the
#: process, so a restart does not forget the sign-in.
STATE_FILE = os.environ.get("FAKE_CODEX_STATE") or ""


def _stored_sign_in() -> bool:
    if os.environ.get("FAKE_CODEX_SIGNED_IN"):
        return True
    if not STATE_FILE:
        return False
    try:
        with open(STATE_FILE, encoding="utf-8") as handle:
            return bool(json.load(handle).get("signed_in"))
    except (OSError, ValueError):
        return False


def _store_sign_in(signed_in: bool) -> None:
    if not STATE_FILE:
        return
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as handle:
            json.dump({"signed_in": bool(signed_in)}, handle)
    except OSError as exc:  # pragma: no cover - the test owns the folder
        _log(f"could not write the state file: {exc}")


_lock = threading.Lock()
_state: dict[str, Any] = {
    "signed_in": False,
    "login_id": "",
    "cancelled": set(),
    "threads": 0,
    "turns": 0,
    # Everything the client asked for, so a test can read it back from the log file.
    "requests": [],
}
_next_server_id = 1000
#: id -> the decision the client sent back for one approval request.
_decisions: dict[int, Any] = {}


def _log(line: str) -> None:
    print(f"fake-codex: {line}", file=sys.stderr, flush=True)


def _send(message: dict[str, Any]) -> None:
    with _lock:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        sys.stdout.flush()


def _notify(method: str, params: dict[str, Any] | None = None) -> None:
    _send({"method": method, "params": params or {}})


def _result(request_id: Any, result: Any) -> None:
    _send({"id": request_id, "result": result})


def _error(request_id: Any, code: int, message: str) -> None:
    _send({"id": request_id, "error": {"code": code, "message": message}})


def _record(method: str, params: dict[str, Any]) -> None:
    _state["requests"].append({"method": method, "params": params})
    path = os.environ.get("FAKE_CODEX_LOG")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"method": method, "params": params}) + "\n")
        except OSError as exc:  # pragma: no cover - the test owns the folder
            _log(f"could not write the request log: {exc}")


def _account() -> dict[str, Any] | None:
    if not _state["signed_in"]:
        return None
    if os.environ.get("FAKE_CODEX_API_KEY_ACCOUNT"):
        return {"type": "apiKey"}
    return {"type": "chatgpt", "email": EMAIL, "planType": PLAN}


# --------------------------------------------------------------------------- #
# Sign-in
# --------------------------------------------------------------------------- #


def _complete_login(login_id: str) -> None:
    """The browser half of the flow, finishing on its own like the real thing."""
    time.sleep(LOGIN_DELAY)
    if login_id in _state["cancelled"]:
        _log(f"login {login_id} was cancelled")
        return
    _state["signed_in"] = True
    _store_sign_in(True)
    _notify("account/login/completed", {"loginId": login_id, "success": True, "error": None})
    _notify("account/updated", {"authMode": "chatgpt", "planType": PLAN})


def _login_start(request_id: Any, params: dict[str, Any]) -> None:
    if os.environ.get("FAKE_CODEX_NO_LOGIN"):
        _error(request_id, -32601, "method not found: account/login/start")
        return
    kind = str(params.get("type") or "chatgpt")
    login_id = f"login-{int(time.time() * 1000) % 1_000_000}"
    _state["login_id"] = login_id
    if kind == "chatgptDeviceCode":
        _result(
            request_id,
            {"loginId": login_id, "verificationUrl": VERIFICATION_URL, "userCode": USER_CODE},
        )
    else:
        _result(request_id, {"type": "chatgpt", "loginId": login_id, "authUrl": AUTH_URL})
    threading.Thread(target=_complete_login, args=(login_id,), daemon=True).start()


# --------------------------------------------------------------------------- #
# Turns
# --------------------------------------------------------------------------- #


def _prompt_of(params: dict[str, Any]) -> str:
    chunks: list[str] = []
    for item in params.get("input") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            chunks.append(str(item.get("text") or ""))
        elif isinstance(item, dict) and item.get("type") == "localImage":
            chunks.append(f"[image {item.get('path')}]")
    return "\n".join(chunks)


def _ask_approval(method: str, thread_id: str, payload: dict[str, Any]) -> Any:
    """Send a server-initiated approval request and wait for the client's decision."""
    global _next_server_id
    _next_server_id += 1
    request_id = _next_server_id
    _send({"id": request_id, "method": method, "params": {"threadId": thread_id, **payload}})
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        if request_id in _decisions:
            return _decisions.pop(request_id)
        time.sleep(0.01)
    return None


def _asks_for(prompt: str, marker: str) -> bool:
    """Whether the prompt asks for one of the scripted behaviours.

    Word boundaries, not a bare substring: a real system prompt says "change a plan",
    which contains "hang", and the turn would silently never answer.
    """
    return re.search(rf"\b{re.escape(marker)}\b", prompt, re.IGNORECASE) is not None


def _run_turn(thread_id: str, turn_id: str, prompt: str) -> None:
    """One turn, in its own thread: approvals, deltas, the final item, the verdict."""
    _notify("turn/started", {"threadId": thread_id, "turnId": turn_id})
    if _asks_for(prompt, "hang"):
        return  # the client's own timeout has to deal with this
    decision = ""
    dynamic_results = []
    for index, call in enumerate(json.loads(os.environ.get("FAKE_CODEX_DYNAMIC_CALLS") or "[]")):
        answer = _ask_approval("item/tool/call", thread_id, {
            "turnId": turn_id, "callId": f"dynamic-{index}",
            "tool": call["tool"], "arguments": call.get("arguments", {}),
        })
        _record("dynamic/result", {"tool": call["tool"], "result": answer})
        dynamic_results.append(answer)
    if _asks_for(prompt, "run command"):
        answer = _ask_approval(
            "item/commandExecution/requestApproval",
            thread_id,
            {"itemId": "item-cmd-1", "command": "npm test", "cwd": "/tmp"},
        )
        decision = str((answer or {}).get("decision") or "") if isinstance(answer, dict) else str(answer or "")
        _notify(
            "item/started",
            {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": {"id": "item-cmd-1", "type": "commandExecution", "command": "npm test"},
            },
        )
    if _asks_for(prompt, "write file"):
        answer = _ask_approval(
            "item/fileChange/requestApproval",
            thread_id,
            {"itemId": "item-file-1", "changes": {"notes.md": {"kind": "update"}}, "cwd": "/tmp"},
        )
        decision = str((answer or {}).get("decision") or "") if isinstance(answer, dict) else str(answer or "")
    if _asks_for(prompt, "boom"):
        _notify(
            "turn/completed",
            {
                "threadId": thread_id,
                "turn": {"id": turn_id, "status": "failed", "error": {"message": "the model exploded"}},
            },
        )
        return
    tail = f" (approval: {decision})" if decision else ""
    reply = f"done: {prompt.strip().splitlines()[-1] if prompt.strip() else 'nothing'}{tail}"
    if dynamic_results:
        reply = json.dumps(dynamic_results)
    for piece in (reply[: len(reply) // 2], reply[len(reply) // 2 :]):
        _notify("item/agentMessage/delta", {
            "threadId": thread_id, "turnId": turn_id, "itemId": "item-msg-1", "delta": piece
        })
        time.sleep(0.01)
    _notify(
        "item/completed",
        {
            "threadId": thread_id,
            "turnId": turn_id,
            "item": {"id": "item-msg-1", "type": "agentMessage", "text": reply},
        },
    )
    _notify("thread/tokenUsage/updated", {
        "threadId": thread_id, "turnId": turn_id,
        "tokenUsage": {"last": {"inputTokens": 41, "outputTokens": 7, "cachedInputTokens": 2}},
    })
    _notify(
        "turn/completed",
        {
            "threadId": thread_id,
            "turn": {
                "id": turn_id,
                "status": "completed",
                "error": None,
            },
        },
    )


# --------------------------------------------------------------------------- #
# Dispatch
# --------------------------------------------------------------------------- #


def _handle(message: dict[str, Any]) -> None:
    method = str(message.get("method") or "")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    request_id = message.get("id")

    if request_id is not None and not method:
        # A response to one of *our* requests: the only ones are approvals.
        try:
            _decisions[int(request_id)] = message.get("result")
        except (TypeError, ValueError):
            pass
        return

    if request_id is None:
        if method == "initialized":
            _log("handshake finished")
        return

    _record(method, params)
    if os.environ.get("FAKE_CODEX_GARBAGE"):
        # A banner, a progress bar, a stray print: none of it is JSON-RPC.
        with _lock:
            sys.stdout.write("not json at all\n[####] 42%\n")
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "method": "who/knows", "params": []}) + "\n")
            sys.stdout.flush()

    if method == "initialize":
        _result(
            request_id,
            {
                "serverInfo": {"name": "fake-codex-app-server", "version": VERSION},
                "capabilities": {"experimentalApi": True},
            },
        )
        return
    if method == "account/read":
        _result(request_id, {"account": _account(), "requiresOpenaiAuth": True})
        return
    if method == "account/login/start":
        _login_start(request_id, params)
        return
    if method == "account/login/cancel":
        login_id = str(params.get("loginId") or "")
        _state["cancelled"].add(login_id)
        _result(request_id, {})
        return
    if method == "account/logout":
        if os.environ.get("FAKE_CODEX_NO_LOGOUT"):
            _error(request_id, -32601, "method not found: account/logout")
            return
        _state["signed_in"] = False
        _store_sign_in(False)
        _result(request_id, {})
        _notify("account/updated", {"authMode": None, "planType": None})
        return
    if method == "model/list":
        _result(request_id, {"data": MODELS, "nextCursor": None})
        return
    if method in ("thread/start", "thread/resume"):
        if method == "thread/resume":
            thread_id = str(params.get("threadId") or "thr_resumed")
            if thread_id.startswith("gone"):  # a thread this Codex no longer has
                _error(request_id, -32602, f"no such thread: {thread_id}")
                return
        else:
            _state["threads"] += 1
            thread_id = f"thr_{_state['threads']:04d}"
        _result(request_id, {"thread": {"id": thread_id}})
        return
    if method == "turn/start":
        _state["turns"] += 1
        turn_id = f"turn_{_state['turns']:04d}"
        thread_id = str(params.get("threadId") or "thr_0001")
        time.sleep(float(os.environ.get("FAKE_CODEX_TURN_START_DELAY") or 0))
        _result(request_id, {"turn": {"id": turn_id, "status": "inProgress"}})
        threading.Thread(
            target=_run_turn, args=(thread_id, turn_id, _prompt_of(params)), daemon=True
        ).start()
        return
    if method == "turn/interrupt":
        if not params.get("turnId"):
            _error(request_id, -32602, "missing field `turnId`")
            return
        _notify(
            "turn/completed",
            {
                "threadId": str(params.get("threadId") or ""),
                "turn": {"id": str(params.get("turnId") or ""), "status": "interrupted", "error": None},
            },
        )
        _result(request_id, {})
        return
    _error(request_id, -32601, f"method not found: {method}")


def app_server() -> None:
    _state["signed_in"] = _stored_sign_in()
    _log(f"app-server ready ({VERSION}, signed_in={_state['signed_in']})")
    if os.environ.get("FAKE_CODEX_NO_HANDSHAKE"):
        _log("exiting before the handshake on purpose")
        raise SystemExit(3)
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            _log(f"ignoring a non-JSON line: {line[:80]}")
            continue
        if isinstance(message, dict):
            try:
                _handle(message)
            except Exception as exc:  # noqa: BLE001 - a fake must not die on one bad line
                _log(f"handler error: {exc}")
    _log("stdin closed — exiting")


def main() -> None:
    def on_term(signum: int, _frame: Any) -> None:
        _log(f"received signal {signum}, exiting")
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, on_term)
    argv = [arg for arg in sys.argv[1:] if arg]
    if "--version" in argv or "-V" in argv:
        print(VERSION, flush=True)
        return
    if argv and argv[0] == "app-server":
        app_server()
        return
    print(f"fake-codex: unknown command {' '.join(argv) or '(none)'}", file=sys.stderr, flush=True)
    raise SystemExit(2)


if __name__ == "__main__":
    main()
