"""WeRead companion tools.

All tools query the owner-private ``weread.sqlite3`` synchronised store only —
they never call the WeRead web API and never return chapter-text snapshots.
Semantic retrieval over a per-book ``weread_book`` KB stays on the existing
``rag`` tool (no duplicate retrieval path).

Tool specs: docs/微信读书/微信读书集成设计.md §9.2.
"""

from __future__ import annotations

from typing import Any

from deeptutor.core.tool_protocol import BaseTool, ToolDefinition, ToolParameter, ToolResult

WEREAD_TOOL_NAMES: tuple[str, ...] = (
    "weread_shelf",
    "weread_book_overview",
    "weread_search_notes",
    "weread_recent_selections",
    "weread_book_kb_overview",
)


def _unbound() -> ToolResult:
    return ToolResult(
        content="No WeRead account is connected on this turn; WeRead tools are unavailable.",
        success=False,
    )


def _ok(payload: Any) -> ToolResult:
    return ToolResult(content=__import__("json").dumps(payload, ensure_ascii=False), success=True)


def _err(message: str) -> ToolResult:
    return ToolResult(content=message, success=False)


class _WereadTool(BaseTool):
    """Shared unbound guard for WeRead tools.

    Implementations resolve the account store through ``augment_kwargs`` (the
    capability injects ``_account_id`` / ``_db_path`` server-side, the model
    never supplies them). M0 keeps these stubbed; M1/M2 wire the real store.
    """

    async def execute(self, **kwargs: Any) -> ToolResult:
        del kwargs
        return _unbound()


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


WEREAD_TOOL_TYPES: tuple[type[BaseTool], ...] = (
    WereadShelfTool,
    WereadBookOverviewTool,
    WereadSearchNotesTool,
    WereadRecentSelectionsTool,
    WereadBookKbOverviewTool,
)

__all__ = ["WEREAD_TOOL_NAMES", "WEREAD_TOOL_TYPES"]
