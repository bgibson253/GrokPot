"""Task-scoped, coalesced text events from providers that actually stream."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Iterator
from uuid import uuid4

from ..events import bus

_callback: ContextVar[Callable[[str], None] | None] = ContextVar("text_stream", default=None)


def callback() -> Callable[[str], None] | None:
    return _callback.get()


@contextmanager
def capture(*, agent_id: int, task_id: int, project_id: int | None) -> Iterator[None]:
    """One provider attempt; bounded batches avoid one SQLite write per token.

    An adapter that buffers its reply never calls the callback, so emits no stream.
    The first chunk resets the preview; retry attempts always have distinct ids.
    """
    loop = asyncio.get_running_loop()
    stream_id = uuid4().hex
    pieces: list[str] = []
    size = 0
    started = False
    closed = False
    timer: asyncio.TimerHandle | None = None

    def flush(*, status: str = "streaming") -> None:
        nonlocal size, started, timer
        if timer is not None:
            timer.cancel()
            timer = None
        if not pieces and (not started or status == "streaming"):
            return
        text = "".join(pieces)
        pieces.clear()
        size = 0
        bus.publish("trace_delta", agent_id=agent_id, task_id=task_id,
                    project_id=project_id, kind="assistant", text=text, call_id=None,
                    stream_id=stream_id, reset=not started, status=status)
        started = True

    def receive(text: str) -> None:
        nonlocal size, timer
        if closed or not isinstance(text, str) or not text:
            return
        pieces.append(text)
        size += len(text)
        if size >= 4096:
            flush()
        elif timer is None:
            timer = loop.call_later(0.05, flush)

    token = _callback.set(receive)
    status = "complete"
    try:
        yield
    except BaseException:
        status = "incomplete"
        raise
    finally:
        closed = True
        _callback.reset(token)
        flush(status=status)
