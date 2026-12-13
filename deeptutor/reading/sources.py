"""Reading-source provider SPI.

A *source provider* gives the reading layer read-only access to an external
book library (shelf, metadata, TOC, notes, progress, user selections) without
coupling ``deeptutor/reading`` to any concrete platform. ``deeptutor/reading``
imports this protocol only; concrete providers (e.g. WeRead) register
themselves through the ``deeptutor.reading_sources`` entry-point group.

Design: docs/微信读书/微信读书集成设计.md §6.2.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from deeptutor.reading.catalog_models import SourceKind


@dataclass(frozen=True, slots=True)
class SourceCapabilities:
    """Which read-only surfaces a provider exposes."""

    shelf: bool = False
    book_meta: bool = False
    toc: bool = False
    # WeRead deliberately never exposes chapter text: the reader renders it on
    # canvas and the network segments are not parseable plaintext.
    chapter_text: bool = False
    # User-selected passages (highlight / copy / desktop capture).
    selections: bool = False
    notes: bool = False
    progress: bool = False
    write_back: bool = False


@dataclass(frozen=True, slots=True)
class SourceHealth:
    """Health of the external connection for one account."""

    state: str = "ok"  # ok / degraded / expired / schema_changed / unavailable
    detail: str = ""
    retry_after_seconds: int = 0


@dataclass(frozen=True, slots=True)
class BookMeta:
    """Book-level metadata. ``book_id`` is the provider's public (URL) id."""

    book_id: str
    api_book_id: str = ""  # provider-internal interface id, when distinct
    title: str = ""
    author: str = ""
    cover_url: str = ""
    category: str = ""
    status: str = ""
    progress_percent: float = 0.0
    last_read_at: float = 0.0
    chapter_count: int = 0
    web_url: str = ""


@dataclass(frozen=True, slots=True)
class ChapterRef:
    """One TOC entry. ``chapter_id`` is the provider's chapter uid."""

    chapter_id: str
    index: int = 0
    title: str = ""
    level: int = 1
    word_count: int = 0
    parent_id: str = ""


@dataclass(frozen=True, slots=True)
class NotesPage:
    """A page of user notes (highlights / thoughts)."""

    items: list[dict] = field(default_factory=list)
    next_cursor: str = ""
    has_more: bool = False


@dataclass(frozen=True, slots=True)
class ReadingProgress:
    """Last-read position reported by the source."""

    chapter_id: str = ""
    percent: float = 0.0
    updated_at: float = 0.0


@dataclass(frozen=True, slots=True)
class ShelfPage:
    """A page of the user's bookshelf."""

    books: list[BookMeta] = field(default_factory=list)
    next_cursor: str = ""
    has_more: bool = False


@runtime_checkable
class ReadingSourceProvider(Protocol):
    """Read-only interface implemented by concrete book-library providers."""

    provider_id: str
    capabilities: SourceCapabilities

    async def probe(self, account_id: str) -> SourceHealth: ...

    async def shelf(
        self,
        account_id: str,
        *,
        cursor: str = "",
        query: str = "",
        limit: int = 50,
    ) -> ShelfPage: ...

    # book_id is the provider's public (URL) id; the provider resolves and
    # caches any internal interface id itself.
    async def book(self, account_id: str, book_id: str) -> BookMeta: ...

    async def toc(self, account_id: str, book_id: str) -> list[ChapterRef]: ...

    async def notes(
        self,
        account_id: str,
        book_id: str,
        *,
        cursor: str = "",
    ) -> NotesPage: ...

    async def progress(self, account_id: str, book_id: str) -> ReadingProgress: ...

    # Optional: user-selected passages (WeRead). Absent on providers that
    # cannot hand back selected text.
    async def selections(
        self,
        account_id: str,
        book_id: str,
        *,
        cursor: str = "",
    ) -> NotesPage: ...


__all__ = [
    "BookMeta",
    "ChapterRef",
    "NotesPage",
    "ReadingProgress",
    "ReadingSourceProvider",
    "ShelfPage",
    "SourceCapabilities",
    "SourceHealth",
    "SourceKind",
]
