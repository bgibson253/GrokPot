"""FastAPI application: routers, websocket, startup/shutdown, static frontend."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import ipaddress
from urllib.parse import urlsplit
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, config, db, store
from .channels.manager import manager as channel_manager
from .events import bus
from .routers import (
    agents,
    wallet as wallet_router,
    email as email_router,
    social as social_router,
    effort as effort_router,
    browser as browser_router,
    control as control_router,
    digest as digest_router,
    export as export_router,
    github as github_router,
    importer as importer_router,
    local as local_router,
    memory as memory_router,
    search as search_router,
    templates as templates_router,
    vercel as vercel_router,
    cloudflare as cloudflare_router,
    vision as vision_router,
    workflows as workflows_router,
    approvals as approvals_router,
    channels,
    chat,
    chatgpt as chatgpt_router,
    claude as claude_router,
    checkpoints as checkpoints_router,
    connect,
    cron,
    mcp as mcp_router,
    models,
    projects,
    settings,
    skills as skills_router,
    state,
    system,
    tools as tools_router,
    usage,
)
from .runtime import auto_effort, cli_tools, wallet_tools  # register task tools
from .runtime import approvals, scheduler
from .runtime import browser as browser_runtime
from .runtime import codexserver
from .runtime import custom_tools
from .runtime import digest
from .runtime import importer as importer_runtime
from .runtime import localengine
from .runtime import skills as skills_runtime
from .runtime import vercel as vercel_runtime
from .runtime import workflows
from .runtime.inbox import orchestrator
from .runtime.mcp import manager as mcp_manager
from .runtime.mcp import sync_loop as mcp_sync_loop

log = logging.getLogger("agentdesk")

FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"

CORS_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
]

#: Requests that change something. A browser sends ``Origin`` on all of these.
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# --------------------------------------------------------------------------- #
# API token (v3 §14, Stream B)
# --------------------------------------------------------------------------- #

#: Bind addresses that mean "this machine only" — no token is required on those.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]", "127.0.0.1:0"})

#: Paths that stay reachable without a token: the health probe (the launcher waits on it
#: before the user has a token) and the two Twilio webhooks, which authenticate
#: themselves with a request signature instead. Listed exactly, not by prefix —
#: ``/api/channels/twilio/send`` sends an SMS on the user's account and must stay
#: behind the token.
AUTH_EXEMPT_PATHS = frozenset(
    {
        "/api/health",
        "/api/channels/twilio/sms",
        "/api/channels/twilio/whatsapp",
    }
)

UNAUTHENTICATED_PUBLIC_BIND = (
    "This server is bound to a public address but no api_token is set. "
    "Set one in Settings → General (or run on 127.0.0.1)."
)


def bind_host() -> str:
    """What ``--host`` the process was started with (``__main__`` puts it here)."""
    return (os.environ.get("AGENTDESK_HOST") or "127.0.0.1").strip()


def is_loopback(host: str) -> bool:
    value = (host or "").strip().lower()
    value = value.split("%", 1)[0]  # scoped IPv6, e.g. fe80::1%en0
    if value in LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def auth_exempt(path: str) -> bool:
    return path.rstrip("/") in AUTH_EXEMPT_PATHS or path in AUTH_EXEMPT_PATHS


def check_token(path: str, header: str | None, query_token: str | None = None) -> str | None:
    """``None`` when the request may proceed, else the reason to refuse it with 403.

    Only ``/api/*`` and ``/ws`` are guarded, and only when the server is bound to a
    non-loopback address: a desktop app on 127.0.0.1 has nothing to authenticate.
    """
    if not (path == "/ws" or path.startswith("/api")):
        return None
    if auth_exempt(path):
        return None
    if is_loopback(bind_host()):
        return None
    expected = (config.get_settings().api_token or "").strip()
    if not expected:
        return UNAUTHENTICATED_PUBLIC_BIND
    presented = (query_token or "").strip()
    if header and header.lower().startswith("bearer "):
        presented = header[7:].strip() or presented
    elif header:
        presented = header.strip() or presented
    if not presented:
        return "Missing bearer token."
    # Compared as bytes: `compare_digest` raises TypeError on non-ASCII str, and a user
    # is free to paste a token with an accent or an emoji in it.
    if not secrets.compare_digest(presented.encode("utf-8"), expected.encode("utf-8")):
        return "Invalid bearer token."
    return None


def warn_if_exposed(host: str) -> None:
    """Log loudly at startup when the server is public without a token (§14)."""
    if is_loopback(host):
        return
    if (config.get_settings().api_token or "").strip():
        log.warning(
            "GrokPot is bound to %s — every /api and /ws request must send "
            "'Authorization: Bearer <api_token>'.",
            host,
        )
        return
    log.error(
        "GrokPot is bound to %s with no api_token set. Every request will be refused "
        "with 403 until you set one in Settings → General.",
        host,
    )


def _authority(host: str) -> tuple[str, int | None] | None:
    if not host or any(c.isspace() for c in host) or any(c in host for c in "/\\?#@,"):
        return None
    try:
        parsed = urlsplit("//" + host)
        name, port = parsed.hostname, parsed.port
        if not name or host.endswith(":"):
            return None
        # Reject ambiguous unbracketed IPv6 and malformed DNS names.
        if ":" in name:
            ipaddress.IPv6Address(name)
        elif not all(part and all(c.isascii() and (c.isalnum() or c == "-") for c in part)
                     for part in name.split(".")):
            return None
        return name.lower(), port
    except ValueError:
        return None


def allowed_host(host: str) -> bool:
    parsed = _authority(host)
    if parsed is None:
        return False
    name, _ = parsed
    bound = bind_host().lower().strip("[]")
    if name in {"127.0.0.1", "localhost", "::1", bound}:
        return True
    # A wildcard bind cannot enumerate deployment DNS names. Token auth remains mandatory.
    return bound in {"0.0.0.0", "::"}


def allowed_origin(origin: str, host: str) -> bool:
    if not allowed_host(host):
        return False
    if origin in CORS_ORIGINS:
        return True
    try:
        parsed = urlsplit(origin)
        if parsed.scheme not in {"http", "https"} or parsed.path or parsed.query or parsed.fragment:
            return False
        authority = _authority(parsed.netloc)
        target = _authority(host)
        if authority is None or target is None:
            return False
        default = 443 if parsed.scheme == "https" else 80
        return (authority[0], authority[1] or default) == (target[0], target[1] or default)
    except ValueError:
        return False


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    config.load_settings(force=True)
    try:
        db.init()
    except Exception:
        log.exception("Schema initialization failed; serving diagnostics only")
        yield
        return
    bus.bind_loop(asyncio.get_running_loop())
    core = await db.run_db(store.ensure_core_agents)
    log.info(
        "GrokPot ready — data dir %s, concierge #%s, administrator #%s",
        config.data_dir(),
        core["concierge"]["id"],
        core["administrator"]["id"],
    )
    from .runtime.control import settle_orphaned_tasks
    queued = await settle_orphaned_tasks()
    scheduler.service.start()
    await asyncio.to_thread(scheduler.service.sync_all)
    await digest.sync_async()  # v3 §13 (Stream B): (re)register the __digest__ job
    # v3.6 §27.2: the wf-<id> timers of every approved workflow schedule, and any run
    # the last process left mid-flight.
    settled = await workflows.settle_orphaned_runs()
    registered = await workflows.sync_schedules()
    log.info(
        "Workflow schedules ready — %s registered, %s stale run(s) closed",
        len(registered),
        len(settled),
    )
    warn_if_exposed(bind_host())  # v3 §14 (Stream B)

    # --- Skills (v2.1): seed the starters on first run, then sync the folder --
    synced = await asyncio.to_thread(skills_runtime.startup)
    log.info(
        "Skills ready — folder %s (seeded %s, added %s, updated %s, removed %s)",
        skills_runtime.skills_root(),
        synced.get("seeded", 0),
        synced.get("added", 0),
        synced.get("updated", 0),
        synced.get("removed", 0),
    )

    # --- Custom tools (v3.1 §19, v3.2 §22): seed the examples, sync the folder,
    # migrate any tool.json left from v3.1, register ------------------------------
    tools_synced = await asyncio.to_thread(custom_tools.startup)
    log.info(
        "Custom tools ready — folder %s (seeded %s, added %s, updated %s, migrated %s, registered %s)",
        custom_tools.tools_root(),
        tools_synced.get("seeded", 0),
        tools_synced.get("added", 0),
        tools_synced.get("updated", 0),
        tools_synced.get("migrated", 0),
        ", ".join(tools_synced.get("registered") or []) or "none",
    )

    # --- Stream B: channels, MCP servers, approval expiry -------------------
    await channel_manager.start_all()
    await mcp_manager.start_all()
    background = [
        asyncio.create_task(approvals.expiry_loop(), name="approval-expiry"),
        asyncio.create_task(mcp_sync_loop(), name="mcp-sync"),
        # v3.8 §30.2: stop the built-in llama-server after `local_idle_stop_minutes`.
        asyncio.create_task(localengine.idle_loop(), name="local-idle-stop"),
        # v3.9 §31.1: warm up the pinned local models in the background — it never
        # blocks startup and never raises (a model that will not start is logged).
        asyncio.create_task(localengine.start_pinned(), name="local-start-pinned"),
    ]
    for task in queued:
        orchestrator.submit(task["id"], task["agent_id"])
    try:
        yield
    finally:
        for task in background:
            task.cancel()
        for task in background:
            with suppress(BaseException):  # draining on shutdown
                await task
        await channel_manager.stop_all()
        await mcp_manager.stop_all()
        await browser_runtime.shutdown()  # v3 §11 (Stream B): close any headless Chromium
        await workflows.shutdown()  # v3.6 §27.2: stop any run still walking its graph
        await localengine.shutdown()  # v3.8 §30.2: the llama-server dies with GrokPot
        await vercel_runtime.shutdown()  # v4.0 §32: stop watching deployments (they carry on at Vercel)
        await importer_runtime.shutdown()  # v4.1 §33: stop any import job still running
        await codexserver.shutdown()  # v5.0 §34.2: the Codex app-server dies with GrokPot
        await scheduler.service.shutdown()
        await orchestrator.shutdown()


def create_app() -> FastAPI:
    app = FastAPI(title="GrokPot", version=__version__, lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def refuse_cross_site_writes(request: Request, call_next: Any) -> Response:
        if request.url.path.startswith("/api") and (len(request.headers.getlist("host")) != 1 or not allowed_host(request.headers.get("host", ""))):
            return JSONResponse({"detail": "Untrusted Host header."}, status_code=403)
        if not db.schema_status()["ok"] and request.url.path.startswith("/api") and request.url.path != "/api/health":
            return JSONResponse({"detail": "Schema unavailable", "schema": db.schema_status()}, status_code=503)
        origin = request.headers.get("origin")
        host = request.headers.get("host") or request.url.netloc
        if request.method in UNSAFE_METHODS and origin and not allowed_origin(origin, host):
            log.warning("refused a %s from origin %s", request.method, origin)
            return JSONResponse(
                {"detail": "Cross-site requests are not allowed."}, status_code=403
            )
        return await call_next(request)

    # --- v3 §14 (Stream B): bearer token when bound to a non-loopback host ---
    @app.middleware("http")
    async def require_api_token(request: Request, call_next: Any) -> Response:
        refusal = check_token(
            request.url.path,
            request.headers.get("authorization"),
            request.query_params.get("token"),
        )
        if refusal is not None:
            log.warning("refused %s %s: %s", request.method, request.url.path, refusal)
            return JSONResponse({"detail": refusal}, status_code=403)
        return await call_next(request)

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        if request.url.path.startswith("/api"):
            response.headers.setdefault("Cache-Control", "no-store")
        if request.url.path in {"/", "/index.html"}:
            host = request.headers.get("host", "")
            websocket_sources = f" ws://{host} wss://{host}" if _authority(host) else ""
            response.headers.setdefault("Content-Security-Policy", (
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: blob: https: http:; font-src 'self' data:; "
                f"connect-src 'self'{websocket_sources}; media-src 'self' blob: data:; "
                "object-src 'none'; frame-src 'none'; base-uri 'none'; "
                "form-action 'none'; frame-ancestors 'none'"
            ))
        return response

    for module in (
        state,
        chat,
        projects,
        agents,
        wallet_router,
        email_router,
        social_router,
        effort_router,
        cron,
        settings,
        channels,
        models,
        usage,
        approvals_router,
        mcp_router,
        skills_router,
        connect,
        system,
        memory_router,
        search_router,
        control_router,
        export_router,
        templates_router,
        vision_router,
        browser_router,
        digest_router,
        tools_router,
        github_router,
        workflows_router,
        checkpoints_router,
        local_router,
        vercel_router,
        cloudflare_router,
        importer_router,
        chatgpt_router,
        claude_router,
    ):
        app.include_router(module.router)

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        if len(websocket.headers.getlist("host")) != 1 or not allowed_host(websocket.headers.get("host", "")):
            await websocket.close(code=1008)
            return
        origin = websocket.headers.get("origin")
        host = websocket.headers.get("host") or websocket.url.netloc
        if origin and not allowed_origin(origin, host):
            # Browsers do not apply same-origin rules to websockets; do it here.
            log.warning("refused a websocket from origin %s", origin)
            await websocket.close(code=1008)
            return
        # v3 §14: HTTP middleware never sees a websocket handshake, so check here too.
        # A browser cannot set headers on a WebSocket, hence `?token=`.
        refusal = check_token(
            "/ws",
            websocket.headers.get("authorization"),
            websocket.query_params.get("token"),
        )
        if refusal is not None:
            log.warning("refused a websocket: %s", refusal)
            await websocket.close(code=1008)
            return
        if not db.schema_status()["ok"]:
            await websocket.close(code=1013)
            return
        await websocket.accept()
        queue = bus.subscribe()
        try:
            snapshot = await db.run_db(store.build_state)
            await websocket.send_json({"type": "state_snapshot", "state": snapshot})
            sender = asyncio.create_task(_pump(websocket, queue))
            reader = asyncio.create_task(_drain(websocket))
            done, pending = await asyncio.wait({sender, reader}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in pending:
                with suppress(BaseException):
                    await task
            for task in done:
                exc = task.exception()
                if exc is not None and not _is_disconnect(exc):
                    raise exc
        except (WebSocketDisconnect, ConnectionError):
            pass
        finally:
            bus.unsubscribe(queue)

    if FRONTEND_DIST.is_dir():
        # Mounted last so /api/* and /ws win.
        app.mount("/", StaticFiles(directory=str(FRONTEND_DIST), html=True), name="frontend")
    else:
        log.info("No built frontend at %s — serving the API only.", FRONTEND_DIST)

    return app


def _is_disconnect(exc: BaseException) -> bool:
    """True for the many ways "the browser tab went away" surfaces mid-broadcast.

    A client can close between two ``send_json`` calls, and Starlette/anyio then raise
    a ``RuntimeError``/``ClosedResourceError`` rather than ``WebSocketDisconnect`` — none
    of which is worth a traceback in the log.
    """
    if isinstance(
        exc,
        WebSocketDisconnect | ConnectionError | ClosedResourceError | BrokenResourceError | EndOfStream,
    ):
        return True
    if isinstance(exc, RuntimeError):
        message = str(exc).lower()
        return "close message" in message or "disconnect" in message or "websocket" in message
    return False


async def _pump(websocket: WebSocket, queue: asyncio.Queue) -> None:
    while True:
        event = await queue.get()
        await websocket.send_json(event)


async def _drain(websocket: WebSocket) -> None:
    """Read (and ignore) client frames so disconnects are noticed promptly."""
    while True:
        await websocket.receive_text()


app = create_app()
