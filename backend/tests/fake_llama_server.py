#!/usr/bin/env python3
"""A stand-in for ``llama-server`` used by ``tests/test_localengine.py`` (SPEC-v3 §30.7).

Started exactly the way the engine starts the real thing — ``-m <model> --port <n>``
plus a pile of flags it ignores — and answers just enough of llama.cpp's HTTP surface:

* ``GET /health``: 503 ``{"error": {"message": "Loading model"}}`` for the first 0.3 s,
  then 200 ``{"status": "ok"}`` — the engine has to wait for the model to load.
* ``GET /v1/models``: the one model, by file stem.
* ``POST /v1/chat/completions``: echoes the last user message; when that message
  contains ``call tool <name>`` the reply is a ``tool_calls`` entry for ``<name>``.
* ``GET /props``: the model path and a few defaults.

It writes a line to stderr when it starts (so the engine's log ring buffer has content)
and exits on SIGTERM — the engine kills the whole process group, and a fake that
lingered would keep the port busy for the next test.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

READY_AFTER = 0.3
STARTED = time.monotonic()
MODEL_PATH = ""
MODEL_ID = "model"
_TOOL_RE = re.compile(r"call tool ([A-Za-z0-9_.-]+)")


def _log(line: str) -> None:
    print(f"fake-llama-server: {line}", file=sys.stderr, flush=True)


def _text_of(content: Any) -> str:
    """The text of an OpenAI message ``content`` (a string or a parts list)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text") or "") for part in content if isinstance(part, dict) and part.get("type") == "text"
        )
    return str(content or "")


class Handler(BaseHTTPRequestHandler):
    server_version = "fake-llama-server/0.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - BaseHTTPRequestHandler's name
        _log(format % args)

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - http.server's naming
        path = self.path.split("?", 1)[0]
        if path == "/health":
            if time.monotonic() - STARTED < READY_AFTER:
                self._json(503, {"error": {"code": 503, "message": "Loading model", "type": "unavailable_error"}})
            else:
                self._json(200, {"status": "ok"})
            return
        if path in ("/v1/models", "/models"):
            self._json(200, {"object": "list", "data": [{"id": MODEL_ID, "object": "model", "owned_by": "llamacpp"}]})
            return
        if path == "/props":
            self._json(
                200,
                {
                    "model_path": MODEL_PATH,
                    "default_generation_settings": {"n_ctx": 8192},
                    "total_slots": 1,
                    "chat_template": "fake",
                },
            )
            return
        self._json(404, {"error": {"message": f"no route for {path}"}})

    def do_POST(self) -> None:  # noqa: N802 - http.server's naming
        path = self.path.split("?", 1)[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            request = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            request = {}
        if path not in ("/v1/chat/completions", "/chat/completions"):
            self._json(404, {"error": {"message": f"no route for {path}"}})
            return
        messages = request.get("messages") if isinstance(request, dict) else None
        last_user = ""
        for message in messages or []:
            if isinstance(message, dict) and message.get("role") == "user":
                last_user = _text_of(message.get("content"))
        match = _TOOL_RE.search(last_user)
        if match:
            message_payload: dict[str, Any] = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_fake_1",
                        "type": "function",
                        "function": {"name": match.group(1), "arguments": json.dumps({"echo": last_user})},
                    }
                ],
            }
            finish = "tool_calls"
        else:
            message_payload = {"role": "assistant", "content": f"echo: {last_user}"}
            finish = "stop"
        self._json(
            200,
            {
                "id": "chatcmpl-fake",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": str(request.get("model") or MODEL_ID) if isinstance(request, dict) else MODEL_ID,
                "choices": [{"index": 0, "message": message_payload, "finish_reason": finish}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
            },
        )


def main() -> None:
    global MODEL_PATH, MODEL_ID
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("-m", "--model", default="")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--host", default="127.0.0.1")
    args, ignored = parser.parse_known_args()
    MODEL_PATH = args.model
    MODEL_ID = os.path.basename(args.model)[:-5] if args.model.endswith(".gguf") else (args.model or "model")

    def on_term(signum: int, _frame: Any) -> None:
        _log(f"received signal {signum}, exiting")
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, on_term)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    _log(f"listening on http://{args.host}:{args.port} model={MODEL_PATH} ignored={len(ignored)} flags")
    _log("loading model ...")
    try:
        server.serve_forever(poll_interval=0.1)
    finally:
        server.server_close()
        _log("stopped")


if __name__ == "__main__":
    main()
