"""Browser endpoints (v3 §11): availability and the optional Playwright install.

Importing this module is also what registers the ``browser`` tool on the toolkit.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from ..runtime import browser

router = APIRouter(prefix="/api", tags=["browser"])


@router.get("/browser/status")
async def browser_status(force: bool = False) -> dict[str, Any]:
    """``{available, reason, install_cmd, …}`` — never raises, even with no Playwright."""
    state = await browser.status(force=force)
    state["installing"] = browser.installing()
    return state


@router.post("/browser/install")
async def browser_install() -> dict[str, Any]:
    """Install Playwright + Chromium in the background.

    Progress streams over the websocket as ``browser_install {status, line}`` with
    ``status`` in ``started | running | done | failed``.
    """
    state = await browser.status()
    if state["available"]:
        return {**state, "started": False, "reason": "Playwright and Chromium are already installed."}
    started = await browser.install()
    if not started.get("started"):
        raise HTTPException(status_code=409, detail=started.get("reason") or "Install already running.")
    return {**state, **started, "installing": browser.installing()}


@router.post("/browser/close")
async def browser_close() -> dict[str, Any]:
    """Close every open browser session (a manual escape hatch for the Safety tab)."""
    closed = await browser.close_all()
    return {"closed": closed}
