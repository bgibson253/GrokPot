"""Record one usage row per LLM call and broadcast it."""

from __future__ import annotations

import logging
from typing import Any

from .. import db, store
from ..events import bus
from ..providers import pricing

log = logging.getLogger("agentdesk.usage")


async def record(
    *,
    agent: dict[str, Any] | None,
    provider: str,
    model: str,
    usage: dict[str, int] | None,
    task_id: int | None = None,
    project_id: int | None = None,
    account: str = "default",
) -> dict[str, Any] | None:
    """Persist an LLM call's token usage; never raises into the agent loop.

    ``account`` is the provider subscription that answered (v3.3 §24) — the one failover
    actually used, not necessarily the one the model spec asked for.
    """
    data = usage or {}
    input_tokens = int(data.get("input_tokens") or 0)
    output_tokens = int(data.get("output_tokens") or 0)
    cached_tokens = int(data.get("cached_tokens") or 0)
    account_id = (account or "default").strip().lower() or "default"
    agent_id = int((agent or {}).get("id") or 0)
    if not agent_id:
        return None
    if project_id is None:
        project_id = (agent or {}).get("project_id")

    cost = pricing.estimate_cost(provider, model, input_tokens, output_tokens)
    try:
        row = await db.run_db(
            store.add_usage,
            agent_id=agent_id,
            project_id=project_id,
            task_id=task_id,
            provider=provider,
            model=model,
            account=account_id,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            cost_usd=cost,
        )
    except Exception:  # pragma: no cover - defensive: usage must never break a run
        log.exception("could not record usage for agent %s", agent_id)
        return None

    bus.publish(
        "usage",
        task_id=task_id,
        agent_id=agent_id,
        project_id=project_id,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost,
    )
    # v3 §5: budgets are checked from here so every path that spends money is covered.
    from . import budget

    try:
        await budget.check(int(project_id) if project_id else None)
    except Exception:  # pragma: no cover - defensive: a budget check must not break a run
        log.exception("budget check failed for agent %s", agent_id)
    return row
