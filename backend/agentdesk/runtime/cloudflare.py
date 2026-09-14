"""Cloudflare Pages REST management and isolated uploads through official Wrangler.

Wrangler is pinned and fetched without credentials or lifecycle scripts. Deploys run
from a private snapshot, never from a repository containing executable configuration.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import stat
import tempfile
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from .. import config, db, store
from ..events import bus
from . import toolkit

API_BASE = "https://api.cloudflare.com/client/v4"
WRANGLER_VERSION = "4.131.1"
TRANSPORT: httpx.AsyncBaseTransport | None = None
_locks: dict[str, asyncio.Lock] = {}
_project_locks: dict[int, asyncio.Lock] = {}


def exclusive_project(operation):
    """Do not let a link change while a project upload is in progress."""
    @wraps(operation)
    async def wrapped(project_id: int, *args, **kwargs):
        lock = _project_locks.setdefault(project_id, asyncio.Lock())
        if lock.locked():
            raise CloudflareError("A Cloudflare operation is running for this project. Wait before changing its link or deploying again.")
        async with lock:
            return await operation(project_id, *args, **kwargs)
    return wrapped

MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_FILES = 20_000


class CloudflareError(ValueError):
    pass


def configured() -> bool:
    s = config.get_settings()
    return bool(s.cloudflare_token.strip() and s.cloudflare_account_id.strip())


def scrub(value: Any, *secrets: str) -> str:
    text = str(value)
    for secret in (config.get_settings().cloudflare_token, *secrets):
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


def account_id(value: str) -> str:
    if not re.fullmatch(r"[a-fA-F0-9]{32}", value):
        raise CloudflareError("Enter the 32-character Cloudflare account ID from your dashboard.")
    return value


def project_name(value: str) -> str:
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,56}[a-z0-9])?", value):
        raise CloudflareError("Pages project names need 1–58 lowercase letters, numbers or hyphens, without leading/trailing hyphens.")
    return value


class Client:
    def __init__(self, token: str | None = None, account: str | None = None):
        settings = config.get_settings()
        self.token = settings.cloudflare_token if token is None else token
        self.account = account_id(settings.cloudflare_account_id if account is None else account)
        if not self.token:
            raise CloudflareError("Connect Cloudflare in Settings → General first.")

    async def request(self, method: str, suffix: str = "", **kwargs: Any) -> Any:
        path = f"/accounts/{self.account}/pages/projects{suffix}"
        try:
            async with httpx.AsyncClient(transport=TRANSPORT, timeout=45) as client:
                response = await client.request(method, API_BASE + path,
                    headers={"Authorization": f"Bearer {self.token}"}, **kwargs)
            data = response.json()
        except (httpx.HTTPError, ValueError):
            raise CloudflareError("Cloudflare could not be reached or returned an invalid response. Try again.") from None
        if response.is_error or not isinstance(data, dict) or data.get("success") is not True:
            # Provider response bodies can echo secrets or binding values. Return only codes.
            codes = [str(e.get("code")) for e in data.get("errors", []) if isinstance(e, dict) and str(e.get("code", "")).isdigit()] if isinstance(data, dict) else []
            raise CloudflareError(f"Cloudflare rejected the request (HTTP {response.status_code}; codes {', '.join(codes) or 'unknown'}). Check account access and Pages Edit permission.")
        return data.get("result")

    async def projects(self) -> list[dict[str, Any]]:
        rows = []
        page = 1
        while True:
            batch = await self.request("GET", params={"page": page, "per_page": 100})
            if not isinstance(batch, list):
                raise CloudflareError("Cloudflare returned an invalid project list.")
            rows.extend({"name": p["name"], "subdomain": p.get("subdomain", "")} for p in batch)
            if len(batch) < 100:
                return rows
            page += 1


async def connection_status() -> dict[str, Any]:
    result = {"configured": configured(), "verified": False,
              "account_id": config.get_settings().cloudflare_account_id, "error": ""}
    if result["configured"]:
        try:
            await Client().request("GET", params={"per_page": 1})
            result["verified"] = True
        except CloudflareError as exc:
            result["error"] = str(exc)
    return result


async def _project(project_id: int) -> dict[str, Any]:
    project = await db.run_db(store.get_project, project_id)
    if project is None:
        raise LookupError(f"There is no project {project_id}.")
    return project


def _client(project: dict[str, Any]) -> Client:
    if not project.get("cloudflare_project_name"):
        raise CloudflareError("Link a Cloudflare Pages project first.")
    return Client(account=project["cloudflare_account_id"])


async def _save(project_id: int, **fields: str) -> dict[str, Any]:
    project = await db.run_db(store.set_project_cloudflare, project_id, **fields)
    if project is None:
        raise LookupError(f"There is no project {project_id}.")
    bus.publish("project", project=project)
    return project


def _deployment(raw: dict[str, Any]) -> dict[str, Any]:
    stage = raw.get("latest_stage") or {}
    status = stage.get("status", "unknown")
    if status == "success" and stage.get("name") != "deploy":
        status = "active"
    return {"id": raw.get("id"), "url": raw.get("url", ""),
            "environment": raw.get("environment", ""), "created_on": raw.get("created_on", ""),
            "stage": stage.get("name", ""), "status": status}


async def project_status(project_id: int) -> dict[str, Any]:
    project = await _project(project_id)
    result = {"connected": configured(), "linked": bool(project["cloudflare_project_name"]),
              "name": project["cloudflare_project_name"], "account_id": project["cloudflare_account_id"],
              "deploy_root": project["cloudflare_deploy_root"], "url": project["cloudflare_url"],
              "deployments": [], "domains": [], "error": ""}
    if result["connected"] and result["linked"]:
        try:
            client = _client(project)
            remote = await client.request("GET", "/" + project_name(result["name"]))
            # Do not return deployment_configs: they can contain secrets.
            canonical = remote.get("canonical_deployment") or {}
            if _deployment(canonical)["status"] == "success" and remote.get("subdomain"):
                result["url"] = "https://" + remote["subdomain"]
            result["production_branch"] = remote.get("production_branch", "main")
            rows = await client.request("GET", f"/{result['name']}/deployments", params={"per_page": 20})
            result["deployments"] = [_deployment(row) for row in rows]
            domains = await client.request("GET", f"/{result['name']}/domains")
            result["domains"] = [{"name": d.get("name", ""), "status": d.get("status", "unknown")} for d in domains]
        except CloudflareError as exc:
            result["error"] = str(exc)
    return result


@exclusive_project
async def link_project(project_id: int, *, name: str = "", create: bool = False,
                       deploy_root: str = "dist") -> dict[str, Any]:
    project = await _project(project_id)
    if create and not name:
        name = (re.sub(r"[^a-z0-9]+", "-", project["name"].lower()).strip("-")[:45] or "website") + f"-{project_id}"
    previous = f"{project.get('cloudflare_account_id')}/{project.get('cloudflare_project_name')}"
    if _locks.get(previous) and _locks[previous].locked():
        raise CloudflareError("Wait for the current upload before changing its hosting link.")
    name = project_name(name.strip())
    client = Client()
    if create:
        await client.request("POST", json={"name": name, "production_branch": "main"})
    else:
        await client.request("GET", "/" + name)
    await _save(project_id, cloudflare_project_name=name, cloudflare_account_id=client.account,
                cloudflare_deploy_root=deploy_root.strip() or "dist", cloudflare_url="")
    return await project_status(project_id)


@exclusive_project
async def unlink_project(project_id: int) -> dict[str, Any]:
    project = await _project(project_id)
    key = f"{project.get('cloudflare_account_id')}/{project.get('cloudflare_project_name')}"
    if _locks.get(key) and _locks[key].locked():
        raise CloudflareError("Wait for the current upload before removing its hosting link.")
    await _save(project_id, cloudflare_project_name="", cloudflare_account_id="",
                cloudflare_deploy_root="", cloudflare_url="")
    return await project_status(project_id)


def _root(project: dict[str, Any], directory: str) -> Path:
    base = Path(project.get("repo_path") or project["workspace_path"]).resolve()
    relative = Path(directory)
    target = (base / relative).resolve()
    if relative.is_absolute() or not target.is_relative_to(base) or not target.is_dir():
        raise CloudflareError("Choose an existing build-output folder inside the project repository or workspace.")
    if any((target / name).exists() for name in ("_worker.js", "functions", ".next", ".vercel")):
        raise CloudflareError("This uploader accepts static builds. Adapt server functions for Cloudflare and deploy them with Wrangler separately.")
    if (target / "package.json").exists() and not (target / "index.html").exists():
        raise CloudflareError("Build the website first, then select its output folder (for example dist or out).")
    return target


def snapshot(source: Path, destination: Path) -> None:
    """Reject links/special files; exclude secret/config files and dependency trees."""
    count = 0
    ignored = {"node_modules", "functions", "__pycache__", "venv", "package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml"}
    for current, dirs, files in os.walk(source, followlinks=False):
        dirs[:] = [d for d in dirs if (not d.startswith(".") and d not in ignored) or d == ".well-known"]
        for name in [*dirs, *files]:
            path = Path(current) / name
            if path.is_symlink():
                raise CloudflareError("Build output contains a symbolic link. Copy the asset into the build first.")
        for name in files:
            if name.startswith(".") or name in ignored or name.startswith("wrangler.") or name.lower().endswith((".pem", ".key", ".p12", ".pfx")):
                continue
            path = Path(current) / name
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise CloudflareError("Build output contains a non-regular file.")
            if info.st_size > MAX_FILE_BYTES:
                raise CloudflareError("Cloudflare Pages assets must be at most 25 MiB each.")
            count += 1
            if count > MAX_FILES:
                raise CloudflareError("This upload supports up to 20,000 assets. Use Wrangler directly for higher account limits.")
            target = destination / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target, follow_symlinks=False)
            if target.is_symlink():
                raise CloudflareError("Build changed during snapshot; try again.")
    if not count:
        raise CloudflareError("The build-output folder has no publishable files.")


def _environment() -> dict[str, str]:
    # Do not forward model keys, NODE_OPTIONS, proxy configuration or npm auth.
    env = {k: os.environ[k] for k in ("PATH", "HOME", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR") if k in os.environ}
    env.update({"CI": "true", "WRANGLER_SEND_METRICS": "false", "WRANGLER_WRITE_LOGS": "false", "NO_COLOR": "1",
                "NPM_CONFIG_USERCONFIG": os.devnull, "NPM_CONFIG_GLOBALCONFIG": os.devnull,
                "npm_config_registry": "https://registry.npmjs.org", "npm_config_ignore_scripts": "true"})
    return env


async def _process(args: list[str], cwd: Path, env: dict[str, str]) -> str:
    proc = await asyncio.create_subprocess_exec(*args, cwd=str(cwd), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, stdin=asyncio.subprocess.DEVNULL,
        start_new_session=(os.name != "nt"))
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), timeout=600)
    except BaseException:
        if proc.returncode is None:
            if os.name != "nt":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        await proc.wait()
        raise
    text = output.decode("utf-8", errors="replace")
    if proc.returncode:
        # Wrangler may print bindings as well as tokens, so do not expose its output.
        raise CloudflareError("Cloudflare deployment failed. Check Pages Edit permission, Node 22+, network access and the static build. No credentials or CLI output were saved.")
    return text


@exclusive_project
async def deploy(project_id: int, *, production: bool = False, directory: str = "") -> dict[str, Any]:
    project = await _project(project_id)
    client = _client(project)
    name = project_name(project["cloudflare_project_name"])
    lock = _locks.setdefault(f"{client.account}/{name}", asyncio.Lock())
    if lock.locked():
        raise CloudflareError("A Cloudflare upload is already running for this site.")
    async with lock:
        source = _root(project, directory.strip() or project["cloudflare_deploy_root"] or "dist")
        npm = shutil.which("npm")
        if not npm:
            raise CloudflareError("Install Node.js 22 or newer (including npm), then retry.")
        remote = await client.request("GET", "/" + name)
        branch = remote.get("production_branch")
        if not branch:
            raise CloudflareError("Cloudflare did not report a production branch; refusing to guess the deployment target.")
        preview_branch = "grokpot-preview" if branch != "grokpot-preview" else "grokpot-preview-alt"
        env = _environment()
        command = [npm, "exec", "--yes", "--ignore-scripts", f"--package=wrangler@{WRANGLER_VERSION}", "--", "wrangler"]
        with tempfile.TemporaryDirectory(prefix="grokpot-pages-") as temp:
            cwd = Path(temp)
            assets = cwd / "assets"
            assets.mkdir()
            await asyncio.to_thread(snapshot, source, assets)
            # Installation completes before credentials enter the child environment.
            await _process([*command, "--version"], cwd, env)
            env.update({"CLOUDFLARE_API_TOKEN": client.token, "CLOUDFLARE_ACCOUNT_ID": client.account})
            command.insert(2, "--offline")
            output = await _process([*command, "pages", "deploy", str(assets), "--force",
                f"--project-name={name}", f"--branch={branch if production else preview_branch}", "--commit-dirty=true"], cwd, env)
        urls = re.findall(r"https://[a-zA-Z0-9.-]+\.pages\.dev", output)
        rows = await client.request("GET", f"/{name}/deployments", params={"per_page": 20})
        matches = [r for r in rows if r.get("url") in urls]
        if not matches:
            raise CloudflareError("Upload finished, but its deployment could not be confirmed. Refresh deployment history before retrying.")
        row = _deployment(matches[0])
        if row["environment"] != ("production" if production else "preview"):
            raise CloudflareError("Cloudflare reported an unexpected deployment target. Inspect its dashboard before continuing.")
        current = await _project(project_id)
        if current['cloudflare_project_name'] != name or current['cloudflare_account_id'] != client.account:
            raise CloudflareError("The hosting link changed during upload. Deployment finished on the original Cloudflare project; inspect its dashboard.")
        await _save(project_id, cloudflare_deploy_root=directory.strip() or project["cloudflare_deploy_root"] or "dist")
        if row["status"] == "success" and production and remote.get("subdomain"):
            await _save(project_id, cloudflare_url="https://" + remote["subdomain"])
        return row


async def add_domain(project_id: int, name: str) -> dict[str, Any]:
    project = await _project(project_id)
    try:
        domain = name.strip().encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise CloudflareError("Enter a valid domain name.") from None
    if len(domain) > 253 or "." not in domain or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in domain.split(".")):
        raise CloudflareError("Enter a domain such as www.example.com, without a URL path.")
    await _client(project).request("POST", f"/{project_name(project['cloudflare_project_name'])}/domains", json={"name": domain})
    return await project_status(project_id)


ACTIONS = ("status", "projects", "link", "unlink", "deploy", "deployments", "domains", "add_domain")
SCHEMA = {"name": "cloudflare", "description": "Host a static website on Cloudflare Pages. Connect credentials in Settings first. Actions: status, projects, link{name?,create?,directory?}, unlink (local link only), deploy{directory?,production?}, deployments, domains, add_domain{name}. Build locally first; directory is relative to the linked repo or workspace (default dist). Uses official pinned Wrangler, requiring Node 22+ and npm; downloads it on first deployment. Preview by default; production and custom domains require approval. Server functions require separate Cloudflare adaptation. Never pass API tokens.",
    "parameters": {"type": "object", "properties": {
        "action": {"type": "string", "enum": list(ACTIONS)},
        "project_id": {"type": "integer", "description": "Administrator only; workers use their assigned project."},
        "name": {"type": "string"}, "create": {"type": "boolean"},
        "directory": {"type": "string"}, "production": {"type": "boolean"}}, "required": ["action"]}}


async def run(ctx: Any, args: dict[str, Any]) -> str:
    try:
        action = args.get("action")
        if action not in ACTIONS:
            raise CloudflareError("Unknown Cloudflare action.")
        pid = args.get("project_id", ctx.project_id)
        if ctx.kind != "administrator" and (pid is None or int(pid) != ctx.project_id):
            raise CloudflareError("You can only operate your assigned project.")
        if action == "projects":
            result = await Client().projects()
        else:
            if not pid:
                raise CloudflareError("A project_id is required.")
            pid = int(pid)
            if action == "link":
                result = await link_project(pid, name=str(args.get("name") or ""), create=args.get("create") is True,
                                            deploy_root=str(args.get("directory") or "dist"))
            elif action == "unlink":
                result = await unlink_project(pid)
            elif action == "deploy":
                result = await deploy(pid, production=args.get("production") is True, directory=str(args.get("directory") or ""))
            elif action == "add_domain":
                result = await add_domain(pid, str(args.get("name") or ""))
            else:
                result = await project_status(pid)
        return json.dumps(result)
    except (ValueError, LookupError, OSError, asyncio.TimeoutError) as exc:
        return "[error] cloudflare: " + scrub(exc)


toolkit.register(SCHEMA, run, kinds=("worker", "lead", "administrator"),
                 enabled=lambda s: bool(s.cloudflare_token and s.cloudflare_account_id), safe=False, group="deploy", tags=("deploy",))
