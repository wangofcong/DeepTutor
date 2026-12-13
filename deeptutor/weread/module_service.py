"""Module lifecycle entry points for the ``weread`` module.

Registered in ``deeptutor/modules/manifests/weread.json`` under ``services``.
M0 keeps these as stubs; M1 wires the background shelf/notes sync and M3 wires
the per-book KB debounce indexer.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


async def start_sync(application_container) -> None:
    """Start background WeRead sync (shelf/notes) + KB debounce lifecycle."""
    del application_container
    # M1/M3: instantiate WereadSyncService / WereadBookKbService lifecycle.
    logger.info("weread sync service: not yet wired (M1/M3)")


async def stop_sync(application_container) -> None:
    """Stop background WeRead sync and KB indexer."""
    del application_container


__all__ = ["start_sync", "stop_sync"]
