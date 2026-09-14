"""Claude (subscription) via the Claude Code CLI — status, install, models.

Thin calls into :mod:`agentdesk.runtime.claudecode`. There is no browser sign-in to
drive here: Claude Code's own ``/login`` (or ``claude setup-token`` pasted into
Settings) is the sign-in, and the card tells the user which to run.
"""

from __future__ import annotations

from typing import Any, NoReturn

from fastapi import APIRouter, HTTPException

from ..runtime import claudecode

router = APIRouter(prefix="/api/claude", tags=["claude"])


def _refuse(exc: claudecode.ClaudeError) -> NoReturn:
    raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.get("/status")
async def claude_status(refresh: bool = False) -> dict[str, Any]:
    """``ClaudeStatus``: installed, version, SDK present, signed in (how), plan. Never fails."""
    return await claudecode.status(refresh=refresh)


@router.post("/recheck")
async def claude_recheck() -> dict[str, Any]:
    """Forget the cached version/sign-in and read them again (after `/login` in a terminal)."""
    return await claudecode.status(refresh=True)


@router.post("/install")
async def claude_install() -> dict[str, Any]:
    """Install Claude Code in the background (``npm install -g @anthropic-ai/claude-code``)."""
    try:
        return await claudecode.install()
    except claudecode.ClaudeError as exc:
        _refuse(exc)


@router.get("/models")
async def claude_models() -> list[dict[str, Any]]:
    try:
        return claudecode.models()
    except claudecode.ClaudeError as exc:
        _refuse(exc)


@router.post("/test")
async def claude_test() -> dict[str, Any]:
    """Raw diagnostics: version, `auth status` output, and one tool-less turn. Never fails."""
    return await claudecode.diagnose()


@router.post("/signin")
async def claude_signin() -> dict[str, Any]:
    """Start Claude Code's sign-in: ``{mode: "browser", auth_url}`` to open, or
    ``{mode: "terminal"}`` when a Terminal window was opened with the command."""
    try:
        return await claudecode.login_start()
    except claudecode.ClaudeError as exc:
        _refuse(exc)


@router.post("/signin/cancel")
async def claude_signin_cancel() -> dict[str, Any]:
    return await claudecode.login_cancel()


@router.post("/signout")
async def claude_signout() -> dict[str, Any]:
    try:
        return await claudecode.logout()
    except claudecode.ClaudeError as exc:
        _refuse(exc)


@router.post("/signin/code")
async def claude_signin_code(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Paste the code the browser page showed: ``{code}`` → the fresh status."""
    try:
        return await claudecode.login_code(str((body or {}).get("code") or ""))
    except claudecode.ClaudeError as exc:
        _refuse(exc)
