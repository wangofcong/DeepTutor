"""WereadSyncService — shelf / TOC / notes synchronisation.

Reads through the saved ``http_session`` (BrowserSessionManager) and writes
into the owner-private ``weread.sqlite3``. Chapter text is never fetched;
``POST /web/book/read`` is never called.

Dual-id rule: the reader URL carries ``web_book_id``; every note endpoint needs
the numeric ``api_book_id`` resolved from ``/web/book/readInfo``. When the id is
unresolved the sync returns ``id_unresolved`` instead of guessing.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any

from deeptutor.weread.account_store import WereadAccountStore, now
from deeptutor.weread.auth import BrowserSessionManager, WEREAD_BASE
from deeptutor.weread.models import quote_hash
from deeptutor.weread.notes import (
    parse_api_book_id,
    parse_bookmarklist,
    parse_outline,
    parse_reviews,
    parse_underlines,
)
from deeptutor.weread.reading_bridge import refresh_material

logger = logging.getLogger(__name__)

# Endpoints probed on login; all read-only.
PROBE_ENDPOINTS = (
    ("GET", "/api/userInfo"),
    ("GET", "/web/shelf"),
    ("POST", "/web/book/outline"),
    ("GET", "/web/book/bookmarklist"),
    ("GET", "/web/book/underlines"),
    ("GET", "/web/book/readInfo"),
)


class WereadSyncService:
    """Coordinates WeRead network sync into the owner's local store."""

    def __init__(
        self,
        account_id: str,
        *,
        store: WereadAccountStore | None = None,
        session: BrowserSessionManager | None = None,
    ):
        self.account_id = account_id
        self.store = store or WereadAccountStore()
        self.session = session or BrowserSessionManager(account_id)

    async def http(self):
        return await self.session.http_client()

    # -- probe -----------------------------------------------------------

    async def probe(self) -> dict[str, Any]:
        """Return provider health; verifies the read-only surface is replayable."""
        if not self.session.has_saved_session():
            return {"state": "unbound", "detail": "no saved session"}
        try:
            async with await self.http() as client:
                resp = await client.get("/api/userInfo")
                if resp.status_code != 200:
                    return {"state": "expired", "detail": f"userInfo {resp.status_code}"}
                return {"state": "ok", "detail": ""}
        except Exception as exc:
            return {"state": "degraded", "detail": str(exc)}

    # -- shelf -------------------------------------------------------------

    async def sync_shelf(self, *, limit: int = 200) -> dict[str, Any]:
        """Synchronise the bookshelf into ``weread_books``."""
        if not self.session.has_saved_session():
            return {"ok": False, "error": "unbound"}
        async with await self.http() as client:
            resp = await client.get("/web/shelf", params={"count": limit})
            if resp.status_code != 200:
                return {"ok": False, "error": f"shelf {resp.status_code}"}
            payload = resp.json()
        books = _extract_shelf_books(payload)
        material_ids = {}
        for raw in books:
            book = _map_shelf_book(raw)
            material_id = _material_id(self.account_id, book["web_book_id"])
            book["material_id"] = material_id
            book["synced_at"] = now()
            material_ids[book["web_book_id"]] = material_id
            self.store.upsert_book(self.account_id, book)
        return {"ok": True, "count": len(books), "material_ids": material_ids}

    async def sync_toc(self, web_book_id: str) -> dict[str, Any]:
        """Resolve the api_book_id then synchronise the TOC for one book."""
        api_book_id = await self.ensure_api_book_id(web_book_id)
        if not api_book_id:
            return {"ok": False, "error": "id_unresolved"}
        async with await self.http() as client:
            resp = await client.post(
                "/web/book/outline", json={"bookId": api_book_id, "chapterUid": None}
            )
            if resp.status_code != 200:
                return {"ok": False, "error": f"outline {resp.status_code}"}
            payload = resp.json()
        chapters = parse_outline(payload)
        self.store.replace_chapters(self.account_id, web_book_id, chapters)
        self.store.upsert_book(
            self.account_id,
            {
                "web_book_id": web_book_id,
                "api_book_id": api_book_id,
                "chapter_count": len(chapters),
                "synced_at": now(),
            },
        )
        # Rebuild the reading material outline so newly synced chapters show up.
        refresh_material(self.account_id, web_book_id)
        return {"ok": True, "count": len(chapters)}

    async def sync_notes(self, web_book_id: str, *, sync_key: str = "0") -> dict[str, Any]:
        """Synchronise highlights / underlines / thoughts for one book.

        The quote source is ``bookmarklist.markText``; ``underlines`` provides
        ranges only (stored as anchors, never quotes). ``review/list`` thoughts
        attach as ``kind="thought"``. Highlights are mirrored into
        ``weread_selections`` (source ``weread_highlight``) so the chat seed can
        quote them (M2-2). The returned ``synckey`` is persisted on the book row
        for incremental syncs.
        """
        api_book_id = await self.ensure_api_book_id(web_book_id)
        if not api_book_id:
            return {"ok": False, "error": "id_unresolved"}
        async with await self.http() as client:
            bookmarks_resp = await client.get(
                "/web/book/bookmarklist",
                params={"bookId": api_book_id, "syncKey": sync_key},
            )
            if bookmarks_resp.status_code != 200:
                return {"ok": False, "error": f"bookmarklist {bookmarks_resp.status_code}"}
            bookmarks = bookmarks_resp.json()
            review_resp = await client.get(
                "/web/review/list",
                params={
                    "bookId": api_book_id,
                    "listType": 11,
                    "listMode": 3,
                    "syncKey": 0,
                    "mine": 1,
                },
            )
            reviews_payload = review_resp.json() if review_resp.status_code == 200 else {}
        mapped = parse_bookmarklist(bookmarks)

        # Highlights -> notes (kind="highlight") and mirror into selections.
        touched_chapters: set[str] = set()
        for note in mapped["notes"]:
            note["account_id"] = self.account_id
            note["book_id"] = web_book_id
            self.store.upsert_note(note)
            if note.get("chapter_id"):
                touched_chapters.add(str(note["chapter_id"]))
            if note.get("quote"):
                self.store.upsert_selection(
                    {
                        "selection_id": f"hl_{note['note_id']}",
                        "account_id": self.account_id,
                        "book_id": web_book_id,
                        "chapter_id": str(note.get("chapter_id") or ""),
                        "chapter_title": str(note.get("chapter_title") or ""),
                        "quote": note["quote"],
                        "quote_hash": quote_hash(note["quote"]),
                        "note": str(note.get("note") or ""),
                        "source": "weread_highlight",
                        "source_url": f"{WEREAD_BASE}/web/reader/{web_book_id}",
                        "note_id": str(note.get("note_id") or ""),
                        "locator": "",
                        "range": str(note.get("range") or ""),
                        "color": str(note.get("color") or ""),
                        "created_at": now(),
                        "updated_at": now(),
                    }
                )

        # Thoughts -> notes (kind="thought").
        thoughts = parse_reviews(reviews_payload)
        for review in thoughts:
            review["account_id"] = self.account_id
            review["book_id"] = web_book_id
            self.store.upsert_note(review)

        # Underlines -> anchors (range/count/score in position_json, no quote).
        underline_count = await self.sync_underlines(web_book_id, api_book_id, list(touched_chapters))

        for removed_id in mapped["removed"]:
            self.store.mark_note_external_removed(self.account_id, removed_id)
            _notify_kb_note_removed(self.account_id, web_book_id, removed_id)

        self.store.upsert_book(
            self.account_id,
            {
                "web_book_id": web_book_id,
                "notes_sync_key": mapped["synckey"],
                "synced_at": now(),
            },
        )
        # Mirror newly synced highlights into the reading material units.
        refresh_material(self.account_id, web_book_id)
        # M3: schedule the per-book KB so new highlights/thoughts land in it.
        _notify_kb_notes_synced(self.account_id, web_book_id, list(touched_chapters))
        return {
            "ok": True,
            "highlights": len(mapped["notes"]),
            "thoughts": len(thoughts),
            "underlines": underline_count,
            "removed": len(mapped["removed"]),
            "synckey": mapped["synckey"],
        }

    async def sync_underlines(
        self,
        web_book_id: str,
        api_book_id: str,
        chapter_ids: list[str],
    ) -> int:
        """Record underline anchors for a bounded set of chapters.

        ``underlines`` carries only ``range/count/score/type`` — never quotes.
        Each anchor is stored as ``kind="underline"`` with a stable synthetic
        id so re-syncs dedupe, and ``position_json`` holds the raw fields.
        """
        if not chapter_ids:
            return 0
        async with await self.http() as client:
            count = 0
            for chapter_id in chapter_ids[:20]:
                try:
                    resp = await client.get(
                        "/web/book/underlines",
                        params={"bookId": api_book_id, "chapterUid": chapter_id},
                    )
                    if resp.status_code != 200:
                        continue
                    payload = resp.json()
                except Exception:
                    logger.debug("underlines fetch failed", exc_info=True)
                    continue
                for anchor in parse_underlines(payload):
                    range_value = str(anchor.get("range") or "")
                    if not range_value:
                        continue
                    synthetic_id = (
                        f"ul_{api_book_id}_{chapter_id}_"
                        f"{hashlib.sha256(range_value.encode('utf-8')).hexdigest()[:10]}"
                    )
                    self.store.upsert_note(
                        {
                            "account_id": self.account_id,
                            "note_id": synthetic_id,
                            "book_id": web_book_id,
                            "chapter_id": chapter_id,
                            "chapter_title": "",
                            "kind": "underline",
                            "quote": "",
                            "note": "",
                            "color": "",
                            "range": range_value,
                            "position_json": anchor,
                            "remote_created_at": 0,
                            "remote_updated_at": 0,
                            "sync_state": "synced",
                        }
                    )
                    count += 1
        return count

    # -- dual id -----------------------------------------------------------

    async def ensure_api_book_id(self, web_book_id: str) -> str | None:
        """Resolve and cache the numeric api_book_id for a web_book_id.

        Caches in ``weread_books.api_book_id``; never guesses from the URL id.
        Returns ``None`` (``id_unresolved``) when the id cannot be resolved.
        """
        cached = self.store.get_book(self.account_id, web_book_id)
        if cached and cached.get("api_book_id"):
            return str(cached["api_book_id"])
        if not self.session.has_saved_session():
            return None
        try:
            async with await self.http() as client:
                resp = await client.get(
                    "/web/book/readInfo", params={"bookId": web_book_id}
                )
                if resp.status_code != 200:
                    return None
                payload = resp.json()
        except Exception:
            logger.debug("readInfo failed", exc_info=True)
            return None
        api_book_id = parse_api_book_id(payload)
        if not api_book_id:
            return None
        self.store.update_book_api_id(self.account_id, web_book_id, api_book_id, "readInfo")
        return api_book_id


def _material_id(account_id: str, web_book_id: str) -> str:
    """Stable material id for one account + one book."""
    import hashlib

    return hashlib.sha256(f"weread:{account_id}:{web_book_id}".encode("utf-8")).hexdigest()[:16]


def _notify_kb_notes_synced(account_id: str, web_book_id: str, chapter_ids: list[str]) -> None:
    """Best-effort M3 trigger: mark the book's KB documents dirty (debounced)."""
    try:
        from deeptutor.weread.book_kb import get_book_kb_service

        get_book_kb_service().on_notes_synced(
            account_id=account_id, web_book_id=web_book_id, chapter_ids=chapter_ids
        )
    except Exception:
        logger.debug("KB notes-synced notify skipped", exc_info=True)


def _notify_kb_note_removed(account_id: str, web_book_id: str, note_id: str) -> None:
    """Best-effort M3 trigger: drop the removed note's KB document (debounced)."""
    try:
        from deeptutor.weread.book_kb import get_book_kb_service

        get_book_kb_service().on_note_removed(
            account_id=account_id, web_book_id=web_book_id, note_id=note_id
        )
    except Exception:
        logger.debug("KB note-removed notify skipped", exc_info=True)


def _extract_shelf_books(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Tolerantly find the book list in a shelf response."""
    for key in ("books", "data", "bookList"):
        value = payload.get(key)
        if isinstance(value, list):
            return [v for v in value if isinstance(v, dict)]
    return []


def _map_shelf_book(raw: dict[str, Any]) -> dict[str, Any]:
    """Map a raw shelf book into a ``weread_books`` row (web_book_id keyed)."""
    web_book_id = str(raw.get("bookId") or raw.get("book_id") or "").strip()
    return {
        "web_book_id": web_book_id,
        "api_book_id": str(raw.get("bookId") or "").strip(),
        "title": str(raw.get("title") or "").strip(),
        "author": str(raw.get("author") or "").strip(),
        "cover_url": str(raw.get("cover") or raw.get("coverUrl") or "").strip(),
        "category": str(raw.get("category") or "").strip(),
        "status": str(raw.get("status") or raw.get("readingStatus") or "shelf").strip(),
        "progress_percent": float(raw.get("progress") or raw.get("readingProgress") or 0),
        "last_read_at": float(raw.get("lastReadTime") or raw.get("last_read_time") or 0),
        "chapter_count": int(raw.get("chapterCount") or raw.get("chapter_count") or 0),
        "web_url": f"{WEREAD_BASE}/web/reader/{web_book_id}" if web_book_id else "",
        "metadata_json": {"raw_keys": sorted(raw.keys())} if raw else {},
    }


__all__ = ["WereadSyncService", "PROBE_ENDPOINTS"]
