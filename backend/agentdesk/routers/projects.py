"""Projects and plan versions. Creating a project routes through the Administrator."""

from __future__ import annotations

import asyncio
import logging
import secrets
import shutil
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from ..runtime import project_document

from .. import config, db, store, social_vault
from ..events import bus
from ..runtime import agent_runner, control, gitops, inbox
from ..runtime import administrator as administrator_runtime
from ..runtime import github as github_runtime
from ..runtime import project_starters
from ..runtime.inbox import orchestrator, publish_state
from ..schemas import ProjectCreate, ProjectPatch
from . import github as github_router

log = logging.getLogger("agentdesk.routers.projects")

router = APIRouter(prefix="/api", tags=["projects"])

PLANNING_TIMEOUT = 900.0


async def project_detail(project_id: int) -> dict[str, Any] | None:
    project = await db.run_db(store.get_project, project_id)
    if project is None:
        return None
    agents = await db.run_db(store.list_agents, project_id)
    return {
        **project,
        "agents": agents,
        "plan": await db.run_db(store.current_plan, project_id),
        "plans": await db.run_db(store.list_plans, project_id),
        "tasks_summary": await db.run_db(store.tasks_summary, project_id),
        # v3 §5: the header draws "$spend / $budget" from these two.
        "spend_month_usd": await db.run_db(store.month_spend, project_id),
        "paused_agent_ids": [a["id"] for a in agents if a.get("paused")],
    }


@router.get("/projects")
async def list_projects() -> list[dict[str, Any]]:
    return await db.run_db(store.list_projects)


@router.get("/project-starters")
async def list_project_starters() -> list[dict[str, Any]]:
    """The opinionated choices shown by the guided New Project page."""
    return project_starters.list_starters()


@router.post("/projects")
async def create_project(payload: ProjectCreate) -> dict[str, Any]:
    """Hand the request to the Administrator, wait for planning, return the project."""
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="A project name is required.")
    if payload.reference_urls:
        payload = payload.model_copy(update={"goal": (payload.goal.strip() or name) + "\n\nAttached reference websites (source material):\n" + "\n".join(f"- {url}" for url in payload.reference_urls)})
    administrator = await db.run_db(store.get_agent_by_kind, "administrator")
    if administrator is None:
        raise HTTPException(status_code=503, detail="The Administrator agent does not exist yet.")

    starter = project_starters.get(payload.starter_id) if payload.starter_id else None
    if payload.starter_id and starter is None:
        raise HTTPException(status_code=400, detail=f"Unknown project starter '{payload.starter_id}'.")
    if starter is not None:
        try:
            starter = project_starters.customize(starter, [a.model_dump() for a in payload.custom_agents])
            if starter['id'] == 'custom':
                from .tools import build_catalogue
                catalogue = await build_catalogue()
                available = {
                    'skills': {row['slug'] for row in await db.run_db(store.list_skills)},
                    'custom_tools': {row['slug'] for row in catalogue['custom']},
                    'disabled_tools': {row['name'] for row in catalogue['builtin']} | set(catalogue['deleted_builtin']),
                }
                for choice in payload.custom_agents:
                    for field, known in available.items():
                        values = getattr(choice, field)
                        if values is not None and not set(values) <= known:
                            raise ValueError(f"Unknown {field.replace('_', ' ')} selected. Refresh the catalogue and try again.")
            valid_keys = {a['key'] for a in [starter['lead'], *starter['agents']]}
            seen = set()
            for grant in payload.social_accounts:
                if grant.account_id in seen or not set(grant.agent_keys) <= valid_keys:
                    raise ValueError('Select each social account once and choose agents from this project team.')
                seen.add(grant.account_id)
                await asyncio.to_thread(social_vault.get, grant.account_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return await _create_guided_project(payload, starter)
    if payload.custom_agents or payload.social_accounts:
        raise HTTPException(status_code=400, detail='Agent and social account choices require a project starter.')

    known_before = {p["id"] for p in await db.run_db(store.list_projects)}
    instructions = (
        f"Start a new project called {name}. Goal: {payload.goal or name}.\n"
        "Create the project, write plan v1, create the agents it needs, and assign their first tasks."
    )
    if payload.cloudflare:
        instructions += "\nUse Cloudflare Pages for hosting. Pass cloudflare: true to create_project and include Cloudflare build/deployment instructions for the website agent."
    # v3.7 §28: a general project is a bucket — say so, so no lead is planned for it.
    if payload.general:
        instructions += (
            "\nThis is a general project (a bucket for loose work): create it with "
            'general: true and give it no Project Lead.'
        )
    # v3.3 §25: a repository is staged (cloned) before planning when it is quick, so the
    # Administrator plans against the real README and file tree rather than guessing.
    staged = await _stage_repo(payload.repo_url, payload.repo_branch)
    if staged["context"]:
        instructions = f"{instructions}\n\n{staged['context']}"
    try:
        task, reply = await agent_runner.run_task_now(
            administrator["id"],
            f"Start new project: {name}",
            instructions,
            timeout=PLANNING_TIMEOUT,
        )

        project_id = orchestrator.task_scratch(task["id"]).get("project_id")
        if not project_id:
            created = [p for p in await db.run_db(store.list_projects) if p["id"] not in known_before]
            matching = [p for p in created if p["name"].strip().lower() == name.lower()] or created
            if not matching:
                raise HTTPException(
                    status_code=502,
                    detail=f"The Administrator did not create a project. It replied: {reply[:400]}",
                )
            project_id = matching[-1]["id"]

        # Honor the user's general flag without adding or deleting implementation agents.
        if payload.general:
            await db.run_db(store.set_project_general, int(project_id), True)
            await _drop_lead(int(project_id))
        else:
            await administrator_runtime.ensure_lead(int(project_id))

        # v3.3 §25: move the staged clone into the project's workspace and link it (or start
        # the background clone when the staging one did not finish in time).
        repo = await _attach_repo(int(project_id), payload.repo_url, payload.repo_branch, staged)
    finally:
        # Planning can fail; a staged clone nobody adopted must not be left behind.
        await _discard_staging(staged)

    detail = await project_detail(int(project_id))
    if detail is None:  # pragma: no cover - defensive
        raise HTTPException(status_code=502, detail="The project vanished after planning.")
    await publish_state()
    return {**detail, "administrator_reply": reply, "task_id": task["id"], "repo": repo}


async def _create_guided_project(payload: ProjectCreate, starter: dict[str, Any]) -> dict[str, Any]:
    """Create an exact starter roster while retaining normal project primitives.

    The free-form endpoint still asks the Administrator model to design a plan. A
    selected starter is different: the user has already chosen the plan shape, so
    applying a structured plan avoids model-dependent role drift and guarantees
    the skills/tools preview matches the agents actually created.
    """
    name = payload.name.strip()
    goal = payload.goal.strip() or name
    staged = await _stage_repo(payload.repo_url, payload.repo_branch)
    project: dict[str, Any] | None = None
    repo: dict[str, Any] | None = None
    try:
        # Attach GitHub before rendering agent prompts, then Vercel can connect to
        # that repository rather than defaulting to a file-upload deployment.
        project = await administrator_runtime.create_project(name, goal, general=False)
        repo = await _attach_repo(int(project["id"]), payload.repo_url, payload.repo_branch, staged)
        plan = project_starters.plan(starter, name, goal, vercel=payload.vercel, cloudflare=payload.cloudflare)
        plan["reference_urls"] = list(payload.reference_urls)
        outcome = await _apply_guided_plan(project, plan, payload)
    finally:
        await _discard_staging(staged)

    detail = await project_detail(int(project["id"]))
    if detail is None:  # pragma: no cover - defensive
        raise HTTPException(status_code=502, detail="The project vanished after applying its starter.")
    await publish_state()
    return {
        **detail,
        "administrator_reply": (
            f"Created from the {starter['title']} starter with "
            f"{len(detail.get('agents') or [])} configured agents."
        ),
        "task_id": None,
        "repo": repo,
        "starter_id": starter["id"],
        "vercel_note": outcome.get("vercel_note") or "",
        "cloudflare_note": outcome.get("cloudflare_note") or "",
        "social_note": outcome.get("social_note") or "",
    }


async def _apply_guided_plan(project, plan, payload):
    """Use normal project primitives, attaching accounts before submitting tasks.

    The vault and project store have separate transactions. Revalidate and write
    grants atomically; a late vault failure is recorded on the created plan and
    returned as a setup warning, never reported as successful attachment.
    """
    project_id = int(project['id'])
    vercel_note = await administrator_runtime.link_vercel_best_effort(project_id) if payload.vercel else ''
    cloudflare_note = await administrator_runtime.link_cloudflare_best_effort(project_id) if payload.cloudflare else ""
    if cloudflare_note:
        plan["hosting_note"] = cloudflare_note
    created = []
    for index, spec in enumerate(plan['agents']):
        agent = await administrator_runtime.create_agent(
            project_id=project_id, name=spec['name'], role=spec['role'],
            kind='lead' if index == 0 else 'worker', template_id=spec['template'],
            recommended_tier=spec['recommended_tier'], rationale=spec['rationale'],
            skills=spec['skills'], responsibilities=spec['responsibilities'])
        if plan['starter_id'] == 'custom':
            # Explicit [] must clear template defaults before any task is queued.
            agent = await db.run_db(store.set_agent_skills, agent['id'], spec['skills'])
            agent = await db.run_db(store.set_agent_tools, agent['id'],
                                    spec.get('custom_tools'), spec.get('disabled_tools'))
        created.append(agent)
    by_key = {spec['key']: agent for spec, agent in zip(plan['agents'], created)}
    social_note = ''
    plan['social_accounts'] = []
    if payload.social_accounts:
        grants = {g.account_id: [by_key[k]['id'] for k in g.agent_keys] for g in payload.social_accounts}
        try:
            records = await asyncio.to_thread(social_vault.grant_project_accounts, grants)
            plan['social_accounts'] = [{'account_id': r['id'], 'provider': r['provider'], 'handle': r['handle'],
                                       'agent_ids': grants[r['id']]} for r in records]
        except Exception:  # storage failure must not tempt a duplicate project retry
            social_note = 'Project created, but social accounts were not attached. Unlock/reconnect in Settings → Connected Accounts and enable the chosen agents there.'
            plan['risks'].append(social_note)
    await administrator_runtime.create_plan(project_id, administrator_runtime.plan_markdown(plan), plan)
    for spec, agent in zip(plan['agents'], created):
        assigned = [r for r in plan['social_accounts'] if agent['id'] in r['agent_ids']]
        instructions = spec['first_task']
        if assigned:
            instructions += '\nSocial accounts enabled for you: ' + ', '.join(f"{r['provider']} @{r['handle']}" for r in assigned)
            instructions += '. Use social_account list_accounts to inspect capabilities. Public actions require user approval.'
        elif social_note:
            instructions += '\n' + social_note
        await administrator_runtime.assign_task(agent, f"Start: {agent['role'] or agent['name']}", instructions)
    return {'vercel_note': vercel_note, 'cloudflare_note': cloudflare_note, 'social_note': social_note}


async def _drop_lead(project_id: int) -> None:
    """A general-project flag removes designation, never the implementation agent."""
    await db.run_db(store.clear_project_lead, project_id)


# --------------------------------------------------------------------------- #
# v3.3 §25: a repository linked as the project is created
# --------------------------------------------------------------------------- #


async def _stage_repo(repo_url: str, branch: str = "") -> dict[str, Any]:
    """Clone the repo into a staging folder if it is quick, and summarise it.

    The project does not exist yet — so neither does its workspace — but the
    Administrator plans much better with the real README and file tree in front of it.
    A clone that does not land inside ``gitops.FAST_CLONE_SECONDS`` is abandoned (git is
    killed, the folder removed) and re-run as a background job once the project exists.
    """
    out: dict[str, Any] = {"url": "", "branch": "", "path": "", "context": ""}
    url = str(repo_url or "").strip()
    if not url:
        return out
    out["url"] = url
    out["branch"] = str(branch or "").strip()
    staging = config.data_dir() / "repo-staging" / secrets.token_hex(6)
    try:
        await gitops.clone(url, staging, out["branch"], timeout=gitops.FAST_CLONE_SECONDS)
    except gitops.GitError as exc:
        log.info("staging clone of %s did not finish in time: %s", url, exc)
        await asyncio.to_thread(shutil.rmtree, staging, True)
        return out
    out["path"] = str(staging)
    out["context"] = await github_router.plan_context(url, staging, out["branch"])
    return out


async def _discard_staging(staged: dict[str, Any]) -> None:
    """Remove a staged clone that was never adopted (``_move_clone`` moved it away)."""
    path = str(staged.get("path") or "")
    if path:
        await asyncio.to_thread(shutil.rmtree, path, True)


def _move_clone(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and not any(target.iterdir()):
        target.rmdir()
    shutil.move(str(source), str(target))
    parent = source.parent
    if parent.is_dir() and not any(parent.iterdir()):
        parent.rmdir()


async def _attach_repo(
    project_id: int, repo_url: str, branch: str, staged: dict[str, Any]
) -> dict[str, Any] | None:
    """Link the repository to the freshly planned project, reusing the staged clone."""
    url = str(repo_url or "").strip()
    if not url:
        return None
    try:
        linked = await github_router.link_repo(project_id, url, branch, clone=False)
    except (LookupError, ValueError) as exc:  # pragma: no cover - the project just planned
        log.warning("could not link %s to project %s: %s", url, project_id, exc)
        return None
    path = Path(str(linked["path"]))
    staged_path = Path(str(staged.get("path"))) if staged.get("path") else None
    if staged_path is not None and gitops.is_repo(staged_path) and not gitops.is_repo(path):
        try:
            await asyncio.to_thread(_move_clone, staged_path, path)
        except OSError as exc:
            log.warning("could not move the staged clone into %s: %s", path, exc)
    if gitops.is_repo(path):
        info = await gitops.status(path)
        project = await db.run_db(store.set_repo_status, int(project_id), info)
        if project is not None:
            bus.publish("project", project=project)
        return {**linked, "cloned": True, "cloning": False, "status": info}
    gitops.start_clone_job(int(project_id))
    return {**linked, "cloned": False, "cloning": True}


@router.get("/projects/{project_id}")
async def get_project(project_id: int) -> dict[str, Any]:
    detail = await project_detail(project_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="No such project.")
    return detail


@router.get("/projects/{project_id}/transcript")
async def project_transcript(
    project_id: int,
    limit: int = 400,
    before_id: int | None = None,
    kinds: str | None = None,
) -> dict[str, Any]:
    """Every agent's chat in this project, merged and oldest first.

    ``kinds`` is a comma-separated filter of trace kinds; the project view passes
    the conversational ones so it shows what agents are doing and what they
    finished, not every tool call.
    """
    project = await db.run_db(store.get_project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="No such project.")
    wanted = [k.strip() for k in (kinds or "").split(",") if k.strip()] or None
    traces = await db.run_db(
        store.list_project_traces, project_id, max(1, min(limit, 2000)), before_id, wanted
    )
    return {"project_id": project_id, "traces": traces}


@router.patch("/projects/{project_id}")
async def patch_project(project_id: int, payload: ProjectPatch) -> dict[str, Any]:
    fields = payload.model_dump(exclude_none=True)
    # v3 §5: a budget of ``null`` clears the cap, which update_project (which skips
    # None by design) cannot express — so it goes through its own setter.
    clears_budget = "budget_usd" in payload.model_fields_set and payload.budget_usd is None
    fields.pop("budget_usd", None)
    # v3.3 §25: repo columns go through set_project_repo, which also recomputes the clone
    # path and drops the cached status when the URL actually changes.
    repo_url = fields.pop("repo_url", None)
    repo_branch = fields.pop("repo_branch", None)
    project = await db.run_db(store.update_project, project_id, **fields) if fields else None
    if clears_budget or payload.budget_usd is not None:
        project = await db.run_db(store.set_project_budget, project_id, payload.budget_usd)
    elif project is None:
        project = await db.run_db(store.get_project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="No such project.")
    if repo_url is not None or repo_branch is not None:
        normalised = (github_runtime.html_url(repo_url) or repo_url) if repo_url else None
        project = (
            await db.run_db(
                store.set_project_repo,
                project_id,
                repo_url=normalised,
                repo_branch=repo_branch,
            )
            or project
        )
    if fields.get("status") in ("paused", "active"):
        # Keep the agents in step with the project the user just paused or restarted.
        await (
            control.pause_project(project_id)
            if fields["status"] == "paused"
            else control.resume_project(project_id)
        )
        project = await db.run_db(store.get_project, project_id)
    enriched = await db.run_db(store.project_with_spend, project_id) or project
    bus.publish("project", project=enriched)
    await publish_state()
    return enriched


@router.put("/projects/{project_id}/lead/{agent_id}")
async def select_project_lead(project_id: int, agent_id: int) -> dict[str, Any]:
    """Make an existing agent the lead, preserving its tasks and configuration."""
    try:
        return await administrator_runtime.select_lead(project_id, agent_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/projects/{project_id}/lead")
async def create_project_lead(project_id: int) -> dict[str, Any]:
    """Create a default Project Lead for an existing project (v3.7 §28).

    Name ``<Project> Lead``, prompt and tier from the ``lead`` template. Refused with 409
    when the project is general or already has one — the right-click menu only offers the
    action when neither is true, but the API says so plainly either way.
    """
    if await db.run_db(store.get_project, project_id) is None:
        raise HTTPException(status_code=404, detail=f"No project {project_id}.")
    try:
        return await administrator_runtime.create_lead(project_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError as exc:  # pragma: no cover - checked above
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/projects/{project_id}")
async def delete_project(project_id: int, delete_files: bool = False) -> dict[str, Any]:
    """Delete a project and everything it owns. ``?delete_files=1`` also removes its
    workspace folder (the clone included) — only when that folder sits under the
    workspace root, so a mis-set path can never take anything else with it."""
    project = await db.run_db(store.get_project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="No such project.")
    removed = await inbox.remove_project(project_id)
    if removed is None:
        raise HTTPException(status_code=404, detail="No such project.")
    files_removed = False
    if delete_files:
        files_removed = await asyncio.to_thread(_remove_workspace, project.get("workspace_path") or "")
    for agent_id in removed["agent_ids"]:
        bus.publish("agent", agent={"id": agent_id, "deleted": True})
    bus.publish("project", project={"id": project_id, "deleted": True})
    await publish_state()
    return {"deleted": project_id, "files_removed": files_removed, **removed}


def _remove_workspace(path: str) -> bool:
    """Remove a project workspace if — and only if — it lives inside the workspace root."""
    if not path:
        return False
    try:
        root = config.get_settings().resolved_workspace_root().resolve()
        target = Path(path).expanduser().resolve()
        if target == root or root not in target.parents or not target.is_dir():
            return False
        shutil.rmtree(target, ignore_errors=True)
        return not target.exists()
    except Exception as exc:  # noqa: BLE001 - deleting files must never fail the request
        log.warning("could not remove workspace %s: %s", path, exc)
        return False


@router.get("/projects/{project_id}/plans")
async def list_plans(project_id: int) -> list[dict[str, Any]]:
    if await db.run_db(store.get_project, project_id) is None:
        raise HTTPException(status_code=404, detail="No such project.")
    return await db.run_db(store.list_plans, project_id)


@router.get("/projects/{project_id}/plan")
async def get_current_plan(project_id: int) -> dict[str, Any]:
    plan = await db.run_db(store.current_plan, project_id)
    if plan is None:
        raise HTTPException(status_code=404, detail="This project has no plan yet.")
    return plan


class ProjectDocumentUpdate(BaseModel):
    content: str = Field(max_length=project_document.MAX_BYTES)
    version: str | None = Field(default=None, max_length=64)


@router.get("/projects/{project_id}/document")
async def read_project_document(project_id: int) -> dict:
    project = await db.run_db(store.get_project, project_id)
    if project is None:
        raise HTTPException(404, "Project not found.")
    return await asyncio.to_thread(project_document.document, project.get("workspace_path") or "")


@router.put("/projects/{project_id}/document")
async def save_project_document(project_id: int, payload: ProjectDocumentUpdate) -> dict:
    project = await db.run_db(store.get_project, project_id)
    if project is None:
        raise HTTPException(404, "Project not found.")
    return await asyncio.to_thread(project_document.document, project.get("workspace_path") or "", payload.content, payload.version)
