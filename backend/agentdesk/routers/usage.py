"""Token/cost reporting."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from .. import db, store
from ..providers import pricing

router = APIRouter(prefix="/api", tags=["usage"])

WINDOWS = ("24h", "7d", "30d", "all")


def _window(value: str | None) -> str:
    window = (value or "24h").lower()
    if window not in WINDOWS:
        raise HTTPException(status_code=400, detail=f"window must be one of {', '.join(WINDOWS)}.")
    return window


#: Providers billed by a subscription rather than by the token (``cost_usd`` is 0 for
#: them, so the dollar figure alone would read as "nothing used").
SUBSCRIPTION_PROVIDERS = ("chatgpt", "claude")


async def _with_subscriptions(summary: dict[str, Any]) -> dict[str, Any]:
    """Add ``subscriptions``: per subscription provider, the window's tokens/calls and,
    for ChatGPT, the plan's live 5-hour / weekly usage windows from Codex."""
    subs: list[dict[str, Any]] = []
    for provider in SUBSCRIPTION_PROVIDERS:
        rows = [r for r in summary.get("by_account", []) if r.get("provider") == provider]
        entry: dict[str, Any] = {
            "provider": provider,
            "input": sum(int(r.get("input") or 0) for r in rows),
            "output": sum(int(r.get("output") or 0) for r in rows),
            "calls": sum(int(r.get("calls") or 0) for r in rows),
        }
        if provider == "chatgpt":
            from ..runtime import codexserver

            if not codexserver.signed_in() and not rows:
                continue
            state = codexserver.state()
            entry["label"] = "ChatGPT"
            entry["plan"] = state.get("plan")
            entry["email"] = state.get("email")
            entry["limits"] = await codexserver.read_rate_limits()
        elif provider == "claude":
            from ..runtime import claudecode

            if not claudecode.signed_in() and not rows:
                continue
            state = claudecode.state()
            entry["label"] = "Claude"
            entry["plan"] = state.get("plan")
            entry["email"] = state.get("email")
            entry["limits"] = None  # Claude Code exposes no rate-limit API yet
        subs.append(entry)
    summary["subscriptions"] = subs
    return summary


@router.get("/usage/summary")
async def usage_summary(window: str = "24h") -> dict[str, Any]:
    summary = await db.run_db(store.usage_summary, _window(window))
    return await _with_subscriptions(summary)


@router.get("/usage/recent")
async def usage_recent(window: str = "24h", limit: int = 100) -> dict[str, Any]:
    rows = await db.run_db(store.list_usage, _window(window), None, None, max(1, min(limit, 500)))
    return {"window": _window(window), "rows": rows}


@router.get("/usage/agents/{agent_id}")
async def usage_for_agent(agent_id: int, window: str = "24h") -> dict[str, Any]:
    agent = await db.run_db(store.get_agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="No such agent.")
    summary = await _with_subscriptions(await db.run_db(store.usage_summary, _window(window), agent_id, None))
    return {"agent_id": agent_id, "name": agent["name"], **summary}


@router.get("/usage/projects/{project_id}")
async def usage_for_project(project_id: int, window: str = "24h") -> dict[str, Any]:
    project = await db.run_db(store.get_project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="No such project.")
    summary = await _with_subscriptions(await db.run_db(store.usage_summary, _window(window), None, project_id))
    return {"project_id": project_id, "name": project["name"], **summary}


@router.get("/usage/pricing")
async def usage_pricing() -> dict[str, Any]:
    """The price table in use (static entries plus anything learned from discovery)."""
    return {
        "unit": "usd_per_million_tokens",
        "prices": {
            key: {"input_per_m": value[0], "output_per_m": value[1]}
            for key, value in sorted(pricing.known_prices().items())
        },
        "free_providers": sorted(pricing.FREE_PROVIDERS),
    }


@router.get("/usage/tasks/{task_id}")
async def usage_for_task(task_id: int, limit: int = 100) -> dict[str, Any]:
    if await db.run_db(store.get_task, task_id) is None:
        raise HTTPException(status_code=404, detail="No such task.")
    return await db.run_db(store.task_usage, task_id, max(1, min(limit, 500)))
