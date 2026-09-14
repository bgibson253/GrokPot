"""Bounded, version-checked access to the project's canonical workspace document."""
from __future__ import annotations

import hashlib
import os
import stat
import tempfile
import threading
from pathlib import Path

from fastapi import HTTPException

MAX_BYTES = 2 * 1024 * 1024
_lock = threading.Lock()


def _path(workspace: str) -> Path:
    if not workspace or not Path(workspace).is_dir():
        raise HTTPException(409, 'The project workspace is unavailable.')
    root = Path(workspace).resolve()
    path = root / 'PROJECT.md'
    if path.is_symlink():
        raise HTTPException(409, 'PROJECT.md must be a regular workspace file, not a symbolic link.')
    return path


def _read(path: Path) -> dict:
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise HTTPException(409, 'PROJECT.md must be a regular file.')
        with path.open('rb') as stream:
            raw = stream.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return {'content': '', 'version': None, 'exists': False}
    if len(raw) > MAX_BYTES:
        raise HTTPException(413, 'PROJECT.md exceeds the 2 MB editor limit.')
    return {'content': raw.decode('utf-8'), 'version': hashlib.sha256(raw).hexdigest(), 'exists': True}


def document(workspace: str, content: str | None = None, version: str | None = None) -> dict:
    with _lock:
        temporary = None
        try:
            path = _path(workspace)
            current = _read(path)
            if content is None:
                return current
            if current['version'] != version:
                raise HTTPException(409, 'PROJECT.md changed since it was loaded. Copy your edits, then cancel and refresh before saving again.')
            raw = content.encode('utf-8')
            if len(raw) > MAX_BYTES:
                raise HTTPException(413, 'PROJECT.md exceeds the 2 MB editor limit.')
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.project-md-', delete=False) as stream:
                temporary = stream.name
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            if path.exists():
                os.chmod(temporary, path.stat().st_mode & 0o777)
            # Recheck after preparing the replacement to detect intervening agent writes.
            if _path(workspace) != path or _read(path)['version'] != version:
                raise HTTPException(409, 'PROJECT.md changed while saving. Copy your edits and refresh.')
            os.replace(temporary, path)
            return {'content': content, 'version': hashlib.sha256(raw).hexdigest(), 'exists': True}
        except (OSError, UnicodeError) as exc:
            raise HTTPException(409, 'PROJECT.md could not be read or saved as a UTF-8 file.') from exc
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)
