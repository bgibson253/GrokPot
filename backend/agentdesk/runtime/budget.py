"""Spend budgets (v3 §5).

After every usage row is written, :func:`check` compares month-to-date spend against
the project's own cap and the global one. At 80 % the user gets one warning per scope
per month; at 100 % the same scope either pauses (``budget_action="pause"``) or just
warns, once.

The "once" is kept in memory: a restart may repeat a warning, which is the right way
round — a silent budget is worse than a duplicate toast.
"""

from __future__ import annotations

import logging
from typing import Any

from .. import config, db, store
from ..models import utcnow
from . import notify

log = logging.getLogger("agentdesk.budget")

WARN_AT = 0.8
GLOBAL_SCOPE = "global"

#: ``(month, scope, threshold)`` tuples already announced.
_announced: set[tuple[str, str, str]] = set()


def _month() -> str:
    return utcnow().strftime("%Y-%m")


def reset_state() -> None:
    """Forget which thresholds have fired (used by the tests and by a settings change)."""
    _announced.clear()


def _once(scope: str, threshold: str) -> bool:
    """True the first time this scope crosses this threshold in the current month."""
    key = (_month(), scope, threshold)
    if key in _announced:
        return False
    _announced.add(key)
    return True


def status(spend: float, budget: float | None) -> str:
    """``"ok"``, ``"warn"`` (≥80 %) or ``"over"`` (≥100 %)."""
    if not budget or budget <= 0:
        return "ok"
    ratio = float(spend or 0.0) / float(budget)
    if ratio >= 1.0:
        return "over"
    if ratio >= WARN_AT:
        return "warn"
    return "ok"


def _money(value: float) -> str:
    return f"${float(value or 0.0):,.2f}"


async def snapshot(project_id: int | None = None) -> dict[str, Any]:
    """Month-to-date spend and caps, for the API and the checks below."""
    settings = config.get_settings()
    total = await db.run_db(store.month_spend, None, True)
    out: dict[str, Any] = {
        "month": _month(),
        "monthly_budget_usd": float(settings.monthly_budget_usd or 0.0),
        "spend_month_usd": total,
        "budget_action": settings.budget_action,
    }
    if project_id:
        project = await db.run_db(store.get_project, project_id)
        out["project_id"] = project_id
        out["project_budget_usd"] = (project or {}).get("budget_usd")
        out["project_spend_month_usd"] = await db.run_db(store.month_spend, project_id)
    return out


async def check(project_id: int | None = None) -> list[dict[str, Any]]:
    """Evaluate both budgets and act. Returns the events it raised (for the tests)."""
    settings = config.get_settings()
    action = (settings.budget_action or "pause").strip().lower()
    if not project_id and float(settings.monthly_budget_usd or 0.0) <= 0:
        return []  # nothing is capped: not even a database read

    state = await db.run_db(store.budget_state, project_id)
    events: list[dict[str, Any]] = []
    if state["project_budget_usd"] > 0:
        events += await _react(
            scope=f"project:{project_id}",
            label=f"Project {state['project_name']}",
            spend=state["project_spend_month_usd"],
            budget=state["project_budget_usd"],
            action=action,
            project_id=int(project_id) if project_id else None,
            link={"type": "project", "id": int(project_id) if project_id else None},
        )
    if state["monthly_budget_usd"] > 0:
        events += await _react(
            scope=GLOBAL_SCOPE,
            label="GrokPot",
            spend=state["spend_month_usd"],
            budget=state["monthly_budget_usd"],
            action=action,
            project_id=None,
            link={"type": "settings", "tab": "safety"},
        )
    return events


async def _react(
    *,
    scope: str,
    label: str,
    spend: float,
    budget: float,
    action: str,
    project_id: int | None,
    link: dict[str, Any],
) -> list[dict[str, Any]]:
    from . import control

    state = status(spend, budget)
    if state == "ok":
        return []
    money = f"{_money(spend)} of {_money(budget)} this month"

    if state == "warn":
        if not _once(scope, "warn"):
            return []
        event = await notify.notify(
            f"{label} is at 80 % of its budget", money, "warning", link
        )
        log.info("budget warning for %s: %s", scope, money)
        return [{"scope": scope, "threshold": "warn", "spend": spend, "budget": budget, "notified": event}]

    if not _once(scope, "over"):
        return []
    paused: list[int] = []
    if action == "pause":
        if project_id:
            outcome = await control.pause_project(project_id, "monthly budget reached")
            paused = [int(project_id)] if outcome else []
        else:
            paused = [int(p["id"]) for p in await control.pause_all_projects("monthly budget reached")]
    if action == "stop":
        from .inbox import orchestrator
        from . import agent_context
        current = agent_context.get_call().get("task_id")
        for task_id in orchestrator.running_tasks():
            task = await db.run_db(store.get_task, task_id, write=False)
            if task and (project_id is None or task["project_id"] == project_id):
                if task_id == current:
                    # Finish persisting this call before cancellation is delivered.
                    import asyncio
                    asyncio.get_running_loop().call_soon(orchestrator.cancel, task_id)
                else:
                    await control.cancel_task(task_id)
    if action == "stop":
        suffix = " Running work is stopping because the budget was reached."
    else:
        suffix = " Work is paused." if paused else " Work continues — raise the budget or pause it yourself."
    event = await notify.notify(f"{label} has spent its budget", money + "." + suffix, "error", link)
    log.warning("budget exhausted for %s: %s (paused %s)", scope, money, paused or "nothing")
    return [
        {
            "scope": scope,
            "threshold": "over",
            "spend": spend,
            "budget": budget,
            "paused_project_ids": paused,
            "notified": event,
        }
    ]


class BudgetExceeded(RuntimeError):
    """A pre-call estimate does not fit the remaining cap."""


def _reserve(session, task_id: int, provider: str, model: str, input_tokens: int, output_tokens: int) -> dict[str, Any]:
    from sqlalchemy import select, func
    from ..models import Task, Usage, BudgetReservation, Project
    from ..providers import pricing
    task = session.get(Task, task_id)
    if task is None or task.status in {"done", "failed", "cancelled"}:
        raise BudgetExceeded("[stopped] task is no longer active")
    settings = config.get_settings()
    estimate = pricing.estimate_cost(provider, model, input_tokens, output_tokens)
    cost = estimate or 0.0
    used = session.execute(select(func.coalesce(func.sum(Usage.cost_usd), 0), func.coalesce(func.sum(Usage.input_tokens + Usage.output_tokens), 0)).where(Usage.task_id == task_id)).one()
    held = session.execute(select(func.coalesce(func.sum(BudgetReservation.cost_usd), 0), func.coalesce(func.sum(BudgetReservation.tokens), 0)).where(BudgetReservation.task_id == task_id)).one()
    remaining = None if task.budget_usd is None else max(0.0, task.budget_usd - used[0] - held[0])
    if remaining is not None and cost > remaining + 1e-9:
        raise BudgetExceeded(f"[stopped] budget: spent or reserved ${used[0] + held[0]:.4f} of ${task.budget_usd:.4f}")
    if task.budget_tokens is not None and used[1] + held[1] + input_tokens + output_tokens > task.budget_tokens:
        raise BudgetExceeded(f"[stopped] token budget: {task.budget_tokens} tokens")
    month_start = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    project = session.get(Project, task.project_id) if task.project_id else None
    if estimate is None and (task.budget_usd is not None or settings.monthly_budget_usd > 0 or (project and project.budget_usd and project.budget_usd > 0)):
        raise BudgetExceeded("[stopped] dollar budget requires known model pricing")
    scopes = [(None, settings.monthly_budget_usd), (task.project_id, project.budget_usd if project else None)]
    for project_id, cap in scopes:
        if cap is None or cap <= 0:
            continue
        usage_query = select(func.coalesce(func.sum(Usage.cost_usd), 0)).where(Usage.created_at >= month_start)
        reserve_query = select(func.coalesce(func.sum(BudgetReservation.cost_usd), 0)).where(BudgetReservation.created_at >= month_start)
        if project_id is not None:
            usage_query = usage_query.where(Usage.project_id == project_id)
            reserve_query = reserve_query.where(BudgetReservation.project_id == project_id)
        available = cap - float(session.scalar(usage_query)) - float(session.scalar(reserve_query))
        remaining = available if remaining is None else min(remaining, available)
        if cost > available + 1e-9:
            raise BudgetExceeded("[stopped] project or global budget would be exceeded by the next call")
    # Native subscription engines make autonomous inner calls with no enforceable
    # per-call output bound. A capped task must select a bounded API provider.
    if provider in {"chatgpt", "claude"} and (remaining is not None or task.budget_tokens is not None):
        raise BudgetExceeded("[stopped] budget requires a provider with enforceable output limits")
    row = BudgetReservation(task_id=task_id, project_id=task.project_id, cost_usd=cost, tokens=input_tokens + output_tokens)
    session.add(row)
    session.flush()
    return {"id": row.id, "cost_usd": cost, "input_tokens": input_tokens, "output_tokens": output_tokens, "remaining": None if remaining is None else max(0.0, remaining - cost)}


def _release(session, reservation_id: int) -> None:
    from ..models import BudgetReservation
    row = session.get(BudgetReservation, reservation_id)
    if row:
        session.delete(row)


def _settle_call(session, reservation: dict, agent: dict, provider: str, model: str, account: str, reply, task_id: int, tier: str):
    from ..providers import pricing
    from . import journal
    from dataclasses import asdict
    inp = int(reply.usage.get("input_tokens", reservation["input_tokens"]))
    out = int(reply.usage.get("output_tokens", max(1, len(reply.text.encode("utf-8")))))
    # Missing usage is charged conservatively; it must not silently cost zero.
    if not reply.usage:
        inp, out = reservation["input_tokens"], reservation["output_tokens"]
    row = store.add_usage(session, agent_id=agent["id"], project_id=agent.get("project_id"), task_id=task_id,
                          provider=provider, model=model, account=account, input_tokens=max(0, inp), output_tokens=max(0, out),
                          cached_tokens=int(reply.usage.get("cached_tokens") or 0), cost_usd=pricing.estimate_cost(provider, model, inp, out),
                          tier=tier, budget_remaining=reservation["remaining"])
    _release(session, reservation["id"])
    journal.append(session, task_id, "usage", row)
    return row


async def invoke(provider, model: str, system: str, messages: list, schemas: list | None, *, provider_name: str, account: str, agent: dict | None):
    """Reserve before every outbound attempt; settle the winning candidate atomically."""
    import asyncio
    import json
    from . import agent_context, text_stream
    from ..providers.base import ProviderError
    from ..events import bus
    task_id = agent_context.get_call().get("task_id")
    if not task_id or not agent:
        return await provider.chat(model, system, messages, schemas)
    # UTF-8 byte count is a conservative token upper bound, including tool schemas.
    inp = len((system + json.dumps(messages, ensure_ascii=False) + json.dumps(schemas or [], ensure_ascii=False)).encode("utf-8"))
    reservation = await db.run_db(_reserve, task_id, provider_name, model, inp, config.get_settings().max_output_tokens)
    try:
        with text_stream.capture(agent_id=agent["id"], task_id=task_id, project_id=agent.get("project_id")):
            reply = await provider.chat(model, system, messages, schemas)
    except ProviderError as exc:
        if exc.kind in {"auth", "quota", "bad_request", "rate_limit", "overloaded"}:
            await db.run_db(_release, reservation["id"])
        # Timeout/network/cancellation may already have consumed tokens. Keep the
        # durable estimate reserved, including across restart, until reconciled.
        raise
    row = await db.run_db(_settle_call, reservation, agent, provider_name, model, account, reply, task_id, agent.get("recommended_tier") or "standard")
    reply.accounted = True
    reply.provider = provider_name
    reply.model = model
    bus.publish("usage", **{k: row[k] for k in ("task_id", "agent_id", "project_id", "input_tokens", "output_tokens", "cost_usd", "tier", "budget_remaining", "provider", "model", "account")})
    return reply
