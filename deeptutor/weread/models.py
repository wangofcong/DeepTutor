"""WeRead domain models.

Design: docs/微信读书/微信读书集成设计.md §7.4, §12.1.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

SelectionSource = Literal[
    "weread_highlight",
    "clipboard",
    "desktop_browser",
    "extension",
    "manual",
]


def normalize_quote(value: str) -> str:
    """Strip surrounding whitespace, then cap at the selection limit."""
    return value.strip()


def quote_hash(quote: str) -> str:
    """Stable 16-hex hash of the normalized quote (dedupe key part)."""
    import hashlib

    return hashlib.sha256(quote.encode("utf-8")).hexdigest()[:16]


class SelectedPassage(BaseModel):
    """A user-supplied passage from a WeRead book — the only book-text source."""

    selection_id: str
    source: SelectionSource
    account_id: str
    # web_book_id — the provider's public (URL) identity for the material.
    book_id: str
    chapter_id: str | None = None
    chapter_title: str | None = None
    quote: str = Field(min_length=1, max_length=2000)
    quote_hash: str = ""
    note: str | None = None
    note_id: str | None = None
    source_url: str | None = None
    locator: str | None = None
    color: str | None = None
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)

    @field_validator("quote")
    def _quote_norm(cls, value: str) -> str:
        return normalize_quote(value)

    @field_validator("quote_hash")
    def _quote_hash_default(cls, value: str, info: Any) -> str:
        if value:
            return value
        quote = info.data.get("quote")
        return quote_hash(quote) if quote else ""

    @field_validator("source_url")
    def _source_url_whitelist(cls, value: str | None) -> str | None:
        if value and not value.startswith("https://weread.qq.com/"):
            raise ValueError("source_url must be a weread.qq.com URL")
        return value


class WeReadBook(BaseModel):
    """Row projection of ``weread_books`` (web_book_id keyed)."""

    account_id: str
    web_book_id: str
    api_book_id: str = ""
    book_kb_id: str = ""
    id_source: str = ""
    id_resolved_at: float = 0.0
    title: str = ""
    author: str = ""
    cover_url: str = ""
    category: str = ""
    status: str = "shelf"
    progress_percent: float = 0.0
    last_read_at: float = 0.0
    chapter_count: int = 0
    web_url: str = ""
    material_id: str = ""
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    synced_at: float = 0.0


class WeReadChapter(BaseModel):
    """Row projection of ``weread_chapters``."""

    account_id: str
    book_id: str
    chapter_id: str
    chapter_index: int = 0
    title: str = ""
    level: int = 1
    word_count: int = 0
    parent_id: str = ""


class WeReadNote(BaseModel):
    """Row projection of ``weread_notes`` (highlight / thought / bookmark)."""

    account_id: str
    note_id: str
    book_id: str
    chapter_id: str = ""
    chapter_title: str = ""
    kind: str = "highlight"
    quote: str = ""
    note: str = ""
    color: str = ""
    range: str = ""
    position_json: dict[str, Any] = Field(default_factory=dict)
    remote_created_at: float = 0.0
    remote_updated_at: float = 0.0
    sync_state: str = "synced"


__all__ = [
    "SelectionSource",
    "SelectedPassage",
    "WeReadBook",
    "WeReadChapter",
    "WeReadNote",
    "normalize_quote",
    "quote_hash",
]
