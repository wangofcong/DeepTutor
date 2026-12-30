"""Long-turn caps: journal watermark/trim, DB gap recovery, tail replay, spill.

The in-memory journal only holds the not-yet-persisted tail above a durability
watermark; late subscribers recover the trimmed prefix from the store, and
oversized tool outputs spill to disk artifacts with a preview left in-stream.
"""

from __future__ import annotations

import asyncio

import pytest

from deeptutor.core.stream import StreamEvent, StreamEventType
from deeptutor.services.path_service import PathService
from deeptutor.services.session.sqlite_store import SQLiteSessionStore
from deeptutor.services.session.turn_runtime import TurnRuntimeManager, _TurnExecution

pytestmark = pytest.mark.asyncio


def _payload(session_id: str, turn_id: str, seq: int, *, type: str = "content") -> dict:
    return {
        "type": type,
        "source": "chat",
        "stage": "",
        "content": f"chunk-{seq}",
        "metadata": {},
        "session_id": session_id,
        "turn_id": turn_id,
        "seq": seq,
        "timestamp": 1000.0 + seq,
    }


def _execution(store, session, turn) -> _TurnExecution:
    return _TurnExecution(
        turn_id=turn["id"],
        session_id=session["id"],
        capability="chat",
        payload={},
    )


async def _make_running(store: SQLiteSessionStore):
    runtime = TurnRuntimeManager(store)
    session = await store.ensure_session(None)
    turn = await store.create_turn(session["id"], capability="chat")
    execution = _execution(store, session, turn)
    runtime._executions[turn["id"]] = execution
    return runtime, session, turn, execution


async def _collect_with_live(runtime, turn_id: str, **kwargs) -> list[dict]:
    events: list[dict] = []

    async def _collect() -> None:
        async for event in runtime.subscribe_turn(turn_id, **kwargs):
            events.append(event)

    task = asyncio.create_task(_collect())
    execution = runtime._executions.get(turn_id)
    for _ in range(200):
        if execution is not None and execution.subscribers:
            break
        await asyncio.sleep(0.01)
    assert execution is not None and execution.subscribers
    await execution.subscribers[0].queue.put(None)
    await asyncio.wait_for(task, timeout=2)
    return events


# ---------------------------------------------------------------------------
# Journal watermark + trim
# ---------------------------------------------------------------------------


async def test_flush_trims_journal_and_advances_watermark(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "chat_history.db")
    runtime, session, turn, execution = await _make_running(store)
    execution.events = [_payload(session["id"], turn["id"], seq) for seq in range(1, 6)]

    await runtime._flush_buffered_events(execution)

    assert execution.persisted_high_seq == 5
    assert execution.events == []
    assert execution.events_persisted
    assert execution.events_flushed
    persisted = await store.get_turn_events(turn["id"])
    assert [event["content"] for event in persisted] == [f"chunk-{i}" for i in range(1, 6)]


async def test_flush_keeps_only_events_above_the_watermark(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "chat_history.db")
    runtime, session, turn, execution = await _make_running(store)
    execution.events = [_payload(session["id"], turn["id"], seq) for seq in range(1, 9)]
    execution.persisted_high_seq = 3

    await runtime._flush_buffered_events(execution)

    persisted = await store.get_turn_events(turn["id"])
    assert [event["seq"] for event in persisted] == [4, 5, 6, 7, 8]
    assert execution.persisted_high_seq == 8
    assert execution.events == []


# ---------------------------------------------------------------------------
# Late-subscriber gap recovery from the durable store
# ---------------------------------------------------------------------------


async def test_subscribe_recovers_persisted_gap_from_store(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "chat_history.db")
    runtime, session, turn, execution = await _make_running(store)
    execution.events = [_payload(session["id"], turn["id"], seq) for seq in range(1, 7)]
    await runtime._flush_buffered_events(execution)

    # New events after the flush: in-memory only, above the watermark.
    execution.events.extend([_payload(session["id"], turn["id"], seq) for seq in (7, 8)])

    events = await _collect_with_live(runtime, turn["id"], after_seq=0)

    assert [event["seq"] for event in events] == list(range(1, 9))
    assert len({event["seq"] for event in events}) == 8


async def test_subscribe_tail_limit_returns_last_n_plus_live(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "chat_history.db")
    runtime, session, turn, execution = await _make_running(store)
    execution.events = [_payload(session["id"], turn["id"], seq) for seq in range(1, 11)]
    await runtime._flush_buffered_events(execution)
    execution.events.extend([_payload(session["id"], turn["id"], seq) for seq in (11, 12)])

    events = await _collect_with_live(runtime, turn["id"], after_seq=0, tail_limit=3)

    assert [event["seq"] for event in events] == [8, 9, 10, 11, 12]


async def test_paged_backlog_tail_falls_back_to_paging_without_native_tail(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "chat_history.db")
    runtime, session, turn, execution = await _make_running(store)
    execution.events = [_payload(session["id"], turn["id"], seq) for seq in range(1, 11)]
    await runtime._flush_buffered_events(execution)

    class _NoTailStore:
        def get_turn_events(self, turn_id, after_seq=0, limit=None):
            return store.get_turn_events(turn_id, after_seq=after_seq, limit=limit)

    runtime.store = _NoTailStore()
    try:
        tail = await runtime._paged_backlog(turn["id"], 0, limit=3)
        assert [event["seq"] for event in tail] == [8, 9, 10]

        full = await runtime._paged_backlog(turn["id"], 0)
        assert [event["seq"] for event in full] == list(range(1, 11))
    finally:
        runtime.store = store


# ---------------------------------------------------------------------------
# Store-level paging primitives
# ---------------------------------------------------------------------------


async def test_sqlite_get_turn_events_tail_and_limit(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "chat_history.db")
    session = await store.ensure_session(None)
    turn = await store.create_turn(session["id"], capability="chat")
    for seq in range(1, 11):
        await store.append_turn_event(
            turn["id"], {"type": "content", "content": f"chunk-{seq}"}
        )

    limited = await store.get_turn_events(turn["id"], limit=3)
    assert [event["seq"] for event in limited] == [1, 2, 3]

    tail = await store.get_turn_events_tail(turn["id"], 3)
    assert [event["seq"] for event in tail] == [8, 9, 10]

    whole = await store.get_turn_events_tail(turn["id"], 100)
    assert [event["seq"] for event in whole] == list(range(1, 11))

    assert await store.get_turn_events_tail(turn["id"], 0) == []


# ---------------------------------------------------------------------------
# Oversized tool-output spill
# ---------------------------------------------------------------------------


def _tool_event(content: str, call_id: str = "call-1") -> StreamEvent:
    return StreamEvent(
        type=StreamEventType.TOOL_RESULT,
        source="chat",
        stage="",
        content=content,
        metadata={"call_id": call_id},
    )


@pytest.fixture
def artifact_paths(monkeypatch, tmp_path):
    service = PathService(workspace_root=tmp_path)
    monkeypatch.setattr(
        "deeptutor.services.path_service.get_path_service", lambda: service, raising=True
    )
    return tmp_path / "user"


async def test_shrink_large_event_spills_artifact_and_truncates(
    tmp_path, artifact_paths
) -> None:
    store = SQLiteSessionStore(tmp_path / "chat_history.db")
    runtime, _session, turn, execution = await _make_running(store)
    event = _tool_event("x" * 20_000)

    result = await runtime._shrink_large_event(execution, event)

    assert "output truncated: 20000 chars" in result.content
    assert result.content.startswith("x" * 100)
    assert len(result.content) < 2_400
    artifacts = result.metadata["tool_metadata"]["artifacts"]
    assert len(artifacts) == 1
    assert artifacts[0]["mime_type"] == "text/plain"
    assert artifacts[0]["size_bytes"] == 20_000
    assert artifacts[0]["truncated_source"] is True
    assert "turn-artifacts" in artifacts[0]["url"]

    spilled = list((artifact_paths / "turn-artifacts" / turn["id"]).iterdir())
    assert len(spilled) == 1
    assert spilled[0].read_text(encoding="utf-8") == "x" * 20_000


async def test_second_spill_in_same_turn_succeeds(tmp_path, artifact_paths) -> None:
    """The artifact dir is shared across a turn; spilling must not fail on it."""
    store = SQLiteSessionStore(tmp_path / "chat_history.db")
    runtime, _session, _turn, execution = await _make_running(store)

    first = await runtime._shrink_large_event(execution, _tool_event("a" * 20_000))
    second = await runtime._shrink_large_event(execution, _tool_event("b" * 18_000, "call-2"))

    assert "output truncated" in first.content
    assert "output truncated" in second.content
    assert "output truncated: 18000 chars" in second.content

    url = second.metadata["tool_metadata"]["artifacts"][0]["url"]
    from urllib.parse import parse_qs, unquote, urlsplit

    relative = unquote(urlsplit(url).path.removeprefix("/files/outputs/"))
    workspace_param = parse_qs(urlsplit(url).query).get("dt_workspace", [""])
    target = artifact_paths / relative
    assert target.exists()
    assert target.read_text(encoding="utf-8") == "b" * 18_000
    assert workspace_param == [""]  # no workspace scope pinning in tests


async def test_small_tool_output_is_untouched(tmp_path, artifact_paths) -> None:
    store = SQLiteSessionStore(tmp_path / "chat_history.db")
    runtime, _session, _turn, execution = await _make_running(store)
    event = _tool_event("tiny result")

    result = await runtime._shrink_large_event(execution, event)

    assert result.content == "tiny result"
    assert "tool_metadata" not in result.metadata


async def test_non_tool_event_is_untouched(tmp_path, artifact_paths) -> None:
    store = SQLiteSessionStore(tmp_path / "chat_history.db")
    runtime, _session, _turn, execution = await _make_running(store)
    event = StreamEvent(
        type=StreamEventType.CONTENT, source="chat", stage="", content="y" * 20_000
    )

    result = await runtime._shrink_large_event(execution, event)

    assert result.content == "y" * 20_000
    assert "tool_metadata" not in (result.metadata or {})
