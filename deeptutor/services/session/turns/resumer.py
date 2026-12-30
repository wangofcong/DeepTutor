"""Takeover resume: re-attach a lost turn and continue it from its checkpoint.

When a turn's owner process dies, recovery would normally declare
``worker_lost`` and the user retries from zero. With a valid round
checkpoint this service instead:

1. seeds the coordinator journal with the turn's durable events, so new
   event seqs continue after the persisted prefix (an empty journal after a
   restart would otherwise hand out seq 1 again and collide);
2. re-acquires the session-exclusive lease for the *same* turn id — the new
   fencing token makes any late write from the dead owner fail;
3. reattaches the durable turn row to the new lease;
4. rebuilds the execution from the checkpointed request payload and runs the
   normal executor, which restores the loop conversation from the checkpoint
   and keeps already-run side-effecting tool calls from re-running (the
   side-effect ledger).

Anything that does not qualify — capability not resumable, no checkpoint,
oversized payload, session busy — declines (``False``) and the caller falls
back to the fail-and-retry behavior.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from deeptutor.runtime.agentic.turn_checkpoint import (
    RESUMABLE_CAPABILITIES,
    turn_checkpoint_store,
)
from deeptutor.runtime.coordination.types import TurnStatus

logger = logging.getLogger(__name__)


class TurnResumer:
    """Mixin over :class:`TurnRuntimeManager`'s execution plumbing."""

    async def resume_turn(self, turn_id: str) -> bool:
        """Reclaim ``turn_id`` and continue it from its checkpoint.

        Returns ``True`` when the turn was re-claimed for execution.
        """
        turn_id = str(turn_id or "").strip()
        if not turn_id:
            return False
        turn = await self.store.get_turn(turn_id)
        if turn is None:
            return False
        capability = str(turn.get("capability") or "")
        if capability not in RESUMABLE_CAPABILITIES:
            return False
        status = str(turn.get("status") or "")
        if status not in {TurnStatus.QUEUED.value, TurnStatus.RUNNING.value}:
            # waiting_input turns are parked on a user answer the previous
            # owner still owes; resuming would silently drop the question.
            return False
        if self.coordinator is None:
            return False
        checkpoint = await turn_checkpoint_store().load(turn_id)
        if checkpoint is None or checkpoint.turn_payload is None:
            return False
        session_id = str(turn.get("session_id") or "")
        session = await self.store.get_session(session_id) if session_id else None
        if session is None:
            return False

        # The digest pins the checkpoint to this exact conversation +
        # prompt; a mismatch means the checkpoint describes something else.
        from deeptutor.runtime.agentic.turn_checkpoint import context_digest

        payload: dict[str, Any] = dict(checkpoint.turn_payload)
        if checkpoint.context_digest != context_digest(
            session_id=session_id,
            capability=capability,
            user_message=str(payload.get("content") or ""),
        ):
            return False

        lease = await self.coordinator.acquire_turn(
            turn_id, f"{self._coordination_scope}:{session_id}", self.owner_id
        )
        if lease is None:
            return False
        try:
            reattached = await self.store.reattach_turn(
                turn_id,
                owner_id=lease.owner_id,
                fencing_token=lease.fencing_token,
            )
            if not reattached:
                return False
        except Exception:
            with contextlib.suppress(Exception):
                await self.coordinator.release_turn(lease)
            raise
        # Events published since the durable prefix must stay visible with
        # their original seqs, so the resumed execution's first event lands
        # above the persisted watermark instead of colliding with it.
        await self._seed_coordinator_journal(turn_id)
        payload["persist_user_message"] = False
        from deeptutor.services.session._turn_runtime_shared import _TurnExecution

        execution = _TurnExecution(
            turn_id=turn_id,
            session_id=session_id,
            capability=capability,
            payload=payload,
            lease=lease,
        )
        async with self._lock:
            if not self._accepting_turns or self._turns_blocked_for_update_locked():
                with contextlib.suppress(Exception):
                    await self.coordinator.release_turn(lease)
                return False
            self._executions[turn_id] = execution
        try:
            from deeptutor.services.workspace.activity import acquire_activity

            activity = acquire_activity()
            try:
                execution.task = asyncio.create_task(self._run_turn(execution))
            except BaseException:
                activity.close()
                raise
            execution.task.add_done_callback(lambda _done: activity.close())
            execution.coordination_task = asyncio.create_task(
                self._coordinate_execution(execution)
            )
        except Exception:
            async with self._lock:
                self._executions.pop(turn_id, None)
            with contextlib.suppress(Exception):
                await self.store.update_turn_status(
                    turn_id, "failed", "Turn could not be resumed"
                )
            with contextlib.suppress(Exception):
                await self.coordinator.release_turn(lease)
            raise
        logger.info(
            "Resumed turn %s from checkpoint at round %s",
            turn_id,
            checkpoint.completed_rounds,
        )
        return True

    async def _seed_coordinator_journal(self, turn_id: str) -> None:
        """Republish durable events the coordinator journal is missing.

        Both coordinators treat an event carrying an explicit ``seq`` as an
        idempotent re-publish (identical payload is accepted, a differing
        one raises), so this is safe to run in every mode.
        """
        try:
            journal = await self.coordinator.read_events(turn_id)
            journal_high = max((int(event.get("seq") or 0) for event in journal), default=0)
            missing = await self.store.get_events(turn_id, after_seq=journal_high)
            if missing:
                await self.coordinator.publish_events(turn_id, missing)
        except Exception:
            logger.exception("Failed to seed journal while resuming turn %s", turn_id)


__all__ = ["TurnResumer"]
