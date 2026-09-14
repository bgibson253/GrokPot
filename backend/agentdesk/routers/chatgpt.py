"""v5.0 §34.4: Sign in with ChatGPT — the Codex app-server (status, sign-in, models).

Every endpoint is a thin call into :mod:`agentdesk.runtime.codexserver` (the router, the
``chatgpt`` provider and model discovery all share that one singleton); a
:class:`~agentdesk.runtime.codexserver.CodexError` carries the HTTP status it should
become. Nothing here ever sees a credential: the sign-in happens in the browser and
lands in Codex's own store, so the flow GrokPot drives is only "start", "cancel",
"who is signed in", "sign out".

The sign-in returns the moment Codex hands over a URL — completion arrives over the
websocket as ``chatgpt_status``, because the user is in their browser by then. An
install streams ``codex_install {status, line}`` the same way.
"""

from __future__ import annotations

from typing import Any, NoReturn

from fastapi import APIRouter, HTTPException

from ..runtime import codexserver

router = APIRouter(prefix="/api/chatgpt", tags=["chatgpt"])


def _refuse(exc: codexserver.CodexError) -> NoReturn:
    raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


def _flag(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


@router.get("/status")
async def chatgpt_status() -> dict[str, Any]:
    """``ChatGPTStatus``: installed, signed in, plan, models, and what is in flight.

    Never fails — "Codex is missing" and "this version is too old" are answers, not
    errors, and the card is what tells the user how to fix either.
    """
    return await codexserver.status()


@router.post("/signin")
async def chatgpt_signin(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Start the sign-in and return at once: ``{login_id, auth_url | verification_url+user_code}``.

    The UI opens ``auth_url`` in the real browser; ``{"device": true}`` asks for the
    device-code flow instead (a machine with no browser, or a stubborn one).
    """
    try:
        return await codexserver.login_start(device=_flag((body or {}).get("device")))
    except codexserver.CodexError as exc:
        _refuse(exc)


@router.post("/signin/cancel")
async def chatgpt_signin_cancel(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Cancel the sign-in in flight. Idempotent: cancelling nothing is ``{ok: true}``."""
    try:
        return await codexserver.login_cancel(str((body or {}).get("login_id") or ""))
    except codexserver.CodexError as exc:
        _refuse(exc)


@router.post("/signout")
async def chatgpt_signout() -> dict[str, Any]:
    """Sign out of ChatGPT in Codex → the fresh ``ChatGPTStatus``.

    400 with the ``codex logout`` hint when this Codex version cannot do it from here.
    """
    try:
        return await codexserver.logout()
    except codexserver.CodexError as exc:
        _refuse(exc)


@router.post("/install")
async def chatgpt_install() -> dict[str, Any]:
    """Install Codex in the background (``npm install -g @openai/codex``) → ``{ok, started}``.

    409 while an install is already running, 400 when ``npm`` is not on PATH. Progress
    streams over the websocket as ``codex_install``.
    """
    try:
        return await codexserver.install()
    except codexserver.CodexError as exc:
        _refuse(exc)


@router.get("/models")
async def chatgpt_models() -> list[dict[str, Any]]:
    """``model/list`` as ``[ModelInfo]`` — the models this subscription may use."""
    try:
        return await codexserver.models()
    except codexserver.CodexError as exc:
        _refuse(exc)


@router.post("/restart")
async def chatgpt_restart() -> dict[str, Any]:
    """Respawn the app-server (after updating Codex) → the fresh ``ChatGPTStatus``."""
    try:
        return await codexserver.restart()
    except codexserver.CodexError as exc:
        _refuse(exc)
