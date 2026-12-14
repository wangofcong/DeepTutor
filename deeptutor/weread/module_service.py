"""Module lifecycle entry points for the ``weread`` module.

Registered in ``deeptutor/modules/manifests/weread.json`` under ``services``.
M0 keeps these as stubs; M1 wires the background shelf/notes sync, M2 adds
periodic notes sync, and M3 wires the per-book KB debounce indexer plus the
DeepTutor discussion recorder.

M2: ``start_sync`` runs a periodic background loop that refreshes the shelf
and, for each bound account, the notes (bookmarklist/underlines/review) at
``notes_sync_interval_seconds`` (default 300s). The loop only ever touches
read-only endpoints; ``POST /web/book/read`` is never called. A session that
expires mid-loop is left untouched (probe handles it) and is retried next
tick.

M3: a second, faster loop drains the per-book KB debounce registry (design
§10.5) so a new highlight/thought/discussion is indexed ~3.5s after it lands.
The ``WereadDiscussionRecorder`` subscribes to ``CAPABILITY_COMPLETE`` events
and persists weread-bound turn Q&A into ``weread_discussions``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from deeptutor.weread.account_store import WereadAccountStore
from deeptutor.weread.settings import load_settings

logger = logging.getLogger(__name__)

# One task per process; start/stop idempotent.
_sync_task: asyncio.Task[Any] | None = None
_kb_task: asyncio.Task[Any] | None = None
_stop_event: asyncio.Event | None = None

# KB debounce drain cadence: the registry's deadline is already ~3.5s out, so
# a 1s poll adds negligible latency while staying cheap.
_KB_POLL_SECONDS = 1.0


async def start_sync(application_container) -> None:
    """Start the background WeRead sync + KB debounce loops and the recorder."""
    global _sync_task, _kb_task, _stop_event
    del application_container
    if _sync_task is not None and not _sync_task.done():
        logger.debug("weread sync loop already running")
        return
    _stop_event = asyncio.Event()
    _sync_task = asyncio.create_task(_run_loop(_stop_event), name="weread-sync-loop")
    _kb_task = asyncio.create_task(_run_kb_loop(_stop_event), name="weread-kb-loop")
    from deeptutor.weread.discussion import get_discussion_recorder

    get_discussion_recorder().subscribe()
    logger.info("weread sync loop started")


async def stop_sync(application_container) -> None:
    """Stop the background WeRead sync/KB loops and the recorder."""
    global _sync_task, _kb_task, _stop_event
    del application_container
    stop_event = _stop_event
    task = _sync_task
    kb_task = _kb_task
    _stop_event = None
    _sync_task = None
    _kb_task = None
    if stop_event is not None:
        stop_event.set()
    for pending in (task, kb_task):
        if pending is not None and not pending.done():
            pending.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pending
    from deeptutor.weread.discussion import get_discussion_recorder

    get_discussion_recorder().unsubscribe()
    logger.info("weread sync loop stopped")


async def _run_loop(stop_event: asyncio.Event) -> None:
    settings = load_settings()
    interval = max(10.0, float(settings.get("notes_sync_interval_seconds", 300)))
    while not stop_event.is_set():
        try:
            await _sync_once()
        except Exception:
            logger.debug("weread periodic sync iteration failed", exc_info=True)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass


async def _run_kb_loop(stop_event: asyncio.Event) -> None:
    """Drain the per-book KB debounce registry on a fast cadence.

    Independent of the network sync loop: KB indexing only touches local data,
    so it must proceed even when the account's WeRead session has expired.
    """
    while not stop_event.is_set():
        try:
            await _drain_kb_syncs()
        except Exception:
            logger.debug("weread KB debounce drain failed", exc_info=True)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=_KB_POLL_SECONDS)
        except asyncio.TimeoutError:
            pass


async def _drain_kb_syncs() -> None:
    """Index every book whose debounce deadline has passed (best-effort)."""
    from deeptutor.weread.book_kb import due_kb_syncs, get_book_kb_service

    due = due_kb_syncs()
    if not due:
        return
    service = get_book_kb_service()
    for account_id, web_book_id in due:
        try:
            await service.sync_book(account_id, web_book_id)
        except Exception:
            logger.debug(
                "weread KB sync failed for %s/%s",
                account_id,
                web_book_id,
                exc_info=True,
            )


async def _sync_once() -> None:
    """Refresh shelf + notes for every bound account with a saved session."""
    from deeptutor.weread.sync import WereadSyncService

    store = WereadAccountStore()
    for account in store.list_accounts():
        account_id = str(account.get("account_id") or "")
        if not account_id:
            continue
        service = WereadSyncService(account_id)
        if not service.session.has_saved_session():
            continue
        # Shelf refresh (cheap) then notes for each book that resolved an
        # api_book_id already (avoids repeated readInfo probes).
        try:
            await service.sync_shelf(limit=200)
        except Exception:
            logger.debug("shelf sync failed for %s", account_id, exc_info=True)
        try:
            for row in store.list_books(account_id, limit=200):
                web_book_id = str(row.get("web_book_id") or "")
                if not web_book_id or not row.get("api_book_id"):
                    continue
                sync_key = str(row.get("notes_sync_key") or "0")
                await service.sync_notes(web_book_id, sync_key=sync_key)
        except Exception:
            logger.debug("notes sync failed for %s", account_id, exc_info=True)


__all__ = ["start_sync", "stop_sync"]
