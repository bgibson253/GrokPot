"""The tools workbench (v3.1 §18/§19/§20, v3.2 §22).

``GET /api/tools`` is the whole catalogue — built-ins, plug-ins, MCP tools and custom
tools, plus the names switched off globally. Every entry carries the tile's ``title``,
``icon`` and rendered ``doc`` (v3.2 §22). ``/api/tools/custom/*`` is CRUD over the custom
tools, backed by both the database and ``<data_dir>/tools/<slug>/TOOL.md`` — including
the raw-markdown editor and the icon upload — and ``GET /api/agents/{id}/tools`` is what
the agent card's *Edit tools…* popover renders.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response

from .. import config, db, store
from ..runtime import custom_tools as custom_runtime
from ..runtime import mcp as mcp_runtime
from ..runtime import operate as operate_runtime
from ..runtime import tool_registry as registry_runtime
from ..runtime import tooldocs as tooldocs_runtime
from ..runtime import tools as tools_runtime
from ..runtime import toolkit
from ..runtime.inbox import publish_state
from ..schemas import CustomToolCreate, CustomToolTest, CustomToolUpdate, ToolMarkdown

router = APIRouter(prefix="/api", tags=["tools"])


# --------------------------------------------------------------------------- #
# Catalogue
# --------------------------------------------------------------------------- #


def _plugin_entries() -> list[dict[str, Any]]:
    """Registry plug-ins (memory, vision, browser, propose_skill, operate, custom)."""
    out: list[dict[str, Any]] = []
    for name, item in toolkit.entries():
        if name in custom_runtime.registered_names():
            continue  # custom tools are listed under "custom", with their full record
        out.append(
            tools_runtime.catalogue_entry(
                name,
                str(item.schema.get("description") or ""),
                list(item.kinds),
                bool(item.safe),
                "plugin",
            )
        )
    return out


def _mcp_entries() -> list[dict[str, Any]]:
    """MCP tools, one per server tool. They ship no doc, so the icon is the 🔌 (§22)."""
    out: list[dict[str, Any]] = []
    for server in mcp_runtime.manager.payload():
        for tool in server.get("tools") or []:
            name = mcp_runtime.tool_name_for(str(server["id"]), str(tool["name"]))
            out.append(
                {
                    "name": name,
                    "description": str(tool.get("description") or ""),
                    "group": "mcp",
                    "kinds": list(toolkit.ALL_KINDS),
                    "safe": not server.get("requires_approval"),
                    "source": "mcp",
                    "server_id": server["id"],
                    "title": name,
                    "icon": {"emoji": tooldocs_runtime.GROUP_ICONS["mcp"]},
                    "doc": "",
                }
            )
    return out


async def build_catalogue() -> dict[str, Any]:
    """The ``GET /api/tools`` payload (also used by ``operate`` and the agent endpoint)."""
    counts = await db.run_db(store.tool_use_counts)
    entries = tools_runtime.catalogue() + _plugin_entries() + _mcp_entries()
    deleted = set(config.get_settings().deleted_builtin_tools)
    return {
        "builtin": [{**entry, "use_count": counts.get(entry["name"], 0)} for entry in entries if entry["name"] not in deleted],
        "custom": await db.run_db(store.list_custom_tools),
        "disabled": [str(name) for name in (config.get_settings().disabled_tools or [])],
        "deleted_builtin": sorted(deleted),
    }


@router.get("/tools")
async def get_tools() -> dict[str, Any]:
    return await build_catalogue()


@router.delete("/tools/builtin/{name}")
async def delete_builtin_tool(name: str) -> dict[str, Any]:
    names = {entry["name"] for entry in tools_runtime.catalogue() + _plugin_entries()}
    if name not in names:
        raise HTTPException(status_code=404, detail="No such built-in tool.")
    deleted = set(config.get_settings().deleted_builtin_tools)
    config.update_settings({"deleted_builtin_tools": sorted(deleted | {name})})
    await custom_runtime.broadcast()
    await publish_state()
    return {"deleted": name}


@router.post("/tools/builtin/{name}/restore")
async def restore_builtin_tool(name: str) -> dict[str, Any]:
    deleted = set(config.get_settings().deleted_builtin_tools)
    if name not in deleted:
        raise HTTPException(status_code=404, detail="This tool has not been deleted.")
    config.update_settings({"deleted_builtin_tools": sorted(deleted - {name})})
    await custom_runtime.broadcast()
    await publish_state()
    return {"restored": name}


@router.get("/agents/{agent_id}/tools")
async def agent_tools(agent_id: int) -> dict[str, Any]:
    """What this agent actually gets, plus the catalogue the toggles are drawn from."""
    agent = await db.run_db(store.get_agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="No such agent.")
    return {
        "agent_id": agent_id,
        "kind": agent["kind"],
        "effective_tools": agent.get("effective_tools") or [],
        "disabled_tools": agent.get("disabled_tools") or [],
        "custom_tools": agent.get("custom_tools") or [],
        "catalogue": await build_catalogue(),
    }


@router.post("/tools/operate/help")
async def operate_help() -> dict[str, Any]:
    """The ``operate_agentdesk`` action catalogue, for the row that expands in the UI."""
    return {"ok": True, "actions": operate_runtime.catalogue(), "description": operate_runtime.description()}


# --------------------------------------------------------------------------- #
# Public registries (Tools ▸ Import ▸ Search registries): GitHub and mcp.so,
# ranked by GitHub stars. Literal paths, declared before "/tools/{name}/doc".
# --------------------------------------------------------------------------- #


def _registry_http_error(exc: registry_runtime.RegistryError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.detail())


def _registry_field(payload: Any, key: str) -> str:
    value = payload.get(key) if isinstance(payload, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_request", "message": f"Send {key}.", "retryable": False},
        )
    return value.strip()


@router.get("/tools/registry/search")
async def registry_search(
    q: str = "", source: str = "all", limit: int = registry_runtime.DEFAULT_LIMIT, kind: str = "tool"
) -> dict[str, Any]:
    """``{results: [...ranked by stars], warnings, github_connected}`` for one query.

    ``kind=skill`` searches GitHub for agent skill repositories (Skills ▸ Import).
    """
    try:
        return await asyncio.to_thread(registry_runtime.search, q, source, limit, kind)
    except registry_runtime.RegistryError as exc:
        raise _registry_http_error(exc) from exc


@router.post("/tools/registry/preview")
async def registry_preview(payload: dict[str, Any]) -> dict[str, Any]:
    """Inspect ``{repo_url}``: a TOOL.md repo previews as a custom tool, anything else as an MCP server."""
    repo_url = _registry_field(payload, "repo_url")
    try:
        return await asyncio.to_thread(registry_runtime.preview, repo_url, payload.get("path", ""), payload.get("kind", "tool"))
    except registry_runtime.RegistryError as exc:
        raise _registry_http_error(exc) from exc


@router.post("/tools/registry/install")
async def registry_install(payload: dict[str, Any]) -> dict[str, Any]:
    """``{preview_token, approved: true}`` adds the reviewed MCP server to settings, disabled."""
    token = _registry_field(payload, "preview_token")
    approved = payload.get("approved") if isinstance(payload, dict) else None
    try:
        outcome = await asyncio.to_thread(registry_runtime.install, token, approved)
    except registry_runtime.RegistryError as exc:
        raise _registry_http_error(exc) from exc
    # The settings write is durable before notification; a failed broadcast is not a rollback.
    try:
        await publish_state()
    except Exception:  # noqa: BLE001 - reported to the caller instead
        outcome["notification_pending"] = True
    return outcome


# --------------------------------------------------------------------------- #
# Custom tools
# --------------------------------------------------------------------------- #


async def _require(slug: str) -> dict[str, Any]:
    record = await db.run_db(store.get_custom_tool, slug)
    if record is None:
        available = await db.run_db(store.list_custom_tools)
        names = ", ".join(t["slug"] for t in available) or "none yet"
        raise HTTPException(status_code=404, detail=f"No custom tool '{slug}'. Available: {names}.")
    return record


async def _after_change(record: dict[str, Any] | None = None) -> None:
    """Write the folder, re-register with the toolkit, tell every client."""
    if record is not None:
        await asyncio.to_thread(custom_runtime.write_file, record)
    await asyncio.to_thread(custom_runtime.reload)
    await custom_runtime.broadcast()
    await publish_state()


@router.get("/tools/custom")
async def list_custom_tools() -> list[dict[str, Any]]:
    return await db.run_db(store.list_custom_tools)


@router.post("/tools/custom")
async def create_custom_tool(payload: CustomToolCreate) -> dict[str, Any]:
    try:
        slug = custom_runtime.slugify(payload.slug or payload.name)
    except custom_runtime.ToolError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if await db.run_db(store.get_custom_tool, slug) is not None:
        raise HTTPException(
            status_code=409,
            detail=f"A custom tool '{slug}' already exists — edit that one (PUT /api/tools/custom/{slug}).",
        )
    if custom_runtime.collides_with_builtin(slug):
        raise HTTPException(
            status_code=409,
            detail=f"'{slug}' is already the name of a built-in tool — pick another name.",
        )
    record = await db.run_db(
        store.upsert_custom_tool,
        slug=slug,
        name=payload.name,
        title=payload.title if payload.title is not None else payload.name,
        icon=payload.icon,
        body=payload.body if payload.body is not None else custom_runtime.starter_body(payload.name),
        description=payload.description,
        kind=payload.kind,
        parameters=payload.parameters,
        config=payload.config,
        scope=payload.scope,
        kinds=payload.kinds,
        enabled=payload.enabled,
        requires_approval=payload.requires_approval,
        timeout_seconds=payload.timeout_seconds,
    )
    await _after_change(record)
    return record


# Declared before "/tools/custom/{slug}" so this literal path always wins.
@router.post("/tools/rescan")
async def rescan_tools() -> dict[str, Any]:
    result = await asyncio.to_thread(custom_runtime.scan)
    await custom_runtime.broadcast()
    await publish_state()
    return result


@router.get("/tools/custom/{slug}")
async def get_custom_tool(slug: str) -> dict[str, Any]:
    return await _require(slug)


@router.put("/tools/custom/{slug}")
async def update_custom_tool(slug: str, payload: CustomToolUpdate) -> dict[str, Any]:
    record = await _require(slug)
    fields = payload.model_dump(exclude_none=True)
    if not fields:
        raise HTTPException(status_code=400, detail="Nothing to update.")
    updated = await db.run_db(store.upsert_custom_tool, slug=record["slug"], **fields)
    await _after_change(updated)
    return updated


@router.delete("/tools/custom/{slug}")
async def delete_custom_tool(slug: str) -> dict[str, Any]:
    record = await _require(slug)
    removed = await db.run_db(store.delete_custom_tool, record["slug"])
    await _after_change()
    return {"deleted": record["slug"], "tool": removed}


@router.get("/tools/custom/{slug}/example")
async def custom_tool_example(slug: str) -> dict[str, Any]:
    record = await _require(slug)
    return {"slug": record["slug"], "arguments": custom_runtime.example_arguments(record)}


@router.post("/tools/custom/{slug}/test")
async def test_custom_tool(slug: str, payload: CustomToolTest | None = None) -> dict[str, Any]:
    """Run the tool once as the user: no approval gate, no agent, no use of a task."""
    record = await _require(slug)
    return await custom_runtime.test_tool(record["slug"], (payload.arguments if payload else {}) or {})


# --------------------------------------------------------------------------- #
# TOOL.md, icons and docs (v3.2 §22)
# --------------------------------------------------------------------------- #


@router.get("/tools/custom/{slug}/markdown", response_class=PlainTextResponse)
async def get_custom_tool_markdown(slug: str) -> PlainTextResponse:
    """The raw ``TOOL.md``, as the Markdown tab in the detail drawer edits it."""
    record = await _require(slug)
    path = await asyncio.to_thread(custom_runtime.markdown_path, record["slug"])
    if path.is_file():
        text = await asyncio.to_thread(path.read_text, "utf-8", "replace")
    else:
        # The row exists but the folder does not (a hand-deleted folder): render it.
        text = custom_runtime.render_tool_md(
            custom_runtime.meta_for(record), record.get("body") or ""
        )
    return PlainTextResponse(text, media_type="text/markdown; charset=utf-8")


@router.put("/tools/custom/{slug}/markdown")
async def put_custom_tool_markdown(slug: str, payload: ToolMarkdown) -> dict[str, Any]:
    """Save an edited ``TOOL.md``: parse, validate, store, rewrite the file, re-register."""
    record = await _require(slug)
    try:
        parsed = await asyncio.to_thread(custom_runtime.validate_md, payload.text, record["slug"])
    except custom_runtime.ToolError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    updated = await db.run_db(store.upsert_custom_tool, **parsed)
    await _after_change(updated)
    return updated


@router.post("/tools/custom/{slug}/icon")
async def upload_custom_tool_icon(slug: str, request: Request) -> dict[str, Any]:
    """Save a PNG/SVG/JPEG/WebP (≤ 1 MB) as the tool's icon and point ``icon`` at it."""
    record = await _require(slug)
    form = await request.form()
    upload = form.get("file")
    if upload is None or isinstance(upload, str):
        raise HTTPException(status_code=400, detail="Attach the image as a multipart 'file' field.")
    data = await upload.read(custom_runtime.MAX_ICON_BYTES + 1)
    try:
        stored = await asyncio.to_thread(
            custom_runtime.save_icon, record["slug"], upload.filename or "", data
        )
    except custom_runtime.ToolError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    updated = await db.run_db(store.upsert_custom_tool, slug=record["slug"], icon=stored)
    await _after_change(updated)
    return updated


@router.get("/tools/custom/{slug}/icon")
async def get_custom_tool_icon(slug: str) -> Response:
    """Serve the uploaded icon. 404 when the tool's icon is an emoji or the file is gone."""
    record = await _require(slug)
    path = await asyncio.to_thread(custom_runtime.icon_file, record["slug"], record.get("icon"))
    if path is None:
        raise HTTPException(status_code=404, detail=f"'{record['slug']}' has no icon image.")
    data = await asyncio.to_thread(path.read_bytes)
    return Response(
        content=data,
        media_type=custom_runtime.icon_content_type(path),
        # An SVG is harmless in <img>, but becomes an active document when
        # opened directly. Sandbox it even for existing, unsanitized uploads.
        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff",
                 "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"},
    )


# Declared after every "/tools/custom/…" route, so a custom tool whose slug happens to
# be "doc" still resolves to its own record rather than to this one.
@router.get("/tools/{name}/doc")
async def get_tool_doc(name: str) -> dict[str, Any]:
    """``{name, title, icon, markdown}`` for any tool: built-in, plug-in, MCP or custom."""
    doc = tooldocs_runtime.doc_for(name)
    if doc is not None:
        return {"name": doc["name"], "title": doc["title"], "icon": doc["icon"], "markdown": doc["markdown"]}

    record = await db.run_db(store.get_custom_tool, name)
    if record is not None:
        return {
            "name": record["slug"],
            "title": record["title"],
            "icon": record["icon"],
            "markdown": record["body"]
            or tooldocs_runtime.fallback_markdown(record["slug"], record["title"], record["description"]),
        }

    # No shipped doc and no row: an MCP tool, or a plug-in whose doc file is missing.
    catalogue = await build_catalogue()
    entry = next((item for item in catalogue["builtin"] if item["name"] == name), None)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"No tool '{name}'.")
    return {
        "name": name,
        "title": entry.get("title") or tooldocs_runtime.prettify(name),
        "icon": entry.get("icon") or tooldocs_runtime.icon_payload(name, entry.get("group")),
        "markdown": entry.get("doc")
        or tooldocs_runtime.fallback_markdown(name, entry.get("title") or name, entry.get("description") or ""),
    }
