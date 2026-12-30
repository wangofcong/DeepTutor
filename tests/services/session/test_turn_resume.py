"""Takeover resume: reattach a lost turn and continue it from its checkpoint."""

from __future__ import annotations

import pytest

import deeptutor.runtime.agentic.turn_checkpoint as checkpoint_module
import deeptutor.services.session.turns.resumer as resumer_module
from deeptutor.runtime.agentic.turn_checkpoint import (
    TurnCheckpointStore,
    context_digest,
    record_round_checkpoint,
)
from deeptutor.runtime.coordination.memory import MemoryCoordinator
from deeptutor.services.session.sqlite_store import SQLiteSessionStore
from deeptutor.services.session.turn_runtime import TurnRuntimeManager

pytestmark = pytest.mark.asyncio


@pytest.fixture
def checkpoint_store(tmp_path, monkeypatch) -> TurnCheckpointStore:
    """Point the process-wide checkpoint lookups at this test's store."""
    store = TurnCheckpointStore(tmp_path / "harness_state" / "turn_checkpoints.db")
    monkeypatch.setattr(checkpoint_module, "turn_checkpoint_store", lambda *a, **k: store)
    monkeypatch.setattr(resumer_module, "turn_checkpoint_store", lambda: store)
    return store


def _payload(session_id: str) -> dict:
    return {
        "session_id": session_id,
        "capability": "chat",
        "content": "continue me",
        "tools": [],
        "knowledge_bases": [],
        "attachments": [],
        "language": "en",
        "config": {},
    }


async def _seed_lost_turn(
    store: SQLiteSessionStore,
    *,
    turn_id: str = "turn_resume_1",
    capability: str = "chat",
    status: str = "running",
    write_checkpoint: bool = True,
) -> str:
    session = await store.create_session()
    await store.begin_turn(
        session["id"],
        capability=capability,
        turn_id=turn_id,
        owner_id="old-worker",
        fencing_token=7,
    )
    if status != "running":
        await store.transition_turn(turn_id, status)
    await store.append_events(
        turn_id,
        [
            {"type": "stage_start", "seq": 1, "stage": "responding", "source": "chat"},
            {"type": "content", "seq": 2, "content": "partial", "stage": "responding"},
        ],
    )
    if write_checkpoint:
        payload = _payload(session["id"])
        payload["capability"] = capability
        await record_round_checkpoint(
            turn_id=turn_id,
            capability=capability,
            stage="responding",
            completed_rounds=2,
            tool_steps=3,
            tool_call_ids=["c1"],
            usage={"total_tokens": 10},
            digest=context_digest(
                session_id=session["id"], capability=capability, user_message="continue me"
            ),
            scheduler="python",
            messages=[{"role": "user", "content": "continue me"}],
            checkpoint_boundary=1,
            turn_payload=payload,
        )
    return turn_id


async def _make_runtime(
    tmp_path, checkpoint_store
) -> tuple[TurnRuntimeManager, SQLiteSessionStore, MemoryCoordinator]:
    store = SQLiteSessionStore(tmp_path / "resume.db")
    coordinator = MemoryCoordinator()
    runtime = TurnRuntimeManager(store, coordinator=coordinator, owner_id="new-worker")

    async def _no_run(execution) -> None:  # pragma: no cover - stubbed engine
        pass

    async def _no_coordinate(execution) -> None:  # pragma: no cover
        pass

    runtime._run_turn = _no_run  # type: ignore[method-assign]
    runtime._coordinate_execution = _no_coordinate  # type: ignore[method-assign]
    return runtime, store, coordinator


async def test_resume_takes_over_the_lost_turn(tmp_path, checkpoint_store) -> None:
    runtime, store, coordinator = await _make_runtime(tmp_path, checkpoint_store)
    try:
        turn_id = await _seed_lost_turn(store)
        assert await runtime.resume_turn(turn_id) is True

        row = await store.get_turn(turn_id)
        assert row["status"] == "running"
        assert row["owner_id"] == "new-worker"
        lease = await coordinator.get_lease(turn_id)
        assert lease is not None
        assert row["fencing_token"] == lease.fencing_token
        assert lease.fencing_token != 7  # stale owner writes now fail
        # A stale-owner append against the rebound row is rejected.
        with pytest.raises(Exception, match="lease lost|fencing"):
            await store.append_events(
                turn_id,
                [{"type": "content", "seq": 9, "content": "zombie write"}],
                fencing_token=7,
            )
        assert turn_id in runtime._executions

        # The durable event prefix was seeded into the journal, so the
        # resumed execution's events continue above seq 2 instead of
        # colliding with it.
        journal = await coordinator.read_events(turn_id)
        assert [int(event["seq"]) for event in journal] == [1, 2]

        published = await coordinator.publish_event(
            turn_id, {"type": "content", "content": "after resume"}
        )
        assert int(published["seq"]) == 3
    finally:
        await runtime.close()
        await coordinator.close()


async def test_resume_declines_when_the_session_lease_is_live(tmp_path, checkpoint_store) -> None:
    runtime, store, coordinator = await _make_runtime(tmp_path, checkpoint_store)
    try:
        turn_id = await _seed_lost_turn(store)
        session = (await store.get_turn(turn_id))["session_id"]
        lease = await coordinator.acquire_turn(
            "turn_live", f"{runtime._coordination_scope}:{session}", "other-worker"
        )
        assert lease is not None
        assert await runtime.resume_turn(turn_id) is False
        await coordinator.release_turn(lease)
    finally:
        await runtime.close()
        await coordinator.close()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"capability": "deep_research"},
        {"status": "waiting_input"},
        {"write_checkpoint": False},
    ],
)
async def test_resume_declines_unqualified_turns(tmp_path, checkpoint_store, kwargs) -> None:
    runtime, store, coordinator = await _make_runtime(tmp_path, checkpoint_store)
    try:
        turn_id = await _seed_lost_turn(store, **kwargs)
        assert await runtime.resume_turn(turn_id) is False
        assert turn_id not in runtime._executions
    finally:
        await runtime.close()
        await coordinator.close()


async def test_resume_declines_a_digest_mismatch(tmp_path, checkpoint_store) -> None:
    runtime, store, coordinator = await _make_runtime(tmp_path, checkpoint_store)
    try:
        session = await store.create_session()
        turn_id = "turn_resume_2"
        await store.begin_turn(
            session["id"], capability="chat", turn_id=turn_id, owner_id="old", fencing_token=1
        )
        payload = _payload(session["id"])
        await record_round_checkpoint(
            turn_id=turn_id,
            capability="chat",
            stage="responding",
            completed_rounds=1,
            tool_steps=1,
            tool_call_ids=["c1"],
            usage=None,
            digest=context_digest(
                session_id="another-session", capability="chat", user_message="continue me"
            ),
            scheduler="python",
            messages=[{"role": "user", "content": "continue me"}],
            checkpoint_boundary=1,
            turn_payload=payload,
        )
        assert await runtime.resume_turn(turn_id) is False
    finally:
        await runtime.close()
        await coordinator.close()


async def test_sqlite_reattach_updates_fencing_and_refuses_terminal(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "reattach.db")
    session = await store.create_session()
    await store.begin_turn(
        session["id"], capability="chat", turn_id="t1", owner_id="old", fencing_token=3
    )
    assert await store.reattach_turn("t1", owner_id="new", fencing_token=9) is True
    row = await store.get_turn("t1")
    assert row["owner_id"] == "new" and row["fencing_token"] == 9
    assert row["status"] == "running"

    await store.transition_turn("t1", "failed", failure_code="worker_lost")
    assert await store.reattach_turn("t1", owner_id="new2", fencing_token=10) is False
    row = await store.get_turn("t1")
    assert row["fencing_token"] == 9  # terminal row untouched

    assert await store.reattach_turn("missing", owner_id="x", fencing_token=1) is False


async def test_recovery_leader_wires_resume_and_skips_waiting_input(
    tmp_path, checkpoint_store
) -> None:
    """End-to-end through the recovery service with the real resume hook."""
    runtime, store, coordinator = await _make_runtime(tmp_path, checkpoint_store)
    from deeptutor.runtime.coordination.recovery import TurnRecoveryService

    async def hook(turn_id: str, turn: dict) -> bool:
        return await runtime.resume_turn(turn_id)

    try:
        turn_id = await _seed_lost_turn(store)
        service = TurnRecoveryService(coordinator, store, resume_hook=hook)
        assert await service.recover_turn(turn_id) is True
        assert turn_id in runtime._executions
        # A running turn was taken over, not failed.
        assert (await store.get_turn(turn_id))["status"] == "running"

        # waiting_input keeps the failed transition even with a checkpoint.
        waiting_id = await _seed_lost_turn(store, turn_id="turn_resume_2")
        await store.transition_turn(waiting_id, "waiting_input")
        assert await service.recover_turn(waiting_id) is True
        row = await store.get_turn(waiting_id)
        assert row["status"] == "failed"
        assert row["failure_code"] == "worker_lost"
    finally:
        await runtime.close()
        await coordinator.close()
