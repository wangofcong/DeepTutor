"""End-to-end delta coalescing for the engine event stream.

Hot model streams emit one ``StreamEvent`` per provider delta. Downstream,
every one of those becomes a coordinator publish (a Lua round trip under the
Redis backend), a journal append, and a subscriber frame. This module sits at
the single consumption point of ``turn_engine.execute`` (``TurnExecutor``) and
merges *lossy transport frames* -- ``content`` / ``thinking`` deltas with no
metadata -- inside a short window, while *semantic events* (tool calls, stage
changes, ``ask_user`` pauses, terminal states, anything carrying metadata)
pass through individually and first flush whatever is pending, so causal
ordering and replay semantics are untouched.

Only *adjacent* deltas of the same ``(type, source, stage)`` group merge into
one frame (a "run"). Interleaved thinking/content therefore keep the exact
raw frame order instead of being regrouped by type; the hot paths -- one long
answer run, or a thinking run followed by a content run -- still collapse to
one frame per run.

Correctness contract:

- The merged stream preserves raw frame order, and per ``(type, source,
  stage)`` group the concatenation of ``content`` is unchanged.
- A semantic event is never emitted before deltas that the engine emitted
  before it.
- Terminal sequences (``done`` / ``error`` / ``wait_for_input``) are semantic,
  so a turn can never end with unpublished deltas still buffered.

Pending deltas are deliberately dropped when the engine fails or the
generator is closed early: deltas are re-derivable from replay and the
terminal semantic events are what durability is built around.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Any

from deeptutor.core.stream import StreamEvent, StreamEventType

#: Deltas of these types are mergeable transport frames.
COALESCIBLE_TYPES: frozenset[StreamEventType] = frozenset(
    {StreamEventType.CONTENT, StreamEventType.THINKING}
)

#: Debounce window: pending deltas flush this many seconds after the first
#: one of the current burst arrived. 30ms keeps the typing feel while cutting
#: publish volume by roughly the inter-arrival/window ratio.
EVENT_COALESCE_WINDOW_SECONDS = 0.03

#: Force a flush once one run accumulated this much text, so a fast provider
#: cannot build an unbounded frame inside one window.
EVENT_COALESCE_MAX_CHARS = 8_192


def _group_key(event: StreamEvent) -> tuple[StreamEventType, str, str]:
    return (event.type, event.source, event.stage)


def _is_coalescible(event: StreamEvent) -> bool:
    """Only pure text deltas merge. Metadata (``call_id``, ``call_kind``, …)
    marks events other consumers segment on -- those stay individual."""
    return (
        event.type in COALESCIBLE_TYPES
        and not event.metadata
        and bool(event.content)
    )


class _Run:
    """A maximal burst of adjacent, same-group deltas."""

    __slots__ = ("key", "events", "chars")

    def __init__(self, event: StreamEvent) -> None:
        self.key = _group_key(event)
        self.events = [event]
        self.chars = len(event.content)

    def append(self, event: StreamEvent) -> None:
        self.events.append(event)
        self.chars += len(event.content)


class _DeltaWindow:
    """Pending delta runs for one turn, with a deadline timer."""

    def __init__(self, window_seconds: float, max_chars: int) -> None:
        self._window_seconds = window_seconds
        self._max_chars = max_chars
        self._runs: list[_Run] = []
        self._deadline: float | None = None
        self._wake = asyncio.Event()
        self._timer: asyncio.Task[None] | None = None

    @property
    def deadline(self) -> float | None:
        return self._deadline

    @property
    def expired(self) -> bool:
        return self._deadline is not None and time.monotonic() >= self._deadline

    def add(self, event: StreamEvent) -> bool:
        """Buffer one delta; ``True`` when the char cap forces a flush now."""
        if self._runs and self._runs[-1].key == _group_key(event):
            run = self._runs[-1]
            run.append(event)
        else:
            run = _Run(event)
            self._runs.append(run)
        if self._deadline is None:
            self._deadline = time.monotonic() + self._window_seconds
            self._timer = asyncio.get_running_loop().create_task(self._expire())
        return run.chars >= self._max_chars

    async def _expire(self) -> None:
        assert self._deadline is not None
        delay = self._deadline - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        self._wake.set()

    async def wait_for_next_or_expiry(self, next_task: asyncio.Future[Any]) -> bool:
        """Wait until ``next_task`` completes or the window expires.

        Returns ``True`` when the next engine event is ready. The underlying
        ``__anext__`` task is never cancelled -- cancelling it would raise
        ``CancelledError`` inside ``turn_engine.execute`` and kill the turn.
        """
        wake_task = asyncio.get_running_loop().create_task(self._wake.wait())
        try:
            await asyncio.wait(
                {next_task, wake_task}, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            wake_task.cancel()
            with suppress(asyncio.CancelledError):
                await wake_task
        return bool(next_task.done())

    def drain(self) -> list[StreamEvent]:
        """Merge every pending run into single frames, in arrival order."""
        merged: list[StreamEvent] = []
        for run in self._runs:
            first = run.events[0]
            merged.append(
                StreamEvent(
                    type=first.type,
                    source=first.source,
                    stage=first.stage,
                    content="".join(item.content for item in run.events),
                    metadata={},
                    timestamp=first.timestamp,
                )
            )
        self._runs.clear()
        self._deadline = None
        self._wake.clear()
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        return merged

    def discard(self) -> None:
        self._runs.clear()
        self._deadline = None
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None


async def coalesce_engine_events(
    events: AsyncIterator[StreamEvent],
    *,
    window_seconds: float = EVENT_COALESCE_WINDOW_SECONDS,
    max_chars: int = EVENT_COALESCE_MAX_CHARS,
) -> AsyncIterator[StreamEvent]:
    """Yield the engine stream with lossy deltas merged, semantics intact."""
    window = _DeltaWindow(window_seconds, max_chars)
    iterator = events.__aiter__()
    next_task: asyncio.Task[StreamEvent] | None = None
    try:
        while True:
            if window.expired:
                for merged in window.drain():
                    yield merged
                continue
            if next_task is None:
                next_task = asyncio.ensure_future(iterator.__anext__())
            if next_task.done():
                ready = True
            elif window.deadline is not None:
                ready = await window.wait_for_next_or_expiry(next_task)
            else:
                await asyncio.wait({next_task}, return_when=asyncio.FIRST_COMPLETED)
                ready = True
            if not ready:
                for merged in window.drain():
                    yield merged
                continue
            assert next_task is not None
            try:
                event = next_task.result()
            except StopAsyncIteration:
                next_task = None
                break
            next_task = None
            if _is_coalescible(event):
                if window.add(event):
                    for merged in window.drain():
                        yield merged
            else:
                for merged in window.drain():
                    yield merged
                yield event
        # Normal exhaustion: flush the tail. Only abrupt teardown (finally)
        # drops pending deltas.
        for merged in window.drain():
            yield merged
    finally:
        # Abrupt close or engine failure: pending deltas are lossy frames,
        # drop them instead of yielding during teardown.
        window.discard()
        if next_task is not None:
            next_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await next_task


__all__ = [
    "COALESCIBLE_TYPES",
    "EVENT_COALESCE_MAX_CHARS",
    "EVENT_COALESCE_WINDOW_SECONDS",
    "coalesce_engine_events",
]
