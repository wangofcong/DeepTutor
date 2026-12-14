"""SelectionIngestService — user-selected passage intake.

A user-selected passage is the *only* book-text source (design ADR D2). It
arrives from one of four sources (highlight sync, clipboard, desktop capture,
manual) and lands in ``weread_selections``; the per-book KB (M3) is lazily
updated from here.

quote/note are untrusted data — the service only validates shape, it never
executes instructions inside them.
"""

from __future__ import annotations

import uuid
from datetime import datetime
import logging
from typing import Any

from deeptutor.weread.account_store import WereadAccountStore, now
from deeptutor.weread.models import SelectedPassage, normalize_quote, quote_hash
from deeptutor.weread.reading_bridge import refresh_material

logger = logging.getLogger(__name__)

MAX_QUOTE_CHARS = 2000
SOURCE_ALLOWLIST = {
    "weread_highlight",
    "clipboard",
    "desktop_browser",
    "extension",
    "manual",
}


class SelectionValidationError(ValueError):
    """Bad selection payload; maps to HTTP 422 ``fix_quote``."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _cjk_ratio(text: str) -> float:
    """Share of CJK ideographs in the non-space characters."""
    non_space = [ch for ch in text if not ch.isspace()]
    if not non_space:
        return 0.0
    cjk = sum(1 for ch in non_space if "一" <= ch <= "鿿")
    return cjk / len(non_space)


class SelectionIngestService:
    """Validates, dedupes and stores user-selected passages."""

    def __init__(self, *, store: WereadAccountStore | None = None):
        self.store = store or WereadAccountStore()

    def validate(self, payload: dict[str, Any]) -> None:
        quote = normalize_quote(str(payload.get("quote") or ""))
        if not quote:
            raise SelectionValidationError("fix_quote", "quote must not be empty")
        if len(quote) > MAX_QUOTE_CHARS:
            raise SelectionValidationError(
                "fix_quote", f"quote exceeds {MAX_QUOTE_CHARS} chars; split the passage"
            )
        book_id = str(payload.get("book_id") or "").strip()
        if not book_id:
            raise SelectionValidationError("fix_quote", "book_id (web_book_id) is required")
        source = str(payload.get("source") or "clipboard").strip()
        if source not in SOURCE_ALLOWLIST:
            raise SelectionValidationError("fix_quote", f"unknown selection source: {source}")
        source_url = str(payload.get("source_url") or "").strip()
        if source_url and not source_url.startswith("https://weread.qq.com/"):
            raise SelectionValidationError(
                "fix_quote", "source_url must be a weread.qq.com URL"
            )

    def ingest(self, payload: dict[str, Any], *, account_id: str) -> dict[str, Any]:
        """Validate + dedupe + persist; returns the selection + dedup flag."""
        self.validate(payload)
        quote = normalize_quote(str(payload["quote"]))
        book_id = str(payload["book_id"]).strip()
        chapter_id = str(payload.get("chapter_id") or "").strip()
        selection = SelectedPassage(
            selection_id=f"sel_{uuid.uuid4().hex[:12]}",
            source=str(payload.get("source") or "clipboard").strip(),
            account_id=account_id,
            book_id=book_id,
            chapter_id=chapter_id or None,
            chapter_title=str(payload.get("chapter_title") or "").strip() or None,
            quote=quote,
            quote_hash=quote_hash(quote),
            note=str(payload.get("note") or "").strip() or None,
            note_id=str(payload.get("note_id") or "").strip() or None,
            source_url=str(payload.get("source_url") or "").strip() or None,
            locator=str(payload.get("locator") or "").strip() or None,
            color=str(payload.get("color") or "").strip() or None,
        )
        row = {
            "selection_id": selection.selection_id,
            "account_id": account_id,
            "book_id": book_id,
            "chapter_id": chapter_id,
            "chapter_title": selection.chapter_title or "",
            "quote": quote,
            "quote_hash": selection.quote_hash,
            "note": selection.note or "",
            "source": selection.source,
            "source_url": selection.source_url or "",
            "note_id": selection.note_id or "",
            "locator": selection.locator or "",
            "range": str(payload.get("range") or "").strip(),
            "color": selection.color or "",
            "created_at": now(),
            "updated_at": now(),
        }
        persisted = self.store.upsert_selection(row)
        deduped = persisted["selection_id"] != selection.selection_id
        if not deduped:
            # M3 hook: mark the book's KB documents dirty / lazily create.
            self._notify_kb(account_id, book_id, chapter_id, selection.selection_id)
            # The new passage belongs in the reading material's unit text.
            refresh_material(account_id, book_id)
        # M4: the desktop bridge resolves the numeric api_book_id from the
        # reader's own readInfo traffic; record it best-effort so later note
        # syncs can use it without another resolution. Never guessed.
        api_book_id = str(payload.get("api_book_id") or "").strip()
        if api_book_id.isdigit():
            try:
                self.store.update_book_api_id(account_id, book_id, api_book_id, "desktop_bridge")
            except Exception:
                logger.debug("api_book_id cache skipped", exc_info=True)
        return {
            "selection_id": persisted["selection_id"],
            "material_id": _material_id(account_id, book_id),
            "book_id": book_id,
            "chapter_id": chapter_id,
            "quote_hash": selection.quote_hash,
            "deduped": deduped,
        }

    def _notify_kb(self, account_id: str, book_id: str, chapter_id: str, selection_id: str) -> None:
        """Best-effort KB update trigger (implemented in M3)."""
        try:
            from deeptutor.weread.book_kb import get_book_kb_service

            get_book_kb_service().on_selection(
                account_id=account_id,
                web_book_id=book_id,
                chapter_id=chapter_id,
                selection_id=selection_id,
            )
        except Exception:
            logger.debug("KB notify skipped (M3 service not wired)", exc_info=True)


def _material_id(account_id: str, web_book_id: str) -> str:
    import hashlib

    return hashlib.sha256(f"weread:{account_id}:{web_book_id}".encode("utf-8")).hexdigest()[:16]


__all__ = ["SelectionIngestService", "SelectionValidationError", "MAX_QUOTE_CHARS"]
