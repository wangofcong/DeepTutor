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
import json
import logging
import re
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
        """Synchronise the bookshelf into ``weread_books``.

        The web shelf is server-rendered today: ``GET /web/shelf`` returns an
        HTML page whose ``window.__INITIAL_STATE__`` carries the full ordered
        ``shelfIndexes`` list, while book metadata is fetched in batches from
        ``POST /web/shelf/syncBook``. Older builds returned JSON directly;
        both shapes are accepted.
        """
        if not self.session.has_saved_session():
            return {"ok": False, "error": "unbound"}
        async with await self.http() as client:
            resp = await client.get("/web/shelf")
            if resp.status_code != 200:
                return {"ok": False, "error": f"shelf {resp.status_code}"}
            content_type = (resp.headers.get("content-type") or "").lower()
            raw_books: list[dict[str, Any]] = []
            progress: dict[str, dict[str, Any]] = {}
            if "json" in content_type:
                raw_books = _extract_shelf_books(resp.json())
            else:
                state = _extract_initial_state(resp.text)
                if state is None:
                    return {"ok": False, "error": "shelf_parse_failed"}
                shelf = state.get("shelf") if isinstance(state.get("shelf"), dict) else {}
                book_ids = _shelf_book_ids(shelf)[: max(0, limit)]
                if not book_ids:
                    raw_books = _shelf_books_from_state(shelf)
                for start in range(0, len(book_ids), 100):
                    batch = book_ids[start : start + 100]
                    sync_resp = await client.post(
                        "/web/shelf/syncBook",
                        json={
                            "bookIds": batch,
                            "count": 100,
                            "isArchive": None,
                            "currentArchiveId": None,
                            "loadMore": True,
                        },
                    )
                    if sync_resp.status_code != 200:
                        return {
                            "ok": False,
                            "error": f"shelf_sync {sync_resp.status_code}",
                        }
                    try:
                        data = sync_resp.json()
                    except Exception:
                        return {"ok": False, "error": "shelf_parse_failed"}
                    raw_books.extend(
                        b
                        for b in (data.get("books") or data.get("booksAndArchives") or [])
                        if isinstance(b, dict)
                    )
                    for entry in data.get("bookProgress") or []:
                        if isinstance(entry, dict) and entry.get("bookId") is not None:
                            progress[str(entry["bookId"])] = entry
        material_ids = {}
        count = 0
        for raw in raw_books[: max(0, limit)]:
            book = _map_shelf_book(raw, progress.get(str(raw.get("bookId") or "")))
            if not book["web_book_id"]:
                continue
            material_id = _material_id(self.account_id, book["web_book_id"])
            book["material_id"] = material_id
            book["synced_at"] = now()
            material_ids[book["web_book_id"]] = material_id
            self.store.upsert_book(self.account_id, book)
            count += 1
        return {"ok": True, "count": count, "material_ids": material_ids}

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
    """Tolerantly find the book list in a shelf JSON response."""
    for key in ("books", "data", "bookList", "booksAndArchives"):
        value = payload.get(key)
        if isinstance(value, list):
            return [v for v in value if isinstance(v, dict)]
    return []


def _extract_initial_state(html: str) -> dict[str, Any] | None:
    """Extract ``window.__INITIAL_STATE__`` from the server-rendered shelf."""
    marker = "window.__INITIAL_STATE__="
    start = html.find(marker)
    if start < 0:
        return None
    try:
        state, _ = json.JSONDecoder().raw_decode(html, start + len(marker))
    except Exception:
        logger.debug("could not parse shelf initial state", exc_info=True)
        return None
    return state if isinstance(state, dict) else None


def _shelf_book_ids(shelf: dict[str, Any]) -> list[str]:
    """Ordered API ids from the shelf index (all books, not just page one)."""
    for key in ("shelfIndexes", "rawIndexes"):
        value = shelf.get(key)
        if not isinstance(value, list):
            continue
        ids: list[str] = []
        seen: set[str] = set()
        for item in value:
            if not isinstance(item, dict):
                continue
            book_id = str(item.get("bookId") or "").strip()
            if book_id and book_id not in seen:
                seen.add(book_id)
                ids.append(book_id)
        if ids:
            return ids
    return []


def _shelf_books_from_state(shelf: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("booksAndArchives", "rawBooks", "books"):
        value = shelf.get(key)
        if isinstance(value, list):
            books = [v for v in value if isinstance(v, dict)]
            if books:
                return books
    return []


_READER_LINK_RE = re.compile(r"/web/reader/([A-Za-z0-9]+)")


def _web_book_id_from_reader_link(link: Any) -> str:
    match = _READER_LINK_RE.search(str(link or ""))
    return match.group(1) if match else ""


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _map_shelf_book(
    raw: dict[str, Any], progress: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Map a raw shelf book into a ``weread_books`` row (web_book_id keyed)."""
    api_book_id = str(raw.get("bookId") or raw.get("book_id") or "").strip()
    web_book_id = (
        str(raw.get("web_book_id") or "").strip()
        or _web_book_id_from_reader_link(raw.get("readerLink") or raw.get("reader_link"))
        or api_book_id
    )
    prog = progress if isinstance(progress, dict) else {}
    progress_value = prog.get("progress")
    if progress_value is None:
        progress_value = raw.get("progress") or raw.get("readingProgress") or 0
    last_read_value = (
        prog.get("readUpdateTime")
        or raw.get("lastReadTime")
        or raw.get("readUpdateTime")
        or raw.get("updateTime")
        or 0
    )
    return {
        "web_book_id": web_book_id,
        "api_book_id": api_book_id,
        "title": str(raw.get("title") or "").strip(),
        "author": str(raw.get("author") or "").strip(),
        "cover_url": str(raw.get("cover") or raw.get("coverUrl") or "").strip(),
        "category": str(raw.get("category") or "").strip(),
        "status": str(raw.get("status") or raw.get("readingStatus") or "shelf").strip(),
        "progress_percent": _as_float(progress_value),
        "last_read_at": _as_float(last_read_value),
        "chapter_count": int(raw.get("chapterCount") or raw.get("chapter_count") or 0),
        "web_url": f"{WEREAD_BASE}/web/reader/{web_book_id}" if web_book_id else "",
        "metadata_json": {"raw_keys": sorted(raw.keys())} if raw else {},
    }


__all__ = ["WereadSyncService", "PROBE_ENDPOINTS"]
