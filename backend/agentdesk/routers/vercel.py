"""v4.0 §32: Vercel — connect, link projects, deploy, env vars, domains.

Importing this module is also what registers the ``vercel`` tool on the toolkit — the
same arrangement ``routers/github.py`` uses for ``github`` and ``git``.

Every endpoint is a thin wrapper over :mod:`agentdesk.runtime.vercel`, which is also
what ``operate_agentdesk`` and the agent tool call, so the three can never drift apart.
The mapping is uniform: an unknown project or deployment is a 404, a second deployment
while one is building is a 409, and anything Vercel (or the folder walk) refuses is a
400 whose detail has been scrubbed of the token.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import config
from ..events import bus
from ..runtime import vercel

log = logging.getLogger("agentdesk.routers.vercel")

router = APIRouter(prefix="/api", tags=["vercel"])


class ConnectIn(BaseModel):
    token: str = ""


class TeamIn(BaseModel):
    team_id: str = ""
    team_slug: str = ""


class LinkIn(BaseModel):
    vercel_project: str = ""
    create: bool = False
    name: str = ""
    deploy_root: str = ""
    framework: str = ""


class DeployIn(BaseModel):
    production: bool = False
    source: str = "auto"
    ref: str = ""


class EnvIn(BaseModel):
    key: str = ""
    value: str = ""
    targets: list[str] | None = None


class DomainIn(BaseModel):
    name: str = ""


# --------------------------------------------------------------------------- #
# Connection
# --------------------------------------------------------------------------- #


async def verify_token(token: str = "", team_id: str | None = None) -> dict[str, Any]:
    """Ping ``/v2/user`` (and list the teams) with a token. Never raises."""
    candidate = str(token or config.get_settings().vercel_token or "").strip()
    empty = {"ok": False, "username": "", "email": "", "name": "", "teams": []}
    if not candidate:
        return {**empty, "error": "No Vercel token is configured."}
    api = vercel.client(candidate, team_id=team_id)
    try:
        user = await api.verify()
    except vercel.VercelError as exc:
        return {**empty, "error": vercel.scrub(exc, candidate)}
    teams: list[dict[str, Any]] = []
    try:
        teams = await api.teams()
    except vercel.VercelError as exc:  # a team-scoped token may not list teams — not fatal
        log.info("could not list Vercel teams: %s", vercel.scrub(exc, candidate))
    return {"ok": True, "error": "", **user, "teams": teams}


@router.post("/vercel/connect")
async def connect_vercel(payload: ConnectIn) -> dict[str, Any]:
    """Paste a personal access token once: it is verified, then stored with the username.

    A bad token is a normal outcome of pasting, not a server error — a 200 with
    ``verified: false`` and the reason, and nothing is stored.
    """
    token = str(payload.token or "").strip()
    if not token or token == config.MASK:
        token = str(config.get_settings().vercel_token or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="A Vercel token is required.")
    result = await verify_token(token, team_id="")
    if not result["ok"]:
        return {
            "configured": vercel.configured(),
            "verified": False,
            "username": "",
            "email": "",
            "teams": [],
            "error": result["error"],
        }
    config.update_settings({"vercel_token": token, "vercel_username": result["username"]})
    bus.publish("settings", settings=config.get_settings().redacted())
    return {
        "configured": True,
        "verified": True,
        "username": result["username"],
        "email": result["email"],
        "teams": result["teams"],
        "error": "",
    }


async def status_payload() -> dict[str, Any]:
    """``VercelStatus`` for the Settings card (a live check when a token is stored)."""
    settings = config.get_settings()
    base = {
        "configured": False,
        "verified": False,
        "username": str(settings.vercel_username or ""),
        "email": "",
        "team_id": str(settings.vercel_team_id or ""),
        "team_slug": str(settings.vercel_team_slug or ""),
        "teams": [],
        "token_page": vercel.TOKEN_PAGE,
        "github_app_url": vercel.GITHUB_APP_URL,
        "error": "",
    }
    if not str(settings.vercel_token or "").strip():
        return base
    result = await verify_token()
    return {
        **base,
        "configured": True,
        "verified": bool(result["ok"]),
        "username": result.get("username") or base["username"],
        "email": result.get("email") or "",
        "teams": result.get("teams") or [],
        "error": result.get("error") or "",
    }


@router.get("/vercel/status")
async def vercel_status() -> dict[str, Any]:
    return await status_payload()


@router.post("/vercel/team")
async def set_vercel_team(payload: TeamIn) -> dict[str, Any]:
    """Pick the team every API call is scoped to (``""`` = the personal account)."""
    config.update_settings(
        {"vercel_team_id": str(payload.team_id or "").strip(), "vercel_team_slug": str(payload.team_slug or "").strip()}
    )
    bus.publish("settings", settings=config.get_settings().redacted())
    return await status_payload()


@router.delete("/vercel/token")
async def disconnect_vercel() -> dict[str, Any]:
    """Forget the token (projects keep their links; deploying just stops working)."""
    config.update_settings(
        {"vercel_token": "", "vercel_username": "", "vercel_team_id": "", "vercel_team_slug": ""}
    )
    bus.publish("settings", settings=config.get_settings().redacted())
    return {"configured": False}


@router.get("/vercel/projects")
async def list_vercel_projects(q: str = "", limit: int = 50) -> list[dict[str, Any]]:
    """The account's (or team's) Vercel projects, for the picker."""
    if not vercel.configured():
        raise HTTPException(status_code=400, detail=vercel.NOT_CONNECTED + ".")
    try:
        return await vercel.client().projects(q, max(1, min(int(limit or 50), 100)))
    except vercel.VercelError as exc:
        raise _resolve(exc) from exc


# --------------------------------------------------------------------------- #
# A project's Vercel link and deployments
# --------------------------------------------------------------------------- #


def _resolve(exc: Exception) -> HTTPException:
    if isinstance(exc, LookupError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, vercel.DeploymentBusy):
        return HTTPException(status_code=409, detail=vercel.scrub(exc))
    return HTTPException(status_code=400, detail=vercel.scrub(exc))


@router.get("/projects/{project_id}/vercel")
async def get_project_vercel(project_id: int) -> dict[str, Any]:
    """``ProjectVercel`` — never errors when Vercel is not connected (``connected: false``)."""
    try:
        return await vercel.project_vercel(project_id)
    except LookupError as exc:
        raise _resolve(exc) from exc


@router.post("/projects/{project_id}/vercel/link")
async def link_project_vercel(project_id: int, payload: LinkIn) -> dict[str, Any]:
    try:
        return await vercel.link_project(
            project_id,
            vercel_project=payload.vercel_project or None,
            create=bool(payload.create),
            name=payload.name or None,
            deploy_root=payload.deploy_root or None,
            framework=payload.framework or None,
        )
    except (LookupError, vercel.VercelError) as exc:
        raise _resolve(exc) from exc


@router.delete("/projects/{project_id}/vercel")
async def unlink_project_vercel(project_id: int) -> dict[str, Any]:
    try:
        return await vercel.unlink_project(project_id)
    except LookupError as exc:
        raise _resolve(exc) from exc


@router.post("/projects/{project_id}/vercel/deploy")
async def deploy_project(project_id: int, payload: DeployIn) -> dict[str, Any]:
    """Start a deployment: the ``QUEUED`` row comes back, progress arrives over WS."""
    try:
        return await vercel.deploy(
            project_id,
            production=bool(payload.production),
            source=payload.source or "auto",
            ref=payload.ref or None,
        )
    except (LookupError, vercel.VercelError) as exc:
        raise _resolve(exc) from exc


@router.get("/projects/{project_id}/vercel/deployments")
async def project_deployments(project_id: int, limit: int = 20) -> list[dict[str, Any]]:
    try:
        return await vercel.list_deployments(project_id, max(1, min(int(limit or 20), 100)))
    except LookupError as exc:
        raise _resolve(exc) from exc


@router.get("/deployments/{deployment_id}")
async def get_deployment(deployment_id: int) -> dict[str, Any]:
    """``DeploymentRow`` plus ``events`` — the last 200 build-log lines."""
    try:
        return await vercel.deployment_row(deployment_id)
    except LookupError as exc:
        raise _resolve(exc) from exc


@router.post("/deployments/{deployment_id}/cancel")
async def cancel_deployment(deployment_id: int) -> dict[str, Any]:
    try:
        return await vercel.cancel_deployment(deployment_id)
    except (LookupError, vercel.VercelError) as exc:
        raise _resolve(exc) from exc


@router.post("/deployments/{deployment_id}/promote")
async def promote_deployment(deployment_id: int) -> dict[str, Any]:
    try:
        return await vercel.promote_deployment(deployment_id)
    except (LookupError, vercel.VercelError) as exc:
        raise _resolve(exc) from exc


@router.post("/deployments/{deployment_id}/rollback")
async def rollback_deployment(deployment_id: int) -> dict[str, Any]:
    try:
        return await vercel.rollback_deployment(deployment_id)
    except (LookupError, vercel.VercelError) as exc:
        raise _resolve(exc) from exc


# --------------------------------------------------------------------------- #
# Environment variables and domains
# --------------------------------------------------------------------------- #


@router.get("/projects/{project_id}/vercel/env")
async def project_env(project_id: int) -> list[dict[str, Any]]:
    try:
        return await vercel.env_list(project_id)
    except (LookupError, vercel.VercelError) as exc:
        raise _resolve(exc) from exc


@router.post("/projects/{project_id}/vercel/env")
async def set_project_env(project_id: int, payload: EnvIn) -> list[dict[str, Any]]:
    """Set (or replace) a variable; the value goes to Vercel encrypted and is never returned."""
    if not str(payload.key or "").strip():
        raise HTTPException(status_code=400, detail="An environment variable needs a key.")
    try:
        return await vercel.env_set(project_id, payload.key, payload.value, payload.targets)
    except (LookupError, vercel.VercelError) as exc:
        raise _resolve(exc) from exc


@router.delete("/projects/{project_id}/vercel/env/{env_id}")
async def remove_project_env(project_id: int, env_id: str) -> list[dict[str, Any]]:
    try:
        return await vercel.env_remove(project_id, env_id)
    except (LookupError, vercel.VercelError) as exc:
        raise _resolve(exc) from exc


@router.get("/projects/{project_id}/vercel/domains")
async def project_domains(project_id: int) -> list[dict[str, Any]]:
    try:
        return await vercel.domains(project_id)
    except (LookupError, vercel.VercelError) as exc:
        raise _resolve(exc) from exc


@router.post("/projects/{project_id}/vercel/domains")
async def add_project_domain(project_id: int, payload: DomainIn) -> list[dict[str, Any]]:
    if not str(payload.name or "").strip():
        raise HTTPException(status_code=400, detail="A domain name is required.")
    try:
        return await vercel.add_domain(project_id, payload.name)
    except (LookupError, vercel.VercelError) as exc:
        raise _resolve(exc) from exc
