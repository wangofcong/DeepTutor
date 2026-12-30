"""Round-boundary checkpoints: after_tools writer and loop resume restore."""

from __future__ import annotations

from typing import Any

import pytest

from deeptutor.agents.loop.agent_loop import AgentLoop
from deeptutor.agents.loop.loop_host import AgentLoopHost
from deeptutor.agents.loop.loop_state import AgentLoopState
from deeptutor.core.context import TurnRuntimeContext, UnifiedContext
from deeptutor.runtime.agentic.turn_checkpoint import (
    TurnCheckpointStore,
    context_digest,
    load_resumable_checkpoint,
)
from deeptutor.runtime.stream_bus import StreamBus

pytestmark = pytest.mark.asyncio

DIGEST = context_digest(
    session_id="s1", capability="chat", user_message="continue me"
)


class _Usage:
    def summary(self) -> dict[str, Any]:
        return {"total_tokens": 42}


def _make_context(turn_id: str = "turn-1") -> UnifiedContext:
    return UnifiedContext(
        session_id="s1",
        user_message="continue me",
        runtime=TurnRuntimeContext(turn_id=turn_id),
        active_capability="chat",
    )


def _make_loop(store: TurnCheckpointStore | None = None) -> tuple[AgentLoop, UnifiedContext]:
    """A minimal AgentLoop carrying only what the checkpoint paths touch."""
    context = _make_context()

    class _Pipeline:
        event_source = "chat"
        event_stage = "responding"
        usage = _Usage()

        def _t(self, key: str, default: str = "") -> str:
            return default

    loop = AgentLoop.__new__(AgentLoop)
    loop._scheduler_engine = "python"
    loop.pipeline = _Pipeline()
    loop.context = context
    loop.stream = StreamBus()
    loop.source = loop.pipeline.event_source
    loop.stage = loop.pipeline.event_stage
    return loop, context


def _make_host(loop: AgentLoop, boundary: int = 2) -> tuple[AgentLoopHost, list[dict[str, Any]]]:
    messages = [
        {"role": "user", "content": "continue me"},
        {"role": "assistant", "content": "working"},
        {"role": "tool", "tool_call_id": "call-9", "content": "done"},
    ]

    class _PipelineHostView:
        usage = _Usage()

        def _t(self, key: str, default: str = "") -> str:
            return default

        def _capability_final_text_override(self, context, text: str) -> str | None:
            return None

        loop_max_tokens = 512

    loop.pipeline = _PipelineHostView()  # type: ignore[assignment]

    class _LoopView:
        pass

    view = _LoopView()
    for attr in ("context", "pipeline", "stream", "stage", "_scheduler_engine"):
        setattr(view, attr, getattr(loop, attr))

    def _fold_context_checkpoint(*, messages, dispatch, checkpoint_boundary):
        return checkpoint_boundary + 1

    view._fold_context_checkpoint = _fold_context_checkpoint  # type: ignore[attr-defined]
    loop_view = view

    host = AgentLoopHost(loop_view, messages, AgentLoopState(rounds=1, tool_steps=1), boundary)
    from deeptutor.runtime.agentic.tool_dispatch import DispatchOutcome

    host.dispatch = DispatchOutcome(
        tool_messages=[
            {"role": "tool", "tool_call_id": "call-1", "content": "result"},
            {"role": "tool", "tool_call_id": "call-2", "content": "result"},
        ],
    )
    return host, messages


async def test_after_tools_writes_a_round_checkpoint(tmp_path) -> None:
    store = TurnCheckpointStore(tmp_path / "harness_state" / "turn_checkpoints.db")
    import deeptutor.runtime.agentic.turn_checkpoint as module

    original = module.turn_checkpoint_store
    module.turn_checkpoint_store = lambda *a, **k: store
    try:
        loop, _ = _make_loop()
        host, _messages = _make_host(loop)
        await host.after_tools()
    finally:
        module.turn_checkpoint_store = original

    checkpoint = await store.load("turn-1")
    assert checkpoint is not None
    assert checkpoint.capability == "chat"
    assert checkpoint.stage == "responding"
    assert checkpoint.completed_rounds == 1
    assert checkpoint.tool_steps == 1
    assert checkpoint.context_digest == DIGEST
    assert checkpoint.usage == {"total_tokens": 42}
    assert checkpoint.scheduler == "python"
    # The boundary folded by this round is recorded, not the pre-round one.
    assert checkpoint.checkpoint_boundary == 3
    # Every tool call consumed by the round is recorded.
    assert checkpoint.tool_call_ids == ("call-1", "call-2")
    # The conversation is restorable.
    assert checkpoint.messages and checkpoint.messages[0]["role"] == "user"


async def test_after_tools_without_a_turn_id_writes_nothing(tmp_path) -> None:
    store = TurnCheckpointStore(tmp_path / "harness_state" / "turn_checkpoints.db")
    import deeptutor.runtime.agentic.turn_checkpoint as module

    original = module.turn_checkpoint_store
    module.turn_checkpoint_store = lambda *a, **k: store
    try:
        loop, _ = _make_loop()
        loop.context = UnifiedContext(
            session_id="s1",
            user_message="q",
            runtime=TurnRuntimeContext(turn_id=""),
            active_capability="chat",
        )
        host, _messages = _make_host(loop)
        await host.after_tools()
    finally:
        module.turn_checkpoint_store = original
    assert await store.load("turn-1") is None


async def test_loop_restores_a_checkpoint_and_continues(tmp_path) -> None:
    store = TurnCheckpointStore(tmp_path / "harness_state" / "turn_checkpoints.db")
    from deeptutor.runtime.agentic.turn_checkpoint import record_round_checkpoint

    await record_round_checkpoint(
        turn_id="turn-1",
        capability="chat",
        stage="responding",
        completed_rounds=4,
        tool_steps=6,
        tool_call_ids=["c1", "c2"],
        usage={"total_tokens": 7},
        digest=DIGEST,
        scheduler="python",
        messages=[
            {"role": "user", "content": "continue me"},
            {"role": "assistant", "content": "draft"},
            {"role": "tool", "tool_call_id": "c1", "content": "r1"},
        ],
        checkpoint_boundary=2,
        turn_payload={"session_id": "s1", "content": "continue me"},
        store=store,
    )
    loop, _context = _make_loop()
    import deeptutor.runtime.agentic.turn_checkpoint as module

    original = module.turn_checkpoint_store
    module.turn_checkpoint_store = lambda *a, **k: store
    try:
        messages: list[dict[str, Any]] = [{"role": "user", "content": "fresh seed"}]
        state = AgentLoopState()
        boundary = await loop._try_restore_checkpoint(messages, state)
    finally:
        module.turn_checkpoint_store = original
    await loop.stream.close()

    assert boundary == 2
    assert [m["role"] for m in messages] == ["user", "assistant", "tool"]
    assert state.rounds == 4
    assert state.tool_steps == 6


async def test_loop_starts_fresh_without_a_checkpoint(tmp_path) -> None:
    store = TurnCheckpointStore(tmp_path / "harness_state" / "turn_checkpoints.db")
    loop, _context = _make_loop()
    import deeptutor.runtime.agentic.turn_checkpoint as module

    original = module.turn_checkpoint_store
    module.turn_checkpoint_store = lambda *a, **k: store
    try:
        messages: list[dict[str, Any]] = [{"role": "user", "content": "fresh seed"}]
        state = AgentLoopState()
        boundary = await loop._try_restore_checkpoint(messages, state)
    finally:
        module.turn_checkpoint_store = original
    await loop.stream.close()

    assert boundary is None
    assert messages == [{"role": "user", "content": "fresh seed"}]
    assert state.rounds == 0


async def test_resume_emits_a_progress_event(tmp_path) -> None:
    from deeptutor.core.stream import StreamEventType
    from deeptutor.runtime.agentic.turn_checkpoint import TurnCheckpoint

    store = TurnCheckpointStore(tmp_path / "harness_state" / "turn_checkpoints.db")
    await store.save(
        TurnCheckpoint(
            turn_id="turn-1",
            capability="chat",
            stage="responding",
            completed_rounds=2,
            tool_steps=2,
            tool_call_ids=("c1",),
            usage={},
            context_digest=DIGEST,
            scheduler="python",
            messages=[{"role": "user", "content": "continue me"}],
            checkpoint_boundary=1,
            turn_payload={"session_id": "s1", "content": "continue me"},
        )
    )
    loop, _context = _make_loop()
    import deeptutor.runtime.agentic.turn_checkpoint as module

    original = module.turn_checkpoint_store
    module.turn_checkpoint_store = lambda *a, **k: store
    try:
        messages: list[dict[str, Any]] = [{"role": "user", "content": "seed"}]
        state = AgentLoopState()
        assert await loop._try_restore_checkpoint(messages, state) == 1
    finally:
        module.turn_checkpoint_store = original
    await loop.stream.close()

    progress_events = [
        e for e in loop.stream._history if e.type == StreamEventType.PROGRESS
    ]
    assert progress_events and progress_events[-1].metadata["checkpoint_rounds"] == 2


async def test_recovery_service_resume_hook_takes_over(tmp_path) -> None:
    """A wired resume hook prevents the failed transition for running turns."""
    from deeptutor.runtime.coordination.recovery import TurnRecoveryService
    from deeptutor.runtime.coordination.types import TurnStatus

    class _Repo:
        def __init__(self) -> None:
            self.turn = {
                "id": "turn-1",
                "status": TurnStatus.RUNNING.value,
                "capability": "chat",
                "fencing_token": 3,
            }
            self.events: list[dict[str, Any]] = []

        async def get_turn(self, turn_id):
            return dict(self.turn)

        async def get_events(self, turn_id, after_seq=0):
            return list(self.events)

        async def append_events(self, turn_id, events, *, fencing_token=None):
            self.events.extend(events)
            return list(self.events)

        async def transition_turn(self, turn_id, status, **kwargs):
            raise AssertionError("a resumed turn must not be failed")

    class _Coord:
        mode = "memory"

        async def get_lease(self, turn_id):
            return None

        async def list_expired_turn_ids(self):
            return ["turn-1"]

        async def read_events(self, turn_id):
            return [{"type": "content", "seq": 1}]

        async def publish_event(self, turn_id, event):
            return dict(event)

    resumed_calls: list[str] = []

    async def hook(turn_id: str, turn: dict[str, Any]) -> bool:
        resumed_calls.append(turn_id)
        return True

    service = TurnRecoveryService(_Coord(), _Repo(), resume_hook=hook)
    assert await service.recover_turn("turn-1") is True
    assert resumed_calls == ["turn-1"]


async def test_recovery_service_waiting_input_never_resumes() -> None:
    from deeptutor.runtime.coordination.recovery import TurnRecoveryService
    from deeptutor.runtime.coordination.types import TurnStatus

    class _Repo:
        async def get_turn(self, turn_id):
            return {
                "id": "turn-1",
                "status": TurnStatus.WAITING_INPUT.value,
                "capability": "chat",
                "fencing_token": 3,
            }

        async def get_events(self, turn_id, after_seq=0):
            return []

        async def append_events(self, turn_id, events, *, fencing_token=None):
            return list(events)

        async def transition_turn(self, turn_id, status, **kwargs):
            return True

    class _Coord:
        mode = "memory"

        async def get_lease(self, turn_id):
            return None

        async def list_expired_turn_ids(self):
            return ["turn-1"]

        async def read_events(self, turn_id):
            return []

        async def publish_event(self, turn_id, event):
            return dict(event)

    async def hook(turn_id: str, turn: dict[str, Any]) -> bool:
        raise AssertionError("waiting_input turns must never be resumed")

    service = TurnRecoveryService(_Coord(), _Repo(), resume_hook=hook)
    # Falls through to the standard failed transition path.
    assert await service.recover_turn("turn-1") is True


async def test_recovery_service_without_a_hook_keeps_today_s_behavior(tmp_path) -> None:
    from deeptutor.runtime.coordination.recovery import TurnRecoveryService
    from deeptutor.runtime.coordination.types import TurnStatus

    class _Repo:
        def __init__(self) -> None:
            self.transitioned = None

        async def get_turn(self, turn_id):
            return {
                "id": "turn-1",
                "status": TurnStatus.RUNNING.value,
                "capability": "chat",
                "fencing_token": 3,
            }

        async def get_events(self, turn_id, after_seq=0):
            return []

        async def append_events(self, turn_id, events, *, fencing_token=None):
            return list(events)

        async def transition_turn(self, turn_id, status, **kwargs):
            self.transitioned = (turn_id, status)
            return True

    class _Coord:
        mode = "memory"

        async def get_lease(self, turn_id):
            return None

        async def list_expired_turn_ids(self):
            return ["turn-1"]

        async def read_events(self, turn_id):
            return []

        async def publish_event(self, turn_id, event):
            return dict(event)

    repo = _Repo()
    service = TurnRecoveryService(_Coord(), repo)
    assert await service.recover_turn("turn-1") is True
    assert repo.transitioned == ("turn-1", TurnStatus.FAILED.value)
