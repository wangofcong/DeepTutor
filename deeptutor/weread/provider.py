"""WereadSourceProvider — the WeRead implementation of ReadingSourceProvider.

M0 stub: the capability surface is declared; real network calls land in M1
(shelf / book / toc via ``http_session``) and M2 (notes). This module never
replays ``POST /web/book/read`` (a progress write) and never fetches chapter
text segments.

Design: docs/微信读书/微信读书集成设计.md §6.2.
"""

from __future__ import annotations

from typing import Any

from deeptutor.reading.sources import (
    BookMeta,
    ChapterRef,
    NotesPage,
    ReadingProgress,
    ReadingSourceProvider,
    ShelfPage,
    SourceCapabilities,
    SourceHealth,
)


class WereadSourceProvider(ReadingSourceProvider):
    """Read-only WeRead surface for one owner account."""

    provider_id = "weread"

    capabilities = SourceCapabilities(
        shelf=True,
        book_meta=True,
        toc=True,
        chapter_text=False,
        selections=True,
        notes=True,
        progress=True,
        write_back=False,
    )

    async def probe(self, account_id: str) -> SourceHealth:
        del account_id
        # M1 wires the browser/http probe (userInfo, shelf, outline, notes,
        # readInfo). Until then the provider reports unbound.
        return SourceHealth(state="unavailable", detail="WeRead provider not configured yet")

    async def shelf(
        self,
        account_id: str,
        *,
        cursor: str = "",
        query: str = "",
        limit: int = 50,
    ) -> ShelfPage:
        del account_id, cursor, query, limit
        return ShelfPage()

    async def book(self, account_id: str, book_id: str) -> BookMeta:
        del account_id
        return BookMeta(book_id=book_id)

    async def toc(self, account_id: str, book_id: str) -> list[ChapterRef]:
        del account_id, book_id
        return []

    async def notes(
        self,
        account_id: str,
        book_id: str,
        *,
        cursor: str = "",
    ) -> NotesPage:
        del account_id, book_id, cursor
        return NotesPage()

    async def progress(self, account_id: str, book_id: str) -> ReadingProgress:
        del account_id, book_id
        return ReadingProgress()

    async def selections(
        self,
        account_id: str,
        book_id: str,
        *,
        cursor: str = "",
    ) -> NotesPage:
        del account_id, book_id, cursor
        return NotesPage()


__all__ = ["WereadSourceProvider"]
