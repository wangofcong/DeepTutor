"""Generated behavior slice of the unified turn runtime."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Callable
import contextlib
import hashlib
import inspect
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from deeptutor.core.stream import StreamEvent, StreamEventType
from deeptutor.services.session.protocol import SessionStoreProtocol
from deeptutor.services.session.scope import store_scope

from .._turn_runtime_shared import (
    _coerce_bool,
    _LiveSubscriber,
    _TurnExecution,
)
from .inbox import TurnInbox

if TYPE_CHECKING:
    from deeptutor.runtime.coordination import RuntimeCoordinator
    from deeptutor.services.app_update import UpdateJob

logger = logging.getLogger(__name__)
_SUBSCRIPTION_POLL_SECONDS = 5.0


class TurnLifecycle:
    def __init__(
        self,
        store: SessionStoreProtocol | None = None,
        *,
        coordinator: RuntimeCoordinator | None = None,
        owner_id: str = "",
        turn_engine: Any | None = None,
    ) -> None:
        from deeptutor.services.session import get_session_store

        self.store = store or get_session_store()
        self.coordinator = coordinator
        from deeptutor.runtime.coordination.worker_identity import new_worker_id

        self.owner_id = owner_id or new_worker_id()
        if turn_engine is None:
            from deeptutor.runtime.turn_engine import get_turn_engine

            turn_engine = get_turn_engine()
        self.turn_engine = turn_engine
        scope_digest = hashlib.sha256(
            store_scope(self.store).cache_key.encode("utf-8")
        ).hexdigest()[:16]
        self._coordination_scope = scope_digest
        self._lock = asyncio.Lock()
        self._executions: dict[str, _TurnExecution] = {}
        self._accepting_turns = True
        # Per-turn reply queues used by tools that pause the agentic
        # loop (e.g. ``ask_user``). Queue is created in ``_run_turn``
        # before the orchestrator is invoked and cleaned up in the
        # ``finally`` block, so callers of ``submit_user_reply`` see
        # ``False`` for any turn that is no longer awaiting input.
        # Each entry is a dict of shape:
        #   {"text": str, "answers": list[{"questionId": str, "text": str}] | None}
        # ``text`` is always present (flat fallback for legacy callers);
        # ``answers`` carries the structured per-question replies when the
        # frontend sends the v2 ``ask_user`` shape.
        self._inboxes: dict[str, TurnInbox] = {}
        self._reply_queues: dict[str, asyncio.Queue[dict[str, Any] | None]] = {}

    async def close(self, *, drain_timeout_seconds: float = 0.0) -> None:
        """Stop accepting work and deterministically release runtime resources."""
        async with self._lock:
            self._accepting_turns = False
            executions = list(self._executions.values())
            reply_queues = list(self._reply_queues.values())
            self._reply_queues.clear()
            self._inboxes.clear()

        tasks: list[asyncio.Task[Any]] = []
        for execution in executions:
            for subscriber in list(execution.subscribers):
                with contextlib.suppress(asyncio.QueueFull):
                    subscriber.queue.put_nowait(None)
            execution.subscribers.clear()
            if execution.task is not None and not execution.task.done():
                execution.shutdown_requested = True
                tasks.append(execution.task)
        for queue in reply_queues:
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(None)
        if tasks:
            if drain_timeout_seconds > 0:
                _done, pending = await asyncio.wait(tasks, timeout=float(drain_timeout_seconds))
            else:
                pending = set(tasks)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        async with self._lock:
            self._executions.clear()

        close_store = getattr(self.store, "close", None)
        if callable(close_store):
            result = close_store()
            if inspect.isawaitable(result):
                await result

    async def has_live_execution(self, turn_id: str) -> bool:
        """Public check for whether this process still owns the turn's runner.

        Lets transport callers (e.g. the unified WS router) avoid reaching into
        ``_lock`` / ``_executions`` directly.
        """
        return await self._has_live_execution(turn_id)

    async def has_live_executions(self) -> bool:
        """Return whether any turn is still owned by this process.

        Managed application updates use this coarse process-level signal before
        stopping the server. Placeholders without a task still count as live:
        they represent turns paused between setup and execution or awaiting a
        resume path, and interrupting either would lose learner-visible work.
        """
        async with self._lock:
            return any(
                execution.task is None or not execution.task.done()
                for execution in self._executions.values()
            )

    async def reserve_managed_update(
        self,
        reserve: Callable[[], UpdateJob],
    ) -> UpdateJob | None:
        """Atomically reserve an update only while this process is idle.

        The same lock publishes new turn ownership. Once ``reserve`` creates
        the durable update marker, later turns are rejected until the launcher
        replaces this process. A failed handoff removes that marker, allowing
        the next turn request to thaw the runtime automatically.
        """
        async with self._lock:
            if any(
                execution.task is None or not execution.task.done()
                for execution in self._executions.values()
            ):
                return None
            job = reserve()
            self._accepting_turns = False
            return job

    @staticmethod
    def _managed_update_is_active() -> bool:
        from deeptutor.services.app_update import UpdateJobStore, update_store_root

        store = UpdateJobStore(update_store_root())
        try:
            job = store.load()
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            return False
        return store.active_path.exists() and job.status in {
            "pending",
            "handoff",
            "running",
            "restarting",
        }

    def _turns_blocked_for_update_locked(self) -> bool:
        if self._accepting_turns:
            return False
        if not self._managed_update_is_active():
            self._accepting_turns = True
            return False
        return True

    async def _ensure_accepting_turns(self) -> None:
        async with self._lock:
            if self._turns_blocked_for_update_locked():
                raise RuntimeError(
                    "DeepTutor is preparing an update; try again after it reconnects"
                )

    async def _has_live_execution(self, turn_id: str) -> bool:
        """Whether this process still owns the turn's in-memory runner."""
        async with self._lock:
            execution = self._executions.get(turn_id)
            if execution is None:
                return False
            # Some tests and pause/resubscribe paths create an execution
            # placeholder without a task. Treat its presence as live so we do
            # not falsely fail a turn that is still owned by this process.
            return execution.task is None or not execution.task.done()

    async def _transition_execution(
        self,
        execution: _TurnExecution,
        status: str,
        error: str = "",
        *,
        failure_code: str = "",
        retryable: bool = False,
    ) -> bool:
        # A turn parked on ``ask_user`` sits at ``waiting_input``, and the
        # waiter's ``finally`` fires its restore to ``running`` through
        # ``asyncio.shield`` — fire-and-forget, so on a cancellation it races
        # this write and loses about as often as it wins. A terminal write
        # that accepts only ``running`` therefore no-ops on exactly the turns
        # a learner stopped mid-question: no terminal row, no ``done`` event,
        # and a durable ``waiting_input`` row that ``_begin_turn_sync`` counts
        # as active — every later message in that session is refused with
        # "Session already has an active turn" (#1297, #1359). Both are live
        # states owned by this execution, so both are valid predecessors of
        # its terminal state; the fencing token is what proves ownership, and
        # it is unchanged.
        fencing_token = execution.lease.fencing_token if execution.lease is not None else None
        for expected in ("running", "waiting_input"):
            if await self.store.transition_turn(
                execution.turn_id,
                status,
                expected_status=expected,
                fencing_token=fencing_token,
                error=error,
                failure_code=failure_code,
                retryable=retryable,
            ):
                self._schedule_turn_terminal_push(execution, status)
                return True
        return False

    def _schedule_turn_terminal_push(self, execution: _TurnExecution, status: str) -> None:
        """Web push for turns that reached a terminal state with nobody watching.

        A live process-local subscriber means the client is on the stream and
        surfaces completion itself; push covers the backgrounded tab / closed
        page / phone-lock-screen case. Strictly fire-and-forget: a push
        failure must never touch the terminal transition that already
        committed, so every error is contained inside the spawned task.
        """
        if status not in {"completed", "failed"}:
            return
        if getattr(execution, "subscribers", None):
            return
        try:
            task = asyncio.create_task(self._push_turn_terminal(execution, status))
        except Exception:
            logger.debug("Turn-terminal push could not be scheduled", exc_info=True)
            return
        # Contain the "task never awaited / garbage collected" noise path: the
        # coroutine itself swallows all exceptions, so an empty callback only
        # prevents GC warnings.
        task.add_done_callback(lambda _t: None)

    async def _push_turn_terminal(self, execution: _TurnExecution, status: str) -> None:
        try:
            from deeptutor.services.path_service import get_path_service
            from deeptutor.services.push.service import notify_turn_terminal

            user_data_dir = get_path_service().user_data_dir
            session = None
            with contextlib.suppress(Exception):
                session = await self.store.get_session(execution.session_id)
            label = str((session or {}).get("title") or "").strip() or "DeepTutor"
            if status == "completed":
                title = "✅ DeepTutor"
            else:
                title = "⚠️ DeepTutor"
            body = f"{execution.capability} · {label}"
            await notify_turn_terminal(
                user_data_dir,
                title=title,
                body=body,
                url=f"/chat/{execution.session_id}",
                tag=f"turn:{execution.turn_id}",
            )
        except Exception:
            logger.debug("Turn-terminal push skipped", exc_info=True)

    async def _coordinate_execution(self, execution: _TurnExecution) -> None:
        """Renew ownership and consume commands addressed to this worker."""
        if self.coordinator is None or execution.lease is None:
            return
        lease = execution.lease
        renew_interval = max(
            0.25,
            min(10.0, float(getattr(self.coordinator, "lease_ttl_seconds", 30.0)) / 3),
        )
        renew_at = time.monotonic() + renew_interval
        command_cursor = "0-0"
        try:
            while execution.task is None or not execution.task.done():
                commands = await self.coordinator.read_commands(
                    execution.turn_id, after_id=command_cursor
                )
                for command_cursor, command in commands:
                    if command.kind == "cancel":
                        if execution.task is not None:
                            execution.task.cancel()
                        return
                    if command.kind == "submit_user_reply":
                        delivered = await self.submit_user_reply(
                            execution.turn_id,
                            text=command.payload.get("text"),
                            answers=command.payload.get("answers"),
                        )
                        if not delivered:
                            turn = await self.store.get_turn(execution.turn_id)
                            persisted_status = str((turn or {}).get("status") or "")
                            logger.warning(
                                "submit_user_reply command %s for turn %s was "
                                "accepted (lease owner=%s) but not delivered: no "
                                "waiter is registered (persisted status=%s)",
                                command.command_id,
                                execution.turn_id,
                                lease.owner_id,
                                persisted_status or "unknown",
                            )
                            if persisted_status == "waiting_input":
                                # The owner lease is alive, but the execution
                                # that owned the ask_user waiter is not. A
                                # queued command can never reach a queue that
                                # no longer exists, so the false-positive ACK
                                # must be followed by a terminal stream; the
                                # cancellation path persists error+done and
                                # frees the session for the next turn.
                                if execution.task is not None and not execution.task.done():
                                    execution.task.cancel()
                                return
                    elif command.kind == "user_input":
                        self.deliver_user_input(
                            execution.turn_id,
                            command.command_id,
                            str(command.payload.get("content") or ""),
                            withdraw=str(command.payload.get("withdraw") or "") or None,
                        )
                if time.monotonic() >= renew_at:
                    renewed = await self.coordinator.renew_turn(lease)
                    if renewed is None:
                        execution.lease_lost = True
                        if execution.task is not None:
                            execution.task.cancel()
                        return
                    lease = renewed
                    execution.lease = renewed
                    renew_at = time.monotonic() + renew_interval
                await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Continuing without a provable lease risks split-brain. Stop the
            # Python coroutine; the leader recovery service writes the durable
            # retryable failure after Redis becomes available again.
            execution.lease_lost = True
            if execution.task is not None:
                execution.task.cancel()

    async def cancel_turn(self, turn_id: str) -> bool:
        async with self._lock:
            execution = self._executions.get(turn_id)
        if execution is None or execution.task is None or execution.task.done():
            if self.coordinator is not None:
                return False
            turn = await self.store.get_turn(turn_id)
            if turn is None or turn.get("status") != "running":
                return False
            await self.store.update_turn_status(turn_id, "cancelled", "Turn cancelled")
            return True
        execution.task.cancel()
        # Wait for the task to finish so its finally block (including save)
        # completes before the caller proceeds.
        try:
            await execution.task
        except asyncio.CancelledError:
            pass
        return True

    def deliver_user_input(
        self,
        turn_id: str,
        command_id: str,
        content: str,
        *,
        withdraw: str | None = None,
    ) -> bool:
        """Put a message sent mid-turn in the turn's inbox, or take one back.

        ``False`` when the turn has no inbox (it already ended); the client
        still holds the message and sends it as the next turn.
        """
        inbox = self._inboxes.get(turn_id)
        if inbox is None:
            return False
        if withdraw:
            inbox.withdraw(withdraw)
        else:
            inbox.put(command_id, content)
        return True

    async def submit_user_reply(
        self,
        turn_id: str,
        text: str | None = None,
        *,
        answers: list[dict[str, Any]] | None = None,
    ) -> bool:
        """Deliver a user reply to a turn that's paused on ``ask_user``.

        Returns ``True`` if the turn was waiting and the reply was
        accepted; ``False`` if no waiter is registered (turn finished,
        was cancelled, or the model never asked).

        Accepts either ``text`` (single free-form reply, legacy single-
        question shape) or ``answers`` (list of ``{questionId, text}``
        pairs, v2 multi-question shape). Both may be passed; the
        consumer prefers structured ``answers`` when present and falls
        back to ``text`` for the legacy case. The payload is enqueued —
        the pipeline's ``await waiter()`` call unblocks on the next
        event-loop tick and substitutes the reply into the matching
        ``role=tool`` message.
        """
        queue = self._reply_queues.get(turn_id)
        if queue is None:
            return False
        payload: dict[str, Any] = {"text": text or "", "answers": answers}
        await queue.put(payload)
        return True

    _BACKLOG_PAGE_SIZE = 500

    async def _paged_backlog(
        self, turn_id: str, after_seq: int, *, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """Fetch persisted events in bounded pages instead of one query.

        ``limit`` keeps only the highest-seq ``limit`` events (tail mode).
        Stores without native paging fall back to paging here, so memory
        stays bounded either way.
        """
        if limit is not None and limit <= 0:
            return []
        if limit is not None:
            tail_getter = getattr(self.store, "get_turn_events_tail", None)
            if callable(tail_getter):
                return list(await tail_getter(turn_id, limit))
            kept: deque[dict[str, Any]] = deque(maxlen=limit)
            after = max(0, int(after_seq))
            while True:
                page = await self.store.get_turn_events(
                    turn_id, after_seq=after, limit=self._BACKLOG_PAGE_SIZE
                )
                if not page:
                    break
                kept.extend(page)
                after = max(int(item.get("seq") or 0) for item in page)
                if len(page) < self._BACKLOG_PAGE_SIZE:
                    break
            return list(kept)
        events: list[dict[str, Any]] = []
        after = max(0, int(after_seq))
        while True:
            page = await self.store.get_turn_events(
                turn_id, after_seq=after, limit=self._BACKLOG_PAGE_SIZE
            )
            if not page:
                break
            events.extend(page)
            after = max(int(item.get("seq") or 0) for item in page)
            if len(page) < self._BACKLOG_PAGE_SIZE:
                break
        return events

    async def subscribe_turn(
        self,
        turn_id: str,
        after_seq: int = 0,
        *,
        tail_limit: int | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        backlog = await self._paged_backlog(turn_id, after_seq, limit=tail_limit)
        last_seq = after_seq
        # Track whether we ever yielded a terminal event (DONE) — if the live
        # queue ends WITHOUT one (e.g. a transient send-side stall on
        # ``safe_send`` swallowed it), we synthesise one before returning so
        # the frontend's ``isStreaming`` state clears immediately rather than
        # waiting on the 45s heartbeat-timeout + reconnect catchup path.
        done_yielded = False
        terminal_error_yielded = False

        def _track(item: dict[str, Any]) -> dict[str, Any]:
            nonlocal done_yielded, terminal_error_yielded
            if str(item.get("type") or "") == "done":
                done_yielded = True
            if str(item.get("type") or "") == "error" and (item.get("metadata") or {}).get(
                "turn_terminal"
            ):
                terminal_error_yielded = True
            return item

        for item in backlog:
            last_seq = max(last_seq, int(item.get("seq") or 0))
            yield _track(item)

        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        subscriber = _LiveSubscriber(queue=queue)
        execution: _TurnExecution | None = None
        live_backlog: list[dict[str, Any]] = []
        persisted_high_seq = 0
        async with self._lock:
            execution = self._executions.get(turn_id)
            if execution is not None:
                execution.subscribers.append(subscriber)
                live_backlog = [
                    item for item in execution.events if int(item.get("seq") or 0) > last_seq
                ]
                persisted_high_seq = execution.persisted_high_seq

        # The in-memory journal only keeps the not-yet-persisted tail (memory
        # cap). Everything published before we registered that is already
        # durable is recovered from the store; the snapshot above covers the
        # un-persisted remainder, and seq dedupe merges the two.
        if execution is not None and last_seq < persisted_high_seq:
            for item in await self.store.get_turn_events(turn_id, after_seq=last_seq):
                seq = int(item.get("seq") or 0)
                if seq <= last_seq:
                    continue
                last_seq = seq
                yield _track(item)

        for item in live_backlog:
            seq = int(item.get("seq") or 0)
            if seq <= last_seq:
                continue
            last_seq = seq
            yield _track(item)

        catchup = []
        if execution is None:
            catchup = await self.store.get_turn_events(turn_id, after_seq=last_seq)
        for item in catchup:
            seq = int(item.get("seq") or 0)
            if seq <= last_seq:
                continue
            last_seq = seq
            yield _track(item)

        turn = await self.store.get_turn(turn_id)
        if execution is None:
            if turn is None or turn.get("status") != "running":
                # Turn already finished and we didn't see a DONE in any of the
                # persisted history above — synthesise one so the caller can
                # still close out its streaming state cleanly.
                if not done_yielded:
                    if (
                        not terminal_error_yielded
                        and turn is not None
                        and str(turn.get("status") or "") == "failed"
                    ):
                        error_event = self._synthesize_error_event(
                            turn_id,
                            turn,
                            seq=last_seq + 1,
                        )
                        if error_event is not None:
                            yield error_event
                            last_seq += 1
                    yield self._synthesize_done_event(
                        turn_id,
                        turn,
                        seq=last_seq + 1,
                    )
                return
            # A running turn may be owned by another worker, including one
            # whose lease is about to be recovered. Keep watching persisted
            # events so recovery can reach this subscriber without requiring
            # the browser to reconnect after its long idle timeout.
        queue_drained = False
        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=_SUBSCRIPTION_POLL_SECONDS)
                except TimeoutError:
                    # A dead producer cannot put a sentinel on its old local
                    # queue. Reconcile against the durable turn, including a
                    # recovery worker's terminal events, while the socket is
                    # still open (#1570).
                    for persisted in await self.store.get_turn_events(turn_id, after_seq=last_seq):
                        seq = int(persisted.get("seq") or 0)
                        if seq <= last_seq:
                            continue
                        last_seq = seq
                        yield _track(persisted)
                    persisted_turn = await self.store.get_turn(turn_id)
                    if persisted_turn is None or str(persisted_turn.get("status") or "") in {
                        "failed",
                        "cancelled",
                        "completed",
                    }:
                        if not done_yielded:
                            if (
                                not terminal_error_yielded
                                and persisted_turn is not None
                                and persisted_turn.get("status") == "failed"
                            ):
                                error_event = self._synthesize_error_event(
                                    turn_id, persisted_turn, seq=last_seq + 1
                                )
                                if error_event is not None:
                                    yield error_event
                                    last_seq += 1
                            yield self._synthesize_done_event(
                                turn_id, persisted_turn, seq=last_seq + 1
                            )
                        break
                    continue
                if item is None:
                    queue_drained = True
                    break
                seq = int(item.get("seq") or 0)
                if seq <= last_seq:
                    continue
                last_seq = seq
                yield _track(item)
        finally:
            async with self._lock:
                execution = self._executions.get(turn_id)
                if execution is not None:
                    execution.subscribers = [
                        sub for sub in execution.subscribers if sub is not subscriber
                    ]
            # Safety net: if we drained the live queue (None sentinel arrived)
            # without ever yielding a DONE, the turn is over server-side but
            # the frontend wouldn't know. Read the persisted turn status one
            # more time and synthesise a terminal DONE only for genuinely
            # terminal turns so ``isStreaming`` clears without waiting on
            # the heartbeat-reconnect fallback. A running turn may be paused
            # on ``ask_user`` or may have had this subscription replaced; in
            # that case a synthetic DONE would falsely mark the turn
            # completed while the backend is still awaiting input.
            # Only a producer sentinel proves that this live stream drained.
            # Cancelling this generator is how the WS router replaces a
            # subscription during resume; synthesising from that cancellation
            # races the replacement and emits a second terminal event.
            if queue_drained and not done_yielded:
                final_turn = await self.store.get_turn(turn_id)
                final_status = str((final_turn or {}).get("status") or "").strip()
                if final_turn is None or final_status in {"failed", "cancelled", "completed"}:
                    yield self._synthesize_done_event(
                        turn_id,
                        final_turn,
                        seq=last_seq + 1,
                    )

    @staticmethod
    def _synthesize_done_event(
        turn_id: str,
        turn: dict[str, Any] | None,
        *,
        seq: int,
    ) -> dict[str, Any]:
        """Build a DONE event payload from the persisted turn status.

        Used as a recovery path when ``subscribe_turn`` finishes without
        ever observing a live or persisted DONE event for a turn that has
        nonetheless terminated server-side. Mirrors the shape of the
        events the runtime would normally publish so the frontend doesn't
        need a special code path to consume it.
        """
        status = "completed"
        error: str | None = None
        if turn is not None:
            raw_status = str(turn.get("status") or "").strip()
            if raw_status in {"failed", "cancelled", "completed"}:
                status = raw_status
            error_text = str(turn.get("error") or "").strip()
            if error_text:
                error = error_text
        metadata: dict[str, Any] = {"status": status, "synthesized": True}
        if error:
            metadata["error"] = error
        failure_code = str((turn or {}).get("failure_code") or "")
        if failure_code:
            metadata["error_code"] = failure_code
        if _coerce_bool((turn or {}).get("retryable"), False):
            metadata["retryable"] = True
        return {
            "type": "done",
            "source": "turn_runtime",
            "stage": "",
            "content": "",
            "metadata": metadata,
            "session_id": str((turn or {}).get("session_id") or ""),
            "turn_id": turn_id,
            "seq": max(1, int(seq)),
            "timestamp": time.time(),
        }

    @staticmethod
    def _synthesize_error_event(
        turn_id: str,
        turn: dict[str, Any] | None,
        *,
        seq: int,
    ) -> dict[str, Any] | None:
        """Build a terminal ERROR event from a failed persisted turn."""
        error = str((turn or {}).get("error") or "").strip()
        if not error:
            return None
        return {
            "type": "error",
            "source": "turn_runtime",
            "stage": "",
            "content": error,
            "metadata": {
                "status": "failed",
                "synthesized": True,
                "turn_terminal": True,
                "error_code": str((turn or {}).get("failure_code") or ""),
                "retryable": _coerce_bool((turn or {}).get("retryable"), False),
            },
            "session_id": str((turn or {}).get("session_id") or ""),
            "turn_id": turn_id,
            "seq": max(1, int(seq)),
            "timestamp": time.time(),
        }

    async def subscribe_session(
        self,
        session_id: str,
        after_seq: int = 0,
    ) -> AsyncIterator[dict[str, Any]]:
        active_turn = await self.store.get_active_turn(session_id)
        if active_turn is None:
            return
        async for item in self.subscribe_turn(active_turn["id"], after_seq=after_seq):
            yield item

    async def _publish_mastery_path_change(
        self,
        execution: _TurnExecution,
        *,
        capability_name: str,
        started_on: str,
        ended_on: str,
        mastery_mode: bool = False,
    ) -> None:
        """Announce a path the turn moved onto, so the client stops lying."""
        if (
            not (capability_name == "mastery_path" or mastery_mode)
            or not ended_on
            or ended_on == started_on
        ):
            return
        await self._publish_live_event(
            execution,
            StreamEvent(
                type=StreamEventType.SESSION_META,
                source="turn_runtime",
                metadata={"mastery_path_id": ended_on},
            ),
        )

    async def _publish_mastery_mode_change(
        self,
        execution: _TurnExecution,
        *,
        started_in: str,
        ended_in: str,
    ) -> None:
        """Announce a mode the tutor switched into, so the client stops lying.

        The three mode buttons above the transcript are the learner's only sign
        of which tools the tutor may reach for. A switch the tutor made itself
        already reached the conversation's stored preference, but an open
        client would keep the old one highlighted until a reload — so the tutor
        would say "I have switched to outline mode" over a header still reading
        "Study", which is the product contradicting itself out loud.
        """
        if not ended_in or ended_in == started_in:
            return
        await self._publish_live_event(
            execution,
            StreamEvent(
                type=StreamEventType.SESSION_META,
                source="turn_runtime",
                metadata={"mastery_session_mode": ended_in},
            ),
        )

    # Tool outputs above this size spill to a workspace artifact: the event
    # keeps a preview plus a reference instead of the full text. Tool
    # results reach the model through the tool-execution message path, and
    # the persisted answer through CONTENT segments only — stream events are
    # UI/replay surface, so this is presentation-layer trimming.
    _TOOL_OUTPUT_ARTIFACT_MIN_CHARS = 16_000
    _TOOL_OUTPUT_PREVIEW_CHARS = 2_000

    async def _spill_event_artifact(
        self,
        execution: _TurnExecution,
        event: StreamEvent,
        text: str,
        *,
        suffix: str = ".txt",
    ) -> str | None:
        """Persist oversized event text under the turn's public outputs.

        Returns the ``/files/outputs`` URL, or ``None`` when spilling is not
        possible (then the caller keeps the full text — trimming must never
        lose data outright).
        """
        import hashlib as _hashlib
        from urllib.parse import quote

        from deeptutor.services.path_service import get_path_service
        from deeptutor.services.workspace.context import workspace_url

        try:
            digest = _hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:12]
            call_id = str((event.metadata or {}).get("call_id") or "output")
            safe_call = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in call_id)[:64]
            relative = (
                f"turn-artifacts/{execution.turn_id}/"
                f"{event.type.value}-{safe_call}-{digest}{suffix}"
            )
            root = get_path_service().get_public_outputs_root()
            target = (root / relative).resolve()
            if not str(target).startswith(str(root.resolve())):
                return None
            await asyncio.to_thread(target.parent.mkdir, 0o755, True, True)
            await asyncio.to_thread(target.write_text, text, "utf-8")
            return workspace_url("/files/outputs/" + quote(relative, safe="/"))
        except Exception:
            logger.warning(
                "Failed to spill large %s payload for turn %s",
                event.type.value,
                execution.turn_id,
                exc_info=True,
            )
            return None

    async def _shrink_large_event(
        self, execution: _TurnExecution, event: StreamEvent
    ) -> StreamEvent:
        """Replace oversized tool output text with a preview + artifact ref.

        The reference rides in ``metadata.tool_metadata.artifacts`` so the
        existing attachment-card pipeline renders an openable card and the
        executor dedupes/persists it like any other artifact.
        """
        if event.type not in {StreamEventType.TOOL_RESULT, StreamEventType.OBSERVATION}:
            return event
        content = event.content or ""
        if len(content) < self._TOOL_OUTPUT_ARTIFACT_MIN_CHARS:
            return event
        url = await self._spill_event_artifact(execution, event, content)
        if url is None:
            return event
        preview = content[: self._TOOL_OUTPUT_PREVIEW_CHARS]
        event.content = (
            f"{preview}\n\n[… output truncated: {len(content)} chars, "
            f"full text stored as artifact {url} …]"
        )
        metadata = event.metadata if isinstance(event.metadata, dict) else {}
        tool_metadata = metadata.get("tool_metadata")
        if not isinstance(tool_metadata, dict):
            tool_metadata = {}
            metadata["tool_metadata"] = tool_metadata
        artifacts = tool_metadata.get("artifacts")
        if not isinstance(artifacts, list):
            artifacts = []
            tool_metadata["artifacts"] = artifacts
        artifacts.append(
            {
                "filename": f"{event.type.value}-output.txt",
                "url": url,
                "mime_type": "text/plain",
                "size_bytes": len(content),
                "truncated_source": True,
            }
        )
        return event

    async def _publish_live_event(
        self,
        execution: _TurnExecution,
        event: StreamEvent,
    ) -> dict[str, Any]:
        event = await self._shrink_large_event(execution, event)
        if event.type == StreamEventType.DONE:
            from deeptutor.services.llm.metrics import current_usage

            collector = current_usage.get()
            if collector is not None and collector.turn_id == execution.turn_id:
                if summary := collector.summary():
                    event.metadata = {**event.metadata, "usage_summary": summary}
            if not event.metadata.get("status"):
                event.metadata = {**event.metadata, "status": "completed"}
        event.session_id = execution.session_id
        event.turn_id = execution.turn_id
        payload = event.to_dict()
        if self.coordinator is not None and execution.lease is not None:
            payload = await self.coordinator.publish_event(execution.turn_id, payload)
        async with self._lock:
            current = self._executions.get(execution.turn_id, execution)
            seq = int(payload.get("seq") or 0)
            if seq <= 0:
                seq = current.next_seq
                current.next_seq += 1
                if current is not execution:
                    execution.next_seq = max(execution.next_seq, current.next_seq)
            else:
                current.next_seq = max(current.next_seq, seq + 1)
                execution.next_seq = max(execution.next_seq, seq + 1)
            payload["seq"] = seq
            current.events.append(payload)
            if current is not execution:
                execution.events.append(payload)
            subscribers = list(current.subscribers)
        if event.type == StreamEventType.DONE or len(execution.events) >= 25:
            # Never expose DONE to a process-local subscriber before the
            # complete event prefix is durable. Redis subscribers already
            # read the same canonical payload from the shared journal.
            await self._flush_buffered_events(execution)
        elif execution.flush_task is None or execution.flush_task.done():
            execution.flush_task = asyncio.create_task(self._flush_live_prefix(execution))
        for subscriber in subscribers:
            with contextlib.suppress(asyncio.QueueFull):
                subscriber.queue.put_nowait(payload)
        return payload

    async def _publish_live_events(
        self,
        execution: _TurnExecution,
        events: list[StreamEvent],
    ) -> list[dict[str, Any]]:
        """Batched ``_publish_live_event`` for adjacent semantic events.

        One coordinator round trip (Redis: one Lua EVAL for the whole burst)
        instead of one per event. Terminal ``DONE`` events must go through
        :meth:`_publish_live_event` — they carry usage enrichment and force a
        synchronous durability flush — so a batch containing one falls back
        to the single-event path item by item.
        """
        if not events:
            return []
        if any(event.type == StreamEventType.DONE for event in events):
            return [
                await self._publish_live_event(execution, event) for event in events
            ]
        payloads: list[dict[str, Any]] = []
        for event in events:
            event = await self._shrink_large_event(execution, event)
            event.session_id = execution.session_id
            event.turn_id = execution.turn_id
            payloads.append(event.to_dict())
        batch_publish = (
            getattr(self.coordinator, "publish_events", None)
            if self.coordinator is not None
            else None
        )
        if batch_publish is not None and execution.lease is not None:
            published = list(await batch_publish(execution.turn_id, payloads))
        else:
            published = payloads
        async with self._lock:
            current = self._executions.get(execution.turn_id, execution)
            subscribers = list(current.subscribers)
            for payload in published:
                seq = int(payload.get("seq") or 0)
                if seq <= 0:
                    seq = current.next_seq
                    current.next_seq += 1
                else:
                    current.next_seq = max(current.next_seq, seq + 1)
                payload["seq"] = seq
                current.events.append(payload)
                if current is not execution:
                    execution.next_seq = max(execution.next_seq, current.next_seq)
                    execution.events.append(payload)
            if current is not execution:
                execution.next_seq = max(execution.next_seq, current.next_seq)
        if len(execution.events) >= 25:
            await self._flush_buffered_events(execution)
        elif execution.flush_task is None or execution.flush_task.done():
            execution.flush_task = asyncio.create_task(self._flush_live_prefix(execution))
        for payload in published:
            for subscriber in subscribers:
                with contextlib.suppress(asyncio.QueueFull):
                    subscriber.queue.put_nowait(payload)
        return published

    @staticmethod
    def _events_all_persisted(execution: _TurnExecution) -> bool:
        watermark = execution.persisted_high_seq
        return not any(
            int(item.get("seq") or 0) > watermark for item in execution.events
        )

    async def _trim_persisted_prefix(self, execution: _TurnExecution, high_seq: int) -> None:
        """Advance the durability watermark and drop the persisted prefix.

        The in-memory journal only keeps events above the watermark; late
        subscribers recover the trimmed prefix from the durable store.
        """
        high = max(execution.persisted_high_seq, int(high_seq or 0))
        async with self._lock:
            execution.persisted_high_seq = high
            if execution.events:
                execution.events[:] = [
                    item
                    for item in execution.events
                    if int(item.get("seq") or 0) > high
                ]
            current = self._executions.get(execution.turn_id)
            if current is not None and current is not execution:
                current.persisted_high_seq = max(current.persisted_high_seq, high)
                if current.events:
                    current.events[:] = [
                        item
                        for item in current.events
                        if int(item.get("seq") or 0) > high
                    ]
            execution.events_persisted = self._events_all_persisted(execution)
        execution.events_flushed = True

    async def _flush_live_prefix(self, execution: _TurnExecution) -> None:
        """Bound the crash-loss window even when the next model/tool is quiet."""
        delay = 0.25
        while True:
            await asyncio.sleep(delay)
            if execution.lease_lost:
                return
            try:
                await self._flush_buffered_events(execution)
            except Exception:
                # Keep the pending prefix and retry transient storage errors.
                # Terminal flushes still propagate failure to the turn owner.
                logger.exception("Live event persistence failed for turn %s", execution.turn_id)
                delay = min(delay * 2, 5.0)
                continue
            if self._events_all_persisted(execution):
                return
            delay = 0.25

    async def _flush_buffered_events(self, execution: _TurnExecution) -> None:
        """Persist the pending prefix, serialized with periodic and terminal writes."""
        async with execution.flush_lock:
            await self._flush_buffered_events_once(execution)

    async def _flush_buffered_events_once(self, execution: _TurnExecution) -> None:
        """One serialized persistence attempt for :meth:`_flush_buffered_events`."""
        async with self._lock:
            pending = [
                item
                for item in execution.events
                if int(item.get("seq") or 0) > execution.persisted_high_seq
            ]
        if not pending:
            execution.events_persisted = self._events_all_persisted(execution)
            execution.events_flushed = True
            return

        append_batch = getattr(self.store, "append_events", None)
        if callable(append_batch):
            try:
                persisted_batch = await append_batch(
                    execution.turn_id,
                    pending,
                    fencing_token=(
                        execution.lease.fencing_token if execution.lease is not None else None
                    ),
                )
            except ValueError as exc:
                # A turn can disappear when the session is deleted while the
                # turn task is draining post-stream persistence. Those events
                # can never persist, so retire them instead of holding them.
                if "Turn not found:" not in str(exc):
                    raise
                logger.warning(
                    "Skip persisting %d buffered event(s) for missing turn %s",
                    len(pending),
                    execution.turn_id,
                )
                await self._trim_persisted_prefix(
                    execution,
                    max(int(item.get("seq") or 0) for item in pending),
                )
                execution.events_persisted = True
                return
            high = max(
                int(item.get("seq") or 0)
                for item in (persisted_batch or pending)
            )
            await self._trim_persisted_prefix(execution, high)
            return

        high = execution.persisted_high_seq
        try:
            for index, payload in enumerate(pending):
                try:
                    persisted = await self.store.append_turn_event(execution.turn_id, payload)
                except ValueError as exc:
                    # A turn can disappear when the session is deleted while the turn
                    # task is draining post-stream persistence. Avoid cascading
                    # failures. The turn will not come back, so drop the whole
                    # remaining batch with one summary line instead of logging once
                    # per buffered event.
                    if "Turn not found:" not in str(exc):
                        raise
                    logger.warning(
                        "Skip persisting %d buffered event(s) for missing turn %s (first: %s)",
                        len(pending) - index,
                        execution.turn_id,
                        payload.get("type", ""),
                    )
                    await self._trim_persisted_prefix(
                        execution,
                        max(int(item.get("seq") or 0) for item in pending),
                    )
                    execution.events_persisted = True
                    return
                high = max(high, int(persisted.get("seq") or int(payload.get("seq") or 0)))
        except Exception:
            # Cache the committed watermark so retries continue after it instead
            # of duplicating already persisted events on non-batching backends.
            await self._trim_persisted_prefix(execution, high)
            raise
        await self._trim_persisted_prefix(execution, high)
