"""Cloudflare connection and project hosting endpoints."""
from typing import Any
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from .. import config
from ..events import bus
from ..runtime import cloudflare

router = APIRouter(prefix="/api", tags=["cloudflare"])

class ConnectIn(BaseModel):
    token: str
    account_id: str

class LinkIn(BaseModel):
    name: str = ""
    create: bool = False
    deploy_root: str = "dist"

class DeployIn(BaseModel):
    production: bool = False
    directory: str = ""

class DomainIn(BaseModel):
    name: str

async def resolve(awaitable):
    try:
        return await awaitable
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    except (cloudflare.CloudflareError, OSError, TimeoutError) as exc:
        raise HTTPException(400, cloudflare.scrub(exc) or "Cloudflare operation timed out. Refresh before retrying.") from None

@router.get("/cloudflare/status")
async def status() -> dict[str, Any]:
    return await cloudflare.connection_status()

@router.post("/cloudflare/connect")
async def connect(payload: ConnectIn) -> dict[str, Any]:
    # Verify Pages access before replacing the saved connection. Never return a token.
    try:
        token = payload.token.strip()
        if not token or token == config.MASK:
            raise cloudflare.CloudflareError("Paste a Cloudflare API token with Pages Edit permission.")
        client = cloudflare.Client(token=token, account=payload.account_id.strip())
        await client.request("GET", params={"per_page": 1})
    except cloudflare.CloudflareError as exc:
        raise HTTPException(400, cloudflare.scrub(exc, payload.token)) from None
    config.update_settings({"cloudflare_token": token, "cloudflare_account_id": client.account})
    bus.publish("settings", settings=config.get_settings().redacted())
    return {"configured": True, "verified": True, "account_id": client.account, "error": ""}

@router.delete("/cloudflare/token")
async def disconnect() -> dict[str, Any]:
    config.update_settings({"cloudflare_token": "", "cloudflare_account_id": ""})
    bus.publish("settings", settings=config.get_settings().redacted())
    return {"configured": False, "verified": False, "account_id": "", "error": ""}

@router.get("/cloudflare/projects")
async def projects():
    async def load():
        return await cloudflare.Client().projects()
    return await resolve(load())

@router.get("/projects/{project_id}/cloudflare")
async def project_status(project_id: int):
    return await resolve(cloudflare.project_status(project_id))

@router.post("/projects/{project_id}/cloudflare/link")
async def link(project_id: int, payload: LinkIn):
    return await resolve(cloudflare.link_project(project_id, **payload.model_dump()))

@router.delete("/projects/{project_id}/cloudflare")
async def unlink(project_id: int):
    return await resolve(cloudflare.unlink_project(project_id))

@router.post("/projects/{project_id}/cloudflare/deploy")
async def deploy(project_id: int, payload: DeployIn):
    return await resolve(cloudflare.deploy(project_id, **payload.model_dump()))

@router.post("/projects/{project_id}/cloudflare/domains")
async def domain(project_id: int, payload: DomainIn):
    return await resolve(cloudflare.add_domain(project_id, payload.name))
