"""Idempotency ledger for side-effectful tool calls.

A crashed-and-retried turn must not re-send a partner message, re-run an
exec, or re-register a cron job. This ledger records each side-effecting
call under ``(turn_id, tool_call_id)`` **before** the tool runs, so a later
attempt of the same turn can tell "already executed" apart from "never ran".

Policy (at-most-once for the recorded call):

- no record        → claim it, execute, record the result
- ``done``         → return the recorded result, never re-execute
- ``claimed`` by the *same process* → execute (the in-process retry path:
  a timed-out call being retried under its own retry policy is intentional)
- ``claimed`` by a *previous* process → skip with a stub result; the call
  may or may not have taken effect, and re-running it risks duplicating the
  side effect. The stub text tells the model exactly that so it can adapt
  (e.g. re-issue the call under a fresh id).
- ``failed``       → execute (a clean raise usually means nothing happened;
  within-process retry semantics are preserved)

Read-only tools are never recorded — re-running them is harmless. Storage is
a small WAL SQLite file in the user data dir: the ledger guards retries that
land on the same deployment, which is precisely the regenerate/resume case.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Whole-name matches. Only calls whose *effect* is the risk are listed;
#: everything else (search, retrieval, reads) re-runs safely.
SIDE_EFFECT_TOOL_NAMES = frozenset({"exec", "cron", "workspace_export"})
#: Deferred MCP/CLI tools are namespaced ``mcp_<server>_<tool>`` / ``cli_<app>``
#: and can write on the remote side, so they are all treated as side-effecting.
SIDE_EFFECT_TOOL_PREFIXES = ("mcp_", "cli_")

#: Bound on the result text stored for reuse — oversized tool output is
#: spilled to artifacts upstream, and a reuse stub never needs more.
_MAX_RECORDED_RESULT_CHARS = 100_000

#: Process identity: stable within one process, different after every restart
#: or worker handoff. A claim held by another identity is treated as
#: "previous attempt, outcome unknown".
PROCESS_IDENTITY = f"{socket.gethostname()}:{os.getpid()}:{time.time():.0f}"


def is_side_effect_tool(tool_name: str) -> bool:
    name = str(tool_name or "")
    return name in SIDE_EFFECT_TOOL_NAMES or name.startswith(SIDE_EFFECT_TOOL_PREFIXES)


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    turn_id: str
    tool_call_id: str
    tool_name: str
    state: str  # claimed | done | failed
    worker_id: str
    result_text: str
    success: bool


class SideEffectLedger:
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
                CREATE TABLE IF NOT EXISTS tool_side_effects (
                    turn_id TEXT NOT NULL,
                    tool_call_id TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    state TEXT NOT NULL,
                    worker_id TEXT NOT NULL,
                    result_text TEXT NOT NULL DEFAULT '',
                    success INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (turn_id, tool_call_id)
                )
                """
            )

    def _ensure_schema(self) -> None:
        if not self._ready:
            self._ensure_schema_sync()
            self._ready = True

    async def lookup(self, turn_id: str, tool_call_id: str) -> LedgerEntry | None:
        def _sync() -> LedgerEntry | None:
            self._ensure_schema()
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM tool_side_effects WHERE turn_id = ? AND tool_call_id = ?",
                    (turn_id, tool_call_id),
                ).fetchone()
            if row is None:
                return None
            return LedgerEntry(
                turn_id=row["turn_id"],
                tool_call_id=row["tool_call_id"],
                tool_name=row["tool_name"],
                state=row["state"],
                worker_id=row["worker_id"],
                result_text=row["result_text"],
                success=bool(row["success"]),
            )

        return await asyncio.to_thread(_sync)

    async def claim(
        self, turn_id: str, tool_call_id: str, tool_name: str
    ) -> LedgerEntry | None:
        """Record that this process is about to execute the call.

        Returns ``None`` when the claim was taken (caller must execute).
        Returns the existing entry when one is present (caller must honor it).
        """

        def _sync() -> LedgerEntry | None:
            self._ensure_schema()
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO tool_side_effects
                        (turn_id, tool_call_id, tool_name, state, worker_id,
                         result_text, success, updated_at)
                    VALUES (?, ?, ?, 'claimed', ?, '', 0, ?)
                    """,
                    (turn_id, tool_call_id, tool_name, PROCESS_IDENTITY, time.time()),
                )
                row = conn.execute(
                    "SELECT * FROM tool_side_effects WHERE turn_id = ? AND tool_call_id = ?",
                    (turn_id, tool_call_id),
                ).fetchone()
            if row is None:  # pragma: no cover - defensive
                return None
            if row["state"] == "done":
                # Already executed — replay regardless of which process ran it.
                return LedgerEntry(
                    turn_id=row["turn_id"],
                    tool_call_id=row["tool_call_id"],
                    tool_name=row["tool_name"],
                    state=row["state"],
                    worker_id=row["worker_id"],
                    result_text=row["result_text"],
                    success=bool(row["success"]),
                )
            if row["worker_id"] == PROCESS_IDENTITY:
                # Our own claim: a fresh insert, a same-process retry of a
                # timed-out call, or a re-entry after our own clean failure.
                return None
            return LedgerEntry(
                turn_id=row["turn_id"],
                tool_call_id=row["tool_call_id"],
                tool_name=row["tool_name"],
                state=row["state"],
                worker_id=row["worker_id"],
                result_text=row["result_text"],
                success=bool(row["success"]),
            )

        return await asyncio.to_thread(_sync)

    async def record_done(
        self, turn_id: str, tool_call_id: str, tool_name: str, *, result_text: str, success: bool
    ) -> None:
        def _sync() -> None:
            self._ensure_schema()
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE tool_side_effects
                    SET state = 'done', result_text = ?, success = ?, updated_at = ?
                    WHERE turn_id = ? AND tool_call_id = ?
                    """,
                    (
                        (result_text or "")[:_MAX_RECORDED_RESULT_CHARS],
                        1 if success else 0,
                        time.time(),
                        turn_id,
                        tool_call_id,
                    ),
                )

        await asyncio.to_thread(_sync)

    async def record_failed(self, turn_id: str, tool_call_id: str) -> None:
        def _sync() -> None:
            self._ensure_schema()
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE tool_side_effects
                    SET state = 'failed', updated_at = ?
                    WHERE turn_id = ? AND tool_call_id = ?
                    """,
                    (time.time(), turn_id, tool_call_id),
                )

        await asyncio.to_thread(_sync)


_LEDGERS: dict[str, SideEffectLedger] = {}


def side_effect_ledger(user_data_dir: Path | None = None) -> SideEffectLedger:
    """Process-wide ledger instance for the current user's data dir."""
    if user_data_dir is None:
        from deeptutor.services.path_service import get_path_service

        user_data_dir = get_path_service().user_data_dir
    key = str(Path(user_data_dir).resolve())
    ledger = _LEDGERS.get(key)
    if ledger is None:
        ledger = SideEffectLedger(Path(key) / "harness_state" / "tool_side_effects.db")
        _LEDGERS[key] = ledger
    return ledger


def _replay_stub(tool_name: str, entry: LedgerEntry) -> dict[str, Any]:
    """The tool result handed back when a previous attempt already ran the call.

    A ``done`` replay reads as the real result. An unknown-outcome replay must
    read as a *tool result* (not an error): the model should continue the turn,
    not trigger a failure path that might retry the call again.
    """
    if entry.state == "done":
        return {
            "result_text": entry.result_text
            or f"{tool_name} already completed in a previous attempt of this turn.",
            "success": entry.success,
            "sources": [],
            "metadata": {
                "side_effect_replay": True,
                "tool_call_id": entry.tool_call_id,
                "replay_state": "done",
            },
            "terminate_turn": False,
            "pause_for_user": None,
        }
    return {
        "result_text": (
            f"{tool_name} was already started by a previous attempt of this turn "
            f"(before a restart), so it was NOT run again to avoid duplicating "
            f"its effect. Outcome unconfirmed. If the effect is needed, re-issue "
            f"the call with a new tool_call id."
        ),
        "success": False,
        "sources": [],
        "metadata": {
            "side_effect_replay": True,
            "tool_call_id": entry.tool_call_id,
            "replay_state": entry.state,
        },
        "terminate_turn": False,
        "pause_for_user": None,
    }


async def gate_side_effect_tool(
    turn_id: str,
    tool_call_id: str,
    tool_name: str,
    *,
    ledger: SideEffectLedger | None = None,
) -> dict[str, Any] | None:
    """Consult the ledger before executing a side-effecting tool call.

    Returns a replayed tool-result dict when the call must NOT run again,
    ``None`` when the caller may proceed (a fresh claim was taken, or the
    same process is retrying its own claim).
    """
    if not is_side_effect_tool(tool_name):
        return None
    turn_id = str(turn_id or "").strip()
    tool_call_id = str(tool_call_id or "").strip()
    if not turn_id or not tool_call_id:
        # Without a stable key there is nothing to be idempotent about; run
        # as before (bare capability-invoked calls land here).
        return None
    try:
        entry = await (ledger or side_effect_ledger()).claim(turn_id, tool_call_id, tool_name)
    except Exception:
        # A broken ledger must never turn into a broken tool call; the
        # previous behavior (execute unconditionally) is the fallback.
        logger.warning("Side-effect ledger unavailable; executing without guard", exc_info=True)
        return None
    if entry is None:
        return None
    return _replay_stub(tool_name, entry)


async def settle_side_effect_tool(
    turn_id: str,
    tool_call_id: str,
    tool_name: str,
    *,
    result_text: str,
    success: bool,
    ledger: SideEffectLedger | None = None,
) -> None:
    """Record the outcome after execution. Best-effort, never raises."""
    if not is_side_effect_tool(tool_name):
        return
    if not str(turn_id or "").strip() or not str(tool_call_id or "").strip():
        return
    try:
        store = ledger or side_effect_ledger()
        if success:
            await store.record_done(
                turn_id, tool_call_id, tool_name, result_text=result_text, success=True
            )
        else:
            await store.record_failed(turn_id, tool_call_id)
    except Exception:
        logger.warning("Failed to record side-effect outcome", exc_info=True)


__all__ = [
    "LedgerEntry",
    "PROCESS_IDENTITY",
    "SIDE_EFFECT_TOOL_NAMES",
    "SIDE_EFFECT_TOOL_PREFIXES",
    "gate_side_effect_tool",
    "is_side_effect_tool",
    "settle_side_effect_tool",
    "side_effect_ledger",
]
