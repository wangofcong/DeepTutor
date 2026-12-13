"""WeRead read-only API parsing: dual book-id resolution and note mapping.

Verified field layouts (docs/微信读书/微信读书集成设计.md 附录 D):

* ``GET /web/book/readInfo`` → ``response.bookInfo.bookId`` is the numeric
  ``api_book_id`` (the reader URL's 24-char ``web_book_id`` must NEVER be used
  against note endpoints — it returns ``errCode -2003``).
* ``GET /web/book/bookmarklist?bookId=<api>&syncKey=0`` → ``updated[]`` items
  carry ``markText`` (the quote), ``chapterUid``, ``chapterName``,
  ``bookmarkId``, ``range``.
* ``GET /web/book/underlines?bookId=<api>&chapterUid=<uid>`` → ``underlines[]``
  carry only ``range/count/score/type`` — no quote. Used for anchors only.
* ``GET /web/review/list?...`` → ``reviews[]`` (thoughts); field names pending a
  second verification (parsed tolerantly).

This module never calls ``POST /web/book/read``.
"""

from __future__ import annotations

import logging
from typing import Any

from deeptutor.weread.auth import WEREAD_BASE
from deeptutor.weread.models import normalize_quote, quote_hash

logger = logging.getLogger(__name__)


def parse_api_book_id(read_info_payload: dict[str, Any]) -> str | None:
    """Extract the numeric ``api_book_id`` from a ``readInfo`` response.

    Returns ``None`` when the expected key is missing (schema drift) — callers
    must NOT fall back to the URL id.
    """
    if not isinstance(read_info_payload, dict):
        return None
    book_info = read_info_payload.get("bookInfo")
    if not isinstance(book_info, dict):
        return None
    book_id = str(book_info.get("bookId") or "").strip()
    return book_id or None


def parse_outline(outline_payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten ``POST /web/book/outline`` itemsArray into ChapterRef dicts.

    Volume/part titles keep their level; empty placeholders are dropped.
    """
    items = outline_payload.get("itemsArray") or outline_payload.get("data") or []
    if not isinstance(items, list):
        return []
    chapters: list[dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        chapter_uid = str(raw.get("chapterUid") or raw.get("id") or "").strip()
        title = str(raw.get("title") or "").strip()
        if not chapter_uid and not title:
            continue
        chapters.append(
            {
                "chapter_id": chapter_uid,
                "chapter_index": int(raw.get("chapterIdx") or raw.get("index") or len(chapters)),
                "title": title,
                "level": int(raw.get("level") or 1),
                "word_count": int(raw.get("wordCount") or raw.get("word_count") or 0),
                "parent_id": str(raw.get("parentChapterUid") or raw.get("parent_id") or "").strip(),
            }
        )
    return chapters


def parse_bookmarklist(bookmark_payload: dict[str, Any]) -> dict[str, Any]:
    """Map a ``bookmarklist`` response into upsertable notes.

    Returns ``{"notes": [...], "removed": [...], "synckey": ...}``. The quote is
    ``markText``; ``underlines`` is NOT a quote source.
    """
    notes: list[dict[str, Any]] = []
    updated = bookmark_payload.get("updated") or []
    for raw in updated if isinstance(updated, list) else []:
        if not isinstance(raw, dict):
            continue
        mark_text = normalize_quote(str(raw.get("markText") or ""))
        bookmark_id = str(raw.get("bookmarkId") or "").strip()
        if not bookmark_id:
            continue
        notes.append(
            {
                "note_id": bookmark_id,
                "chapter_id": str(raw.get("chapterUid") or "").strip(),
                "chapter_title": str(raw.get("chapterName") or "").strip(),
                "kind": "highlight",
                "quote": mark_text,
                "note": "",
                "color": str(raw.get("colorStyle") or "").strip(),
                "range": str(raw.get("range") or "").strip(),
                "remote_created_at": int(raw.get("createTime") or 0),
                "remote_updated_at": int(raw.get("createTime") or 0),
            }
        )
    removed = []
    removed_raw = bookmark_payload.get("removed") or []
    if isinstance(removed_raw, list):
        for raw in removed_raw:
            if isinstance(raw, dict) and str(raw.get("bookmarkId") or "").strip():
                removed.append(str(raw["bookmarkId"]).strip())
    return {
        "notes": notes,
        "removed": removed,
        "synckey": str(bookmark_payload.get("synckey") or "").strip(),
    }


def parse_underlines(underlines_payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Map ``underlines`` ranges (anchors only — never quotes)."""
    result: list[dict[str, Any]] = []
    items = underlines_payload.get("underlines") or []
    for raw in items if isinstance(items, list) else []:
        if not isinstance(raw, dict):
            continue
        result.append(
            {
                "range": str(raw.get("range") or "").strip(),
                "count": int(raw.get("count") or 0),
                "score": float(raw.get("score") or 0),
                "type": int(raw.get("type") or 0),
            }
        )
    return result


def parse_reviews(review_payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Map ``review/list`` thoughts into notes (tolerant: field names pending).

    Returns a list of note dicts; a bare ``reviews[]`` of zero rows yields an
    empty list and is not an error.
    """
    notes: list[dict[str, Any]] = []
    reviews = review_payload.get("reviews") or []
    if not isinstance(reviews, list):
        return notes
    for raw in reviews:
        if not isinstance(raw, dict):
            continue
        review_id = str(raw.get("reviewId") or raw.get("id") or "").strip()
        if not review_id:
            continue
        # Quote/note field names are best-effort until a second verification.
        quote = normalize_quote(
            str(raw.get("markText") or raw.get("quote") or "").strip()
        )
        note = str(raw.get("content") or raw.get("text") or "").strip()
        notes.append(
            {
                "note_id": review_id,
                "chapter_id": str(raw.get("chapterUid") or "").strip(),
                "chapter_title": str(raw.get("chapterName") or "").strip(),
                "kind": "thought",
                "quote": quote,
                "note": note,
                "remote_created_at": int(raw.get("createTime") or 0),
                "remote_updated_at": int(raw.get("createTime") or 0),
            }
        )
    return notes


__all__ = [
    "parse_api_book_id",
    "parse_bookmarklist",
    "parse_outline",
    "parse_reviews",
    "parse_underlines",
]
