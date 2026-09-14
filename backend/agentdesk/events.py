"""In-process event bus fanned out to websocket clients."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

log = logging.getLogger("agentdesk.events")

MAX_QUEUE = 1000


class EventBus:
    """Fan-out bus. ``publish`` is safe to call from any thread."""

    def __init__(self, *, durable: bool = False) -> None:
        self._durable = durable
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        self._loop = loop or asyncio.get_event_loop()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=MAX_QUEUE)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def publish(self, event_type: str, **fields: Any) -> None:
        """Fan an event out. Never raises: a broken event must not kill an agent loop."""
        durable_seq = fields.pop("_durable_seq", None)
        event = {"type": event_type, **fields}
        if self._durable:
            from . import db
            from .runtime import journal
            if durable_seq is not None:
                event["seq"] = durable_seq
            elif db._SessionFactory is not None and db.schema_status()["ok"]:
                try:
                    event = db.with_session(journal.event, event)
                except Exception:
                    log.exception("Could not persist event; forcing clients to resync")
                    event = {"type": "resync_required", "reason": "event_storage_unavailable"}

        try:
            # Ensure the payload is JSON serialisable at publish time, not at send time.
            json.dumps(event, default=str)
        except (TypeError, ValueError) as exc:
            log.warning("dropping unserialisable %s event: %s", event_type, exc)
            return
        try:
            loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None and (self._loop is None or loop is self._loop):
            self._dispatch(event)
            return
        target = self._loop
        if target is not None and not target.is_closed():
            try:
                target.call_soon_threadsafe(self._dispatch, event)
            except RuntimeError as exc:  # pragma: no cover - loop closed mid-publish
                log.debug("could not publish %s: %s", event_type, exc)

    def _dispatch(self, event: dict[str, Any]) -> None:
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:  # a client that is not reading fast enough
                self._drop_oldest(queue)
                try:
                    queue.put_nowait(event)
                except asyncio.QueueFull:  # pragma: no cover - nothing left to drop
                    log.warning("dropping %s for a stalled websocket client", event.get("type"))

    @staticmethod
    def _drop_oldest(queue: asyncio.Queue[dict[str, Any]], share: int = 10) -> None:
        """Make room by discarding the oldest events.

        Dropping the *subscriber* instead would leave that websocket connected and
        permanently silent, which looks like a frozen UI.
        """
        for _ in range(max(1, MAX_QUEUE // share)):
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:  # pragma: no cover - single producer
                return


bus = EventBus(durable=True)
