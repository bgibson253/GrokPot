"""The agent loop: LLM ↔ tools, with the status-light transitions."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from typing import Any

from .. import config, db, store
from ..events import bus
from ..providers import failover, registry
from ..providers.base import LLMReply, ProviderError
from . import (
    administrator,
    agent_context,
    checkpoints,
    compaction,
    memory,
    notify,
    prompts,
    tools,
    usage,
    budget,
)
from .inbox import orchestrator, publish_task, set_status

log = logging.getLogger("agentdesk.runner")


async def trace(
    agent_id: int,
    kind: str,
    content: str,
    *,
    task_id: int | None = None,
    project_id: int | None = None,
    meta: dict[str, Any] | None = None,
) -> None:
    """Persist one transcript line for an agent and push it to the UI."""
    try:
        if task_id is not None and kind in {"user", "assistant", "final"}:
            task = await db.run_db(store.get_task, task_id)
            route = (task or {}).get("origin") or {}
            if route:
                meta = {**(meta or {}), "route": route}
        row = await db.run_db(
            store.add_trace,
            agent_id=agent_id,
            kind=kind,
            content=content or "",
            task_id=task_id,
            project_id=project_id,
            meta=meta,
        )
        bus.publish("trace", trace=row)
    except Exception as exc:  # noqa: BLE001 - never let logging break the loop
        log.warning("trace write failed: %s", exc)

CANCELLED_RESULT = "[cancelled] stopped by the user."


async def execute_task(task_id: int, agent_id: int) -> str:
    """Run one task to completion and return its result text."""
    task = await db.run_db(store.get_task, task_id)
    agent = await db.run_db(store.get_agent, agent_id)
    if task is None or agent is None:
        return f"[error] task {task_id} or agent {agent_id} no longer exists."

    if task["status"] not in {"queued", "running", "blocked"}:
        return task.get("result") or ""
    pid = task.get("project_id")
    try:
        running = await db.run_db(store.update_task, task_id, "running")
        if running:
            publish_task(running)
        await set_status(agent_id, "green", task["title"] or "Working")
        ctx = tools.ToolContext(agent=agent, task_id=task_id, scratch=orchestrator.task_scratch(task_id))
        await trace(agent_id, "task_start", task["title"] or "Task", task_id=task_id, project_id=pid,
                    meta={"task": {"id": task_id, "title": task["title"], "status": "running"}})
        await trace(agent_id, "user", task["instructions"] or task["title"], task_id=task_id, project_id=pid)
        await checkpoints.take_for_task(task, agent, "before")
        result = await _run_loop(ctx, task)
        if agent.get("kind") != "concierge":
            report = await db.run_db(store.add_message, content=result, role="assistant", channel="internal",
                                     project_id=pid, from_agent_id=agent_id)
            bus.publish("message", message=report)
        await _settle(agent_id)
        await trace(agent_id, "final", result, task_id=task_id, project_id=pid,
                    meta={"task": {"id": task_id, "title": task["title"], "status": "done"}})
        finished = await db.run_db(store.complete_task, task_id, result)
        if finished:
            if finished["agent"]:
                bus.publish("agent", agent=finished["agent"])
            publish_task(finished["task"])
        return result
    except asyncio.CancelledError:
        with suppress(Exception):
            if orchestrator.shutting_down:
                from . import journal
                if await db.run_db(journal.last_checkpoint, task_id, write=False):
                    await db.run_db(store.mark_task_resumable, task_id)
                else:
                    await _cancelled(agent, task)
            else:
                await _cancelled(agent, task)
        raise
    except budget.BudgetExceeded as exc:
        return await _fail(agent_id, task_id, str(exc), task=task)
    except ProviderError as exc:
        from ..providers.errors import normalized, trace_meta
        safe = normalized(exc)
        detail = str(safe)
        # The user-facing text stays generic; the raw CLI/vendor error lives in the trace meta.
        await trace(agent_id, "error", detail, task_id=task_id, project_id=pid, meta=trace_meta(safe))
        return await _fail(agent_id, task_id, detail, task=task)
    except Exception as exc:
        # Exception text can contain credentials or tool inputs; expose a safe recovery message.
        detail = f"Task could not finish ({type(exc).__name__}). Retry the task; if it repeats, check diagnostics."
        log.error("task %s failed (%s)", task_id, type(exc).__name__)
        await trace(agent_id, "error", detail, task_id=task_id, project_id=pid)
        return await _fail(agent_id, task_id, detail, task=task)
    finally:
        try:
            await checkpoints.take_for_task(task, agent, "after")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("after-checkpoint for task %s failed (%s)", task_id, type(exc).__name__)


async def _run_loop(ctx: tools.ToolContext, task: dict[str, Any]) -> str:
    from dataclasses import replace
    from ..providers.errors import normalized
    from ..providers.replay_provider import serialize_error, serialize_reply
    from . import journal, budget, toolkit
    agent = ctx.agent
    saved = await db.run_db(journal.last_checkpoint, ctx.task_id, write=False) if task.get("resume") else None
    from . import auto_effort
    schemas = tools.tools_for(agent)
    system = saved["system"] if saved else await _system_prompt(agent, task)
    if agent.get("effort") == "auto" and auto_effort.PROMPT not in system:
        system += "\n\n" + auto_effort.PROMPT
    messages = saved["messages"] if saved else [first_turn(task, take_images(ctx.task_id))]
    if saved:
        ctx.scratch.update(saved.get("scratch") or {})
        await trace(agent["id"], "resumed", f"Resumed after restart at step {saved['seq']}", task_id=ctx.task_id, project_id=task.get("project_id"))
        await journal.record(ctx.task_id, "resumed", after_seq=saved["seq"])
        if saved.get("phase") == "final":
            return saved["final_text"]
        if saved.get("native_inflight"):
            raise RuntimeError("Native provider turn interrupted; external side effects require inspection")
    iteration = int((saved or {}).get("iteration") or 0)
    pending = list((saved or {}).get("pending") or [])
    inflight = (saved or {}).get("inflight")
    dynamic_finish = None
    dynamic_lock = asyncio.Lock()
    last_compaction = None
    truncated_text = str((saved or {}).get("truncated_text") or "")
    truncations = int((saved or {}).get("truncations") or 0)
    final_text = ""

    async def checkpoint(phase="ready", **extra):
        await journal.record(ctx.task_id, "checkpoint", phase=phase, iteration=iteration, system=system,
                             messages=without_images(messages), scratch=ctx.scratch, pending=pending, inflight=inflight,
                             truncated_text=truncated_text, truncations=truncations, **extra)

    async def request_reply(spec, current_agent):
        try:
            return await failover.chat_with_failover(spec, current_agent, system, messages, schemas)
        except ProviderError as exc:
            # Keep classification for offline replay without persisting vendor errors,
            # which can contain credentials or request contents.
            await db.run_db(journal.append, ctx.task_id, "provider_error", serialize_error(normalized(exc)))
            raise

    async def call_tool(name, arguments, call_id):
        if name == tools.FINISH_TOOL and ctx.scratch.get("effort_continue"):
            return "[error] Effort selected. Return control without finish so the original task can continue automatically."
        await trace(agent["id"], "tool_call", name, task_id=ctx.task_id, project_id=task.get("project_id"),
                    meta={"tool": name, "arguments": tools.redact_arguments(name, arguments), "call_id": call_id})
        output = await tools.execute(ctx, name, arguments)
        await trace(agent["id"], "tool_result", output, task_id=ctx.task_id, project_id=task.get("project_id"), meta={"tool": name, "call_id": call_id})
        ctx.scratch.setdefault("tools_called", []).append(name)
        return output

    async def execute_dynamic_tool(name, arguments, call_id):
        nonlocal dynamic_finish
        async with dynamic_lock:
            if dynamic_finish is not None:
                return "[error] Task already finished; return the final answer."
            await journal.record(ctx.task_id, "tool_begin", call_id=call_id, name=name, arguments=tools.redact_arguments(name, arguments))
            output = await call_tool(name, arguments, call_id)
            await journal.record(ctx.task_id, "tool_result", call_id=call_id, name=name, text=output, scratch=ctx.scratch)
            if name == tools.FINISH_TOOL and not output.startswith(("[error]", "[denied", "[approval")):
                dynamic_finish = output
            return output

    async def consume_pending():
        nonlocal pending, inflight
        finish = None
        while pending:
            call = pending[0]
            name, call_id = call["name"], call["id"]
            entry = toolkit.entry(name)
            if inflight == call_id and not (entry and entry.replay_safe):
                output = "[interrupted] not re-run — check the external result and redo if needed"
                await trace(agent["id"], "tool_result", output, task_id=ctx.task_id, project_id=task.get("project_id"), meta={"tool": name, "call_id": call_id, "interrupted": True})
            else:
                inflight = call_id
                await checkpoint("tools")  # commit intent before invoking a side effect
                output = await call_tool(name, call.get("arguments") or {}, call_id)
            messages.append({"role": "tool", "tool_call_id": call_id, "name": name, "content": output})
            pending.pop(0)
            inflight = None
            await checkpoint("tools" if pending else "ready")
            if name == tools.FINISH_TOOL and not output.startswith(("[error]", "[denied", "[approval", "[interrupted]")):
                finish = output
        return finish

    if pending:
        final_text = (await consume_pending()) or ""
    if saved:
        messages.append({"role": "user", "content": f"[system] resumed after a restart at step {saved['seq']}. Do not repeat completed or interrupted side effects without checking."})
    await checkpoint()
    while not final_text:
        iteration += 1
        # Both standard tool calls and native provider handoffs come through here.
        # Consume the flag together with an explicit continuation, before saving
        # the next request, so a selection note can never become the task result.
        if agent.get("effort") == "auto" and ctx.scratch.pop("effort_continue", False):
            level = ctx.scratch.get("auto_effort", "low")
            messages.append({"role": "user", "content": (
                f"[system] Effort selection applied: {level}. Continue and complete the original task now. "
                "Do not repeat the effort-selection note or wait for user confirmation. "
                "Only call set_effort again if the task actually requires a different level."
            )})
        provider_name, _requested_account, model, provider = registry.resolve_full(agent.get("model"), agent)
        if compaction.should_compact(messages, system, iteration=iteration, last_iteration=last_compaction):
            # Task compaction uses the deterministic local summary: no hidden paid
            # provider call outside the reservation gate.
            messages = await compaction.compact(messages, provider, model, system, agent_id=agent["id"], task_id=ctx.task_id, project_id=task.get("project_id"), local_only=True)
            last_compaction = iteration
            await journal.record(ctx.task_id, "compaction", messages=without_images(messages))
        # Save the exact input before a request. Native providers cannot be replayed
        # after an uncertain crash because their own tools may have run externally.
        await checkpoint(native_inflight=provider_name in {"chatgpt", "claude"})
        with agent_context.calling(agent=agent, project_id=task.get("project_id"), task_id=ctx.task_id,
                                   workspace=agent_context.workspace_of(ctx), tool_executor=execute_dynamic_tool,
                                   effort=ctx.scratch.get("auto_effort", "low") if agent.get("effort") == "auto" else ""):
            try:
                reply, account, switched = await request_reply(agent.get("model"), agent)
            except budget.BudgetExceeded:
                economy = config.get_settings().tier_models.get("economy")
                if not config.get_settings().budget_downgrade or not economy or economy == agent.get("model"):
                    raise
                agent = {**agent, "model": economy, "recommended_tier": "economy"}
                await journal.record(ctx.task_id, "tier_downgrade", model=economy)
                provider_name, _requested_account, model = registry.resolve_spec3(economy, agent)
                await checkpoint(native_inflight=provider_name in {"chatgpt", "claude"})
                reply, account, switched = await request_reply(economy, agent)
        provider_name = reply.provider or provider_name
        model = reply.model or model
        await journal.record(ctx.task_id, "provider_reply", **serialize_reply(
            replace(reply, provider=provider_name, model=model), account=account))
        if switched:
            await trace(agent["id"], "assistant", failover.switch_message(switched), task_id=ctx.task_id, project_id=task.get("project_id"), meta={"failover": switched})
        if not reply.accounted:
            await usage.record(agent=agent, provider=provider_name, model=model, usage=reply.usage, task_id=ctx.task_id, project_id=task.get("project_id"), account=account)
        await budget.check(task.get("project_id"))
        if reply.stop_reason in {"max_tokens", "length"}:
            # Never execute an incomplete tool call. One bounded continuation then
            # an explicit truncation marker keeps cut-off reports from looking done.
            truncated_text += reply.text
            truncations += 1
            if truncations >= 2:
                final_text = truncated_text + "\n[truncated] Provider output limit reached after continuation."
                break
            messages.append({"role": "assistant", "content": reply.text})
            messages.append({"role": "user", "content": "Continue the interrupted response from where it stopped. Repeat any incomplete tool call in full."})
            await checkpoint()
            continue
        if not reply.tool_calls and agent.get("effort") == "auto" and ctx.scratch.get("effort_continue"):
            messages.append({"role": "assistant", "content": reply.text or "Effort selected."})
            await checkpoint()
            continue
        if not reply.tool_calls:
            final_text = (dynamic_finish if dynamic_finish is not None else truncated_text + reply.text).strip() or "(no output)"
            break
        if reply.text.strip():
            await trace(agent["id"], "assistant", reply.text.strip(), task_id=ctx.task_id, project_id=task.get("project_id"), meta={"model": registry.spec_label(provider_name, account, model)})
        pending = [c.to_dict() for c in reply.tool_calls]
        messages.append({"role": "assistant", "content": reply.text, "tool_calls": list(pending)})
        await checkpoint("tools")
        final_text = (await consume_pending()) or ""
    if agent.get("kind") == "administrator":
        final_text = await _maybe_apply_plan_fallback(ctx, final_text)
    await checkpoint("final", final_text=final_text)
    await journal.record(ctx.task_id, "final", text=final_text)
    return final_text


async def _maybe_apply_plan_fallback(ctx: tools.ToolContext, text: str) -> str:
    """Model returned a fenced JSON plan instead of tool calls → do it deterministically."""
    called = ctx.scratch.get("tools_called") or []
    if "create_project" in called or "create_plan" in called:
        return text
    outcome = await administrator.apply_plan_fallback(text, project_id=ctx.scratch.get("project_id"))
    if outcome is None:
        return text
    ctx.scratch["project_id"] = outcome["project"]["id"]
    names = ", ".join(f"{a['name']} ({a['recommended_tier']})" for a in outcome["agents"])
    # v4.0 §32.3: the plan asked for Vercel — say how that went.
    deploy_note = " ".join(str(outcome.get(key) or "") for key in ("vercel_note", "cloudflare_note")).strip()
    return (
        f"{text}\n\n[Administrator] Created project '{outcome['project']['name']}' "
        f"with plan v{outcome['plan']['version']} and agents: {names or 'none'}.{deploy_note}"
    )


async def _system_prompt(agent: dict[str, Any], task: dict[str, Any]) -> str:
    parts = [agent.get("system_prompt") or f"You are {agent['name']}."]
    if agent['id'] == config.get_settings().email_agent_id:
        from .email_tools import CREATION_PROMPT
        parts.append("Current Emails workflow (supersedes earlier signup handoff instructions):\n" + CREATION_PROMPT)
    context: list[str] = [f"Your name: {agent['name']}", f"Your role: {agent.get('role') or 'agent'}"]

    project_id = agent.get("project_id") or task.get("project_id")
    lead_name = ""
    vercel_name = ""
    if project_id:
        project = await db.run_db(store.get_project, project_id)
        if project:
            context.append(f"Project: {project['name']} (id {project['id']}, status {project['status']})")
            if project["goal"]:
                context.append(f"Project goal: {project['goal']}")
            context.append(f"Workspace: {project['workspace_path']}")
            # v4.0 §32: a linked project tells its agents they can deploy previews.
            vercel_name = str(project.get("vercel_project_name") or "")
            if project.get("cloudflare_project_name"):
                context.append(f"Cloudflare Pages hosting: {project['cloudflare_project_name']}. Build static assets, then use cloudflare deploy for a preview; output folder: {project.get('cloudflare_deploy_root') or 'dist'}. Production requires approval. Vercel hosting is independent; follow the user's selected host.")
        teammates = await db.run_db(store.list_agents, project_id)
        others = [a["name"] for a in teammates if a["id"] != agent["id"]]
        if others:
            context.append("Other agents on this project: " + ", ".join(others))
        # v3.7 §28: who the project's lead is, so a worker knows who to report to.
        lead = next((a for a in teammates if a["kind"] == "lead"), None)
        if lead is not None and lead["id"] != agent["id"]:
            lead_name = lead["name"]
            context.append(f"Project Lead: {lead_name}")
    parts.append("Runtime context:\n" + "\n".join(f"- {line}" for line in context))

    # --- skills (v2.1): what this agent can load, and what it can hand out ----
    effective = await db.run_db(store.skills_for_agent, agent)
    if effective:
        parts.append(prompts.skills_section(effective))
    if agent.get("kind") == "administrator":
        assignable = await db.run_db(store.list_skills, True)
        if assignable:
            parts.append(prompts.assignable_skills_section(assignable))

    # --- v3 §1/§2: durable memory, and the invitation to propose a new skill --
    remembered = await memory.section(agent, project_id)
    if remembered:
        parts.append(remembered)
    if config.get_settings().skill_proposals_enabled and agent.get("kind") != "concierge":
        parts.append(prompts.skill_proposal_section())

    # --- v3.1 §20: the Administrator can operate GrokPot; the Concierge relays -
    operate = prompts.operate_section(agent)
    if operate:
        parts.append(operate)

    # --- v3.6 §27.4: define repeatable pipelines as workflows -----------------
    pipelines = prompts.workflows_section(agent)
    if pipelines:
        parts.append(pipelines)

    # --- v3.7 §28: the lead coordinates its project; workers report to it ------
    leads = prompts.leads_section(agent, lead_name)
    if leads:
        parts.append(leads)

    # --- v3.8 §30.5: the Administrator knows models can run on this machine ---
    local_models = prompts.local_models_section(agent)
    if local_models:
        parts.append(local_models)

    # --- v4.0 §32: deploy previews to Vercel (workers only when the project is linked) --
    deploy = prompts.vercel_section(agent, vercel_name)
    if deploy:
        parts.append(deploy)

    # --- v4.1 §33.4: import from other agent tools (Administrator and Concierge) ---
    imports = prompts.import_section(agent)
    if imports:
        parts.append(imports)

    parts.append(
        "Finish by replying with plain text (or calling `finish`). Your reply is shown to whoever "
        "asked for this task, so make it self-contained."
    )
    parts.append(prompts.TEAM_EXECUTION_POLICY)
    return "\n\n".join(parts)


async def _fail(agent_id: int, task_id: int, detail: str, task: dict[str, Any] | None = None) -> str:
    from sqlalchemy.exc import OperationalError
    for attempt in range(3):
        try:
            outcome = await db.run_db(store.fail_task, task_id, detail)
            break
        except OperationalError:
            if attempt == 2:
                with suppress(Exception):
                    await set_status(agent_id, "red", "Task failure could not be saved. Check diagnostics.")
                raise
            await asyncio.sleep(0.05 * (attempt + 1))
    if outcome is None:
        current = await db.run_db(store.get_task, task_id)
        return str((current or {}).get("result") or f"[failed] {detail}")
    failed = outcome["task"]
    if outcome["agent"]:
        bus.publish("agent", agent=outcome["agent"])
        agent = outcome["agent"]
        bus.publish("agent_status", agent_id=agent_id, status=agent["status"],
                    status_detail=agent["status_detail"], waiting_on_agent_id=None,
                    paused=bool(agent["paused"]), last_error=agent["last_error"])
    publish_task(failed)
    title = str((task or failed).get("title") or f"Task {task_id}")
    # Notifications are best effort after the durable transition.
    with suppress(Exception):
        await notify.notify(f"Task failed: {title}", detail[:300], "warning", {"type": "agent", "id": agent_id})
    return failed["result"]


async def _cancelled(agent: dict[str, Any], task: dict[str, Any]) -> str:
    """Mark a task the user cancelled: trace, status, light, notification (v3 §4)."""
    agent_id = int(agent["id"])
    task_id = int(task["id"])
    await trace(
        agent_id,
        "error",
        "cancelled by user",
        task_id=task_id,
        project_id=task.get("project_id"),
        meta={"cancelled": True},
    )
    await _settle(agent_id)
    cancelled = await db.run_db(store.update_task, task_id, "cancelled", CANCELLED_RESULT, True)
    if cancelled:
        publish_task(cancelled)
    await notify.notify(
        f"Task cancelled: {task.get('title') or task_id}",
        f"{agent.get('name') or 'An agent'} stopped working on it.",
        "warning",
        {"type": "agent", "id": agent_id},
    )
    return CANCELLED_RESULT


async def _settle(agent_id: int) -> None:
    """Back to 🔴 idle, unless another task is already queued for this agent."""
    if not orchestrator.gate(agent_id).is_set():
        # v3 §4: paused. Whatever is queued stays queued, so do not promise otherwise.
        await set_status(agent_id, "red", "Paused")
    elif orchestrator.pending(agent_id):
        await set_status(agent_id, "green", "Starting next queued task")
    else:
        await set_status(agent_id, "red", "Idle")


async def start_task(agent_id: int, title: str, instructions: str, project_id: int | None = None,
                     *, sender_agent_id: int | None = None, **options: Any) -> dict[str, Any]:
    """Create a task and queue it, preserving the human or agent caller."""
    options.setdefault("origin", "user")
    task = await db.run_db(store.create_task, agent_id, title, instructions, project_id,
                           sender_agent_id=sender_agent_id, **options)
    publish_task(task)
    orchestrator.submit(task["id"], agent_id)
    return task


async def run_task_now(
    agent_id: int, title: str, instructions: str, project_id: int | None = None, timeout: float | None = 300.0,
    *, origin: str = "user", images: list[dict[str, Any]] | None = None, **options: Any
) -> tuple[dict[str, Any], str]:
    """Create a task, run it, and wait for the result (used by chat and planning).

    ``images`` (neutral ``image_part`` dicts) ride along in memory with the task's first
    user turn — the task row only carries ``instructions``.
    """
    task = await db.run_db(store.create_task, agent_id, title, instructions, project_id, origin=origin, **options)
    if images:
        attach_images(task["id"], images)
    publish_task(task)
    try:
        result = await orchestrator.run_to_completion(task["id"], agent_id, timeout)
    finally:
        _TASK_IMAGES.pop(task["id"], None)
    return task, result


#: Camera frames waiting for a task's first model turn (task id → image parts). Kept
#: out of the task row and the journal so a picture the user showed the webcam is
#: never written to disk or the database.
_TASK_IMAGES: dict[int, list[dict[str, Any]]] = {}

IMAGE_DROPPED_NOTE = "[camera frame omitted from the saved transcript]"


def attach_images(task_id: int, images: list[dict[str, Any]]) -> None:
    parts = [part for part in images if isinstance(part, dict) and part.get("type") == "image"]
    if parts:
        _TASK_IMAGES[int(task_id)] = parts


def take_images(task_id: int) -> list[dict[str, Any]]:
    return _TASK_IMAGES.pop(int(task_id), [])


def first_turn(task: dict[str, Any], images: list[dict[str, Any]]) -> dict[str, Any]:
    """The opening user message: plain text, or text + image parts when frames arrived."""
    from ..providers.base import text_part

    text = task.get("instructions") or task.get("title") or ""
    if not images:
        return {"role": "user", "content": text}
    return {"role": "user", "content": [text_part(text), *images]}


def without_images(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A copy of ``messages`` safe to journal: image parts become a short note."""
    out: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list) or not any(
            isinstance(part, dict) and part.get("type") == "image" for part in content
        ):
            out.append(message)
            continue
        kept = [
            part if part.get("type") != "image" else {"type": "text", "text": IMAGE_DROPPED_NOTE}
            for part in content if isinstance(part, dict)
        ]
        out.append({**message, "content": kept})
    return out
