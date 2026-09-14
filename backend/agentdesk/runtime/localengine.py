"""Built-in local models (SPEC-v3 §30, §31): the llama.cpp engine manager.

GrokPot can run GGUF models itself. This module is the module-level singleton
behind the ``local`` provider and ``/api/local`` (like ``runtime/browser.py``): it
downloads **llama-server** — llama.cpp's OpenAI-compatible HTTP server — for this
machine, downloads models from Hugging Face into GrokPot's own folder, and runs a
**pool** of server processes on demand — one per model, each on its own port, kept
within a memory budget (§31), so several agents on different local models answer at
the same time. Ollama and LM Studio stay separate providers; nothing else has to be
installed.

All state lives in memory plus three small JSON files (``engine.json`` next to the
downloaded binary, ``local_pins.json`` with the models to keep loaded, and the
``local_*`` settings). Every HTTP transfer — the GitHub release JSON, the engine zip,
the model files — goes through one seam, :func:`open_stream`, so the tests fake GitHub
and Hugging Face without any network. Nothing that runs in the background (an install,
a download, the pinned models starting) ever lets an exception escape: it lands in the
state as ``status: "error"`` and is published over the websocket (``engine_install`` /
``model_download`` / ``local_server`` / ``local_pool`` events).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import threading
import time
import zipfile
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from .. import config
from ..events import bus

log = logging.getLogger("agentdesk.localengine")

RELEASES_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases"
RELEASES_PAGE = "https://github.com/ggml-org/llama.cpp/releases"
SERVER_DOCS = "https://github.com/ggml-org/llama.cpp/tree/master/tools/server"
HF_FILE_URL = "https://huggingface.co/{repo}/resolve/main/{file}"
HF_REPO_URL = "https://huggingface.co/{repo}"
USER_AGENT = "GrokPot (local models)"

BINARY_NAME = "llama-server"
ENGINE_JSON = "engine.json"
GGUF_SUFFIX = ".gguf"
MMPROJ_SUFFIX = ".mmproj.gguf"
PART_SUFFIX = ".part"

#: Seconds a freshly started server gets to answer ``/health`` with 200 (a large
#: model on a slow disk takes a while to load). Not a setting: §30.3 lists none for it.
START_TIMEOUT = 180.0
HEALTH_INTERVAL = 0.5
HEALTH_TIMEOUT = 2.0
#: SIGTERM, then SIGKILL after this many seconds.
STOP_GRACE = 10.0
#: How often the idle loop looks at ``last_used_at``.
IDLE_CHECK_SECONDS = 15.0
#: Progress events go out at most this often (plus on every state change).
PROGRESS_INTERVAL = 0.5
#: Server log lines are published at most this often.
LOG_EVENT_INTERVAL = 0.25
LOG_LINES = 200
CHUNK_SIZE = 256 * 1024
DOWNLOAD_TIMEOUT = httpx.Timeout(connect=20.0, read=120.0, write=30.0, pool=20.0)
#: RAM and the GPU do not change while the process runs; the probe shells out.
HARDWARE_TTL = 3600.0

#: Where llama.cpp publishes prebuilt zips, by ``(os, arch)`` — see :func:`asset_patterns`.
ASSET_PATTERNS: dict[tuple[str, str], tuple[str, ...]] = {
    ("macos", "arm64"): ("macos-arm64",),
    ("macos", "x64"): ("macos-x64",),
    ("linux", "x64"): ("ubuntu-x64",),
    ("linux", "arm64"): ("ubuntu-arm64",),
    ("windows", "x64"): ("win-cpu-x64", "win-avx2-x64", "win-x64"),
}

#: Catalog tags that carry over to the provider's model list.
CAPABILITY_TAGS: tuple[str, ...] = ("tools", "reasoning", "coder", "vision")


class LocalError(RuntimeError):
    """A refusal with the HTTP status the router hands straight through."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _monotonic() -> float:
    """The clock the idle loop and the throttles read (tests monkeypatch this)."""
    return time.monotonic()


def size_label(size_bytes: int | None) -> str:
    """``4.7 GB`` / ``808 MB`` — decimal units, the way Hugging Face shows them."""
    if not size_bytes or size_bytes <= 0:
        return "?"
    if size_bytes >= 1_000_000_000:
        return f"{size_bytes / 1_000_000_000:.1f} GB"
    if size_bytes >= 1_000_000:
        return f"{size_bytes / 1_000_000:.0f} MB"
    return f"{size_bytes / 1000:.0f} KB"


def _spawn(coro: Any, name: str) -> asyncio.Task[Any]:
    """A fire-and-forget task kept alive by a strong reference (see ``connect._spawn``)."""
    task = asyncio.create_task(coro, name=name)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


_background: set[asyncio.Task[Any]] = set()


# --------------------------------------------------------------------------- #
# Folders
# --------------------------------------------------------------------------- #


def _folder(setting: str, default_name: str) -> Path:
    path = Path(setting).expanduser() if setting else config.data_dir() / default_name
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:  # an unwritable override: report through the listings, not a 500
        log.warning("cannot create %s: %s", path, exc)
    return path


def engine_dir() -> Path:
    """``settings.local_engine_dir`` or ``<data_dir>/engine`` (created on demand)."""
    return _folder((config.get_settings().local_engine_dir or "").strip(), "engine")


def models_dir() -> Path:
    """``settings.local_models_dir`` or ``<data_dir>/models`` (created on demand)."""
    return _folder((config.get_settings().local_models_dir or "").strip(), "models")


def base_url() -> str:
    """The OpenAI-compatible base URL of the pool's **first** port (``local_port``).

    The provider's static getter (and the catalog's ``_base_url_for``) use it; a chat
    call goes to the URL :func:`ensure_model` returns — the instance's own port.
    """
    return f"http://127.0.0.1:{int(config.get_settings().local_port or 11435)}/v1"


def _root_url(port: int | None = None) -> str:
    return f"http://127.0.0.1:{int(port or config.get_settings().local_port or 11435)}"


# --------------------------------------------------------------------------- #
# Platform + release assets
# --------------------------------------------------------------------------- #


def platform_info() -> dict[str, str]:
    """``{os: macos|linux|windows, arch: arm64|x64|<other>}`` for this machine."""
    system = platform.system().lower()
    os_name = {"darwin": "macos", "linux": "linux", "windows": "windows"}.get(system, system or "unknown")
    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        arch = "arm64"
    elif machine in ("x86_64", "amd64", "x64"):
        arch = "x64"
    else:
        arch = machine or "unknown"
    if os_name == "macos" and arch == "x64" and _rosetta():
        # An Intel Python on an Apple Silicon Mac: the native arm64 build is the one
        # with Metal, and it runs fine next to a translated Python.
        arch = "arm64"
    return {"os": os_name, "arch": arch}


def _rosetta() -> bool:
    """Whether this (x86_64) process is being translated on an Apple Silicon Mac."""
    try:
        out = subprocess.run(  # noqa: S603 - fixed argv
            ["sysctl", "-n", "sysctl.proc_translated"], capture_output=True, text=True, timeout=5, check=False
        )
    except Exception:  # noqa: BLE001 - cosmetic
        return False
    return out.stdout.strip() == "1"


def asset_patterns(info: dict[str, str] | None = None) -> list[str]:
    """The ``bin-<pattern>`` fragments a release asset must carry for this platform, in order."""
    current = info or platform_info()
    return list(ASSET_PATTERNS.get((current["os"], current["arch"]), ()))


def asset_matches(name: str, pattern: str) -> bool:
    """A release zip for this platform: ``llama-b<build>-bin-<platform>.zip``, never ``cudart-…``."""
    lowered = (name or "").lower()
    return lowered.endswith(".zip") and not lowered.startswith("cudart-") and f"bin-{pattern}" in lowered


def pick_asset(assets: list[dict[str, Any]], patterns: list[str]) -> dict[str, Any] | None:
    for pattern in patterns:
        for asset in assets:
            if isinstance(asset, dict) and asset_matches(str(asset.get("name") or ""), pattern):
                return asset
    return None


# --------------------------------------------------------------------------- #
# The HTTP seam
# --------------------------------------------------------------------------- #


class _StreamBody:
    """An async byte iterator that also closes the response and client behind it."""

    def __init__(self, client: httpx.AsyncClient, response: httpx.Response) -> None:
        self._client = client
        self._response = response

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._response.aiter_bytes(CHUNK_SIZE)

    async def aclose(self) -> None:
        with suppress(Exception):
            await self._response.aclose()
        with suppress(Exception):
            await self._client.aclose()


async def open_stream(
    url: str, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], AsyncIterator[bytes]]:
    """``(status, lower-cased headers, async byte iterator)`` for a GET of ``url``.

    The single network seam of this module: every download and the GitHub release
    lookup go through it, so the tests replace it with in-memory fakes. Callers close
    the iterator (``aclose``) whether or not they read it.
    """
    client = httpx.AsyncClient(follow_redirects=True, timeout=DOWNLOAD_TIMEOUT)
    try:
        request = client.build_request("GET", url, headers=headers or {})
        response = await client.send(request, stream=True)
    except BaseException:
        await client.aclose()
        raise
    lowered = {str(key).lower(): str(value) for key, value in response.headers.items()}
    return response.status_code, lowered, _StreamBody(client, response)


async def _aclose(body: Any) -> None:
    closer = getattr(body, "aclose", None)
    if callable(closer):
        with suppress(Exception):
            await closer()


async def _fetch_json(url: str, headers: dict[str, str] | None = None) -> Any:
    request_headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    request_headers.update(headers or {})
    status, _headers, body = await open_stream(url, request_headers)
    try:
        chunks: list[bytes] = []
        if status == 200:
            async for chunk in body:
                chunks.append(chunk)
    finally:
        await _aclose(body)
    if status != 200:
        raise LocalError(f"GitHub answered HTTP {status} for {url}", 502)
    try:
        return json.loads(b"".join(chunks).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise LocalError(f"GitHub returned something that is not JSON for {url}: {exc}", 502) from exc


def _content_length(headers: dict[str, str]) -> int | None:
    try:
        value = int(str(headers.get("content-length") or "").strip())
    except ValueError:
        return None
    return value if value >= 0 else None


def _content_range_total(headers: dict[str, str]) -> int | None:
    match = re.search(r"/\s*(\d+)\s*$", str(headers.get("content-range") or ""))
    return int(match.group(1)) if match else None


async def _download_file(
    url: str,
    part: Path,
    *,
    on_progress: Callable[[int, int | None], None] | None = None,
    size_hint: int | None = None,
    not_found: str | None = None,
) -> int:
    """Stream ``url`` into ``part`` — appending after a ``206`` when it already exists.

    Returns the number of bytes on disk when done. A ``.part`` left by an earlier
    attempt is resumed with ``Range: bytes=<n>-``; a server that answers ``200`` to
    that (no range support) restarts the file from scratch.
    """
    part.parent.mkdir(parents=True, exist_ok=True)
    existing = part.stat().st_size if part.exists() else 0
    headers = {"User-Agent": USER_AGENT}
    if existing > 0:
        headers["Range"] = f"bytes={existing}-"
    status, response_headers, body = await open_stream(url, headers)
    try:
        if status == 404:
            raise LocalError(not_found or f"HTTP 404 for {url}", 404)
        if status in (401, 403):
            raise LocalError(
                f"HTTP {status} for {url} — a gated or private repository. Accept its licence on "
                "Hugging Face and download the file yourself, then Import from disk; or pick another "
                "quantisation from an open repository (bartowski, unsloth, ggml-org).",
                502,
            )
        if status == 416 and existing > 0:
            # "Range not satisfiable": the .part already holds the whole file.
            if on_progress:
                on_progress(existing, existing)
            return existing
        if status == 206 and existing > 0:
            mode, done = "ab", existing
            length = _content_length(response_headers)
            total = _content_range_total(response_headers) or (existing + length if length else size_hint)
        elif status == 200:
            mode, done = "wb", 0
            total = _content_length(response_headers) or size_hint
        else:
            raise LocalError(f"HTTP {status} for {url}", 502)
        if on_progress:
            on_progress(done, total)
        with part.open(mode) as handle:
            async for chunk in body:
                if not chunk:
                    continue
                handle.write(chunk)
                done += len(chunk)
                if on_progress:
                    on_progress(done, total)
        return done
    finally:
        await _aclose(body)


# --------------------------------------------------------------------------- #
# Engine: the llama-server binary
# --------------------------------------------------------------------------- #


@dataclass
class Binary:
    """A usable ``llama-server``: how to invoke it and where it came from."""

    argv: list[str]
    source: str  # setting | download | path
    version: str | None
    display: str

    def directory(self) -> Path | None:
        """The folder the executable lives in (``cwd`` and the shared-library path)."""
        candidate = Path(self.argv[0]).expanduser()
        if candidate.is_file():
            return candidate.parent
        found = shutil.which(self.argv[0])
        return Path(found).parent if found else None


@dataclass
class EngineInstall:
    status: str = "resolving"  # resolving | downloading | extracting | done | error
    progress: float = 0.0
    downloaded_bytes: int = 0
    total_bytes: int | None = None
    version: str | None = None
    asset: str | None = None
    url: str | None = None
    error: str | None = None
    started_at: str | None = None
    finished_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "progress": round(self.progress, 4),
            "downloaded_bytes": self.downloaded_bytes,
            "total_bytes": self.total_bytes,
            "version": self.version,
            "asset": self.asset,
            "url": self.url,
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


_install: EngineInstall | None = None
_install_task: asyncio.Task[Any] | None = None
_install_published = 0.0


def _binary_name() -> str:
    return f"{BINARY_NAME}.exe" if os.name == "nt" else BINARY_NAME


def installed_binary_path() -> Path:
    """Where an install puts the executable: ``<engine_dir>/bin/llama-server[.exe]``."""
    return engine_dir() / "bin" / _binary_name()


def read_engine_json() -> dict[str, Any]:
    path = engine_dir() / ENGINE_JSON
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _resolve_binary() -> tuple[Binary | None, str | None]:
    """``(binary, error)`` — the first usable llama-server in §30.2's order.

    ``settings.local_server_binary`` wins (a path, or a full command line); then the
    downloaded ``<engine_dir>/bin/llama-server``; then whatever is on ``PATH``
    (Homebrew's ``brew install llama.cpp``). A setting that names something that does
    not exist is reported as ``error`` rather than silently skipped.
    """
    value = (config.get_settings().local_server_binary or "").strip()
    if value:
        candidate = Path(value).expanduser()
        if candidate.is_file():
            return Binary([str(candidate)], "setting", None, str(candidate)), None
        try:
            argv = shlex.split(value, posix=os.name != "nt")
        except ValueError:
            argv = [value]
        if argv and (Path(argv[0]).expanduser().is_file() or shutil.which(argv[0])):
            return Binary(argv, "setting", None, value), None
        return None, f"local_server_binary points at '{value}', which is not an executable."
    downloaded = installed_binary_path()
    if downloaded.is_file():
        meta = read_engine_json()
        version = str(meta.get("version") or "") or None
        return Binary([str(downloaded)], "download", version, str(downloaded)), None
    found = shutil.which(BINARY_NAME)
    if found:
        return Binary([found], "path", None, found), None
    return None, None


def find_binary() -> Binary | None:
    """The llama-server GrokPot would start, or ``None``."""
    return _resolve_binary()[0]


def engine_available() -> bool:
    return find_binary() is not None


def installing() -> bool:
    return _install_task is not None and not _install_task.done()


def _expected_asset(patterns: list[str]) -> str | None:
    if _install is not None and _install.asset:
        return _install.asset
    stored = read_engine_json().get("asset")
    if stored:
        return str(stored)
    return f"llama-b<build>-bin-{patterns[0]}.zip" if patterns else None


def _no_asset_message(tag: str, names: list[str]) -> str:
    info = platform_info()
    listed = ", ".join(names) if names else "(no assets)"
    return (
        f"No prebuilt llama-server for {info['os']}/{info['arch']} in {tag}: {listed}. "
        "Paste a release asset URL, or point GrokPot at a llama-server you built/installed "
        "(brew install llama.cpp)."
    )


def engine_status() -> dict[str, Any]:
    """``EngineStatus`` (§30.4)."""
    binary, error = _resolve_binary()
    info = platform_info()
    patterns = asset_patterns(info)
    if error is None and _install is not None and _install.status == "error":
        error = _install.error
    if error is None and binary is None and not patterns:
        error = _no_asset_message("a release", [])
    return {
        "installed": binary is not None,
        "source": binary.source if binary else None,
        "binary": binary.display if binary else None,
        "version": binary.version if binary else None,
        "installing": installing(),
        "install": _install.to_dict() if _install is not None else None,
        "platform": info,
        "asset": _expected_asset(patterns),
        "error": error,
    }


def _publish_install(force: bool = False) -> None:
    global _install_published
    if _install is None:
        return
    now = _monotonic()
    if not force and now - _install_published < PROGRESS_INTERVAL:
        return
    _install_published = now
    bus.publish("engine_install", **_install.to_dict())


def _set_install(status: str, **changes: Any) -> None:
    if _install is None:
        return
    _install.status = status
    for key, value in changes.items():
        setattr(_install, key, value)
    _publish_install(force=True)


async def install_engine(url: str | None = None, version: str | None = None) -> dict[str, Any]:
    """Download llama-server for this machine in the background; returns at once.

    ``url`` is the escape hatch (a release asset URL, verbatim — the CUDA/Vulkan
    builds, or a renamed asset); ``version`` picks a release tag instead of ``latest``.
    """
    global _install, _install_task
    if installing():
        raise LocalError("An engine install is already running.", 409)
    _install = EngineInstall(
        status="resolving",
        url=(url or "").strip() or None,
        version=(version or "").strip() or None,
        started_at=_now_iso(),
    )
    _install_task = _spawn(_run_install((url or "").strip(), (version or "").strip()), "local-engine-install")
    _publish_install(force=True)
    return engine_status()


def _tag_from_name(name: str) -> str | None:
    match = re.search(r"\b(b\d{3,6})\b", name)
    return match.group(1) if match else None


async def _resolve_asset(url: str, version: str) -> tuple[str, str, str]:
    """``(asset name, download url, release tag)`` for this platform (or the given URL)."""
    if url:
        name = Path(urlparse(url).path).name or "llama-server.zip"
        return name, url, version or _tag_from_name(name) or "custom"
    api = f"{RELEASES_API}/tags/{version}" if version else f"{RELEASES_API}/latest"
    payload = await _fetch_json(api)
    if not isinstance(payload, dict):
        raise LocalError(f"GitHub returned an unexpected release payload for {api}", 502)
    tag = str(payload.get("tag_name") or version or "latest")
    assets = [asset for asset in payload.get("assets") or [] if isinstance(asset, dict)]
    picked = pick_asset(assets, asset_patterns())
    if picked is None or not picked.get("browser_download_url"):
        raise LocalError(_no_asset_message(tag, [str(a.get("name") or "") for a in assets]), 404)
    return str(picked["name"]), str(picked["browser_download_url"]), tag


def _safe_extract(archive: zipfile.ZipFile, target: Path) -> None:
    """Extract a zip, refusing members that would land outside ``target``."""
    root = target.resolve()
    for member in archive.infolist():
        destination = (root / member.filename).resolve()
        if destination != root and root not in destination.parents:
            raise LocalError(f"{archive.filename} contains an unsafe path: {member.filename}", 502)
    archive.extractall(root)


def _install_archive(archive: Path, tag: str, asset_name: str, url: str) -> Path:
    """Blocking: unzip, find ``llama-server``, move its folder to ``<engine_dir>/bin``."""
    root = engine_dir()
    staging = root / "extract.tmp"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(archive) as zipped:
            _safe_extract(zipped, staging)
    except zipfile.BadZipFile as exc:
        raise LocalError(f"{asset_name} is not a zip archive: {exc}", 502) from exc
    wanted = _binary_name()
    found = next((path for path in staging.rglob(wanted) if path.is_file()), None)
    if found is None:
        shutil.rmtree(staging, ignore_errors=True)
        raise LocalError(f"{asset_name} does not contain {wanted}.", 502)
    target = root / "bin"
    shutil.rmtree(target, ignore_errors=True)
    shutil.move(str(found.parent), str(target))
    shutil.rmtree(staging, ignore_errors=True)
    if os.name != "nt":
        for entry in target.iterdir():
            if entry.is_file():
                with suppress(OSError):
                    entry.chmod(entry.stat().st_mode | 0o755)
    if platform.system() == "Darwin":
        with suppress(Exception):  # best effort: Gatekeeper's quarantine flag
            subprocess.run(  # noqa: S603 - fixed argv, no shell
                ["xattr", "-dr", "com.apple.quarantine", str(target)],
                capture_output=True,
                timeout=30,
                check=False,
            )
    binary = target / wanted
    (root / ENGINE_JSON).write_text(
        json.dumps(
            {
                "version": tag,
                "asset": asset_name,
                "url": url,
                "installed_at": _now_iso(),
                "binary": str(binary),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    with suppress(OSError):
        archive.unlink()
    return binary


async def _run_install(url: str, version: str) -> None:
    install = _install
    if install is None:  # pragma: no cover - always set by install_engine
        return
    try:
        asset_name, download_url, tag = await _resolve_asset(url, version)
        install.asset, install.url, install.version = asset_name, download_url, tag
        _set_install("downloading")
        archive = engine_dir() / "downloads" / asset_name
        part = archive.with_name(archive.name + PART_SUFFIX)

        def progress(done: int, total: int | None) -> None:
            install.downloaded_bytes = done
            install.total_bytes = total
            install.progress = min(1.0, done / total) if total else 0.0
            _publish_install()

        await _download_file(download_url, part, on_progress=progress)
        part.replace(archive)
        _set_install("extracting", progress=1.0)
        current = find_binary()
        if current is not None and current.source == "download":
            await _stop_running_from(installed_binary_path())  # `bin/` is about to be replaced under them
        binary = await asyncio.to_thread(_install_archive, archive, tag, asset_name, download_url)
        log.info("installed llama-server %s at %s", tag, binary)
        _set_install("done", progress=1.0, finished_at=_now_iso())
        await _refresh_provider()
    except asyncio.CancelledError:
        _set_install("error", error="The install was cancelled.", finished_at=_now_iso())
        raise
    except Exception as exc:  # noqa: BLE001 - recorded, never raised out of the task
        message = str(exc) or type(exc).__name__
        log.warning("llama-server install failed: %s", message)
        _set_install("error", error=message, finished_at=_now_iso())


async def remove_engine() -> dict[str, Any]:
    """Delete the downloaded ``bin/`` + ``engine.json`` (never a PATH/setting binary)."""
    global _install
    if installing():
        raise LocalError("Wait for the running install to finish first.", 409)
    binary = find_binary()
    if binary is not None and binary.source == "download":
        await _stop_running_from(installed_binary_path())
    shutil.rmtree(engine_dir() / "bin", ignore_errors=True)
    with suppress(OSError):
        (engine_dir() / ENGINE_JSON).unlink()
    _install = None
    from ..providers import catalog

    catalog.reset_cache()
    return engine_status()


# --------------------------------------------------------------------------- #
# Catalog
# --------------------------------------------------------------------------- #


def _entry(
    entry_id: str,
    name: str,
    repo: str,
    file: str,
    *,
    params: str,
    size_bytes: int,
    family: str,
    tags: tuple[str, ...],
    notes: str,
    min_ram_gb: int,
    recommended: bool = False,
    mmproj: str | None = None,
) -> dict[str, Any]:
    return {
        "id": entry_id,
        "name": name,
        "repo": repo,
        "file": file,
        "mmproj": mmproj,
        "params": params,
        "size_bytes": size_bytes,
        "size_label": size_label(size_bytes),
        "family": family,
        "tags": list(tags),
        "notes": notes,
        "min_ram_gb": min_ram_gb,
        "recommended": recommended,
        "hf_url": HF_REPO_URL.format(repo=repo),
    }


#: The library shown in Settings → Models → Built-in. Q4_K_M unless noted; sizes are
#: approximate. The file names cannot be verified from inside the build sandbox, so a
#: 404 surfaces on the row as a readable error, never as a crash (§30.2).
LOCAL_CATALOG: list[dict[str, Any]] = [
    _entry(
        "llama-3.2-1b",
        "Llama 3.2 1B Instruct",
        "bartowski/Llama-3.2-1B-Instruct-GGUF",
        "Llama-3.2-1B-Instruct-Q4_K_M.gguf",
        params="1B",
        size_bytes=808_000_000,
        family="llama",
        tags=("tools",),
        notes="Tiny and quick — fine for triage and formatting on any laptop.",
        min_ram_gb=4,
    ),
    _entry(
        "llama-3.2-3b",
        "Llama 3.2 3B Instruct",
        "bartowski/Llama-3.2-3B-Instruct-GGUF",
        "Llama-3.2-3B-Instruct-Q4_K_M.gguf",
        params="3B",
        size_bytes=2_020_000_000,
        family="llama",
        tags=("tools",),
        notes="A good small all-rounder with tool calling.",
        min_ram_gb=8,
        recommended=True,
    ),
    _entry(
        "llama-3.1-8b",
        "Llama 3.1 8B Instruct",
        "bartowski/Meta-Llama-3.1-8B-Instruct-GGUF",
        "Meta-Llama-3.1-8B-Instruct-Q4_K_M.gguf",
        params="8B",
        size_bytes=4_920_000_000,
        family="llama",
        tags=("tools",),
        notes="The classic 8B assistant; solid tool calling and long context.",
        min_ram_gb=16,
        recommended=True,
    ),
    _entry(
        "qwen2.5-7b",
        "Qwen2.5 7B Instruct",
        "bartowski/Qwen2.5-7B-Instruct-GGUF",
        "Qwen2.5-7B-Instruct-Q4_K_M.gguf",
        params="7B",
        size_bytes=4_680_000_000,
        family="qwen",
        tags=("tools",),
        notes="Strong general model for agents; reliable tool calls with --jinja.",
        min_ram_gb=16,
        recommended=True,
    ),
    _entry(
        "qwen2.5-coder-7b",
        "Qwen2.5 Coder 7B Instruct",
        "bartowski/Qwen2.5-Coder-7B-Instruct-GGUF",
        "Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf",
        params="7B",
        size_bytes=4_680_000_000,
        family="qwen",
        tags=("tools", "coder"),
        notes="Tuned for code: edits, tests and shell work.",
        min_ram_gb=16,
    ),
    _entry(
        "qwen3-4b",
        "Qwen3 4B",
        "Qwen/Qwen3-4B-GGUF",
        "Qwen3-4B-Q4_K_M.gguf",
        params="4B",
        size_bytes=2_500_000_000,
        family="qwen",
        tags=("tools", "reasoning"),
        notes="Small thinking model with tool calling; punches above its size.",
        min_ram_gb=8,
        recommended=True,
    ),
    _entry(
        "qwen3-8b",
        "Qwen3 8B",
        "Qwen/Qwen3-8B-GGUF",
        "Qwen3-8B-Q4_K_M.gguf",
        params="8B",
        size_bytes=5_030_000_000,
        family="qwen",
        tags=("tools", "reasoning"),
        notes="Qwen3's 8B thinking model — the best local agent model for 16 GB machines.",
        min_ram_gb=16,
    ),
    _entry(
        "gemma-3-4b",
        "Gemma 3 4B it",
        "ggml-org/gemma-3-4b-it-GGUF",
        "gemma-3-4b-it-Q4_K_M.gguf",
        params="4B",
        size_bytes=2_490_000_000,
        family="gemma",
        tags=("tools", "vision"),
        notes="Google's 4B instruct model; sees images once its projector is downloaded.",
        min_ram_gb=8,
        mmproj="mmproj-model-f16.gguf",
    ),
    _entry(
        "phi-4-mini",
        "Phi-4-mini instruct",
        "unsloth/Phi-4-mini-instruct-GGUF",
        "Phi-4-mini-instruct-Q4_K_M.gguf",
        params="3.8B",
        size_bytes=2_490_000_000,
        family="phi",
        tags=("tools",),
        notes="Microsoft's compact reasoning-heavy instruct model.",
        min_ram_gb=8,
    ),
    _entry(
        "mistral-7b-v0.3",
        "Mistral 7B Instruct v0.3",
        "bartowski/Mistral-7B-Instruct-v0.3-GGUF",
        "Mistral-7B-Instruct-v0.3-Q4_K_M.gguf",
        params="7B",
        size_bytes=4_370_000_000,
        family="mistral",
        tags=("tools",),
        notes="Mistral's 7B with native function calling.",
        min_ram_gb=16,
    ),
    _entry(
        "deepseek-r1-distill-qwen-7b",
        "DeepSeek-R1-Distill-Qwen-7B",
        "bartowski/DeepSeek-R1-Distill-Qwen-7B-GGUF",
        "DeepSeek-R1-Distill-Qwen-7B-Q4_K_M.gguf",
        params="7B",
        size_bytes=4_680_000_000,
        family="deepseek",
        tags=("reasoning",),
        notes="Chain-of-thought reasoning distilled into 7B; no tool calling.",
        min_ram_gb=16,
    ),
    _entry(
        "gpt-oss-20b",
        "gpt-oss-20b",
        "ggml-org/gpt-oss-20b-GGUF",
        "gpt-oss-20b-mxfp4.gguf",
        params="20B (MXFP4)",
        size_bytes=12_100_000_000,
        family="gpt-oss",
        tags=("tools", "reasoning"),
        notes="OpenAI's open-weight reasoning model; needs ~16 GB free memory.",
        min_ram_gb=24,
    ),
]


def catalog_entry(entry_id: str) -> dict[str, Any] | None:
    wanted = (entry_id or "").strip().lower()
    return next((dict(entry) for entry in LOCAL_CATALOG if entry["id"] == wanted), None)


def _catalog_by_file() -> dict[str, dict[str, Any]]:
    return {str(entry["file"]): entry for entry in LOCAL_CATALOG}


def hf_file_url(repo: str, file: str) -> str:
    return HF_FILE_URL.format(repo=repo.strip().strip("/"), file=file.strip().lstrip("/"))


def _stem(file_name: str) -> str:
    """``Qwen2.5-7B-Instruct-Q4_K_M.gguf`` → the model id (its stem)."""
    name = file_name
    if name.lower().endswith(GGUF_SUFFIX):
        name = name[: -len(GGUF_SUFFIX)]
    return name


def catalog_payload() -> list[dict[str, Any]]:
    """``GET /api/local/catalog``: the entries plus ``downloaded`` / ``downloading`` / ``fit``."""
    folder = models_dir()
    out: list[dict[str, Any]] = []
    for entry in LOCAL_CATALOG:
        item = dict(entry)
        target = folder / str(entry["file"])
        item["downloaded"] = target.is_file()
        item["downloading"] = _download_for_target(target)
        item["fit"] = fit(int(entry["size_bytes"] or 0))
        out.append(item)
    return out


# --------------------------------------------------------------------------- #
# Downloads
# --------------------------------------------------------------------------- #

DOWNLOAD_KEYS: tuple[str, ...] = (
    "id",
    "status",
    "repo",
    "file",
    "url",
    "target",
    "model_id",
    "catalog_id",
    "progress",
    "downloaded_bytes",
    "total_bytes",
    "speed_bps",
    "eta_seconds",
    "error",
    "started_at",
    "finished_at",
)


@dataclass
class Download:
    id: str
    status: str  # queued | downloading | done | error | cancelled
    repo: str | None
    file: str
    url: str
    target: str
    model_id: str
    catalog_id: str | None
    progress: float = 0.0
    downloaded_bytes: int = 0
    total_bytes: int | None = None
    speed_bps: float | None = None
    eta_seconds: float | None = None
    error: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    last_publish: float = field(default=0.0, repr=False)

    def to_dict(self) -> dict[str, Any]:
        data = {key: getattr(self, key) for key in DOWNLOAD_KEYS}
        data["progress"] = round(float(self.progress or 0.0), 4)
        return data


_downloads: dict[str, Download] = {}
_download_tasks: dict[str, asyncio.Task[Any]] = {}


def downloads() -> list[dict[str, Any]]:
    """Every download this process knows about, oldest first."""
    return [download.to_dict() for download in _downloads.values()]


def get_download(download_id: str) -> dict[str, Any] | None:
    download = _downloads.get(download_id)
    return download.to_dict() if download else None


def _download_for_target(target: Path) -> dict[str, Any] | None:
    for download in _downloads.values():
        if download.status in ("queued", "downloading") and Path(download.target) == target:
            return download.to_dict()
    return None


def _publish_download(download: Download, force: bool = False) -> None:
    now = _monotonic()
    if not force and now - download.last_publish < PROGRESS_INTERVAL:
        return
    download.last_publish = now
    bus.publish("model_download", **download.to_dict())


def _hf_repo_from_url(url: str) -> str | None:
    match = re.match(r"^https?://(?:www\.)?huggingface\.co/([^/]+/[^/]+)/resolve/", url.strip())
    return match.group(1) if match else None


def start_download(
    *,
    catalog_id: str | None = None,
    repo: str | None = None,
    file: str | None = None,
    url: str | None = None,
) -> dict[str, Any]:
    """Queue a model download (``{catalog_id}`` | ``{repo, file}`` | ``{url}``) → ``Download``.

    At most ``local_max_downloads`` run at once; the rest wait as ``queued``. A catalog
    entry with a projector also queues ``<stem>.mmproj.gguf`` next to the model.
    """
    entry: dict[str, Any] | None = None
    size_hint: int | None = None
    catalog_id = (catalog_id or "").strip() or None
    repo = (repo or "").strip().strip("/") or None
    file = (file or "").strip().lstrip("/") or None
    url = (url or "").strip() or None
    if catalog_id:
        entry = catalog_entry(catalog_id)
        if entry is None:
            raise LocalError(f"Unknown catalog entry '{catalog_id}'.", 404)
        repo, file = str(entry["repo"]), str(entry["file"])
        url = hf_file_url(repo, file)
        size_hint = int(entry["size_bytes"] or 0) or None
    elif url:
        file = Path(urlparse(url).path).name
        repo = repo or _hf_repo_from_url(url)
        if not url.lower().startswith(("http://", "https://")):
            raise LocalError("The url must start with http:// or https://.", 400)
    elif repo and file:
        url = hf_file_url(repo, file)
    else:
        raise LocalError("Give a catalog_id, a repo + file, or a url to download.", 400)
    if not file or not file.lower().endswith(GGUF_SUFFIX):
        raise LocalError(f"Only .gguf files can be downloaded (got '{file or url}').", 400)
    if "/" in file or "\\" in file or file.startswith("."):
        raise LocalError(f"'{file}' is not a plain file name.", 400)

    stem = _stem(file)
    download = _queue_download(
        repo=repo,
        file=file,
        url=url,
        target=models_dir() / file,
        model_id=stem,
        catalog_id=entry["id"] if entry else None,
        size_hint=size_hint,
    )
    if entry and entry.get("mmproj"):
        companion = models_dir() / f"{stem}{MMPROJ_SUFFIX}"
        if not companion.is_file() and _download_for_target(companion) is None:
            _queue_download(
                repo=repo,
                file=str(entry["mmproj"]),
                url=hf_file_url(str(repo), str(entry["mmproj"])),
                target=companion,
                model_id=stem,
                catalog_id=entry["id"],
                size_hint=None,
            )
    _pump()
    return download.to_dict()


def _queue_download(
    *,
    repo: str | None,
    file: str,
    url: str,
    target: Path,
    model_id: str,
    catalog_id: str | None,
    size_hint: int | None,
) -> Download:
    if _download_for_target(target) is not None:
        raise LocalError(f"{file} is already downloading.", 409)
    if target.is_file():
        raise LocalError(f"{file} is already in the models folder.", 409)
    download = Download(
        id=secrets.token_hex(4),
        status="queued",
        repo=repo,
        file=file,
        url=url,
        target=str(target),
        model_id=model_id,
        catalog_id=catalog_id,
        total_bytes=size_hint,
    )
    _downloads[download.id] = download
    _publish_download(download, force=True)
    return download


def _pump() -> None:
    """Start queued downloads while fewer than ``local_max_downloads`` are running."""
    limit = max(1, int(config.get_settings().local_max_downloads or 1))
    active = sum(1 for download in _downloads.values() if download.status == "downloading")
    for download in list(_downloads.values()):
        if active >= limit:
            break
        if download.status != "queued" or download.id in _download_tasks:
            continue
        download.status = "downloading"
        download.started_at = _now_iso()
        active += 1
        task = _spawn(_run_download(download), f"local-download-{download.id}")
        _download_tasks[download.id] = task
        task.add_done_callback(lambda done, did=download.id: _download_finished(did))
        _publish_download(download, force=True)


def _download_finished(download_id: str) -> None:
    _download_tasks.pop(download_id, None)
    _pump()


def _not_found_message(download: Download) -> str:
    if download.repo:
        return f"{download.repo} has no file {download.file} — open the repo and use Custom download"
    return f"HTTP 404 for {download.url}"


async def _run_download(download: Download) -> None:
    target = Path(download.target)
    part = target.with_name(target.name + PART_SUFFIX)
    session_started = _monotonic()
    session_base = part.stat().st_size if part.exists() else 0

    def progress(done: int, total: int | None) -> None:
        download.downloaded_bytes = done
        if total:
            download.total_bytes = total
        elapsed = _monotonic() - session_started
        moved = done - session_base
        if elapsed > 0.2 and moved > 0:
            download.speed_bps = moved / elapsed
            remaining = (download.total_bytes or 0) - done
            download.eta_seconds = remaining / download.speed_bps if remaining > 0 else 0.0
        download.progress = min(1.0, done / download.total_bytes) if download.total_bytes else 0.0
        _publish_download(download)

    try:
        size = await _download_file(
            download.url,
            part,
            on_progress=progress,
            size_hint=download.total_bytes,
            not_found=_not_found_message(download),
        )
        part.replace(target)
        download.status = "done"
        download.progress = 1.0
        download.downloaded_bytes = size
        download.total_bytes = download.total_bytes or size
        download.eta_seconds = 0.0
        download.finished_at = _now_iso()
        _publish_download(download, force=True)
        log.info("downloaded %s (%s)", target.name, size_label(size))
        await _refresh_provider()
    except asyncio.CancelledError:
        download.status = "cancelled"
        download.finished_at = _now_iso()
        download.eta_seconds = None
        _publish_download(download, force=True)
        raise
    except Exception as exc:  # noqa: BLE001 - recorded, never raised out of the task
        download.status = "error"
        download.error = str(exc) or type(exc).__name__
        download.finished_at = _now_iso()
        download.eta_seconds = None
        _publish_download(download, force=True)
        log.warning("download of %s failed: %s", download.file, download.error)


async def cancel_download(download_id: str) -> dict[str, Any]:
    """Stop a download; its ``.part`` stays so a retry resumes where it left off."""
    download = _downloads.get((download_id or "").strip())
    if download is None:
        raise LocalError(f"No download '{download_id}'.", 404)
    if download.status == "queued":
        download.status = "cancelled"
        download.finished_at = _now_iso()
        _publish_download(download, force=True)
        _pump()
    elif download.status == "downloading":
        task = _download_tasks.get(download.id)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait([task])
        if download.status == "downloading":  # the task never got to its handler
            download.status = "cancelled"
            download.finished_at = _now_iso()
            _publish_download(download, force=True)
    return download.to_dict()


async def _refresh_provider() -> None:
    """A model arrived (or the engine did): refresh the provider and tell the UI."""
    from ..providers import catalog

    catalog.reset_cache()
    try:
        await catalog.discover_entry("local", force=True)
    except Exception as exc:  # noqa: BLE001 - discovery must not fail the download
        log.debug("refreshing the local provider failed: %s", exc)
    bus.publish("provider_connected", provider="local", models_count=len(list_models()))


# --------------------------------------------------------------------------- #
# Models on disk
# --------------------------------------------------------------------------- #

_QUANT_RE = re.compile(r"(?:^|[-_.])((?:i?q\d(?:_[a-z0-9]+)*)|f16|bf16|f32|mxfp4|q\d)$", re.IGNORECASE)
_PARAMS_RE = re.compile(r"(?:^|[-_])(\d+(?:\.\d+)?)b(?:$|[-_])", re.IGNORECASE)


def model_path(model_id: str) -> Path:
    return models_dir() / f"{model_id}{GGUF_SUFFIX}"


def mmproj_path(model_id: str) -> Path:
    return models_dir() / f"{model_id}{MMPROJ_SUFFIX}"


def has_model(model_id: str) -> bool:
    value = (model_id or "").strip()
    return bool(value) and "/" not in value and "\\" not in value and model_path(value).is_file()


def has_mmproj(model_id: str) -> bool:
    """Whether ``<models_dir>/<id>.mmproj.gguf`` exists — the only way a local model sees."""
    value = (model_id or "").strip()
    if not value or "/" in value or "\\" in value:
        return False
    try:
        return mmproj_path(value).is_file()
    except OSError:  # pragma: no cover - unreadable folder
        return False


def _guess_quant(stem: str) -> str | None:
    match = _QUANT_RE.search(stem)
    return match.group(1).upper() if match else None


def _guess_params(stem: str) -> str | None:
    match = _PARAMS_RE.search(stem)
    return f"{match.group(1)}B" if match else None


def _guess_family(stem: str) -> str:
    head = re.split(r"[-_. ]", stem, maxsplit=1)[0].lower()
    return re.sub(r"\d.*$", "", head) or head or "gguf"


def _is_loaded(model_id: str) -> bool:
    """Whether the pool holds a ``starting``/``running`` instance for ``model_id``."""
    instance = _servers.get(model_id)
    return instance is not None and instance.loaded()


def _model_entry(path: Path) -> dict[str, Any]:
    stem = _stem(path.name)
    try:
        stat = path.stat()
        size = int(stat.st_size)
        modified = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
    except OSError:
        size, modified = 0, None
    entry = _catalog_by_file().get(path.name)
    return {
        "id": stem,
        "file": path.name,
        "path": str(path),
        "size_bytes": size,
        "size_label": size_label(size),
        "catalog_id": entry["id"] if entry else None,
        "name": entry["name"] if entry else stem,
        "family": entry["family"] if entry else _guess_family(stem),
        "params": entry["params"] if entry else _guess_params(stem),
        "quant": _guess_quant(stem),
        "tags": [tag for tag in (entry["tags"] if entry else []) if tag != "vision"],
        "fit": fit(size),
        "loaded": _is_loaded(stem),
        "vision": has_mmproj(stem),
        "modified_at": modified,
        # v3.9 §31.4: keep-loaded flag and what an instance of it would take.
        "pinned": stem in _load_pins(),
        "memory_estimate_bytes": _estimate_bytes(size + _companion_size(stem)),
    }


def list_models() -> list[dict[str, Any]]:
    """Every ``*.gguf`` in the models folder (companions and ``.part`` files excluded)."""
    try:
        entries = sorted(models_dir().iterdir(), key=lambda path: path.name.lower())
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for path in entries:
        lowered = path.name.lower()
        if not lowered.endswith(GGUF_SUFFIX) or lowered.endswith(MMPROJ_SUFFIX):
            continue
        if not path.is_file():  # a broken symlink, a folder
            continue
        out.append(_model_entry(path))
    return out


def get_model(model_id: str) -> dict[str, Any] | None:
    value = (model_id or "").strip()
    return _model_entry(model_path(value)) if has_model(value) else None


def model_infos() -> list[dict[str, Any]]:
    """The provider's model list for ``catalog._fetch("local")`` — never the network."""
    from ..providers import catalog

    context = int(config.get_settings().local_context or 8192)
    out: list[dict[str, Any]] = []
    for model in list_models():
        tags = ["local", str(model["size_label"])]
        if model["loaded"]:
            tags.append("loaded")
        tags += [tag for tag in model["tags"] if tag in CAPABILITY_TAGS and tag not in tags]
        out.append(
            catalog.model_info(
                "local",
                str(model["id"]),
                label=str(model["name"] or model["id"]),
                context_length=context,
                input_price_per_m=0.0,
                output_price_per_m=0.0,
                tags=tags,
            )
        )
    return out


async def import_model(path: str, mode: str = "link") -> dict[str, Any]:
    """Bring a GGUF from elsewhere on disk into the models folder.

    ``link`` (default) symlinks it so a 20 GB file is not duplicated; ``copy`` and
    ``move`` put the bytes in the folder. A ``<stem>.mmproj.gguf`` next to the source
    comes along the same way.
    """
    mode = (mode or "link").strip().lower()
    if mode not in ("link", "copy", "move"):
        raise LocalError("mode must be link, copy or move.", 400)
    source = Path((path or "").strip()).expanduser()
    if not source.name.lower().endswith(GGUF_SUFFIX) or not source.is_file():
        raise LocalError(f"'{path}' is not an existing .gguf file.", 400)
    source = source.resolve()
    folder = models_dir().resolve()
    if source.parent == folder:
        return _model_entry(source)
    target = folder / source.name
    if target.exists() or target.is_symlink():
        raise LocalError(f"{source.name} is already in the models folder.", 409)

    companion_source = source.with_name(f"{_stem(source.name)}{MMPROJ_SUFFIX}")
    pairs = [(source, target)]
    if companion_source.is_file():
        companion_target = folder / companion_source.name
        if not companion_target.exists():
            pairs.append((companion_source, companion_target))

    def bring() -> None:
        for src, dst in pairs:
            if mode == "link":
                os.symlink(str(src), str(dst))
            elif mode == "copy":
                shutil.copy2(str(src), str(dst))
            else:
                shutil.move(str(src), str(dst))

    try:
        await asyncio.to_thread(bring)
    except OSError as exc:
        raise LocalError(f"Could not {mode} {source.name}: {exc}", 400) from exc
    await _refresh_provider()
    return _model_entry(target)


async def delete_model(model_id: str, force: bool = False) -> dict[str, Any]:
    """Remove a model, its projector and any ``.part``; 409 while loaded unless ``force``.

    ``force`` stops just that model's instance (the rest of the pool keeps serving);
    a pin on the model goes with it.
    """
    value = (model_id or "").strip()
    if not value or "/" in value or "\\" in value:
        raise LocalError(f"No local model '{model_id}'.", 404)
    if not has_model(value) and not model_path(value).is_symlink():  # a broken link still goes
        raise LocalError(f"No local model '{model_id}'.", 404)
    if _is_loaded(value) and not force:
        raise LocalError(f"'{value}' is loaded in the server — stop it first, or pass force.", 409)
    if value in _servers:  # its instance — or the record of its failed start
        await stop_server(value)
    if value in _load_pins():
        _pins.discard(value)
        _save_pins()
        _publish_pool()
    for download in _downloads.values():
        if download.status in ("queued", "downloading") and download.model_id == value:
            await cancel_download(download.id)
    removed: list[str] = []
    for path in (
        model_path(value),
        mmproj_path(value),
        model_path(value).with_name(f"{model_path(value).name}{PART_SUFFIX}"),
        mmproj_path(value).with_name(f"{mmproj_path(value).name}{PART_SUFFIX}"),
    ):
        if path.is_file() or path.is_symlink():
            with suppress(OSError):
                path.unlink()
                removed.append(path.name)
    await _refresh_provider()
    return {"ok": True, "id": value, "removed": removed}


# --------------------------------------------------------------------------- #
# Hardware
# --------------------------------------------------------------------------- #

_hardware_cache: tuple[float, dict[str, Any]] | None = None


def _ram_bytes() -> int | None:
    system = platform.system()
    try:
        if system == "Darwin":
            out = subprocess.run(  # noqa: S603 - fixed argv
                ["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5, check=False
            )
            return int(out.stdout.strip())
        if system == "Linux":
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
        if system == "Windows":  # pragma: no cover - not exercised on the build machine
            import ctypes

            class MemoryStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = MemoryStatus()
            status.dwLength = ctypes.sizeof(MemoryStatus)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))  # type: ignore[attr-defined]
            return int(status.ullTotalPhys)
    except Exception as exc:  # noqa: BLE001 - fall through to sysconf
        log.debug("could not read the RAM size: %s", exc)
    try:
        return int(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"))
    except (ValueError, OSError, AttributeError):
        return None


def _mac_chip() -> str | None:
    try:
        out = subprocess.run(  # noqa: S603 - fixed argv
            ["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True, timeout=5, check=False
        )
        return out.stdout.strip() or None
    except Exception:  # noqa: BLE001 - cosmetic
        return None


def _gpu_probe(info: dict[str, str]) -> tuple[str, str | None]:
    if info["os"] == "macos" and info["arch"] == "arm64":
        return "metal", _mac_chip() or "Apple Silicon"
    if shutil.which("nvidia-smi"):
        try:
            out = subprocess.run(  # noqa: S603 - fixed argv
                ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            name = out.stdout.strip().splitlines()[0].strip() if out.stdout.strip() else None
            return ("cuda", name) if out.returncode == 0 else ("unknown", None)
        except Exception:  # noqa: BLE001 - the tool exists but did not answer
            return "unknown", None
    if info["os"] == "macos":
        return "unknown", None
    return "none", None


def hardware() -> dict[str, Any]:
    """``Hardware`` (§30.4): RAM, CPU count, GPU kind — cached for a minute."""
    global _hardware_cache
    now = _monotonic()
    if _hardware_cache is not None and now - _hardware_cache[0] < HARDWARE_TTL:
        return dict(_hardware_cache[1])
    info = platform_info()
    ram = _ram_bytes()
    ram_gb = round(ram / 1024**3, 1) if ram else None
    gpu, gpu_name = _gpu_probe(info)
    payload = {
        "os": info["os"],
        "arch": info["arch"],
        "cpu_count": os.cpu_count(),
        "ram_gb": ram_gb,
        "gpu": gpu,
        "gpu_name": gpu_name,
        "recommended_max_gb": round(ram_gb * 0.55) if ram_gb else None,
    }
    _hardware_cache = (now, payload)
    return dict(payload)


def forget_hardware() -> None:
    global _hardware_cache
    _hardware_cache = None


def fit(size_bytes: int | None) -> str:
    """``fits`` ≤ 55 % of RAM, ``tight`` ≤ 80 %, else ``too_big`` (``unknown`` without RAM)."""
    ram_gb = hardware().get("ram_gb")
    if not ram_gb or not size_bytes or size_bytes <= 0:
        return "unknown"
    ratio = size_bytes / (float(ram_gb) * 1024**3)
    if ratio <= 0.55:
        return "fits"
    if ratio <= 0.80:
        return "tight"
    return "too_big"


# --------------------------------------------------------------------------- #
# Server pool: one llama-server per model (§31)
# --------------------------------------------------------------------------- #

#: Ports are taken from ``local_port`` upwards; this many are tried before giving up.
PORT_RANGE = 100
#: Admission (§31.1) polls this often for a busy instance to finish its request.
ADMISSION_INTERVAL = 0.5
#: The pool size when ``local_max_servers`` is 0 — the memory budget is the real limit.
DEFAULT_MAX_SERVERS = 8
GIB = 1024**3
#: :func:`memory_estimate`: file × 1.1 + KV cache + 300 MB. The KV cache scales with the
#: model: about 16 KiB per token per billion parameters for a grouped-query-attention
#: model at f16 (Llama 3 8B ≈ 128 KiB/token; Qwen2.5 7B is about half that, Gemma 3
#: somewhat more), and the parameter count is read off the file size (Q4 ≈ 0.6 GB/B).
MODEL_FILE_FACTOR = 1.1
KV_BYTES_PER_TOKEN_PER_B = 16 * 1024
BYTES_PER_B_PARAMS = 600_000_000
MODEL_OVERHEAD_BYTES = 300 * 1024 * 1024
#: The memory budget when the RAM size is unknown.
UNKNOWN_RAM_BUDGET = 8 * GIB
#: ``<data_dir>/local_pins.json`` — the models to keep loaded (§31.1).
PINS_FILE = "local_pins.json"

#: The ``LocalServer`` payload (§30.4 + §31.4), in this order.
SERVER_KEYS: tuple[str, ...] = (
    "status",
    "model",
    "port",
    "pid",
    "base_url",
    "started_at",
    "last_used_at",
    "restart_needed",
    "error",
    "idle_stop_minutes",
    "active_requests",
    "pinned",
    "memory_bytes",
)


@dataclass
class ServerInstance:
    """One llama-server process serving one model; ``to_dict()`` is its ``LocalServer``.

    ``last_used`` is the monotonic clock the idle loop and the LRU eviction compare;
    ``last_used_at`` the ISO stamp the UI shows. ``active_requests`` counts the chat
    calls in flight (``begin_request`` / ``end_request``) — a busy instance is never
    evicted. ``log`` is the 200-line ring buffer its reader thread fills.
    """

    model: str
    port: int
    status: str = "starting"  # starting | running | error | stopped
    proc: subprocess.Popen[str] | None = field(default=None, repr=False)
    argv: list[str] = field(default_factory=list, repr=False)
    pid: int | None = None
    started_at: str | None = None
    last_used_at: str | None = None
    last_used: float = 0.0
    active_requests: int = 0
    pinned: bool = False
    memory_bytes: int | None = None
    restart_needed: bool = False
    error: str | None = None
    log: deque[str] = field(default_factory=lambda: deque(maxlen=LOG_LINES), repr=False)
    reader: threading.Thread | None = field(default=None, repr=False)
    line_published: float = field(default=0.0, repr=False)

    @property
    def base_url(self) -> str:
        """``http://127.0.0.1:<its port>`` — the root the provider appends ``/v1`` to."""
        return _root_url(self.port)

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def loaded(self) -> bool:
        """Whether it holds (or is taking) its share of the memory budget."""
        return self.status in ("starting", "running")

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "model": self.model,
            "port": self.port,
            "pid": self.pid,
            "base_url": self.base_url if self.loaded() else None,
            "started_at": self.started_at,
            "last_used_at": self.last_used_at,
            "restart_needed": self.restart_needed,
            "error": self.error,
            "idle_stop_minutes": int(config.get_settings().local_idle_stop_minutes or 0),
            "active_requests": self.active_requests,
            "pinned": self.pinned,
            "memory_bytes": self.memory_bytes,
        }


#: The pool, keyed by model id. ``stopped`` instances are dropped (their final state is
#: published once); a failed start stays as an ``error`` record until the next start
#: of that model or a stop clears it.
_servers: dict[str, ServerInstance] = {}
#: Models to keep loaded — also the ones not running yet (persisted to ``PINS_FILE``).
_pins: set[str] = set()
_pins_loaded = False
_lock_state: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None


def _pool_lock() -> asyncio.Lock:
    """The one pool ``asyncio.Lock`` for the *current* loop — the tests run one loop per test.

    Held while an instance starts or stops (two agents asking for the same model share
    one start), never while an instance is serving.
    """
    global _lock_state
    loop = asyncio.get_running_loop()
    if _lock_state is None or _lock_state[0] is not loop:
        _lock_state = (loop, asyncio.Lock())
    return _lock_state[1]


# --- pins -------------------------------------------------------------------- #


def _pins_path() -> Path:
    return config.data_dir() / PINS_FILE


def _load_pins() -> set[str]:
    """The pinned model ids, read from ``local_pins.json`` once per process (``reset`` forgets)."""
    global _pins_loaded
    if not _pins_loaded:
        _pins.clear()
        try:
            raw = json.loads(_pins_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        names = raw.get("pinned") if isinstance(raw, dict) else raw
        if isinstance(names, list):
            _pins.update(str(name).strip() for name in names if str(name).strip())
        _pins_loaded = True
    return _pins


def _save_pins() -> None:
    try:
        _pins_path().write_text(json.dumps({"pinned": sorted(_pins)}, indent=2), encoding="utf-8")
    except OSError as exc:
        log.warning("could not write %s: %s", _pins_path(), exc)


def pinned_models() -> list[str]:
    """The models marked *keep loaded*, running or not."""
    return sorted(_load_pins())


def _record_pin(model_id: str, pinned: bool) -> None:
    """Update the persisted pin set and the flag on the model's instance, when it has one."""
    _load_pins()
    if pinned:
        _pins.add(model_id)
    else:
        _pins.discard(model_id)
    _save_pins()
    instance = _servers.get(model_id)
    if instance is not None:
        instance.pinned = bool(pinned)


def set_pinned(model_id: str, pinned: bool) -> dict[str, Any]:
    """Mark a model as *keep loaded* (or not): exempt from idle stop and LRU eviction.

    Returns the instance's ``LocalServer`` when the pool holds one, else
    ``{model, pinned, running: false}``. A pinned model is also started at backend
    startup (:func:`start_pinned`).
    """
    value = (model_id or "").strip()
    instance = _servers.get(value)
    if instance is None and not has_model(value):
        raise LocalError(f"No local model '{model_id}' — download it in Settings → Models → Built-in", 404)
    _record_pin(value, pinned)
    if instance is not None:
        _publish_instance(instance, invalidate=False)
    _publish_pool()
    if instance is not None:
        return server_state(value)
    return {"model": value, "pinned": bool(pinned), "running": False}


# --- memory ------------------------------------------------------------------ #


def _estimate_bytes(file_bytes: int) -> int:
    settings = config.get_settings()
    context = max(1, int(settings.local_context or 8192))
    parallel = max(1, int(settings.local_parallel or 1))
    return int(max(0, file_bytes) * MODEL_FILE_FACTOR + kv_cache_bytes(file_bytes, context, parallel) + MODEL_OVERHEAD_BYTES)


def kv_cache_bytes(file_bytes: int, context: int, parallel: int) -> int:
    """The KV cache an instance reserves: ``context × parallel × 16 KiB × params (B)``.

    The parameter count is estimated from the file size (a Q4 file is ~0.6 GB per
    billion parameters), never below 0.5 B so a tiny test file still gets a cache.
    """
    params_b = max(0.5, max(0, file_bytes) / BYTES_PER_B_PARAMS)
    return int(context * parallel * KV_BYTES_PER_TOKEN_PER_B * params_b)


def _companion_size(model_id: str) -> int:
    try:
        return int(mmproj_path(model_id).stat().st_size) if has_mmproj(model_id) else 0
    except OSError:
        return 0


def memory_estimate(model_id: str) -> int:
    """What an instance of ``model_id`` takes: file (+ projector) × 1.1 + KV cache + 300 MB.

    The KV-cache term is :func:`kv_cache_bytes` — sized from the context, the parallel
    slots and the model's (estimated) parameter count.
    """
    value = (model_id or "").strip()
    try:
        size = int(model_path(value).stat().st_size)
    except OSError:
        size = 0
    return _estimate_bytes(size + _companion_size(value))


def memory_budget_bytes() -> int:
    """``local_memory_budget_gb`` GiB when set, else 70 % of the RAM (8 GiB when unknown)."""
    configured = float(config.get_settings().local_memory_budget_gb or 0.0)
    if configured > 0:
        return int(configured * GIB)
    ram_gb = hardware().get("ram_gb")
    if not ram_gb:
        return UNKNOWN_RAM_BUDGET
    return int(float(ram_gb) * 0.7 * GIB)


def max_servers() -> int:
    """``local_max_servers`` when > 0, else :data:`DEFAULT_MAX_SERVERS`."""
    configured = int(config.get_settings().local_max_servers or 0)
    return configured if configured > 0 else DEFAULT_MAX_SERVERS


def _loaded_instances() -> list[ServerInstance]:
    """``starting``/``running`` instances, oldest first."""
    return sorted((i for i in _servers.values() if i.loaded()), key=lambda i: i.started_at or "")


def pool_usage() -> int:
    """The memory estimates of every ``starting``/``running`` instance, summed."""
    return sum(int(instance.memory_bytes or 0) for instance in _loaded_instances())


def pool_state() -> dict[str, Any]:
    """``LocalPool`` (§31.1): budget, usage, the running and the pinned models."""
    budget = memory_budget_bytes()
    usage = pool_usage()
    return {
        "budget_bytes": budget,
        "budget_gb": round(budget / GIB, 1),
        "usage_bytes": usage,
        "usage_gb": round(usage / GIB, 1),
        "max_servers": max_servers(),
        "running": [instance.model for instance in _loaded_instances()],
        "pinned": pinned_models(),
        "ram_gb": hardware().get("ram_gb"),
    }


# --- ports, argv, environment ------------------------------------------------ #


def _first_port() -> int:
    return int(config.get_settings().local_port or 11435)


def _port_in_use(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.3):
            return True
    except OSError:
        return False


def _port_bindable(port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", int(port)))
            return True
    except OSError:
        return False


def _allocate_port() -> int:
    """The lowest free port ≥ ``local_port`` held by neither an instance nor a foreign process."""
    first = _first_port()
    taken = {instance.port for instance in _servers.values() if instance.loaded() or instance.alive()}
    last = first + max(1, int(PORT_RANGE)) - 1
    for port in range(first, last + 1):
        if port in taken:
            continue
        if _port_in_use(port) or not _port_bindable(port):
            continue
        return port
    if first == last:
        raise LocalError(f"Port {first} is in use — change it under Advanced", 409)
    raise LocalError(f"Ports {first}-{last} are all in use — change the first port under Advanced", 409)


def _argv_for(model_id: str, binary: Binary, port: int | None = None) -> list[str]:
    """The llama-server command line the current settings produce for ``model_id`` on ``port``."""
    settings = config.get_settings()
    parallel = max(1, int(settings.local_parallel or 1))
    context = max(1, int(settings.local_context or 8192))
    argv = [
        *binary.argv,
        "-m",
        str(model_path(model_id)),
        "--host",
        "127.0.0.1",
        "--port",
        str(int(port or _first_port())),
        "-c",
        str(context * parallel),
        "-ngl",
        str(int(settings.local_gpu_layers)),
        "-np",
        str(parallel),
        "--jinja",
    ]
    if int(settings.local_threads or 0) > 0:
        argv += ["-t", str(int(settings.local_threads))]
    if has_mmproj(model_id):
        argv += ["--mmproj", str(mmproj_path(model_id))]
    extra = (settings.local_extra_args or "").strip()
    if extra:
        try:
            argv += shlex.split(extra, posix=os.name != "nt")
        except ValueError:
            argv += extra.split()
    return argv


def _launch_env(binary: Binary) -> tuple[str | None, dict[str, str]]:
    """``(cwd, env)``: the binary's folder first on the shared-library path."""
    env = dict(os.environ)
    folder = binary.directory()
    if folder is None:
        return None, env
    for key in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
        previous = env.get(key, "")
        env[key] = f"{folder}{os.pathsep}{previous}" if previous else str(folder)
    return str(folder), env


# --- payloads ---------------------------------------------------------------- #


def _sync(instance: ServerInstance, binary: Binary | None) -> None:
    """Recompute ``restart_needed``: the argv the settings produce now vs. the one it runs."""
    if instance.loaded() and binary is not None and instance.argv:
        instance.restart_needed = _argv_for(instance.model, binary, instance.port) != instance.argv
    else:
        instance.restart_needed = False


def _recent(statuses: tuple[str, ...] | None = None) -> ServerInstance | None:
    """The most recently used instance (among ``statuses`` when given)."""
    candidates = [i for i in _servers.values() if statuses is None or i.status in statuses]
    return max(candidates, key=lambda i: i.last_used, default=None)


def _idle_record(model_id: str | None) -> dict[str, Any]:
    """A ``LocalServer`` for a model nothing serves (or the empty pool's summary)."""
    return {
        "status": "stopped",
        "model": model_id,
        "port": _first_port(),
        "pid": None,
        "base_url": None,
        "started_at": None,
        "last_used_at": None,
        "restart_needed": False,
        "error": None,
        "idle_stop_minutes": int(config.get_settings().local_idle_stop_minutes or 0),
        "active_requests": 0,
        "pinned": bool(model_id) and model_id in _load_pins(),
        "memory_bytes": memory_estimate(model_id) if model_id and has_model(model_id) else None,
    }


def server_state(model_id: str | None = None) -> dict[str, Any]:
    """``LocalServer`` for one model — or, with no model, the pool **summary** (§31.1).

    The summary keeps ``LocalStatus.server`` meaningful for an older UI: ``running``
    when any instance runs (``model``/``port`` = the most recently used one), else
    ``starting`` when one starts, else ``error`` when the last start failed, else
    ``stopped`` with the first port.
    """
    binary = find_binary()
    if model_id is None:
        picked = _recent(("running",)) or _recent(("starting",)) or _recent(("error",))
        if picked is None:
            return _idle_record(None)
        _sync(picked, binary)
        return picked.to_dict()
    value = (model_id or "").strip()
    instance = _servers.get(value)
    if instance is None:
        return _idle_record(value)
    _sync(instance, binary)
    return instance.to_dict()


def servers() -> list[dict[str, Any]]:
    """Every instance the pool holds (running, starting, failed), by ``started_at``."""
    binary = find_binary()
    out: list[dict[str, Any]] = []
    for instance in sorted(_servers.values(), key=lambda i: i.started_at or ""):
        _sync(instance, binary)
        out.append(instance.to_dict())
    return out


def server_log(model_id: str | None = None, n: int = 100) -> list[str]:
    """The last ``n`` lines one instance wrote (no model = the most recently used one)."""
    count = max(1, min(int(n or 100), LOG_LINES))
    instance = _servers.get((model_id or "").strip()) if model_id else _recent()
    if instance is None:
        return []
    return list(instance.log)[-count:]


def _tail(instance: ServerInstance, count: int = 5) -> str:
    lines = list(instance.log)[-count:]
    return " | ".join(lines) if lines else "(no output)"


# --- events ------------------------------------------------------------------ #


def _publish_instance(instance: ServerInstance, *, invalidate: bool = True) -> None:
    """``local_server {…LocalServer}`` for one instance (always with ``model`` and ``port``)."""
    if invalidate:
        _invalidate_catalog()  # a state change moves the `loaded` tag in the model list
    _sync(instance, find_binary())
    bus.publish("local_server", **instance.to_dict())


def _publish_line(instance: ServerInstance, line: str) -> None:
    """A throttled server log line while the instance starts (from its reader thread)."""
    bus.publish("local_server", **instance.to_dict(), line=line)


def _publish_pool() -> None:
    """``local_pool {…LocalPool}`` — after every start and stop."""
    bus.publish("local_pool", **pool_state())


def _invalidate_catalog() -> None:
    try:
        from ..providers import catalog

        catalog.reset_cache()
    except Exception as exc:  # noqa: BLE001 - cosmetic: the tag refreshes on the next discovery
        log.debug("could not reset the model cache: %s", exc)


# --- the process ------------------------------------------------------------- #


def _reader(instance: ServerInstance, proc: subprocess.Popen[str]) -> None:
    """Thread: copy one server's output into its ring buffer, publishing (throttled)."""
    stream = proc.stdout
    if stream is None:  # pragma: no cover - always a pipe
        return
    try:
        for raw in stream:
            line = raw.rstrip("\r\n")
            if not line:
                continue
            instance.log.append(line)
            now = _monotonic()
            if instance.status == "starting" and now - instance.line_published >= LOG_EVENT_INTERVAL:
                instance.line_published = now
                _publish_line(instance, line)
    except Exception as exc:  # noqa: BLE001 - the pipe went away
        log.debug("llama-server log reader stopped: %s", exc)
    finally:
        with suppress(Exception):
            stream.close()


def _terminate_group(proc: subprocess.Popen[str], sig: int | None) -> None:
    if os.name == "nt":  # pragma: no cover - not exercised on the build machine
        if sig == signal.SIGTERM:
            proc.terminate()
        else:
            proc.kill()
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


async def _kill(proc: subprocess.Popen[str]) -> None:
    """SIGTERM the process group, wait :data:`STOP_GRACE`, then SIGKILL it."""
    if proc.poll() is not None:
        return
    _terminate_group(proc, signal.SIGTERM)
    try:
        await asyncio.to_thread(proc.wait, STOP_GRACE)
    except subprocess.TimeoutExpired:
        log.warning("llama-server (pid %s) ignored SIGTERM — killing it", proc.pid)
        _terminate_group(proc, None)
        with suppress(subprocess.TimeoutExpired):
            await asyncio.to_thread(proc.wait, 5)


async def _wait_healthy(instance: ServerInstance, proc: subprocess.Popen[str]) -> str | None:
    """Poll the instance's ``/health`` until 200; the error text otherwise (exit, timeout)."""
    deadline = time.monotonic() + START_TIMEOUT
    url = f"{instance.base_url}/health"
    async with httpx.AsyncClient(timeout=HEALTH_TIMEOUT, trust_env=False) as client:
        while True:
            if proc.poll() is not None:
                await asyncio.sleep(0.2)  # let the reader thread drain the last lines
                return f"llama-server exited with code {proc.returncode}: {_tail(instance)}"
            try:
                response = await client.get(url)
                if response.status_code == 200:
                    return None
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                return f"llama-server did not answer /health within {int(START_TIMEOUT)} s: {_tail(instance)}"
            await asyncio.sleep(HEALTH_INTERVAL)


def _fail(instance: ServerInstance, message: str) -> None:
    """Record a failed start: the instance stays in the pool as an ``error`` row."""
    instance.status = "error"
    instance.error = message
    instance.proc = None
    instance.pid = None
    _servers[instance.model] = instance
    _publish_instance(instance)
    _publish_pool()
    log.warning("llama-server for %s failed to start: %s", instance.model, message)


def _touch(instance: ServerInstance) -> None:
    instance.last_used = _monotonic()
    instance.last_used_at = _now_iso()


async def _start_locked(model_id: str, binary: Binary, *, pin: bool | None, estimate: int) -> ServerInstance:
    """Launch one instance and wait for its ``/health`` — under the pool lock, room made."""
    instance = ServerInstance(
        model=model_id,
        port=_first_port(),
        memory_bytes=estimate,
        started_at=_now_iso(),
        pinned=model_id in _load_pins(),
    )
    _touch(instance)
    try:
        instance.port = _allocate_port()  # before it joins the pool: its own row must not count
    except LocalError as exc:
        _fail(instance, str(exc))
        raise
    _servers[model_id] = instance
    if pin is not None:
        _record_pin(model_id, pin)
    argv = _argv_for(model_id, binary, instance.port)
    cwd, env = _launch_env(binary)
    try:
        proc = subprocess.Popen(  # noqa: S603 - argv from settings + a validated model path
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=os.name != "nt",
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0,
        )
    except OSError as exc:
        message = f"Could not start {argv[0]}: {exc}"
        _fail(instance, message)
        raise LocalError(message, 500) from exc
    instance.proc, instance.argv, instance.pid = proc, argv, proc.pid
    _publish_instance(instance)
    _publish_pool()
    thread = threading.Thread(
        target=_reader, args=(instance, proc), daemon=True, name=f"llama-server-log-{instance.port}"
    )
    instance.reader = thread
    thread.start()
    log.info("starting llama-server for %s on port %s (pid %s)", model_id, instance.port, proc.pid)
    try:
        failure = await _wait_healthy(instance, proc)
    except asyncio.CancelledError:
        # The caller gave up (a cancelled agent turn, shutdown): do not leave a half-started
        # process holding memory that nothing waits for and the idle loop never sees.
        _terminate_group(proc, None)
        with suppress(subprocess.TimeoutExpired):
            proc.wait(2)
        _drop(instance)
        raise
    if failure is not None:
        await _kill(proc)
        _fail(instance, failure)
        raise LocalError(failure, 502)
    instance.status = "running"
    instance.error = None
    _touch(instance)
    _publish_instance(instance)
    _publish_pool()
    log.info("llama-server is serving %s on port %s", model_id, instance.port)
    return instance


def _drop(instance: ServerInstance) -> None:
    """An instance leaves the pool: its final ``stopped`` state, published once."""
    instance.proc = None
    instance.pid = None
    instance.status = "stopped"
    instance.error = None
    if _servers.get(instance.model) is instance:
        del _servers[instance.model]
    _publish_instance(instance)
    _publish_pool()


async def _stop_instance(instance: ServerInstance) -> None:
    """Kill one instance (SIGTERM, then SIGKILL) and drop it from the pool."""
    proc = instance.proc
    if proc is not None:
        await _kill(proc)
        log.info("stopped llama-server for %s on port %s (pid %s)", instance.model, instance.port, proc.pid)
    _drop(instance)


async def _stop_locked(model_id: str | None) -> list[str]:
    if model_id is None:
        targets = sorted(_servers.values(), key=lambda i: i.started_at or "")
    else:
        found = _servers.get((model_id or "").strip())
        targets = [found] if found is not None else []
    stopped: list[str] = []
    for instance in targets:
        was_loaded = instance.loaded()
        await _stop_instance(instance)
        if was_loaded:
            stopped.append(instance.model)
    return stopped


async def _stop_running_from(binary_path: Path) -> list[str]:
    """Stop every instance started from ``binary_path`` (a reinstall replaces it)."""
    wanted = str(binary_path)
    async with _pool_lock():
        stopped: list[str] = []
        for instance in list(_servers.values()):
            if instance.loaded() and instance.argv and instance.argv[0] == wanted:
                await _stop_instance(instance)
                stopped.append(instance.model)
        return stopped


# --- admission --------------------------------------------------------------- #


def _busy_message(model_id: str) -> str:
    return (
        f"All loaded models are busy and {model_id} does not fit next to them — "
        "raise the memory budget, unpin a model, or wait"
    )


async def _make_room(model_id: str, estimate: int) -> ServerInstance | None:
    """Evict LRU idle, unpinned instances until ``model_id`` fits; the blocker otherwise.

    Returns ``None`` once ``pool_usage() + estimate`` fits the budget and the pool is
    below ``max_servers()``; else the instance standing in the way: a **pinned** one
    when the pinned instances alone leave no room (waiting cannot help), otherwise the
    least recently used **busy** one (``active_requests > 0`` — worth waiting for).
    Nothing is unloaded when unloading every idle instance would still not be enough.
    """
    budget = memory_budget_bytes()
    limit = max_servers()

    def fits_beside(instances: list[ServerInstance]) -> bool:
        return sum(int(i.memory_bytes or 0) for i in instances) + estimate <= budget and len(instances) < limit

    while True:
        loaded = [i for i in _loaded_instances() if i.model != model_id]
        if fits_beside(loaded):
            return None
        pinned = [i for i in loaded if i.pinned]
        if not fits_beside(pinned):
            return pinned[0]
        stuck = [i for i in loaded if i.pinned or i.active_requests > 0]
        if not fits_beside(stuck):
            return min((i for i in stuck if not i.pinned), key=lambda i: i.last_used)
        idle = [i for i in loaded if i not in stuck]
        victim = min(idle, key=lambda i: i.last_used)
        log.info("unloading %s (idle) to make room for %s", victim.model, model_id)
        await _stop_instance(victim)


async def _acquire(model_id: str, *, pin: bool | None, explicit: bool, missing_status: int) -> ServerInstance:
    """The running instance for ``model_id`` — found, or admitted and started (§31.1).

    ``explicit`` is a start the user asked for (``start_server``): it ignores
    ``local_auto_start``. The pool lock is held while an instance starts or stops;
    the wait for a busy instance to finish happens outside it.
    """
    value = (model_id or "").strip()
    if not has_model(value):
        raise LocalError(f"No local model '{model_id}' — download it in Settings → Models → Built-in", missing_status)
    deadline: float | None = None
    while True:
        async with _pool_lock():
            settings = config.get_settings()
            binary, error = _resolve_binary()
            instance = _servers.get(value)
            if instance is not None and instance.status == "running":
                _sync(instance, binary)
                # A settings change restarts it on its next idle use — never under a request,
                # and never behind the user's back when auto-start is off.
                restart = (
                    instance.restart_needed
                    and instance.active_requests == 0
                    and (explicit or bool(settings.local_auto_start))
                )
                if not restart:
                    if pin is not None:
                        set_pinned(value, pin)
                    _touch(instance)
                    return instance
            if not explicit and not settings.local_auto_start:
                raise LocalError(
                    f"The built-in server is not running '{value}' — start it from Settings → Models → "
                    "Built-in (auto-start is off).",
                    409,
                )
            if binary is None:
                raise LocalError(
                    error or "llama-server is not installed — press Set up under Settings → Models → Built-in.",
                    409,
                )
            estimate = memory_estimate(value)
            budget = memory_budget_bytes()
            if estimate > budget:
                raise LocalError(
                    f"'{value}' is too big for the memory budget: it needs ~{size_label(estimate)} and the pool "
                    f"may use {size_label(budget)} — raise the memory budget under Advanced, or pick a smaller "
                    "quantisation.",
                    409,
                )
            if instance is not None and instance.loaded():
                await _stop_instance(instance)  # a restart, or a start that was left half-way
            blocker = await _make_room(value, estimate)
            if blocker is None:
                return await _start_locked(value, binary, pin=pin, estimate=estimate)
            if blocker.pinned:  # pinned models leave no room: waiting cannot help
                raise LocalError(_busy_message(value), 503)
        now = _monotonic()
        if deadline is None:
            deadline = now + max(0.0, float(settings.local_admission_timeout or 0))
        if now >= deadline:
            raise LocalError(_busy_message(value), 503)
        await asyncio.sleep(ADMISSION_INTERVAL)


async def ensure_model(model_id: str) -> str:
    """An instance is serving ``model_id`` when this returns; its root URL is the result.

    Admission (§31.1): a running instance is reused; otherwise idle, unpinned instances
    are evicted least-recently-used first until the model fits the memory budget and
    ``max_servers()``; when only busy instances remain it waits up to
    ``local_admission_timeout`` for a request to finish, then raises a 503
    :class:`LocalError`. Also raises for an unknown model (404), a missing engine,
    ``local_auto_start`` off (unless that model already runs), a model bigger than the
    whole budget, or a server that failed to come up — the provider turns each into a
    ``ProviderError`` with the same, user-facing text.
    """
    instance = await _acquire(model_id, pin=None, explicit=False, missing_status=404)
    return instance.base_url


async def start_server(model_id: str, pin: bool | None = None) -> dict[str, Any]:
    """Start ``model_id`` if needed (making room as ``ensure_model`` does) → ``LocalServer``.

    A running instance is returned as is (restarted when its settings changed);
    ``pin`` sets the keep-loaded flag when given — ``None`` leaves it alone.
    """
    instance = await _acquire(model_id, pin=pin, explicit=True, missing_status=400)
    return server_state(instance.model)


async def stop_server(model_id: str | None = None) -> list[str]:
    """Stop one instance (or every instance when ``model_id`` is ``None``) → the models stopped.

    SIGTERM to the process group, SIGKILL after :data:`STOP_GRACE` seconds. A failed
    start's ``error`` row is cleared the same way (but not counted).
    """
    async with _pool_lock():
        return await _stop_locked(model_id)


async def start_pinned() -> list[str]:
    """Start every pinned model so it is warm before the first request — best effort.

    Runs in the background at startup (``app.lifespan``); a model that will not start
    is logged, never raised. Returns the models that came up.
    """
    started: list[str] = []
    try:
        pins = pinned_models()
        if not pins:
            return started
        if find_binary() is None:
            log.info("pinned local models not started: llama-server is not installed")
            return started
        for model in pins:
            if not has_model(model):
                log.info("pinned local model %s is not on disk any more", model)
                continue
            try:
                await start_server(model, pin=True)
                started.append(model)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - best effort, the row shows the error
                log.warning("could not start pinned local model %s: %s", model, exc)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - never fail startup over this
        log.warning("starting the pinned local models failed: %s", exc)
    return started


# --- requests, idle stop, shutdown ------------------------------------------- #


def begin_request(model_id: str) -> None:
    """A chat call starts on ``model_id``'s instance: it cannot be evicted until ``end_request``."""
    instance = _servers.get((model_id or "").strip())
    if instance is None:
        return
    instance.active_requests += 1
    _touch(instance)
    _publish_instance(instance, invalidate=False)


def end_request(model_id: str) -> None:
    instance = _servers.get((model_id or "").strip())
    if instance is None:
        return
    instance.active_requests = max(0, instance.active_requests - 1)
    _touch(instance)
    _publish_instance(instance, invalidate=False)


def touch(model_id: str | None = None) -> None:
    """Record a request on one instance (no model = the most recently used one)."""
    instance = _servers.get((model_id or "").strip()) if model_id else _recent()
    if instance is not None:
        _touch(instance)


async def check_idle() -> bool:
    """Stop every unpinned, idle instance nothing used for ``local_idle_stop_minutes`` (0 = never)."""
    minutes = int(config.get_settings().local_idle_stop_minutes or 0)
    if minutes <= 0:
        return False

    def stale(instance: ServerInstance) -> bool:
        return (
            instance.status == "running"
            and not instance.pinned
            and instance.active_requests == 0
            and _monotonic() - instance.last_used >= minutes * 60
        )

    if not any(stale(instance) for instance in _servers.values()):
        return False
    stopped = False
    async with _pool_lock():
        for instance in list(_servers.values()):
            if _servers.get(instance.model) is instance and stale(instance):
                log.info("stopping llama-server for %s after %s idle minutes", instance.model, minutes)
                await _stop_instance(instance)
                stopped = True
    return stopped


async def idle_loop() -> None:
    """Background task (started from ``app.lifespan``): the per-instance idle-stop timer."""
    while True:
        await asyncio.sleep(IDLE_CHECK_SECONDS)
        try:
            await check_idle()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - never kill the loop
            log.warning("idle check failed: %s", exc)


async def shutdown() -> None:
    """Cancel downloads/installs (keeping their ``.part``) and stop every instance."""
    for download in _downloads.values():
        if download.status == "queued":
            download.status = "cancelled"
            download.finished_at = _now_iso()
    tasks = [task for task in _download_tasks.values() if not task.done()]
    if _install_task is not None and not _install_task.done():
        tasks.append(_install_task)
    for task in tasks:
        task.cancel()
    if tasks:
        with suppress(Exception):
            await asyncio.wait(tasks)
    if _servers:
        await stop_server()


def reset() -> None:
    """Forget every in-memory state (tests): kills the live instances synchronously."""
    global _install, _install_task, _lock_state, _hardware_cache, _pins_loaded
    for instance in list(_servers.values()):
        proc = instance.proc
        if proc is not None and proc.poll() is None:
            _terminate_group(proc, None)
            with suppress(subprocess.TimeoutExpired):
                proc.wait(5)
        instance.proc = None
    _servers.clear()
    _pins.clear()
    _pins_loaded = False
    _lock_state = None
    _install, _install_task = None, None
    _downloads.clear()
    _download_tasks.clear()
    _hardware_cache = None


# --------------------------------------------------------------------------- #
# Status + test
# --------------------------------------------------------------------------- #


def settings_view() -> dict[str, Any]:
    settings = config.get_settings()
    return {
        "port": int(settings.local_port),
        "context": int(settings.local_context),
        "gpu_layers": int(settings.local_gpu_layers),
        "threads": int(settings.local_threads),
        "parallel": int(settings.local_parallel),
        "auto_start": bool(settings.local_auto_start),
        "idle_stop_minutes": int(settings.local_idle_stop_minutes),
        "extra_args": str(settings.local_extra_args or ""),
        "server_binary": str(settings.local_server_binary or ""),
        # v3.9 §31.3
        "max_servers": int(settings.local_max_servers or 0),
        "memory_budget_gb": float(settings.local_memory_budget_gb or 0.0),
        "admission_timeout": int(settings.local_admission_timeout or 0),
    }


def status() -> dict[str, Any]:
    """``LocalStatus`` (§30.4 + §31.4): everything the Built-in card renders, in one call."""
    return {
        "engine": engine_status(),
        "server": server_state(),
        "servers": servers(),
        "pool": pool_state(),
        "hardware": hardware(),
        "models": list_models(),
        "downloads": downloads(),
        "catalog": catalog_payload(),
        "engine_dir": str(engine_dir()),
        "models_dir": str(models_dir()),
        "settings": settings_view(),
    }


async def test_model(model_id: str | None = None) -> dict[str, Any]:
    """Ping one local model — the same reply shape as ``POST /api/models/test``.

    Goes through the provider (and so ``ensure_model``): it runs beside the other
    instances. No model = the most recently used loaded one, else the first on disk.
    """
    from ..providers import registry
    from ..providers.base import ProviderError

    model = (model_id or "").strip()
    if not model:
        recent = _recent(("running", "starting"))
        model = recent.model if recent is not None else ""
    if not model:
        available = list_models()
        model = str(available[0]["id"]) if available else ""
    if not model:
        return {
            "ok": False,
            "model": None,
            "latency_ms": 0,
            "error": "No local models yet — download one under Settings → Models → Built-in.",
        }
    spec = f"local:{model}"
    started = time.perf_counter()
    try:
        provider = registry.get_provider("local")
        reply = await provider.chat(
            model,
            "You are a connectivity check. Reply with the single word OK.",
            [{"role": "user", "content": "ping"}],
            [],
        )
    except ProviderError as exc:
        return {"ok": False, "model": spec, "latency_ms": _ms(started), "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - the same catch-all as the models router
        return {"ok": False, "model": spec, "latency_ms": _ms(started), "error": f"{type(exc).__name__}: {exc}"}
    return {
        "ok": True,
        "model": spec,
        "account": "default",
        "latency_ms": _ms(started),
        "reply": reply.text[:200],
        "usage": reply.usage,
    }


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)
