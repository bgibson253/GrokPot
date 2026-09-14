"""Host-side helpers: open a URL in the default browser of the machine running the
backend, report the shell sandbox, and stream a backup of the data directory."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import sys
import tempfile
import webbrowser
import zipfile
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from .. import config
from ..runtime import sandbox

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/system", tags=["system"])

#: Folders inside the data dir that a backup skips unless asked for.
HEAVY_DIRS = ("workspaces",)

#: Never worth backing up: caches, sqlite side files, the venv of a skill script.
SKIP_NAMES = frozenset({"__pycache__", ".git", "node_modules", ".venv", ".DS_Store"})

BACKUP_CHUNK = 256 * 1024


def _open(url: str) -> bool:
    """Open ``url`` in the user's default browser; True when a launcher accepted it."""
    if sys.platform == "darwin":
        try:
            subprocess.run(["open", url], check=True, timeout=10)
            return True
        except Exception as exc:  # pragma: no cover - platform dependent
            log.warning("`open %s` failed: %s", url, exc)
    elif sys.platform.startswith("win"):
        try:
            subprocess.run(["cmd", "/c", "start", "", url], check=True, timeout=10)
            return True
        except Exception as exc:  # pragma: no cover - platform dependent
            log.warning("start %s failed: %s", url, exc)
    try:
        return bool(webbrowser.open(url, new=2))
    except Exception as exc:  # pragma: no cover
        log.warning("webbrowser.open(%s) failed: %s", url, exc)
        return False


@router.post("/open")
async def open_url(body: dict[str, Any] | None = None) -> dict[str, Any]:
    url = str((body or {}).get("url") or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Only http(s) URLs can be opened.")
    ok = await asyncio.to_thread(_open, url)
    return {"ok": ok, "url": url}


@router.get("/sandbox")
async def sandbox_status() -> dict[str, Any]:
    """Is the docker sandbox usable, and which backend is actually in force (v3 §7)."""
    return await sandbox.probe()


# --------------------------------------------------------------------------- #
# Backup (v3 §9)
# --------------------------------------------------------------------------- #


def _backup_members(root: Path, workspaces: bool) -> list[tuple[Path, str]]:
    """``[(absolute path, name inside the zip)]`` for everything worth keeping."""
    members: list[tuple[Path, str]] = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        parts = relative.parts
        if any(part in SKIP_NAMES for part in parts):
            continue
        if not workspaces and parts and parts[0] in HEAVY_DIRS:
            continue
        if path.is_file() and not path.is_symlink():
            members.append((path, str(relative)))
    return members


def write_backup(root: Path, workspaces: bool = False, target: Path | None = None) -> Path:
    """Zip the data directory and return the archive's path.

    Written to disk rather than memory because the skills folder (and, with
    ``?workspaces=1``, everything an agent ever produced) can be large. With no
    ``target`` it lands in a temporary file that the download stream deletes; the
    Administrator's ``backup`` action (v3.1 §20) passes a path under
    ``<data_dir>/backups/`` so the zip survives for the user to find.
    """
    if target is None:
        handle = tempfile.NamedTemporaryFile(prefix="agentdesk-backup-", suffix=".zip", delete=False)
        handle.close()
        target = Path(handle.name)
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path, name in _backup_members(root, workspaces):
            try:
                archive.write(path, name)
            except OSError as exc:  # one unreadable file must not fail the whole backup
                log.warning("skipping %s in the backup: %s", path, exc)
    return target


def _stream(path: Path) -> Iterator[bytes]:
    try:
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(BACKUP_CHUNK)
                if not chunk:
                    return
                yield chunk
    finally:
        path.unlink(missing_ok=True)


@router.get("/backup")
async def backup(workspaces: int = 0) -> StreamingResponse:
    """Zip of the data directory (database, settings, skills). ``?workspaces=1`` adds those."""
    root = config.data_dir()
    if not root.is_dir():  # pragma: no cover - data_dir() creates it
        raise HTTPException(status_code=500, detail="The data directory is missing.")
    archive = await asyncio.to_thread(write_backup, root, bool(workspaces))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    name = f"agentdesk-backup-{stamp}.zip"
    return StreamingResponse(
        _stream(archive),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Content-Length": str(archive.stat().st_size),
        },
    )


@router.post("/shutdown")
async def shutdown() -> dict[str, Any]:
    """Ask this backend to exit (the desktop app uses it to replace a stale instance)."""
    log.warning("shutdown requested over the API")

    def _later() -> None:
        os.kill(os.getpid(), signal.SIGTERM)

    asyncio.get_running_loop().call_later(0.3, _later)
    return {"ok": True}
