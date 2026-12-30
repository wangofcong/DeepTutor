"""Delta coalescing at the engine-consumption boundary (optimization #4).

Contract under test:
- adjacent same-group deltas merge; interleaved runs keep raw frame order;
- semantic events flush pending deltas before themselves;
- metadata-bearing events never merge;
- the deadline flushes a silent burst; exhaustion flushes the tail.
"""

from __future__ import annotations

import asyncio

import pytest

from deeptutor.core.stream import StreamEvent, StreamEventType
from deeptutor.services.session.turns.coalescer import coalesce_engine_events

CONTENT = StreamEventType.CONTENT
THINKING = StreamEventType.THINKING
TOOL_CALL = StreamEventType.TOOL_CALL


def _event(kind: StreamEventType, text: str, **kwargs) -> StreamEvent:
    return StreamEvent(type=kind, content=text, **kwargs)


async def _source(events, *, stall: float = 0.0):
    for event in events:
        yield event
    if stall:
        await asyncio.sleep(stall)


async def _collect(events, **kwargs) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    stall = kwargs.pop("stall", 0.0)
    async for event in coalesce_engine_events(_source(events, stall=stall), **kwargs):
        out.append((event.type.value, event.content))
    return out


@pytest.mark.asyncio
async def test_adjacent_content_deltas_merge_into_one_frame() -> None:
    out = await asyncio.wait_for(
        _collect(
            [_event(CONTENT, "a"), _event(CONTENT, "b"), _event(CONTENT, "c")],
            stall=0.15,
            window_seconds=0.03,
        ),
        timeout=3,
    )
    assert out == [("content", "abc")]


@pytest.mark.asyncio
async def test_thinking_run_then_content_run_stays_ordered() -> None:
    out = await _collect(
        [
            _event(THINKING, "t1"),
            _event(THINKING, "t2"),
            _event(CONTENT, "a"),
            _event(CONTENT, "b"),
        ],
        window_seconds=10,
    )
    assert out == [("thinking", "t1t2"), ("content", "ab")]


@pytest.mark.asyncio
async def test_interleaved_runs_are_never_regrouped() -> None:
    out = await _collect(
        [_event(CONTENT, "a"), _event(THINKING, "t"), _event(CONTENT, "b")],
        window_seconds=10,
    )
    assert out == [("content", "a"), ("thinking", "t"), ("content", "b")]


@pytest.mark.asyncio
async def test_semantic_event_flushes_pending_deltas_first() -> None:
    out = await _collect(
        [
            _event(CONTENT, "a"),
            _event(CONTENT, "b"),
            _event(TOOL_CALL, "call", metadata={"call_id": "x"}),
        ],
        window_seconds=10,
    )
    assert out == [("content", "ab"), ("tool_call", "call")]


@pytest.mark.asyncio
async def test_metadata_bearing_content_stays_individual() -> None:
    out = await _collect(
        [
            _event(CONTENT, "a", metadata={"call_id": "x"}),
            _event(CONTENT, "b"),
        ],
        window_seconds=10,
    )
    assert out == [("content", "a"), ("content", "b")]


@pytest.mark.asyncio
async def test_deadline_flushes_silent_burst() -> None:
    out = await _collect([_event(CONTENT, "a")], stall=0.12, window_seconds=0.03)
    assert out == [("content", "a")]


@pytest.mark.asyncio
async def test_char_cap_forces_flush_of_accumulated_run() -> None:
    out = await _collect(
        [_event(CONTENT, "x" * 100), _event(CONTENT, "y" * 100)],
        window_seconds=10,
        max_chars=150,
    )
    assert out == [("content", "x" * 100 + "y" * 100)]


@pytest.mark.asyncio
async def test_long_mixed_stream_keeps_text_and_semantics() -> None:
    events = []
    for index in range(200):
        events.append(_event(CONTENT, f"c{index}"))
        if index % 37 == 0:
            events.append(_event(TOOL_CALL, f"tool{index}", metadata={"i": index}))
    out = await _collect(events, window_seconds=0.02)
    text = "".join(content for kind, content in out if kind == "content")
    assert text == "".join(f"c{index}" for index in range(200))
    assert sum(1 for kind, _ in out if kind == "tool_call") == 6


@pytest.mark.asyncio
async def test_done_is_never_merged_and_flushes_first() -> None:
    out = await _collect(
        [
            _event(CONTENT, "a"),
            _event(CONTENT, "b"),
            StreamEvent(type=StreamEventType.DONE, content=""),
        ],
        window_seconds=10,
    )
    assert out == [("content", "ab"), ("done", "")]
