"""The sandboxed shell backend (v3 §7).

With ``settings.shell_backend == "docker"`` every ``run_shell`` call becomes

    docker run --rm -i --network <net> -v <workspace>:/workspace -w /workspace
        [-v <skills>:/skills:ro] -e AGENTDESK_* <image> sh -lc <command>

so the agent's command sees the project workspace and its skills and nothing else of
the machine. Availability is probed once and cached briefly: a missing ``docker`` binary
or a stopped daemon has to produce a clear message rather than a confusing exit code,
and the user is notified the first time it happens.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from .. import config

log = logging.getLogger("agentdesk.sandbox")

WORKSPACE_MOUNT = "/workspace"
SKILLS_MOUNT = "/skills"
PROBE_TIMEOUT = 8.0

#: How long an availability answer is trusted (the daemon can come and go).
CACHE_SECONDS = 30.0

MISSING_DOCKER = (
    "the shell sandbox is set to docker but the `docker` command was not found — "
    "install Docker, or set the shell backend back to local in Settings → Safety."
)

_cache: tuple[float, bool, str, str] | None = None  # (checked_at, available, detail, version)
_warned = False


def docker_selected(settings: config.Settings | None = None) -> bool:
    return str((settings or config.get_settings()).shell_backend or "local").lower() == "docker"


def image(settings: config.Settings | None = None) -> str:
    return str((settings or config.get_settings()).docker_image or "python:3.12-slim")


def network(settings: config.Settings | None = None) -> str:
    return str((settings or config.get_settings()).docker_network or "none")


def _which_docker() -> str | None:
    import shutil

    return shutil.which("docker")


def _probe() -> tuple[bool, str, str]:
    """``(available, detail, version)`` — blocking; :func:`availability` wraps it."""
    binary = _which_docker()
    if not binary:
        return False, MISSING_DOCKER, ""
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [binary, "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return False, "the Docker daemon did not answer within 8s.", ""
    except OSError as exc:  # pragma: no cover - unreadable binary
        return False, f"could not run docker: {exc}", ""
    lines = [line.strip() for line in (completed.stdout or "").splitlines() if line.strip()]
    version = lines[0] if lines else ""
    if completed.returncode != 0 or not version:
        reason = " ".join((completed.stderr or "").split())[:300] or "the daemon is not responding"
        return False, f"Docker is installed but not usable: {reason}", version
    return True, "", version


async def availability(force: bool = False) -> tuple[bool, str]:
    """``(available, detail)``. ``detail`` is empty when Docker is usable."""
    global _cache
    now = time.monotonic()
    if _cache is not None and not force and now - _cache[0] < CACHE_SECONDS:
        return _cache[1], _cache[2]
    available, detail, version = await asyncio.to_thread(_probe)
    _cache = (now, available, detail, version)
    return available, detail


async def probe() -> dict[str, Any]:
    """The payload for ``GET /api/system/sandbox``."""
    settings = config.get_settings()
    available, detail = await availability(force=True)
    version = _cache[3] if _cache else ""
    return {
        "docker_available": available,
        "docker_version": version or None,
        "backend": str(settings.shell_backend or "local").lower(),
        "image": image(settings),
        "network": network(settings),
        "error": detail or None,
    }


def reset_cache() -> None:
    """Forget the cached probe (settings changed, or a test wants a fresh answer)."""
    global _cache, _warned
    _cache = None
    _warned = False


async def warn_unavailable(detail: str) -> None:
    """Tell the user once that the sandbox they asked for is not there."""
    global _warned
    if _warned:
        return
    _warned = True
    from . import notify

    await notify.notify(
        "The shell sandbox is unavailable",
        detail,
        "error",
        {"type": "settings", "tab": "safety"},
    )


def container_name(task_id: int | None = None) -> str:
    """A predictable-but-unique name, so a cancelled or timed-out run can be killed."""
    suffix = uuid.uuid4().hex[:8]
    return f"agentdesk-{task_id or 'adhoc'}-{suffix}"


def _container_env(env: dict[str, str], skills_root: Path | None) -> list[str]:
    """``-e NAME=value`` for the ``AGENTDESK_*`` variables, remapped to container paths."""
    out: list[str] = []
    for name, value in sorted(env.items()):
        if not name.startswith("AGENTDESK_"):
            continue
        mapped = value
        if name == "AGENTDESK_WORKSPACE":
            mapped = WORKSPACE_MOUNT
        elif name == "AGENTDESK_SKILLS_DIR":
            mapped = SKILLS_MOUNT
        elif name == "AGENTDESK_SKILL_DIR" and skills_root is not None:
            try:
                mapped = f"{SKILLS_MOUNT}/{Path(value).resolve().relative_to(skills_root).as_posix()}"
            except (ValueError, OSError):
                continue  # a skill outside the mounted folder is not visible in there
        out += ["-e", f"{name}={mapped}"]
    return out


def docker_argv(
    command: str,
    *,
    workspace: Path | str,
    env: dict[str, str] | None = None,
    name: str | None = None,
    settings: config.Settings | None = None,
    mounts: list[str] | None = None,
) -> list[str]:
    """The full ``docker run`` argv for one command (no shell quoting involved).

    ``mounts`` adds extra ``-v`` specs — a custom script tool mounts its own folder at
    ``/tool`` read-only (v3.1 §19) so the script it runs is visible in the container.
    """
    resolved = config.get_settings() if settings is None else settings
    binary = _which_docker() or "docker"
    skills_root: Path | None = None
    try:
        skills_root = resolved.resolved_skills_root().resolve()
    except Exception as exc:  # noqa: BLE001 - a bad skills path only costs the mount
        log.debug("no skills mount for the sandbox: %s", exc)
    argv = [binary, "run", "--rm", "-i"]
    if name:
        argv += ["--name", name]
    argv += ["--network", network(resolved)]
    argv += ["-v", f"{Path(workspace).resolve()}:{WORKSPACE_MOUNT}", "-w", WORKSPACE_MOUNT]
    if skills_root is not None and skills_root.is_dir():
        argv += ["-v", f"{skills_root}:{SKILLS_MOUNT}:ro"]
    for spec in mounts or []:
        argv += ["-v", str(spec)]
    argv += _container_env(env or dict(os.environ), skills_root)
    argv += [image(resolved), "sh", "-lc", command]
    return argv


def kill_container(name: str) -> None:
    """Best-effort ``docker rm -f`` — killing the client does not stop the container."""
    binary = _which_docker()
    if not binary or not name:
        return
    try:
        subprocess.run(  # noqa: S603 - fixed argv, no shell
            [binary, "rm", "-f", name], capture_output=True, timeout=PROBE_TIMEOUT
        )
    except Exception as exc:  # noqa: BLE001 - the container may already be gone
        log.debug("could not remove container %s: %s", name, exc)
