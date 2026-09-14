"""Import projects from Claude Code, Codex, OpenClaw, Hermes, a folder or a description (v4.1 §33).

The adapters in :mod:`agentdesk.runtime.importers` only *read* the other tools' homes;
this module is what turns a :class:`~agentdesk.runtime.importers.Bundle` into
GrokPot rows, in one background job per ``run`` call, following §33.2 step by step:

1. the **project** (``status="active"``) and its **workspace** — linked to the original
   folder (``options.workspace == "link"``) or copied into GrokPot (``"copy"``), with a
   GitHub remote linked as the project's repository;
2. the **lead** (the instructions become its system prompt), the **agents** (Claude
   subagents) and a **plan v1** titled "Imported from <source>";
3. **skills** copied into the skills folder and attached to the lead;
4. **memories** in the project scope;
5. **sessions** as ``channel="import"`` messages plus full markdown transcripts under
   ``<workspace>/imported/<source>/``;
6. **schedules** created disabled + unapproved, each with a ``schedule_cron`` approval;
7. **MCP servers** appended to the settings switched off;
8. a marker in ``<data_dir>/imports.json``.

``import_progress`` events go out after every step, the job result stays in memory
(``GET /api/import/jobs/{id}``) and a notification fires at the end. A candidate that
fails is recorded in the job's ``warnings`` and the job carries on with the next one;
nothing raises out of the job.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import uuid
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from .. import config, db, store
from ..events import bus
from . import administrator, agent_runner, approvals, importers, notify, prompts, scheduler
from . import skills as skills_runtime
from .importers import DEFAULT_WORKSPACE_MODE, HOME_SOURCES, Bundle, ImportedAgent, Options, base
from .importers import describe as describe_source
from .inbox import orchestrator, publish_state

log = logging.getLogger("agentdesk.importer")

#: The steps of one candidate, in order — the progress bar counts them (§33.2).
STEPS: tuple[str, ...] = ("load", "project", "workspace", "agents", "skills", "memory", "sessions", "cron", "mcp", "record")

#: Finished jobs kept in memory for ``GET /api/import/jobs/{id}``.
MAX_JOBS = 50

#: Where the full transcripts go, under the project's workspace (§33.2.5).
TRANSCRIPTS_DIR = "imported"

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

_jobs: dict[str, dict[str, Any]] = {}
_tasks: dict[str, asyncio.Task[None]] = {}


class ImporterError(ValueError):
    """A bad request: unknown source or candidate, a missing path, empty input (→ 400)."""


class _Recorded(Exception):
    """A candidate failure that is already in the job's warnings (with the step it stopped at)."""


# --------------------------------------------------------------------------- #
# Sources, scan, preview
# --------------------------------------------------------------------------- #


def adapter_for(source: str) -> importers.Adapter:
    adapter = importers.get(source)
    if adapter is None:
        known = ", ".join(importers.SOURCES)
        raise ImporterError(f"unknown import source '{source}' — one of {known}.")
    return adapter


def sources() -> list[dict[str, Any]]:
    """``GET /api/import/sources`` — cheap: what is installed, never a deep scan."""
    out: list[dict[str, Any]] = []
    for source_id, adapter in importers.SOURCES.items():
        try:
            info = adapter.available()
        except Exception as exc:  # noqa: BLE001 - a broken home must not hide the others
            log.warning("could not check %s: %s", source_id, exc)
            info = {"found": False, "home": None, "note": f"could not check: {exc}"}
        candidates = info.get("candidates")
        out.append(
            {
                "id": source_id,
                "name": adapter.NAME,
                "found": bool(info.get("found")),
                "home": info.get("home"),
                "note": str(info.get("note") or ""),
                "candidates": int(candidates) if isinstance(candidates, int) else None,
                "blurb": adapter.BLURB,
                "default_workspace": DEFAULT_WORKSPACE_MODE.get(source_id),
            }
        )
    return out


def remember_home(source: str, path: str) -> str:
    """Save a home override into ``settings.import_paths`` (§33.3) when it is a real folder."""
    text = str(path or "").strip()
    if not text or source not in HOME_SOURCES:
        return text
    if not base.is_dir(Path(text).expanduser()):
        return text
    current = dict(config.get_settings().import_paths or {})
    if current.get(source) != text:
        current[source] = text
        config.update_settings({"import_paths": current})
    return text


def scan(source: str, path: str = "") -> dict[str, Any]:
    adapter = adapter_for(source)
    if adapter.ID == describe_source.ID:
        raise ImporterError("a description is not scanned — POST /api/import/describe with the text.")
    if adapter.ID == importers.folder.ID and not str(path or "").strip():
        raise ImporterError("path is required: the folder to import.")
    try:
        result = adapter.scan(str(path or ""))
    except Exception as exc:  # noqa: BLE001 - an adapter bug is a warning, never a 500
        log.warning("scan of %s failed: %s", source, exc)
        home = adapter.home(str(path or ""))
        result = base.ScanResult(source=adapter.ID, home=str(home) if home else None, found=False)
        result.warnings.append(f"scan failed: {type(exc).__name__}: {exc}")
    return result.to_dict()


def preview(source: str, candidate_id: str, path: str = "") -> dict[str, Any]:
    adapter = adapter_for(source)
    if adapter.ID == describe_source.ID:
        raise ImporterError("a description has no preview — POST /api/import/describe with the text.")
    ident = str(candidate_id or "").strip() or (str(path or "").strip() if adapter.ID == importers.folder.ID else "")
    if not ident:
        raise ImporterError("candidate_id is required.")
    try:
        manifest = adapter.manifest(ident, Options(), str(path or ""))
    except Exception as exc:  # noqa: BLE001 - never a 500
        log.warning("preview of %s %s failed: %s", source, ident, exc)
        manifest = _empty_manifest(adapter.ID, ident, [f"preview failed: {type(exc).__name__}: {exc}"])
    if manifest is None:
        raise ImporterError(f"{adapter.NAME} has no candidate '{ident}'.")
    manifest["already_imported"] = base.marker_for(adapter.ID, ident)
    manifest["workspace_default"] = DEFAULT_WORKSPACE_MODE.get(adapter.ID)
    return manifest


def _empty_manifest(source: str, candidate_id: str, warnings: list[str]) -> dict[str, Any]:
    bundle = Bundle(source=source, candidate_id=candidate_id, name=Path(candidate_id).name or candidate_id, warnings=warnings)
    return bundle.manifest()


# --------------------------------------------------------------------------- #
# Jobs
# --------------------------------------------------------------------------- #


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def job(job_id: str) -> dict[str, Any] | None:
    record = _jobs.get(str(job_id or ""))
    return _job_payload(record) if record else None


def jobs() -> list[dict[str, Any]]:
    return [_job_payload(record) for record in _jobs.values()]


async def wait(job_id: str, timeout: float = 60.0) -> dict[str, Any] | None:
    """Wait for a job to finish (tests and scripts); the job record, or ``None`` when unknown."""
    task = _tasks.get(str(job_id or ""))
    if task is not None:
        with suppress(asyncio.TimeoutError, TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout)
    return job(job_id)


def _job_payload(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": record["job_id"],
        "status": record["status"],
        "source": record["source"],
        "candidate_ids": list(record["candidate_ids"]),
        "options": dict(record["options"]),
        "step": record.get("step"),
        "done": record.get("done", 0),
        "total": record.get("total", 0),
        "message": record.get("message") or "",
        "projects": [dict(p) for p in record.get("projects") or []],
        "warnings": list(record.get("warnings") or []),
        "error": record.get("error"),
        "started_at": record.get("started_at"),
        "finished_at": record.get("finished_at"),
    }


def _publish_progress(record: dict[str, Any], project_id: int | None = None) -> None:
    bus.publish(
        "import_progress",
        job_id=record["job_id"],
        status=record["status"],
        step=record.get("step"),
        done=record.get("done", 0),
        total=record.get("total", 0),
        message=record.get("message") or "",
        project_id=project_id,
    )


def _trim_jobs() -> None:
    finished = [k for k, v in _jobs.items() if v["status"] != "running"]
    while len(_jobs) > MAX_JOBS and finished:
        _jobs.pop(finished.pop(0), None)


async def run(source: str, candidate_ids: list[str], options: Any = None, path: str = "") -> str:
    """Start the import job for ``candidate_ids`` and return its id (§33.2)."""
    adapter = adapter_for(source)
    if adapter.ID == describe_source.ID:
        raise ImporterError("a description is imported with POST /api/import/describe.")
    ids = [str(c).strip() for c in (candidate_ids or []) if str(c or "").strip()]
    if adapter.ID == importers.folder.ID and not ids and str(path or "").strip():
        ids = [str(path).strip()]
    if not ids:
        raise ImporterError("candidate_ids is empty — pick at least one candidate.")
    opts = Options.from_dict(options)
    job_id = uuid.uuid4().hex[:12]
    record: dict[str, Any] = {
        "job_id": job_id,
        "status": "running",
        "source": adapter.ID,
        "candidate_ids": ids,
        "options": opts.to_dict(),
        "path": str(path or ""),
        "step": "queued",
        "done": 0,
        "total": len(ids) * len(STEPS),
        "message": f"Importing {len(ids)} candidate{'s' if len(ids) != 1 else ''} from {adapter.NAME}…",
        "projects": [],
        "warnings": [],
        "error": None,
        "started_at": _now(),
        "finished_at": None,
    }
    _jobs[job_id] = record
    _trim_jobs()
    task = asyncio.create_task(_run_job(record, adapter, opts), name=f"import-{job_id}")
    _tasks[job_id] = task
    task.add_done_callback(lambda done: _tasks.pop(job_id, None) if _tasks.get(job_id) is done else None)
    _publish_progress(record)
    return job_id


async def _run_job(record: dict[str, Any], adapter: importers.Adapter, opts: Options) -> None:
    job_id = record["job_id"]
    try:
        for candidate_id in record["candidate_ids"]:
            try:
                await _import_candidate(record, adapter, candidate_id, opts)
            except asyncio.CancelledError:
                raise
            except _Recorded:
                continue
            except Exception as exc:  # noqa: BLE001 - one bad candidate must not stop the rest
                log.warning("import of %s (%s) failed: %s", candidate_id, adapter.ID, exc)
                record["warnings"].append(f"{candidate_id}: {type(exc).__name__}: {exc}")
        record["status"] = "done"
        record["step"] = "done"
        record["done"] = record["total"]
        names = [p["name"] for p in record["projects"]]
        count = len(names)
        record["message"] = (
            f"Imported {count} project{'s' if count != 1 else ''} from {adapter.NAME}"
            if count
            else f"Nothing was imported from {adapter.NAME}"
        )
    except asyncio.CancelledError:
        record["status"] = "error"
        record["error"] = "cancelled"
        record["finished_at"] = _now()
        raise
    except Exception as exc:  # noqa: BLE001 - the job must never die silently
        log.exception("import job %s failed", job_id)
        record["status"] = "error"
        record["error"] = f"{type(exc).__name__}: {exc}"
    record["finished_at"] = _now()
    last = record["projects"][-1]["id"] if record["projects"] else None
    _publish_progress(record, last)
    with suppress(Exception):
        await publish_state()
    with suppress(Exception):
        if record["projects"]:
            body = ", ".join(p["name"] for p in record["projects"])
            if record["warnings"]:
                body += f" — {len(record['warnings'])} warning{'s' if len(record['warnings']) != 1 else ''}"
            await notify.notify(record["message"], body, "info", {"type": "project", "id": last})
        else:
            detail = record["error"] or (record["warnings"][0] if record["warnings"] else "nothing to import")
            await notify.notify(f"Import from {adapter.NAME} did not create a project", detail, "warning")


def _step(record: dict[str, Any], step: str, message: str, project_id: int | None = None) -> None:
    record["step"] = step
    record["message"] = message
    record["done"] = min(record["total"], int(record.get("done", 0)) + 1)
    _publish_progress(record, project_id)


async def _import_candidate(record: dict[str, Any], adapter: importers.Adapter, candidate_id: str, opts: Options) -> None:
    _step(record, "load", f"Reading {Path(candidate_id).name or candidate_id}…")
    bundle = await asyncio.to_thread(adapter.load, candidate_id, opts, record.get("path") or "")
    if bundle is None:
        raise ImporterError(f"{adapter.NAME} has no candidate '{candidate_id}'.")
    warnings: list[str] = list(bundle.warnings)
    label = bundle.name

    # 1. the project
    _step(record, "project", f"Creating the project {label}")
    goal = bundle.goal or f"Imported from {adapter.NAME}."
    project = await db.run_db(store.create_project, bundle.name, goal, "active")
    project_id = int(project["id"])
    record["projects"].append({"id": project_id, "name": project["name"], "source": adapter.ID, "candidate_id": candidate_id})
    bus.publish("project", project=project)
    summary: dict[str, Any] = {}
    try:
        mode = opts.workspace or DEFAULT_WORKSPACE_MODE.get(adapter.ID, "copy")
        _step(record, "workspace", f"{'Linking' if mode == 'link' else 'Copying'} the workspace of {label}", project_id)
        project, summary["workspace"] = await _attach_workspace(project, bundle, mode, warnings)

        _step(record, "agents", f"Creating the agents of {label}", project_id)
        lead, workers = await _create_agents(project, bundle, adapter, warnings)
        summary["agents"] = 1 + len(workers)

        _step(record, "skills", f"Importing the skills of {label}", project_id)
        summary["skills"] = await _import_skills(bundle, lead, workers, opts, warnings)

        _step(record, "memory", f"Importing the memory of {label}", project_id)
        summary["memories"] = await _import_memories(project_id, bundle, adapter, opts, warnings)

        _step(record, "sessions", f"Importing the sessions of {label}", project_id)
        summary["sessions"] = await _import_sessions(project, bundle, adapter, opts, warnings)

        _step(record, "cron", f"Importing the schedules of {label}", project_id)
        summary["cron"] = await _import_cron(project, bundle, lead, adapter, opts, warnings)

        _step(record, "mcp", f"Adding the MCP servers of {label}", project_id)
        summary["mcp"] = await _import_mcp(bundle, adapter, opts, warnings)

        await _write_plan(project, bundle, adapter, lead, workers, summary, warnings)

        _step(record, "record", f"Recording the import of {label}", project_id)
        await asyncio.to_thread(base.add_marker, adapter.ID, candidate_id, project_id, project["name"])
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - recorded on the job; the project that exists is kept
        log.warning("import of %s stopped at %s: %s", label, record.get("step"), exc)
        warnings.append(f"the import stopped at step '{record.get('step')}' — project {project_id} was kept: {exc}")
        raise _Recorded(str(exc)) from exc
    finally:
        record["warnings"].extend(f"{label}: {text}" for text in warnings)
        with suppress(Exception):
            await publish_state()


# --------------------------------------------------------------------------- #
# 1. workspace
# --------------------------------------------------------------------------- #


async def _attach_workspace(
    project: dict[str, Any], bundle: Bundle, mode: str, warnings: list[str]
) -> tuple[dict[str, Any], dict[str, Any]]:
    project_id = int(project["id"])
    source = Path(bundle.path).expanduser() if bundle.path else None
    if source is None or not base.is_dir(source):
        if bundle.path:
            warnings.append(f"{bundle.path} does not exist — the project keeps its own workspace")
        return project, {"mode": "none", "path": project["workspace_path"]}
    outcome: dict[str, Any] = {"mode": mode, "path": str(source)}
    if mode == "link":
        updated = await db.run_db(store.update_project, project_id, workspace_path=str(source))
        project = updated or project
    else:
        target = Path(project["workspace_path"])
        stats = await asyncio.to_thread(_copy_workspace, source, target, warnings)
        outcome.update(stats)
        outcome["path"] = str(target)

    remote = await asyncio.to_thread(base.git_remote, source)
    if remote.get("github_url"):
        linked = await db.run_db(
            store.set_project_repo,
            project_id,
            repo_url=remote["github_url"],
            repo_branch=remote.get("branch") or "",
            repo_path=str(source),
        )
        project = linked or project
        outcome["repo_url"] = remote["github_url"]
        outcome["repo_branch"] = remote.get("branch") or ""
        try:
            from . import gitops

            status = await gitops.status(source)
            project = await db.run_db(store.set_repo_status, project_id, status) or project
        except Exception as exc:  # noqa: BLE001 - the cached status is a nicety
            log.debug("could not read the git status of %s: %s", source, exc)
    elif remote.get("remote"):
        warnings.append(f"the git remote {remote['remote']} is not on GitHub — the repository was not linked")
    bus.publish("project", project=project)
    return project, outcome


def _copy_workspace(source: Path, target: Path, warnings: list[str]) -> dict[str, Any]:
    """Copy the workspace into ``target`` (§33.2.1).

    Everything comes along except dependency/VCS folders (``node_modules``, ``.git``,
    ``.venv``…), symlinks, and files above the per-file limit. The copy stops at the
    total-size or file-count limit and says exactly which one it hit and where to raise
    it — the ``import_copy_max_*`` settings (Settings → General → Import) — or that
    "use the folder in place" needs no copy at all.
    """
    limits = base.copy_limits()
    files = 0
    total = 0
    skipped_large = 0
    largest = 0
    largest_name = ""
    try:
        source_resolved = source.resolve()
        target_resolved = target.resolve()
    except OSError:
        source_resolved, target_resolved = source, target

    def stopped(by: str, reason: str) -> dict[str, Any]:
        warnings.append(
            f"the workspace copy stopped after {files:,} files ({base.size_label(total)}) — {reason}. "
            f"The rest is still in {source}. Raise the limit under Settings → General → Import, or import "
            f"again with \"Use the folder in place\" (no copy, no limit)."
        )
        return {
            "files": files,
            "bytes": total,
            "skipped": skipped_large,
            "capped": True,
            "capped_by": by,
            "limits": limits,
        }

    for dirpath, dirnames, filenames in os.walk(source):
        current = Path(dirpath)
        try:
            relative = current.relative_to(source)
        except ValueError:  # pragma: no cover - os.walk stays under source
            continue
        dirnames[:] = sorted(d for d in dirnames if d not in base.SKIP_DIRS and not d.startswith(".git"))
        try:
            here = current.resolve()
        except OSError:
            here = current
        if here == target_resolved or target_resolved in here.parents:
            dirnames[:] = []
            continue
        for name in sorted(filenames):
            file = current / name
            try:
                if file.is_symlink():
                    continue
                size = file.stat().st_size
            except OSError:
                continue
            if size > limits["file_bytes"]:
                skipped_large += 1
                if size > largest:
                    largest, largest_name = size, str(file.relative_to(source))
                continue
            if files >= limits["files"]:
                return stopped("files", f"the {limits['files']:,}-file limit was reached")
            if total + size > limits["total_bytes"]:
                return stopped("bytes", f"the {base.size_label(limits['total_bytes'])} total-size limit was reached")
            destination = target / relative / name
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(file, destination)
            except OSError as exc:
                warnings.append(
                    f"could not copy {file.relative_to(source_resolved) if file.is_absolute() else file}: "
                    f"{exc.strerror or exc}"
                )
                continue
            files += 1
            total += size
    if skipped_large:
        warnings.append(
            f"{skipped_large:,} file(s) larger than {base.size_label(limits['file_bytes'])} were not copied "
            f"(largest: {largest_name}, {base.size_label(largest)}) — raise the per-file limit under "
            f"Settings → General → Import, or use the folder in place."
        )
    return {"files": files, "bytes": total, "skipped": skipped_large, "limits": limits}


# --------------------------------------------------------------------------- #
# 2. lead, agents, plan
# --------------------------------------------------------------------------- #


def _lead_prompt(bundle: Bundle, adapter: importers.Adapter, lead_name: str, project: dict[str, Any]) -> str:
    origin = ", ".join(bundle.instructions_from) if bundle.instructions_from else ""
    header = f"Imported from {adapter.NAME}" + (f" — instructions from {origin}" if origin else "") + "."
    if bundle.instructions.strip():
        return f"{header}\n\n{bundle.instructions.strip()}\n\n{prompts.LEAD_HINT}"
    generic = prompts.lead_system_prompt(name=lead_name, project=project["name"], goal=project["goal"])
    return f"{generic}\n\n{header} No instructions file was found in the source, so this is the standard lead prompt."


def _worker_prompt(spec: ImportedAgent, adapter: importers.Adapter, lead_name: str, project: dict[str, Any]) -> str:
    header = f"Imported from {adapter.NAME} ({spec.source_file})." if spec.source_file else f"Imported from {adapter.NAME}."
    body = spec.prompt.strip() or prompts.worker_system_prompt(
        name=spec.name, role=spec.role, project=project["name"], goal=project["goal"]
    )
    lead_line = prompts.worker_lead_line(lead_name)
    return f"{header}\n\n{body}" + (f"\n\n{lead_line}" if lead_line else "")


async def _create_agents(
    project: dict[str, Any], bundle: Bundle, adapter: importers.Adapter, warnings: list[str]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    project_id = int(project["id"])
    lead_name = (bundle.lead_name or "").strip() or f"{project['name']} Lead"
    origin = ", ".join(bundle.instructions_from) if bundle.instructions_from else adapter.NAME
    rationale = f"imported from {origin}" + (f" (model {bundle.model})" if bundle.model else "")
    lead = await db.run_db(
        store.create_agent,
        name=lead_name,
        role=prompts.LEAD_ROLE,
        system_prompt=_lead_prompt(bundle, adapter, lead_name, project),
        kind="lead",
        project_id=project_id,
        model="auto",
        recommended_tier=bundle.tier,
        rationale=rationale,
    )
    bus.publish("agent", agent=lead)
    refreshed = await db.run_db(store.get_project, project_id)
    if refreshed is not None:
        bus.publish("project", project=refreshed)
    workers: list[dict[str, Any]] = []
    taken = {lead_name.lower()}
    for spec in bundle.agents:
        name = (spec.name or "").strip() or "Imported agent"
        if name.lower() in taken:
            name = f"{name} ({adapter.NAME})"
        taken.add(name.lower())
        try:
            worker = await db.run_db(
                store.create_agent,
                name=name,
                role=spec.role or "Imported agent",
                system_prompt=_worker_prompt(spec, adapter, lead_name, project),
                kind="worker",
                project_id=project_id,
                model="auto",
                recommended_tier=spec.tier if spec.tier in administrator.VALID_TIERS else "standard",
                rationale=f"imported from {spec.source_file or adapter.NAME}" + (f" (model {spec.model})" if spec.model else ""),
            )
        except Exception as exc:  # noqa: BLE001 - one bad agent file must not stop the import
            warnings.append(f"could not create the agent {name}: {exc}")
            continue
        bus.publish("agent", agent=worker)
        workers.append({**worker, "_spec": spec})
    return lead, workers


async def _write_plan(
    project: dict[str, Any],
    bundle: Bundle,
    adapter: importers.Adapter,
    lead: dict[str, Any],
    workers: list[dict[str, Any]],
    summary: dict[str, Any],
    warnings: list[str],
) -> dict[str, Any]:
    project_id = int(project["id"])
    title = f"Imported from {adapter.NAME}"
    roster: list[dict[str, Any]] = [
        {
            "name": lead["name"],
            "role": lead["role"],
            "recommended_tier": lead["recommended_tier"],
            "rationale": lead["rationale"],
            "kind": "lead",
            "source_file": ", ".join(bundle.instructions_from),
        }
    ]
    for worker in workers:
        spec: ImportedAgent | None = worker.get("_spec")
        roster.append(
            {
                "name": worker["name"],
                "role": worker["role"],
                "recommended_tier": worker["recommended_tier"],
                "rationale": worker["rationale"],
                "kind": "worker",
                "source_file": spec.source_file if spec else "",
            }
        )
    workspace = summary.get("workspace") or {}
    lines = [f"# {title}", "", f"**Source:** {bundle.path or bundle.candidate_id} ({adapter.NAME}, candidate `{bundle.candidate_id}`)", ""]
    if project.get("goal"):
        lines += [f"**Goal:** {project['goal']}", ""]
    lines += ["## Agents", "", "| Agent | Role | Tier | Why |", "|---|---|---|---|"]
    for entry in roster:
        lines.append(f"| {entry['name']} | {entry['role']} | {entry['recommended_tier']} | {entry['rationale']} |")
    lines += ["", "## What was imported", ""]
    origin = ", ".join(bundle.instructions_from) if bundle.instructions_from else "none found"
    lines.append(f"- Instructions: {len(bundle.instructions):,} chars from {origin}")
    mode = workspace.get("mode")
    if mode == "link":
        lines.append(f"- Workspace: used in place at `{workspace.get('path')}`")
    elif mode == "copy":
        lines.append(f"- Workspace: {workspace.get('files', 0)} files copied from `{bundle.path}`")
    else:
        lines.append("- Workspace: GrokPot's own folder (the source folder was not found)")
    if workspace.get("repo_url"):
        lines.append(f"- Repository: {workspace['repo_url']} (branch {workspace.get('repo_branch') or '?'})")
    skills = summary.get("skills") or []
    lines.append(f"- Skills: {', '.join(skills) if skills else 'none'}")
    lines.append(f"- Memories: {summary.get('memories', 0)}")
    lines.append(
        f"- Sessions: {summary.get('sessions', 0)} of {bundle.sessions_total} "
        f"(full transcripts under `{TRANSCRIPTS_DIR}/{adapter.ID}/`)"
    )
    lines.append(f"- Schedules: {summary.get('cron', 0)} (each waits for your approval)")
    lines.append(f"- MCP servers: {summary.get('mcp', 0)} (added switched off)")
    if bundle.note:
        lines += ["", f"_{bundle.note}_"]
    if warnings:
        lines += ["", "## Warnings", ""] + [f"- {w}" for w in warnings]
    payload = {
        "name": project["name"],
        "goal": project.get("goal") or "",
        "summary": f"{title}: the lead carries the original instructions; skills, memory and sessions were brought over.",
        "source": adapter.ID,
        "candidate_id": bundle.candidate_id,
        "agents": roster,
        "imported": {**{k: v for k, v in summary.items() if k != "workspace"}, "workspace": workspace},
        "warnings": list(warnings),
    }
    plan = await db.run_db(store.create_plan, project_id, "\n".join(lines), payload)
    bus.publish("plan", plan=plan)
    return plan


# --------------------------------------------------------------------------- #
# 3. skills
# --------------------------------------------------------------------------- #


async def _import_skills(
    bundle: Bundle, lead: dict[str, Any], workers: list[dict[str, Any]], opts: Options, warnings: list[str]
) -> list[str]:
    if not opts.skills or not bundle.skills:
        return []
    slugs: list[str] = []
    names: dict[str, str] = {}
    for skill in bundle.skills:
        try:
            record = await asyncio.to_thread(skills_runtime.import_folder, skill.path, name_hint=skill.slug_hint or skill.name)
        except (skills_runtime.SkillError, OSError) as exc:
            warnings.append(f"skill {skill.source_file or skill.path}: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001 - a broken skill folder must not stop the import
            warnings.append(f"skill {skill.source_file or skill.path}: {type(exc).__name__}: {exc}")
            continue
        if record["slug"] not in slugs:
            slugs.append(record["slug"])
        names[record["slug"]] = str(record.get("name") or skill.name)
    if not slugs:
        return []
    await db.run_db(store.set_agent_skills, int(lead["id"]), sorted(set(lead.get("skills") or []) | set(slugs)))
    # A subagent that names a skill in its prompt (or its front-matter) gets it too.
    for worker in workers:
        spec: ImportedAgent | None = worker.get("_spec")
        haystack = (worker.get("system_prompt") or "").lower()
        wanted = {s.lower() for s in (spec.skills if spec else [])}
        mine = [
            slug
            for slug in slugs
            if slug in wanted or names[slug].lower() in wanted or _mentions_skill(haystack, slug, names[slug])
        ]
        if mine:
            await db.run_db(store.set_agent_skills, int(worker["id"]), mine)
    bus.publish("skills_changed", skills=await db.run_db(store.skills_with_usage))
    return slugs


def _mentions_skill(haystack: str, slug: str, name: str) -> bool:
    """Whether a prompt obviously refers to a skill: its name as a phrase, its slug as a
    word (three letters or more), or ``/slug`` / ``skill slug`` / ``slug skill``."""
    label = " ".join(str(name or "").lower().split())
    if len(label) >= 3 and re.search(rf"\b{re.escape(label)}\b", haystack):
        return True
    if len(slug) >= 3 and re.search(rf"\b{re.escape(slug)}\b", haystack):
        return True
    return any(needle in haystack for needle in (f"/{slug}", f"skill {slug}", f"skill `{slug}`", f"{slug} skill"))


# --------------------------------------------------------------------------- #
# 4. memory
# --------------------------------------------------------------------------- #


def _upsert_memories(session: Session, project_id: int, source: str, memories: list[Any]) -> int:
    count = 0
    for item in memories:
        content = str(item.content or "").strip()
        if not content:
            continue
        store.upsert_memory(
            session,
            scope=f"project:{project_id}",
            key=str(item.key or "")[:120],
            content=content,
            tags=["import", source],
            pinned=bool(item.pinned),
            source=f"import:{source}",
        )
        count += 1
    return count


async def _import_memories(project_id: int, bundle: Bundle, adapter: importers.Adapter, opts: Options, warnings: list[str]) -> int:
    if not opts.memory or not bundle.memories:
        return 0
    try:
        return await db.run_db(_upsert_memories, project_id, adapter.ID, bundle.memories)
    except Exception as exc:  # noqa: BLE001 - memory is never worth losing the project
        warnings.append(f"memory could not be imported: {exc}")
        return 0


# --------------------------------------------------------------------------- #
# 5. sessions
# --------------------------------------------------------------------------- #


def _safe_name(value: str) -> str:
    text = _SAFE_NAME_RE.sub("-", str(value or "")).strip("-.")
    return (text or "session")[:80]


def _transcript_markdown(session: base.ImportedSession, adapter: importers.Adapter) -> str:
    lines = [f"# {session.title or session.id}", ""]
    lines.append(f"Imported from {adapter.NAME} · session `{session.id}`" + (f" · last activity {session.updated_at}" if session.updated_at else ""))
    if session.source_file:
        lines.append(f"Source: `{session.source_file}`")
    if session.model:
        lines.append(f"Model: {session.model}")
    lines += ["", "---", ""]
    for item in session.messages:
        who = "User" if item.get("role") == "user" else "Assistant" if item.get("role") == "assistant" else "System"
        stamp = f" · {item['ts']}" if item.get("ts") else ""
        lines += [f"## {who}{stamp}", "", str(item.get("content") or ""), ""]
    return "\n".join(lines).rstrip() + "\n"


def _write_transcripts(folder: Path, sessions: list[base.ImportedSession], adapter: importers.Adapter, warnings: list[str]) -> int:
    written = 0
    try:
        folder.mkdir(parents=True, exist_ok=True)
        ignore = folder.parent / ".gitignore"
        if not ignore.exists():
            # Keeps the transcripts out of the user's own `git status` when the folder is used in place.
            ignore.write_text("*\n", encoding="utf-8")
    except OSError as exc:
        warnings.append(f"could not create {folder}: {exc.strerror or exc}")
        return 0
    for session in sessions:
        path = folder / f"{_safe_name(session.id)}.md"
        try:
            path.write_text(_transcript_markdown(session, adapter), encoding="utf-8")
            written += 1
        except OSError as exc:
            warnings.append(f"could not write {path.name}: {exc.strerror or exc}")
    return written


def _insert_session_rows(session: Session, project_id: int, rows: list[tuple[str, str]]) -> int:
    for role, content in rows:
        store.add_message(session, content=content, role=role, channel="import", project_id=project_id)
    return len(rows)


async def _import_sessions(
    project: dict[str, Any], bundle: Bundle, adapter: importers.Adapter, opts: Options, warnings: list[str]
) -> int:
    if opts.sessions <= 0 or not bundle.sessions:
        return 0
    selected = bundle.sessions[: opts.sessions]
    workspace = Path(str(project.get("workspace_path") or ""))
    folder = workspace / TRANSCRIPTS_DIR / adapter.ID
    await asyncio.to_thread(_write_transcripts, folder, selected, adapter, warnings)
    imported = 0
    for session in reversed(selected):  # oldest of the selected first, so ids read chronologically
        when = (session.updated_at or "")[:10] or "unknown date"
        note = f"Imported from {adapter.NAME}: {session.title or session.id} ({when})"
        tail = session.messages[-opts.messages_per_session :] if opts.messages_per_session > 0 else []
        rows: list[tuple[str, str]] = [("system", note)]
        rows += [(str(item.get("role") or "user"), str(item.get("content") or "")) for item in tail if str(item.get("content") or "").strip()]
        try:
            await db.run_db(_insert_session_rows, int(project["id"]), rows)
        except Exception as exc:  # noqa: BLE001 - keep going with the next session
            warnings.append(f"session {session.id} could not be stored: {exc}")
            continue
        imported += 1
    return imported


# --------------------------------------------------------------------------- #
# 6. schedules
# --------------------------------------------------------------------------- #


async def _import_cron(
    project: dict[str, Any], bundle: Bundle, lead: dict[str, Any], adapter: importers.Adapter, opts: Options, warnings: list[str]
) -> int:
    if not opts.cron or not bundle.cron:
        return 0
    created = 0
    for item in bundle.cron:
        if not item.schedule:
            warnings.append(f"schedule '{item.name}' ({item.raw_schedule or 'no schedule'}) was skipped: {item.note or 'not a cron schedule'}")
            continue
        instructions = item.prompt.strip() or item.name
        note = f"Imported from {adapter.NAME}: '{item.name}'" + ("" if item.enabled else " (it was disabled there)")
        instructions = f"{instructions}\n\n({note})"
        try:
            row = await scheduler.add_cron(int(lead["id"]), item.schedule, instructions, approved=False, enabled=False)
        except ValueError as exc:
            warnings.append(f"schedule '{item.name}': {exc}")
            continue
        try:
            await approvals.file_deferred(
                agent_id=int(lead["id"]),
                tool="schedule_cron",
                arguments={
                    "cron_id": row["id"],
                    "agent": lead["name"],
                    "cron_expr": row["cron_expr"],
                    "human_freq": row["human_freq"],
                    "instructions": row["instructions"],
                    "imported_from": adapter.ID,
                },
                reason=f"imported from {adapter.NAME}",
                project_id=int(project["id"]),
            )
        except Exception as exc:  # noqa: BLE001 - the row exists (inert); the user can enable it by hand
            warnings.append(f"schedule '{item.name}' was created but its approval could not be filed: {exc}")
        created += 1
    return created


# --------------------------------------------------------------------------- #
# 7. MCP servers
# --------------------------------------------------------------------------- #


def _same_server(existing: dict[str, Any], server: base.ImportedMcp) -> bool:
    if server.url:
        return str(existing.get("url") or "").strip() == server.url
    return (
        str(existing.get("command") or "").strip() == server.command
        and [str(a) for a in (existing.get("args") or [])] == list(server.args)
    )


async def _import_mcp(bundle: Bundle, adapter: importers.Adapter, opts: Options, warnings: list[str]) -> int:
    if not opts.mcp or not bundle.mcp:
        return 0
    servers = [entry.model_dump() for entry in config.get_settings().mcp_servers]
    taken = {str(entry.get("id") or "") for entry in servers}
    added = 0
    for server in bundle.mcp:
        match = next((entry for entry in servers if _same_server(entry, server)), None)
        if match is not None:
            warnings.append(f"MCP server {server.name or server.id} is already configured as '{match.get('id')}' — skipped")
            continue
        ident = server.id
        counter = 2
        while ident in taken:
            ident = f"{server.id}-{counter}"
            counter += 1
        taken.add(ident)
        servers.append(
            {
                "id": ident,
                "name": server.name or server.id,
                "transport": server.transport,
                "command": server.command,
                "args": list(server.args),
                "env": dict(server.env),
                "url": server.url,
                "headers": dict(server.headers),
                "enabled": False,
                "requires_approval": False,
                "agents": "all",
            }
        )
        added += 1
    if added:
        try:
            await asyncio.to_thread(config.update_settings, {"mcp_servers": servers})
        except Exception as exc:  # noqa: BLE001 - settings validation
            warnings.append(f"MCP servers could not be saved: {exc}")
            return 0
    return added


# --------------------------------------------------------------------------- #
# History
# --------------------------------------------------------------------------- #


def history() -> list[dict[str, Any]]:
    rows = base.read_markers()
    out = [
        {
            "source": str(row.get("source") or ""),
            "candidate_id": str(row.get("candidate_id") or ""),
            "project_id": int(row.get("project_id") or 0),
            "name": row.get("name"),
            "imported_at": row.get("imported_at"),
        }
        for row in rows
    ]
    out.sort(key=lambda row: str(row.get("imported_at") or ""), reverse=True)
    return out


def forget(project_id: int) -> bool:
    return base.forget_marker(int(project_id))


# --------------------------------------------------------------------------- #
# A pasted description (Grok Bot and anything else) — §33.3 describe
# --------------------------------------------------------------------------- #


def _name_from_description(text: str) -> str:
    """A provisional project name from the first line of a description."""
    for raw in text.splitlines():
        line = base.strip_markdown(raw).strip(" -–—:#*•\t")
        if not line:
            continue
        line = re.sub(r"[.!?].*$", "", line).strip() if len(line) > 60 else line
        if len(line) > 60:
            line = " ".join(line.split()[:6])
        return line[:60].strip() or "Imported bots"
    return "Imported bots"


#: How long the Administrator gets to plan a described project (the same budget as
#: ``POST /api/projects``).
PLANNING_TIMEOUT = 900.0


def _describe_instructions(name: str, text: str) -> str:
    """The standard "start a new project" brief plus what a pasted team needs.

    Deliberately the same opening sentence as ``POST /api/projects`` uses, so the
    Administrator (and the mock provider the tests run on) takes exactly the path it
    takes for any new project: create it, plan it, create the agents, assign work.
    """
    goal = f"{describe_source.GOAL_PREFIX}{text}"
    return (
        f"Start a new project called {name}. Goal: {goal}\n"
        "Create the project, write plan v1, create the agents it needs, and assign their first tasks.\n\n"
        "This project rebuilds a team of agents (\"bots\") the user had in another tool — Grok Bot or "
        "similar, which has no export — from the description above: plan one agent per bot, the first one "
        "being the Project Lead, carrying over each bot's purpose, instructions, routines and connected "
        "tools into its system prompt; schedule_cron every routine or recurring schedule the description "
        "mentions on the agent that owns it (each schedule waits for the user's approval — say so in your "
        "summary); assign the first concrete task of each agent that can start now; and reply with a short "
        "summary that names the project and the agents you created."
    )


async def describe(text: str, name: str = "") -> dict[str, Any]:
    """Rebuild a described team as a project — the ordinary new-project path, with the
    description as the goal — and return once the Administrator has planned it."""
    body = str(text or "").strip()
    if not body:
        raise ImporterError("paste a description first.")
    body = base.cap_text(body, describe_source.MAX_TEXT)
    title = str(name or "").strip()[:120] or _name_from_description(body)
    admin = await db.run_db(store.get_agent_by_kind, "administrator")
    if admin is None:
        admin = (await db.run_db(store.ensure_core_agents))["administrator"]
    known_before = {p["id"] for p in await db.run_db(store.list_projects)}
    task, reply = await agent_runner.run_task_now(
        int(admin["id"]),
        f"Start new project: {title}",
        _describe_instructions(title, body),
        timeout=PLANNING_TIMEOUT,
    )
    project_id = orchestrator.task_scratch(int(task["id"])).get("project_id")
    if not project_id:
        created = [p for p in await db.run_db(store.list_projects) if p["id"] not in known_before]
        matching = [p for p in created if p["name"].strip().lower() == title.lower()] or created
        if not matching:
            raise ImporterError(f"the Administrator did not create a project. It replied: {str(reply)[:400]}")
        project_id = int(matching[-1]["id"])
    project_id = int(project_id)
    await administrator.ensure_lead(project_id)
    project = await db.run_db(store.get_project, project_id)
    if project is None:  # pragma: no cover - deleted mid-planning
        raise ImporterError("the project disappeared while the Administrator was planning it.")
    await asyncio.to_thread(base.add_marker, describe_source.ID, f"describe:{project_id}", project_id, project["name"])
    await publish_state()
    return {"project_id": project_id, "task_id": int(task["id"]), "name": project["name"], "project": project}


# --------------------------------------------------------------------------- #
# Lifecycle
# --------------------------------------------------------------------------- #


async def shutdown() -> None:
    """Cancel every running import job (the app lifespan calls this)."""
    tasks = list(_tasks.values())
    _tasks.clear()
    for task in tasks:
        task.cancel()
    for task in tasks:
        with suppress(BaseException):  # draining on shutdown
            await task


def reset() -> None:
    """Forget every job record (tests)."""
    _jobs.clear()
    _tasks.clear()
