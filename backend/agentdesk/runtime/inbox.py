"""Inter-agent messaging and task orchestration.

One asyncio worker (and queue) per agent, so an agent runs exactly one task at a
time. When an agent asks another agent for something it goes 🟡 with
``waiting_on_agent_id`` set until the other agent's task finishes.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from .. import db, store
from ..events import bus

log = logging.getLogger("agentdesk.inbox")

WAIT_TIMEOUT = 300.0  # seconds an agent will wait on another agent

#: How many finished tasks' scratch dictionaries to keep (callers read them right
#: after ``run_to_completion``; without a cap this grows for the life of the process).
MAX_SCRATCH = 500

#: What a cancelled task resolves its waiters with (v3 §4).
CANCELLED = "[cancelled]"


async def set_status(
    agent_id: int,
    status: str,
    status_detail: str = "",
    waiting_on_agent_id: int | None = None,
) -> dict[str, Any] | None:
    """Persist an agent status transition and broadcast it."""
    agent = await db.run_db(store.set_agent_status, agent_id, status, status_detail, waiting_on_agent_id)
    if agent is not None:
        bus.publish(
            "agent_status",
            agent_id=agent["id"],
            status=agent["status"],
            status_detail=agent["status_detail"],
            waiting_on_agent_id=agent["waiting_on_agent_id"],
            last_error=agent.get("last_error"),
            paused=bool(agent.get("paused")),  # v3 §4: the tree draws a ⏸ from this
        )
    return agent


def publish_task(task: dict[str, Any]) -> None:
    bus.publish("task", task=task, _durable_seq=task.get("event_seq"))


async def publish_state() -> None:
    """Broadcast a fresh snapshot after a structural change (project/agent/cron)."""
    state = await db.run_db(store.build_state)
    bus.publish("state_snapshot", state=state)


class Orchestrator:
    """Per-agent task queues plus a future per task so callers can await results."""

    def __init__(self) -> None:
        self._submitted: dict[int, int] = {}
        self._scheduled: dict[int, tuple[int, int | None]] = {}
        self._suspended: set[int] = set()
        self._ended: dict[int, asyncio.Event] = {}
        self._dispatch_task: asyncio.Task | None = None
        self._wake: asyncio.Event | None = None
        self.shutting_down = False
        self._queues: dict[int, asyncio.Queue[int]] = {}
        self._workers: dict[int, asyncio.Task[None]] = {}
        self._futures: dict[int, asyncio.Future[str]] = {}
        self.scratch: dict[int, dict[str, Any]] = {}
        # --- v3 §4: control ------------------------------------------------
        #: The asyncio task actually running one task id, so it can be cancelled.
        self._running: dict[int, asyncio.Task[str]] = {}
        #: Task ids the user asked to stop, so the worker can tell a deliberate
        #: cancellation from being shut down itself.
        self._cancelling: set[int] = set()
        #: Agent ids whose *worker* is being cancelled (shutdown, or a deleted agent), so
        #: it never mistakes that for "the user cancelled one of my tasks".
        self._stopping: set[int] = set()
        #: Per-agent gate: cleared while the agent is paused, so queued work waits.
        self._gates: dict[int, asyncio.Event] = {}
        #: Callbacks awaited after every task finishes (v3 §11 asks for this hook).
        self._task_end: list[Callable[[int], Any]] = []

    # -- plumbing ---------------------------------------------------------- #

    def _queue(self, agent_id: int) -> asyncio.Queue[int]:
        queue = self._queues.get(agent_id)
        if queue is None:
            queue = asyncio.Queue()
            self._queues[agent_id] = queue
        return queue

    def _ensure_worker(self, agent_id: int) -> None:
        worker = self._workers.get(agent_id)
        if worker is None or worker.done():
            self._workers[agent_id] = asyncio.create_task(
                self._worker(agent_id), name=f"agent-worker-{agent_id}"
            )

    def future_for(self, task_id: int) -> asyncio.Future[str]:
        future = self._futures.get(task_id)
        if future is None or future.cancelled():
            future = asyncio.get_running_loop().create_future()
            self._futures[task_id] = future
        return future

    def pending(self, agent_id: int) -> int:
        queue = self._queues.get(agent_id)
        return (queue.qsize() if queue else 0) + sum(a == agent_id for a in self._submitted.values())

    # -- public API -------------------------------------------------------- #

    def wake(self) -> None:
        if not self._submitted:
            return
        restart = self._dispatch_task is None or self._dispatch_task.done()
        if self._wake is None or restart:
            self._wake = asyncio.Event()
        self._wake.set()
        if restart:
            self._dispatch_task = asyncio.create_task(self._dispatch_ready(), name="task-dispatcher")

    def submit(self, task_id: int, agent_id: int) -> asyncio.Future[str]:
        self.shutting_down = False
        future = self.future_for(task_id)
        if task_id not in self._scheduled:
            self._submitted[task_id] = agent_id
        self._ended.setdefault(task_id, asyncio.Event()).clear()
        self.wake()
        return future

    async def _dispatch_ready(self) -> None:
        from . import graph
        while not self.shutting_down:
            assert self._wake is not None
            await self._wake.wait()
            self._wake.clear()
            if not self._submitted:
                continue
            submitted = set(self._submitted)
            rows = await db.run_db(graph.readiness, list(submitted))
            for row in rows:
                ident = row["id"]
                if ident not in self._submitted:
                    continue
                if row.get("event_seq"):
                    publish_task(row)
                if row["status"] in graph.TERMINAL:
                    self._submitted.pop(ident, None)
                    self.resolve_task(ident, row.get("result") or "")
                    self._ended.setdefault(ident, asyncio.Event()).set()
                    self._wake.set()
                    continue
                aid, pid = row["agent_id"], row["project_id"]
                occupied = {a for a, _ in self._scheduled.values()}
                active = sum(1 for i, (_, project) in self._scheduled.items() if project == pid and i not in self._suspended)
                if not row.get("runnable") or aid in occupied or active >= row["max_parallel_agents"]:
                    continue
                self._scheduled[ident] = (aid, pid)
                self._submitted.pop(ident, None)
                self._queue(aid).put_nowait(ident)
                self._ensure_worker(aid)
            # Removed rows must not leave awaiters stranded.
            present = {r["id"] for r in rows}
            for ident in (submitted - present) & self._submitted.keys():
                self._submitted.pop(ident, None)
                self.resolve_task(ident, "[cancelled] task removed")

    def suspend_slot(self, task_id: int | None) -> None:
        if task_id is not None:
            self._suspended.add(task_id)
            self.wake()

    async def resume_slot(self, task_id: int | None) -> None:
        if task_id is None or task_id not in self._scheduled:
            return
        _, pid = self._scheduled[task_id]
        while True:
            project = await db.run_db(store.get_project, pid, write=False) if pid else None
            cap = max(1, int((project or {}).get("max_parallel_agents") or 64))
            active = sum(1 for i, (_, p) in self._scheduled.items() if p == pid and i not in self._suspended)
            if active < cap:
                self._suspended.discard(task_id)
                return
            # Task completion wakes the same dispatcher signal; this wait uses its own
            # end events, so it cannot steal the dispatcher's notification.
            running = [self._ended.setdefault(i, asyncio.Event()).wait() for i, (_, p) in self._scheduled.items() if p == pid and i not in self._suspended]
            if not running:
                continue
            waits = [asyncio.create_task(w) for w in running]
            try:
                await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for wait in waits:
                    wait.cancel()
                await asyncio.gather(*waits, return_exceptions=True)

    async def wait_stopped(self, task_id: int, timeout: float) -> bool:
        if task_id not in self._scheduled:
            return True
        try:
            await asyncio.wait_for(self._ended.setdefault(task_id, asyncio.Event()).wait(), timeout)
            return True
        except TimeoutError:
            return False

    async def run_to_completion(
        self, task_id: int, agent_id: int, timeout: float | None = WAIT_TIMEOUT
    ) -> str:
        future = self.submit(task_id, agent_id)
        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout)
        except (asyncio.TimeoutError, TimeoutError):
            return f"[timeout] task {task_id} did not finish within {timeout}s."

    def task_scratch(self, task_id: int) -> dict[str, Any]:
        scratch = self.scratch.setdefault(task_id, {})
        while len(self.scratch) > MAX_SCRATCH:  # oldest first — callers read it right after the run
            self.scratch.pop(next(iter(self.scratch)), None)
        return scratch

    def resolve_task(self, task_id: int, result: str) -> None:
        """Resolve a task's future and drop it (awaiters hold their own reference)."""
        future = self._futures.pop(task_id, None)
        if future is not None and not future.done():
            future.set_result(result)

    # -- control (v3 §4) --------------------------------------------------- #

    def on_task_end(self, callback: Callable[[int], Any]) -> Callable[[int], Any]:
        """Register a callback run (and awaited, if it returns an awaitable) after
        every task, whether it finished, failed or was cancelled.

        Feature modules use it to release per-task resources — a browser context, a
        temporary file — without the runner having to know about them. Exceptions are
        logged and swallowed: a broken cleanup must not take the worker with it.
        """
        if callback not in self._task_end:
            self._task_end.append(callback)
        return callback

    async def _fire_task_end(self, task_id: int) -> None:
        for callback in list(self._task_end):
            try:
                outcome = callback(task_id)
                if inspect.isawaitable(outcome):
                    await outcome
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - cleanup is best-effort
                log.warning("task-end callback %r failed for task %s: %s", callback, task_id, exc)

    def gate(self, agent_id: int) -> asyncio.Event:
        """The pause gate for an agent — set (open) unless the agent is paused."""
        event = self._gates.get(agent_id)
        if event is None:
            event = asyncio.Event()
            event.set()
            self._gates[agent_id] = event
        return event

    async def _sync_gate(self, agent_id: int) -> None:
        """Close the gate when the database says the agent is paused.

        The gates live in memory, so a restart (or a pause written straight to the
        database) has to be picked up the first time a task wants to run.
        """
        if not self.gate(agent_id).is_set():
            return
        agent = await db.run_db(store.get_agent, agent_id)
        if agent is not None and agent.get("paused"):
            self.gate(agent_id).clear()

    def set_paused(self, agent_id: int, paused: bool) -> None:
        """Open or close an agent's gate. Queued tasks simply wait while it is closed."""
        event = self.gate(agent_id)
        self.wake()
        if paused:
            event.clear()
        else:
            event.set()
            if self.pending(agent_id):
                self._ensure_worker(agent_id)

    def is_running(self, task_id: int) -> bool:
        task = self._running.get(task_id)
        return task is not None and not task.done()

    def running_tasks(self) -> list[int]:
        return [task_id for task_id, task in self._running.items() if not task.done()]

    def cancel(self, task_id: int) -> str | None:
        """Stop a task. Returns ``"running"``, ``"queued"`` or ``None`` (nothing to stop).

        A running task's asyncio task is cancelled — the runner catches that, marks the
        task ``cancelled`` and settles the agent. A queued one is lifted out of its
        queue so it never starts; the caller marks it in the database.
        """
        if self._submitted.pop(task_id, None) is not None:
            self.resolve_task(task_id, CANCELLED)
            self.wake()
            return "queued"
        running = self._running.get(task_id)
        if running is not None and not running.done():
            self._cancelling.add(task_id)
            running.cancel()
            return "running"
        if self._drop_queued(task_id):
            self.resolve_task(task_id, CANCELLED)
            return "queued"
        return None

    def _drop_queued(self, task_id: int) -> bool:
        """Remove a task id from whichever agent queue holds it, keeping the order.

        ``task_done`` is called once per item taken out: for the dropped one because it
        will never be processed, and for each re-queued one to balance the extra
        ``put_nowait`` (the worker still calls ``task_done`` when it finishes it).
        """
        for agent_id, queue in self._queues.items():
            held: list[int] = []
            found = False
            while not queue.empty():
                try:
                    candidate = queue.get_nowait()
                except asyncio.QueueEmpty:  # pragma: no cover - single consumer
                    break
                if candidate == task_id:
                    found = True
                    with suppress(ValueError):
                        queue.task_done()
                else:
                    held.append(candidate)
            for candidate in held:
                queue.put_nowait(candidate)
                with suppress(ValueError):
                    queue.task_done()
            if found:
                self._scheduled.pop(task_id, None)
                self._suspended.discard(task_id)
                self._ended.setdefault(task_id, asyncio.Event()).set()
                self.wake()
                log.info("dropped queued task %s from agent %s", task_id, agent_id)
                return True
        return False

    async def forget_agent(self, agent_id: int) -> list[int]:
        """Stop an agent's worker and drop its queue — used when it is deleted.

        Anything still queued is resolved as cancelled so callers waiting on those
        tasks (``delegate_task``, chat) return immediately instead of timing out.
        """
        worker = self._workers.pop(agent_id, None)
        queue = self._queues.pop(agent_id, None)
        dropped = [ident for ident, aid in self._submitted.items() if aid == agent_id]
        for ident in dropped:
            self._submitted.pop(ident, None)
        if queue is not None:
            while not queue.empty():
                try:
                    dropped.append(queue.get_nowait())
                except asyncio.QueueEmpty:  # pragma: no cover - single consumer
                    break
                with suppress(ValueError):  # the worker may have accounted for it already
                    queue.task_done()
        self._gates.pop(agent_id, None)
        if worker is not None and not worker.done():
            self._stopping.add(agent_id)
            worker.cancel()
            with suppress(BaseException):  # cancelling a deleted agent's worker
                await worker
            self._stopping.discard(agent_id)
        for task_id in dropped:
            self._scheduled.pop(task_id, None)
            self._suspended.discard(task_id)
            self._ended.setdefault(task_id, asyncio.Event()).set()
            self.resolve_task(task_id, "[cancelled] the agent was deleted.")
        if not self._submitted and not self._scheduled and self._dispatch_task is not None:
            self._dispatch_task.cancel()
            await asyncio.gather(self._dispatch_task, return_exceptions=True)
            self._dispatch_task = None
            self._wake = None
        elif dropped:
            self.wake()
        return dropped

    async def shutdown(self) -> None:
        self.shutting_down = True
        if self._dispatch_task is not None:
            if self._dispatch_task.done():
                with suppress(BaseException):
                    self._dispatch_task.result()
            else:
                self._dispatch_task.cancel()
                await asyncio.gather(self._dispatch_task, return_exceptions=True)
        self._dispatch_task = None
        self._stopping.update(self._workers)
        workers = list(self._workers.values())
        for worker in workers:
            worker.cancel()
        for worker in workers:
            with suppress(BaseException):  # draining on shutdown
                await worker
        self._workers.clear()
        self._queues.clear()
        self._futures.clear()
        self.scratch.clear()
        self._running.clear()
        self._cancelling.clear()
        self._stopping.clear()
        self._gates.clear()
        self._submitted.clear()
        self._scheduled.clear()
        self._suspended.clear()
        self._ended.clear()
        self._wake = None

    # -- worker ------------------------------------------------------------ #

    async def _worker(self, agent_id: int) -> None:
        queue = self._queue(agent_id)
        while True:
            task_id = await queue.get()
            try:
                await self._run_task(task_id, agent_id)
            except asyncio.CancelledError:
                self.resolve_task(task_id, CANCELLED)
                raise
            finally:
                self._running.pop(task_id, None)
                self._scheduled.pop(task_id, None)
                self._suspended.discard(task_id)
                self._ended.setdefault(task_id, asyncio.Event()).set()
                if not self.shutting_down:
                    self.wake()
                with suppress(ValueError):  # the drop path may have accounted for it
                    queue.task_done()

    def _worker_cancelled(self, agent_id: int) -> bool:
        """Whether the cancellation being handled right now was aimed at *this worker*.

        Without this, a worker cancelled in the window between ``cancel(task_id)`` and the
        task actually stopping would treat the shutdown's own ``CancelledError`` as "the
        user cancelled one of my tasks", swallow it, and go back to waiting on its queue —
        leaving ``shutdown()`` (and a test's loop teardown) waiting for a worker that will
        never end. Two independent signals, because either can be missing:

        * ``_stopping`` — set by :meth:`shutdown` and :meth:`forget_agent`, which is every
          place GrokPot itself stops a worker;
        * ``Task.cancelling()`` (3.11+) — the cancellations requested against the task
          running this coroutine, which also catches a bare ``loop.close()``.
        """
        if agent_id in self._stopping:
            return True
        counter = getattr(asyncio.current_task(), "cancelling", None)
        try:
            return bool(counter()) if callable(counter) else False
        except Exception:  # noqa: BLE001 - a probe must never decide the outcome by raising
            return False

    async def _run_task(self, task_id: int, agent_id: int) -> None:
        """Run one task in its own asyncio task, so ``cancel`` can stop just that one.

        The pause gate is awaited *inside* it: a paused agent's task therefore sits here
        with its row still ``queued``, and cancelling it while it waits works the same
        way as cancelling one that is already running.
        """
        from .agent_runner import execute_task, _fail
        from ..providers import failover

        async def _run() -> str:
            while True:
                await self._sync_gate(agent_id)
                await self.gate(agent_id).wait()
                task = await db.run_db(store.get_task, task_id)
                agent = await db.run_db(store.get_agent, agent_id)
                if task is None or agent is None:
                    return "[error] Task or agent no longer exists."
                if task["status"] not in {"queued", "running", "blocked"}:
                    return task.get("result") or ""
                if agent.get("paused"):
                    self.set_paused(agent_id, True)
                    continue
                delay, detail = failover.blocked_for(agent.get("model"), agent)
                if delay <= 0:
                    break
                if agent["status"] != "yellow" or agent["status_detail"] != detail:
                    await set_status(agent_id, "yellow", detail)
                # Cancellation is immediate; config changes and reset circuits are picked up within a second.
                await asyncio.sleep(min(1.0, delay))
            return await execute_task(task_id, agent_id)

        runner: asyncio.Task[str] = asyncio.create_task(_run(), name=f"agent-task-{task_id}")
        self._running[task_id] = runner
        try:
            self.resolve_task(task_id, await runner)
        except asyncio.CancelledError:
            self.resolve_task(task_id, CANCELLED)
            if task_id not in self._cancelling or self._worker_cancelled(agent_id):
                raise  # the whole worker is going away, not just this task
            self._cancelling.discard(task_id)
        except Exception as exc:
            detail = f"Task could not start ({type(exc).__name__}). Retry the task; if it repeats, check diagnostics."
            try:
                result = await _fail(agent_id, task_id, detail)
            except Exception as failure:
                log.error("could not persist task %s failure (%s)", task_id, type(failure).__name__)
                result = "[error] Could not save task failure. Check diagnostics."
            self.resolve_task(task_id, result)
        finally:
            await self._fire_task_end(task_id)


orchestrator = Orchestrator()


# --------------------------------------------------------------------------- #
# Deleting agents / projects
# --------------------------------------------------------------------------- #


async def _after_delete(removed: dict[str, Any]) -> dict[str, Any]:
    """Unregister the deleted cron jobs and stop the deleted agents' workers."""
    from .scheduler import service, unregister_workflow

    for cron_id in removed.get("cron_ids") or []:
        service.unregister(int(cron_id))
    # v3.6 §27.2: a deleted project's workflow timers go with it.
    for workflow_id in removed.get("workflow_ids") or []:
        unregister_workflow(int(workflow_id))
    for agent_id in removed.get("agent_ids") or []:
        await orchestrator.forget_agent(int(agent_id))
    for task_id in removed.get("task_ids") or []:
        orchestrator.resolve_task(int(task_id), "[cancelled] the task was deleted.")
        orchestrator.scratch.pop(int(task_id), None)
    return removed


async def remove_agent(agent_id: int) -> dict[str, Any] | None:
    """Delete an agent and everything it owned, in the database and in memory."""
    removed = await db.run_db(store.delete_agent, agent_id)
    if removed is None:
        return None
    return await _after_delete(removed)


async def remove_project(project_id: int) -> dict[str, Any] | None:
    """Delete a project, its agents and everything they owned."""
    removed = await db.run_db(store.delete_project, project_id)
    if removed is None:
        return None
    # v3.7 §29: the checkpoint rows went with the project; its history repository goes
    # too, so a recreated project never inherits someone else's past.
    from . import checkpoints

    await asyncio.to_thread(checkpoints.forget, int(project_id))
    return await _after_delete(removed)


async def request_from_agent(
    *,
    sender_agent_id: int,
    sender_task_id: int | None,
    target: dict[str, Any],
    title: str,
    instructions: str,
    timeout: float = WAIT_TIMEOUT,
    channel_note: str = "",
) -> str:
    """Create a task on ``target``, go 🟡 on the sender, await the reply."""
    if target["id"] == sender_agent_id:
        return "[error] an agent cannot delegate to itself."

    task = await db.run_db(
        store.create_task,
        target["id"],
        title,
        instructions,
        target["project_id"],
        parent_task_id=sender_task_id,
        sender_agent_id=sender_agent_id,
    )
    publish_task(task)
    # The request itself is a chat line — "Lead → Researcher: …" — so it is
    # stored *and* broadcast, and shows up live in the project's Chats.
    sent = await db.run_db(
        store.add_message,
        content=instructions,
        role="user",
        channel="internal",
        project_id=target["project_id"],
        from_agent_id=sender_agent_id,
        to_agent_id=target["id"],
    )
    bus.publish("message", message=sent)

    future = orchestrator.submit(task["id"], target["id"])
    detail = f"Waiting on {target['name']}" + (f" ({channel_note})" if channel_note else "")
    await set_status(sender_agent_id, "yellow", detail, target["id"])
    if sender_task_id is not None:
        blocked = await db.run_db(store.update_task, sender_task_id, "blocked")
        if blocked:
            publish_task(blocked)
    orchestrator.suspend_slot(sender_task_id)
    try:
        result = await asyncio.wait_for(asyncio.shield(future), timeout)
    except (asyncio.TimeoutError, TimeoutError):
        result = f"[timeout] {target['name']} did not reply within {int(timeout)}s."
    finally:
        await orchestrator.resume_slot(sender_task_id)
        await set_status(sender_agent_id, "green", f"Working (reply from {target['name']})")
        if sender_task_id is not None:
            resumed = await db.run_db(store.update_task, sender_task_id, "running")
            if resumed:
                publish_task(resumed)

    reply = await db.run_db(
        store.add_message,
        content=result,
        role="assistant",
        channel="internal",
        project_id=target["project_id"],
        from_agent_id=target["id"],
        to_agent_id=sender_agent_id,
    )
    bus.publish("message", message=reply)
    return result
