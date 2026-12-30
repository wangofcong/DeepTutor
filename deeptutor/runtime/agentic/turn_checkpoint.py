"""Round-boundary checkpoints that make an agentic turn resumable.

A crashed-and-retried turn currently re-runs from round 0, wasting every
completed round. This store snapshots the loop's conversation **after each
round's tool side effects have settled** (i.e. before the next round's model
call), so a later attempt of the same turn can continue where it stopped
instead of starting over.

Discipline mirrors the durable-turn DONE rule: the checkpoint is written at
a boundary where nothing is in flight — the previous round's tools are
dispatched and settled (the side-effect ledger has them), and the next model
call has not begun. A crash between the boundary and the next round loses
nothing that the checkpoint does not already contain.

Storage is a small WAL SQLite file in the user data dir, next to the
side-effect ledger. Payload size is capped: once the conversation outgrows
the cap the checkpoint is recorded without its messages (``messages=None``),
which marks the turn as *observed but not resumable* — recovery falls back
to today's fail-and-retry behavior instead of corrupting the loop.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Capabilities whose loop resume is supported. Recovery consults this set
#: before attempting to continue a turn from its checkpoint; others keep the
#: existing fail-and-retry behavior.
RESUMABLE_CAPABILITIES = frozenset({"chat"})

#: Serialized conversation cap. Beyond it the checkpoint stays observable but
#: loses its messages, so resume is declined rather than restoring a truncated
#: conversation that would hallucinate continuity.
_MAX_CHECKPOINT_BYTES = 1_000_000

_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class TurnCheckpoint:
    turn_id: str
    capability: str
    stage: str
    completed_rounds: int
    tool_steps: int
    tool_call_ids: tuple[str, ...]
    usage: dict[str, Any] = field(default_factory=dict)
    context_digest: str = ""
    scheduler: str = ""
    # ``None`` means "recorded, but too large to restore" — never resume.
    messages: list[dict[str, Any]] | None = None
    # The normalized turn request, needed to rebuild the execution context.
    # ``None`` means the same as for ``messages``.
    turn_payload: dict[str, Any] | None = None
    checkpoint_boundary: int = 0
    updated_at: float = 0.0


def context_digest(
    *,
    session_id: str = "",
    capability: str = "",
    user_message: str = "",
) -> str:
    """Fingerprint the logical turn identity a checkpoint belongs to.

    A checkpoint restored into a different conversation, capability, or
    prompt would silently continue someone else's answer, so resume
    validates this digest before trusting anything else in the payload.
    """
    seed = json.dumps(
        [str(session_id or ""), str(capability or ""), str(user_message or "")],
        ensure_ascii=False,
    )
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


class TurnCheckpointStore:
    """One SQLite file per user data dir."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)
        self._ready = False

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_schema_sync(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS turn_checkpoints (
                    turn_id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    worker_id TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL
                )
                """
            )

    def _ensure_schema(self) -> None:
        if not self._ready:
            self._ensure_schema_sync()
            self._ready = True

    def _save_sync(self, checkpoint: TurnCheckpoint, worker_id: str) -> None:
        payload = {
            "schema": _SCHEMA_VERSION,
            "capability": checkpoint.capability,
            "stage": checkpoint.stage,
            "completed_rounds": checkpoint.completed_rounds,
            "tool_steps": checkpoint.tool_steps,
            "tool_call_ids": list(checkpoint.tool_call_ids),
            "usage": checkpoint.usage,
            "context_digest": checkpoint.context_digest,
            "scheduler": checkpoint.scheduler,
            "checkpoint_boundary": checkpoint.checkpoint_boundary,
        }
        if checkpoint.messages is not None:
            payload["messages"] = checkpoint.messages
        if checkpoint.turn_payload is not None:
            payload["turn_payload"] = checkpoint.turn_payload
        text = json.dumps(payload, ensure_ascii=False, default=str)
        if len(text.encode("utf-8")) > _MAX_CHECKPOINT_BYTES:
            # Drop the conversation, keep the observation. The digest and
            # counters still say "rounds were completed and lost" — recovery
            # must not treat this as a resumable turn.
            payload.pop("messages", None)
            payload["checkpoint_boundary"] = 0
            text = json.dumps(payload, ensure_ascii=False, default=str)
        if len(text.encode("utf-8")) > _MAX_CHECKPOINT_BYTES:
            # A giant turn payload (inline attachments) is not restorable
            # either; keep only the counters.
            payload.pop("turn_payload", None)
            text = json.dumps(payload, ensure_ascii=False, default=str)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO turn_checkpoints
                    (turn_id, payload, worker_id, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (checkpoint.turn_id, text, worker_id, time.time()),
            )

    def save_sync(self, checkpoint: TurnCheckpoint, worker_id: str = "") -> None:
        self._ensure_schema()
        self._save_sync(checkpoint, worker_id)

    async def save(self, checkpoint: TurnCheckpoint, worker_id: str = "") -> None:
        await asyncio.to_thread(self.save_sync, checkpoint, worker_id)

    def _row_to_checkpoint(self, row: sqlite3.Row | None) -> TurnCheckpoint | None:
        if row is None:
            return None
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            return None
        messages = payload.get("messages")
        if not isinstance(messages, list):
            messages = None
        turn_payload = payload.get("turn_payload")
        if not isinstance(turn_payload, dict):
            turn_payload = None
        return TurnCheckpoint(
            turn_id=str(row["turn_id"]),
            capability=str(payload.get("capability") or ""),
            stage=str(payload.get("stage") or ""),
            completed_rounds=int(payload.get("completed_rounds") or 0),
            tool_steps=int(payload.get("tool_steps") or 0),
            tool_call_ids=tuple(str(c) for c in payload.get("tool_call_ids") or []),
            usage=dict(payload.get("usage") or {}),
            context_digest=str(payload.get("context_digest") or ""),
            scheduler=str(payload.get("scheduler") or ""),
            messages=messages,
            turn_payload=turn_payload,
            checkpoint_boundary=int(payload.get("checkpoint_boundary") or 0),
            updated_at=float(row["updated_at"] or 0.0),
        )

    def load_sync(self, turn_id: str) -> TurnCheckpoint | None:
        self._ensure_schema()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM turn_checkpoints WHERE turn_id = ?", (str(turn_id or ""),)
            ).fetchone()
        return self._row_to_checkpoint(row)

    async def load(self, turn_id: str) -> TurnCheckpoint | None:
        return await asyncio.to_thread(self.load_sync, str(turn_id or ""))

    def clear_sync(self, turn_id: str) -> None:
        try:
            self._ensure_schema()
            with self._connect() as conn:
                conn.execute(
                    "DELETE FROM turn_checkpoints WHERE turn_id = ?", (str(turn_id or ""),)
                )
        except sqlite3.Error:
            logger.warning("Failed to clear checkpoint for turn %s", turn_id, exc_info=True)

    async def clear(self, turn_id: str) -> None:
        await asyncio.to_thread(self.clear_sync, str(turn_id or ""))


_CHECKPOINT_STORES: dict[str, TurnCheckpointStore] = {}


def turn_checkpoint_store(user_data_dir: Path | None = None) -> TurnCheckpointStore:
    """Process-wide checkpoint store for the current user's data dir."""
    if user_data_dir is None:
        from deeptutor.services.path_service import get_path_service

        user_data_dir = get_path_service().user_data_dir
    key = str(Path(user_data_dir).resolve())
    store = _CHECKPOINT_STORES.get(key)
    if store is None:
        store = TurnCheckpointStore(Path(key) / "harness_state" / "turn_checkpoints.db")
        _CHECKPOINT_STORES[key] = store
    return store


async def record_round_checkpoint(
    *,
    turn_id: str,
    capability: str,
    stage: str,
    completed_rounds: int,
    tool_steps: int,
    tool_call_ids: list[str],
    usage: dict[str, Any] | None,
    digest: str,
    scheduler: str,
    messages: list[dict[str, Any]],
    checkpoint_boundary: int,
    turn_payload: dict[str, Any] | None = None,
    store: TurnCheckpointStore | None = None,
    worker_id: str = "",
) -> None:
    """Snapshot the loop at a round boundary. Best-effort, never raises.

    A broken checkpoint store must never break a working turn — the
    checkpoint is an optimization over fail-and-retry, not a correctness
    requirement of it. The write (JSON-serializing a conversation that can
    reach the size cap) runs off the event loop thread.
    """
    turn_id = str(turn_id or "").strip()
    if not turn_id:
        return
    checkpoint = TurnCheckpoint(
        turn_id=turn_id,
        capability=str(capability or ""),
        stage=str(stage or ""),
        completed_rounds=max(0, int(completed_rounds)),
        tool_steps=max(0, int(tool_steps)),
        tool_call_ids=tuple(str(c) for c in tool_call_ids[-1_000:]),
        usage=dict(usage or {}),
        context_digest=str(digest or ""),
        scheduler=str(scheduler or ""),
        messages=list(messages),
        turn_payload=dict(turn_payload) if isinstance(turn_payload, dict) else None,
        checkpoint_boundary=max(0, int(checkpoint_boundary)),
    )
    try:
        await asyncio.to_thread(
            (store or turn_checkpoint_store()).save_sync, checkpoint, worker_id
        )
    except Exception:
        logger.warning("Failed to write round checkpoint for turn %s", turn_id, exc_info=True)


def load_resumable_checkpoint(
    turn_id: str,
    *,
    capability: str,
    session_id: str,
    user_message: str,
    store: TurnCheckpointStore | None = None,
) -> TurnCheckpoint | None:
    """Load the checkpoint for a turn re-execution, or ``None`` to start fresh.

    Every gate must pass: the capability is resumable, the recorded digest
    matches the re-executed context, and the payload still carries its
    conversation. Any miss falls back to the fail-and-retry behavior.
    """
    turn_id = str(turn_id or "").strip()
    capability = str(capability or "")
    if not turn_id or capability not in RESUMABLE_CAPABILITIES:
        return None
    try:
        checkpoint = (store or turn_checkpoint_store()).load_sync(turn_id)
    except Exception:
        logger.warning("Failed to read checkpoint for turn %s", turn_id, exc_info=True)
        return None
    if (
        checkpoint is None
        or checkpoint.messages is None
        or checkpoint.turn_payload is None
        or checkpoint.completed_rounds <= 0
    ):
        return None
    if checkpoint.context_digest != context_digest(
        session_id=session_id, capability=capability, user_message=user_message
    ):
        return None
    return checkpoint


__all__ = [
    "RESUMABLE_CAPABILITIES",
    "TurnCheckpoint",
    "TurnCheckpointStore",
    "context_digest",
    "load_resumable_checkpoint",
    "record_round_checkpoint",
    "turn_checkpoint_store",
]
