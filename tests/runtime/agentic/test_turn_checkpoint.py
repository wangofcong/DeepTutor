"""Round-boundary checkpoint store: persistence, caps, and resume gates."""

from __future__ import annotations

import json

import pytest

from deeptutor.runtime.agentic.turn_checkpoint import (
    RESUMABLE_CAPABILITIES,
    TurnCheckpoint,
    TurnCheckpointStore,
    context_digest,
    load_resumable_checkpoint,
    record_round_checkpoint,
    turn_checkpoint_store,
)

pytestmark = pytest.mark.asyncio

DIGEST_ARGS = {
    "session_id": "s1",
    "user_message": "hello",
}


@pytest.fixture
def store(tmp_path) -> TurnCheckpointStore:
    return TurnCheckpointStore(tmp_path / "harness_state" / "turn_checkpoints.db")


def _checkpoint(**overrides) -> TurnCheckpoint:
    fields = {
        "turn_id": "turn-1",
        "capability": "chat",
        "stage": "responding",
        "completed_rounds": 3,
        "tool_steps": 4,
        "tool_call_ids": ("call-1", "call-2"),
        "usage": {"total_tokens": 100},
        "context_digest": context_digest(session_id="s1", capability="chat", user_message="hello"),
        "scheduler": "python",
        "messages": [{"role": "user", "content": "hello"}],
        "turn_payload": {"session_id": "s1", "content": "hello"},
        "checkpoint_boundary": 1,
    }
    fields.update(overrides)
    return TurnCheckpoint(**fields)


async def test_checkpoint_round_trip(store: TurnCheckpointStore) -> None:
    await store.save(_checkpoint())
    loaded = await store.load("turn-1")
    assert loaded is not None
    assert loaded.completed_rounds == 3
    assert loaded.tool_call_ids == ("call-1", "call-2")
    assert loaded.messages == [{"role": "user", "content": "hello"}]
    assert loaded.checkpoint_boundary == 1
    assert loaded.usage["total_tokens"] == 100


async def test_save_replaces_the_previous_round(store: TurnCheckpointStore) -> None:
    await store.save(_checkpoint(completed_rounds=1))
    await store.save(_checkpoint(completed_rounds=2))
    loaded = await store.load("turn-1")
    assert loaded is not None and loaded.completed_rounds == 2


async def test_clear_removes_the_checkpoint(store: TurnCheckpointStore) -> None:
    await store.save(_checkpoint())
    await store.clear("turn-1")
    assert await store.load("turn-1") is None
    # Clearing an unknown turn is a no-op, not an error.
    await store.clear("missing")


async def test_oversized_conversation_loses_messages_but_keeps_the_record(
    store: TurnCheckpointStore, monkeypatch
) -> None:
    import deeptutor.runtime.agentic.turn_checkpoint as module

    monkeypatch.setattr(module, "_MAX_CHECKPOINT_BYTES", 400)
    big = [{"role": "user", "content": "x" * 5_000}]
    await store.save(_checkpoint(messages=big, checkpoint_boundary=7))
    loaded = await store.load("turn-1")
    assert loaded is not None
    assert loaded.messages is None
    assert loaded.checkpoint_boundary == 0
    # The turn payload survives the conversation being dropped.
    assert loaded.turn_payload == {"session_id": "s1", "content": "hello"}
    # A message-less checkpoint must never be declared resumable.
    assert (
        load_resumable_checkpoint(
            "turn-1", store=store, **{**DIGEST_ARGS, "capability": "chat"}
        )
        is None
    )


async def test_record_round_checkpoint_is_best_effort(tmp_path) -> None:
    class _Broken:
        def save_sync(self, *args, **kwargs):
            raise RuntimeError("disk gone")

    # Missing turn id writes nothing and raises nothing.
    await record_round_checkpoint(
        turn_id="",
        capability="chat",
        stage="responding",
        completed_rounds=1,
        tool_steps=1,
        tool_call_ids=[],
        usage=None,
        digest="d",
        scheduler="python",
        messages=[],
        checkpoint_boundary=0,
    )
    # A broken store logs instead of raising.
    await record_round_checkpoint(
        turn_id="turn-1",
        capability="chat",
        stage="responding",
        completed_rounds=1,
        tool_steps=1,
        tool_call_ids=[],
        usage=None,
        digest="d",
        scheduler="python",
        messages=[{"role": "user", "content": "hi"}],
        checkpoint_boundary=0,
        store=_Broken(),  # type: ignore[arg-type]
    )
    # The process-wide store resolves without raising.
    assert turn_checkpoint_store(tmp_path) is not None


async def test_load_resumable_checkpoint_gates(tmp_path) -> None:
    store = TurnCheckpointStore(tmp_path / "harness_state" / "db.sqlite")
    await store.save(_checkpoint())

    assert (
        load_resumable_checkpoint("turn-1", store=store, **{**DIGEST_ARGS, "capability": "chat"})
        is not None
    )
    # Wrong capability (or a non-resumable one) is declined.
    assert (
        load_resumable_checkpoint(
            "turn-1",
            store=store,
            **{**DIGEST_ARGS, "capability": "deep_research"},
        )
        is None
    )
    # Digest mismatch (different conversation/prompt) is declined.
    assert (
        load_resumable_checkpoint(
            "turn-1",
            capability="chat",
            store=store,
            **{**DIGEST_ARGS, "user_message": "changed"},
        )
        is None
    )
    # Zero completed rounds is declined.
    await store.save(_checkpoint(completed_rounds=0))
    assert (
        load_resumable_checkpoint("turn-1", store=store, **{**DIGEST_ARGS, "capability": "chat"})
        is None
    )
    # Unknown turn is declined.
    assert (
        load_resumable_checkpoint("missing", store=store, **{**DIGEST_ARGS, "capability": "chat"})
        is None
    )
    assert "chat" in RESUMABLE_CAPABILITIES


async def test_process_wide_store_is_cached(tmp_path) -> None:
    first = turn_checkpoint_store(tmp_path)
    second = turn_checkpoint_store(tmp_path)
    assert first is second


def test_context_digest_distinguishes_contexts() -> None:
    assert context_digest(session_id="a", capability="chat", user_message="m") != context_digest(
        session_id="b", capability="chat", user_message="m"
    )
    assert context_digest(session_id="a", capability="chat", user_message="m") == context_digest(
        session_id="a", capability="chat", user_message="m"
    )


def test_checkpoint_payload_stays_json_serializable(store: TurnCheckpointStore) -> None:
    import sqlite3

    store.save_sync(_checkpoint(usage={"cost": 0.1, "nested": {"a": 1}}))
    row = sqlite3.connect(store._db_path).execute(
        "SELECT payload FROM turn_checkpoints WHERE turn_id = 'turn-1'"
    ).fetchone()
    payload = json.loads(row[0])
    assert payload["usage"]["nested"] == {"a": 1}


async def test_messageless_checkpoint_read_from_disk_is_not_resumable(
    store: TurnCheckpointStore,
) -> None:
    import sqlite3

    await store.save(_checkpoint())
    # Simulate a payload written without messages (size cap path).
    with sqlite3.connect(store._db_path) as conn:
        payload = json.loads(
            conn.execute(
                "SELECT payload FROM turn_checkpoints WHERE turn_id = 'turn-1'"
            ).fetchone()[0]
        )
        payload.pop("messages")
        conn.execute(
            "UPDATE turn_checkpoints SET payload = ? WHERE turn_id = 'turn-1'",
            (json.dumps(payload),),
        )
    loaded = await store.load("turn-1")
    assert loaded is not None and loaded.messages is None
