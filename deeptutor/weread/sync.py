"""WereadSyncService — shelf / TOC / notes synchronisation.

Reads through the saved ``http_session`` (BrowserSessionManager) and writes
into the owner-private ``weread.sqlite3``. Chapter text is never fetched;
``POST /web/book/read`` is never called.

Dual-id rule: the reader URL carries ``web_book_id``; every note endpoint needs
the numeric ``api_book_id`` resolved from ``/web/book/readInfo``. When the id is
unresolved the sync returns ``id_unresolved`` instead of guessing.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from deeptutor.weread.account_store import WereadAccountStore, now
from deeptutor.weread.auth import BrowserSessionManager, WEREAD_BASE
from deeptutor.weread.notes import (
    parse_api_book_id,
    parse_bookmarklist,
    parse_outline,
    parse_reviews,
    parse_underlines,
)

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
        return {"ok": True, "count": len(chapters)}

    async def sync_notes(self, web_book_id: str, *, sync_key: str = "0") -> dict[str, Any]:
        """Synchronise highlights / underlines / thoughts for one book.

        The quote source is ``bookmarklist.markText``; ``underlines`` provides
        ranges only. ``review/list`` thoughts attach as ``kind="thought"``.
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
        for note in mapped["notes"]:
            note["account_id"] = self.account_id
            note["book_id"] = web_book_id
            self.store.upsert_note(note)
        for review in parse_reviews(reviews_payload):
            review["account_id"] = self.account_id
            review["book_id"] = web_book_id
            self.store.upsert_note(review)
        for removed_id in mapped["removed"]:
            self.store.mark_note_external_removed(self.account_id, removed_id)
        return {
            "ok": True,
            "highlights": len(mapped["notes"]),
            "thoughts": len(parse_reviews(reviews_payload)),
            "removed": len(mapped["removed"]),
            "synckey": mapped["synckey"],
        }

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
