"""Durable neutral run checkpoints and event recovery; no provider/tool I/O on replay."""
from __future__ import annotations
import json
from typing import Any
from sqlalchemy import select, func
from ..models import TaskStep, DurableEvent, Task, iso_utc
from .. import db


def append(session, task_id: int, kind: str, payload: dict) -> dict:
    if session.get(Task, task_id) is None:
        raise ValueError("No such task")
    seq = int(session.scalar(select(func.max(TaskStep.seq)).where(TaskStep.task_id == task_id)) or 0) + 1
    row = TaskStep(task_id=task_id, seq=seq, kind=kind, payload_json=json.dumps(payload, default=str))
    session.add(row)
    session.flush()
    return {"task_id": task_id, "seq": seq, "kind": kind, "payload": payload, "created_at": iso_utc(row.created_at)}


def steps(session, task_id: int, since: int = 0, limit: int = 10000) -> list[dict]:
    rows = session.scalars(select(TaskStep).where(TaskStep.task_id == task_id, TaskStep.seq > since).order_by(TaskStep.seq).limit(limit))
    return [{"task_id": r.task_id, "seq": r.seq, "kind": r.kind, "payload": json.loads(r.payload_json), "created_at": iso_utc(r.created_at)} for r in rows]


def last_checkpoint(session, task_id: int) -> dict | None:
    row = session.scalar(select(TaskStep).where(TaskStep.task_id == task_id, TaskStep.kind == "checkpoint").order_by(TaskStep.seq.desc()).limit(1))
    if row is None:
        return None
    return {**json.loads(row.payload_json), "seq": row.seq}


async def record(task_id: int, kind: str, **payload: Any) -> dict:
    return await db.run_db(append, task_id, kind, payload)


def event(session, payload: dict) -> dict:
    row = DurableEvent(payload_json=json.dumps(payload, default=str))
    session.add(row)
    session.flush()
    return {**payload, "seq": row.seq}


def events_since(session, since: int = 0, limit: int = 1000) -> dict:
    limit = max(1, min(limit, 10000))
    latest = int(session.scalar(select(func.max(DurableEvent.seq))) or 0)
    first = int(session.scalar(select(func.min(DurableEvent.seq))) or 0)
    rows = list(session.scalars(select(DurableEvent).where(DurableEvent.seq > since).order_by(DurableEvent.seq).limit(limit + 1)))
    return {"events": [{**json.loads(r.payload_json), "seq": r.seq} for r in rows[:limit]], "latest_seq": latest,
            "has_more": len(rows) > limit, "reset_required": since > latest or bool(since and first and since < first - 1)}


def task_changed(session, task) -> dict:
    from ..schemas import task_dict
    payload = task_dict(task)
    append(session, task.id, "state", payload)
    persisted = event(session, {"type": "task", "task": payload})
    return {**payload, "event_seq": persisted["seq"]}


def replay(session, task_id: int) -> dict:
    # Return deterministic recorded steps; no credentials, network or tool execution.
    rows = steps(session, task_id, limit=1000000)
    replies = [r["payload"] for r in rows if r["kind"] == "provider_reply"]
    finals = [r["payload"]["text"] for r in rows if r["kind"] == "final"]
    return {"task_id": task_id, "offline": True, "steps": len(rows), "replies": replies, "final_text": finals[-1] if finals else None}


async def replay_offline(task_id: int) -> dict:
    """Feed journal replies through the offline provider and recorded tool outputs.

    This reproduces the recorded decisions. Prompt changes are inputs to inspection,
    not new model responses. No task, tool, usage or provider state is mutated.
    """
    from ..providers.replay_provider import ReplayProvider, RecordedProviderError, serialize_reply
    from .tools import FINISH_TOOL

    rows = await db.run_db(steps, task_id, 0, 1000000, write=False)
    provider = ReplayProvider(rows)
    messages = []
    replies, errors, replayed = [], [], []
    final_text = None
    dynamic_finish = None
    prefix = ""
    truncations = 0
    recorded = None
    missing = []
    # Checkpoints contain completed neutral tool outputs, including recovered calls.
    outputs = {}
    for row in rows:
        payload = row["payload"]
        if row["kind"] == "checkpoint":
            for message in payload.get("messages", []):
                if message.get("role") == "tool":
                    outputs[message.get("tool_call_id")] = message.get("content", "")
        elif row["kind"] == "tool_result":
            outputs[payload["call_id"]] = payload.get("text", "")
        elif row["kind"] == "final":
            recorded = payload.get("text")
    for row in rows:
        payload = row["payload"]
        kind = row["kind"]
        if kind == "checkpoint":
            messages = payload.get("messages", messages)
        if kind in {"provider_reply", "provider_error"}:
            try:
                reply = await provider.chat("recorded", "", messages, [])
            except RecordedProviderError as exc:
                errors.append({"seq": row["seq"], "kind": exc.kind, "status": exc.status})
                continue
            replies.append(serialize_reply(reply, account=payload.get("account")))
            replayed.append({"seq": row["seq"], "kind": "assistant", "text": reply.text})
            if reply.stop_reason in {"max_tokens", "length"}:
                prefix += reply.text
                truncations += 1
                if truncations >= 2:
                    final_text = prefix + "\n[truncated] Provider output limit reached after continuation."
                continue
            if not reply.tool_calls:
                final_text = (dynamic_finish if dynamic_finish is not None else prefix + reply.text).strip() or "(no output)"
            for call in reply.tool_calls:
                if call.id not in outputs:
                    missing.append(call.id)
                    continue
                output = outputs[call.id]
                replayed.append({"seq": row["seq"], "kind": "tool_result", "call_id": call.id, "text": output})
                if call.name == FINISH_TOOL and not output.startswith(("[error]", "[denied", "[approval", "[interrupted]")):
                    final_text = output
        elif kind == "tool_result" and payload.get("name") == FINISH_TOOL:
            output = payload.get("text", "")
            if not output.startswith(("[error]", "[denied", "[approval", "[interrupted]")):
                dynamic_finish = final_text = output
    return {"task_id": task_id, "offline": True, "mode": "recorded_provider_replay",
            "steps": len(rows), "replies": replies, "events": replayed, "errors": errors,
            "final_text": final_text, "recorded_final_text": recorded,
            "matches_recorded_final": recorded is not None and final_text == recorded,
            "missing_tool_results": missing, "complete": recorded is not None and not missing}
