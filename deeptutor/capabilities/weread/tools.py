"""WeRead companion tools.

All tools query the owner-private ``weread.sqlite3`` synchronised store only —
they never call the WeRead web API and never return chapter-text snapshots.
Semantic retrieval over a per-book ``weread_book`` KB stays on the existing
``rag`` tool (no duplicate retrieval path).

Tool specs: docs/微信读书/微信读书集成设计.md §9.2.
"""

from __future__ import annotations

import json
from typing import Any

from deeptutor.core.tool_protocol import BaseTool, ToolDefinition, ToolParameter, ToolResult

WEREAD_TOOL_NAMES: tuple[str, ...] = (
    "weread_shelf",
    "weread_book_overview",
    "weread_search_notes",
    "weread_recent_selections",
    "weread_book_kb_overview",
)


def _store() -> Any:
    from deeptutor.weread.account_store import WereadAccountStore

    return WereadAccountStore()


def _account_id() -> str:
    from deeptutor.multi_user.context import get_current_user

    return str(get_current_user().id or "").strip()


def _ok(payload: Any) -> ToolResult:
    return ToolResult(
        content=json.dumps(payload, ensure_ascii=False, default=str),
        success=True,
    )


def _err(message: str) -> ToolResult:
    return ToolResult(content=message, success=False)


def _account_ok() -> bool:
    """Tools answer for the current turn's account; empty account = unbound."""
    return bool(_account_id())


class _WereadTool(BaseTool):
    """Base for WeRead tools; resolves the owner's account from the turn."""

    async def execute(self, **kwargs: Any) -> ToolResult:
        if not _account_ok():
            return _err(
                "No WeRead account is connected on this turn; WeRead tools are unavailable."
            )
        return await self._execute(_account_id(), _store(), kwargs)

    async def _execute(
        self, account_id: str, store: Any, kwargs: dict[str, Any]
    ) -> ToolResult:
        raise NotImplementedError


class WereadShelfTool(_WereadTool):
    """List the local synced WeRead shelf."""

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="weread_shelf",
            description=(
                "List the user's synced WeRead shelf (title, author, cover, "
                "progress, book_id, material_id, book_kb_id). Local only."
            ),
            parameters=[
                ToolParameter(name="query", type="string", description="Filter by title.", required=False),
                ToolParameter(name="status", type="string", description="Filter: shelf/reading/finished.", required=False),
                ToolParameter(name="limit", type="integer", description="Max results (default 50).", required=False),
                ToolParameter(name="cursor", type="string", description="Pagination cursor.", required=False),
            ],
        )

    async def _execute(
        self, account_id: str, store: Any, kwargs: dict[str, Any]
    ) -> ToolResult:
        limit = max(1, min(int(kwargs.get("limit") or 50), 50))
        rows = store.list_books(
            account_id,
            query=str(kwargs.get("query") or "").strip(),
            status=str(kwargs.get("status") or "").strip(),
            cursor=str(kwargs.get("cursor") or "").strip(),
            limit=limit,
        )
        books = [
            {
                "book_id": r.get("web_book_id", ""),
                "title": r.get("title", ""),
                "author": r.get("author", ""),
                "cover_url": r.get("cover_url", ""),
                "status": r.get("status", "shelf"),
                "progress_percent": r.get("progress_percent", 0),
                "material_id": r.get("material_id", ""),
                "book_kb_id": r.get("book_kb_id", ""),
                "web_url": r.get("web_url", ""),
            }
            for r in rows
        ]
        return _ok({"books": books, "count": len(books)})


class WereadBookOverviewTool(_WereadTool):
    """Overview of one WeRead book."""

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="weread_book_overview",
            description=(
                "Book metadata, TOC summary, recent selections and per-book KB "
                "status/counts. Never returns chapter text."
            ),
            parameters=[
                ToolParameter(name="book_id", type="string", description="web_book_id.", required=True),
            ],
        )

    async def _execute(
        self, account_id: str, store: Any, kwargs: dict[str, Any]
    ) -> ToolResult:
        book_id = str(kwargs.get("book_id") or "").strip()
        if not book_id:
            return _err("book_id is required")
        book = store.get_book(account_id, book_id)
        if book is None:
            return _err(f"book {book_id} not found in the local shelf")
        chapters = store.list_chapters(account_id, book_id)
        selections = store.list_selections(account_id, book_id=book_id, limit=5)
        kb = store.get_book_kb(account_id, book_id)
        return _ok(
            {
                "book": {
                    "title": book.get("title", ""),
                    "author": book.get("author", ""),
                    "cover_url": book.get("cover_url", ""),
                    "status": book.get("status", "shelf"),
                    "progress_percent": book.get("progress_percent", 0),
                    "web_url": book.get("web_url", ""),
                    "book_id": book_id,
                    "material_id": book.get("material_id", ""),
                },
                "toc_summary": {
                    "count": len(chapters),
                    "titles": [
                        c.get("title", "") for c in chapters[:30] if c.get("title")
                    ],
                },
                "recent_selections": [
                    {
                        "selection_id": s.get("selection_id", ""),
                        "chapter_title": s.get("chapter_title", ""),
                        "quote": s.get("quote", ""),
                        "created_at": s.get("created_at", 0),
                    }
                    for s in selections
                ],
                "book_kb": _kb_payload(kb),
            }
        )


class WereadSearchNotesTool(_WereadTool):
    """Search the user's own realtime highlights/thoughts/selections."""

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="weread_search_notes",
            description=(
                "Search the user's own WeRead highlights, thoughts and "
                "selections (local realtime store). Not a full-text index."
            ),
            parameters=[
                ToolParameter(name="query", type="string", description="Search term.", required=True),
                ToolParameter(name="book_id", type="string", description="Restrict to one book.", required=False),
                ToolParameter(name="limit", type="integer", description="Max results (default 20).", required=False),
            ],
        )

    async def _execute(
        self, account_id: str, store: Any, kwargs: dict[str, Any]
    ) -> ToolResult:
        query = str(kwargs.get("query") or "").strip()
        if not query:
            return _err("query is required")
        book_id = str(kwargs.get("book_id") or "").strip()
        limit = max(1, min(int(kwargs.get("limit") or 20), 20))
        notes = store.search_notes(account_id, query=query, book_id=book_id, limit=limit)
        selections = store.list_selections(account_id, book_id=book_id, limit=limit)
        matching_selections = [
            s for s in selections if query.lower() in str(s.get("quote") or "").lower()
        ]
        return _ok(
            {
                "notes": [
                    {
                        "kind": n.get("kind", ""),
                        "book_id": n.get("book_id", ""),
                        "chapter_title": n.get("chapter_title", ""),
                        "quote": n.get("quote", ""),
                        "note": n.get("note", ""),
                    }
                    for n in notes
                ],
                "selections": [
                    {
                        "selection_id": s.get("selection_id", ""),
                        "chapter_title": s.get("chapter_title", ""),
                        "quote": s.get("quote", ""),
                    }
                    for s in matching_selections
                ],
                "count": len(notes) + len(matching_selections),
            }
        )


class WereadRecentSelectionsTool(_WereadTool):
    """Recent selected passages for quick follow-up."""

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="weread_recent_selections",
            description=(
                "Recently selected/highlighted passages with chapter and time, "
                "for continuing a discussion."
            ),
            parameters=[
                ToolParameter(name="book_id", type="string", description="Restrict to one book.", required=False),
                ToolParameter(name="limit", type="integer", description="Max results (default 20).", required=False),
            ],
        )

    async def _execute(
        self, account_id: str, store: Any, kwargs: dict[str, Any]
    ) -> ToolResult:
        book_id = str(kwargs.get("book_id") or "").strip()
        limit = max(1, min(int(kwargs.get("limit") or 20), 20))
        rows = store.list_selections(account_id, book_id=book_id, limit=limit)
        return _ok(
            {
                "selections": [
                    {
                        "selection_id": s.get("selection_id", ""),
                        "book_id": s.get("book_id", ""),
                        "chapter_title": s.get("chapter_title", ""),
                        "quote": s.get("quote", ""),
                        "created_at": s.get("created_at", 0),
                    }
                    for s in rows
                ],
                "count": len(rows),
            }
        )


class WereadBookKbOverviewTool(_WereadTool):
    """Per-book KB status and counts."""

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="weread_book_kb_overview",
            description=(
                "Per-book weread_book KB status, document counts and last "
                "indexed time. Does not trigger a rebuild."
            ),
            parameters=[
                ToolParameter(name="book_id", type="string", description="web_book_id.", required=True),
            ],
        )

    async def _execute(
        self, account_id: str, store: Any, kwargs: dict[str, Any]
    ) -> ToolResult:
        book_id = str(kwargs.get("book_id") or "").strip()
        if not book_id:
            return _err("book_id is required")
        kb = store.get_book_kb(account_id, book_id)
        return _ok(_kb_payload(kb))


def _kb_payload(kb: dict[str, Any] | None) -> dict[str, Any]:
    if not kb:
        return {"book_kb_id": None, "status": "absent", "counts": {}, "last_indexed_at": 0}
    counts = kb.get("counts_json")
    if isinstance(counts, str):
        try:
            counts = json.loads(counts)
        except Exception:
            counts = {}
    return {
        "book_kb_id": kb.get("book_kb_id"),
        "status": kb.get("status", "absent"),
        "counts": counts if isinstance(counts, dict) else {},
        "last_indexed_at": kb.get("last_indexed_at", 0),
    }


WEREAD_TOOL_TYPES: tuple[type[BaseTool], ...] = (
    WereadShelfTool,
    WereadBookOverviewTool,
    WereadSearchNotesTool,
    WereadRecentSelectionsTool,
    WereadBookKbOverviewTool,
)

__all__ = ["WEREAD_TOOL_NAMES", "WEREAD_TOOL_TYPES"]
