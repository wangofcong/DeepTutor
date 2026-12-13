"""Bridge WeRead books into the Immersive Reading library.

WeRead books become ``selection_only`` materials: a catalog record with
``source_kind=weread`` and ``content_mode=user_selection``, an outline from the
synced TOC, and user-selected passages surfaced from ``weread_selections``.
There is no chapter text and no ReadingStore manifest — the reading store is
never asked to ingest book bytes.

Design: docs/微信读书/微信读书集成设计.md §7.1–§7.2, §12.3.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any

from deeptutor.reading.catalog_models import IngestionStatus, SourceKind
from deeptutor.reading.catalog_store import ReadingCatalogStore
from deeptutor.weread.account_store import WereadAccountStore

logger = logging.getLogger(__name__)


def material_id_for(account_id: str, web_book_id: str) -> str:
    """Stable material id: ``sha256(f"weread:{account}:{web_book_id}")[:16]``."""
    return hashlib.sha256(f"weread:{account_id}:{web_book_id}".encode("utf-8")).hexdigest()[:16]


class WereadReadingBridge:
    """Creates/updates catalog material records and computes coverage."""

    def __init__(
        self,
        *,
        store: WereadAccountStore | None = None,
        catalog: ReadingCatalogStore | None = None,
    ):
        self.store = store or WereadAccountStore()
        self.catalog = catalog or ReadingCatalogStore()

    def open_book(
        self,
        account_id: str,
        web_book_id: str,
        *,
        workspace_id: str = "",
    ) -> dict[str, Any]:
        """Ensure a selection_only material exists and activate it in a workspace."""
        book = self.store.get_book(account_id, web_book_id)
        if book is None:
            raise KeyError(f"book {web_book_id} not in the synced shelf")
        material_id = material_id_for(account_id, web_book_id)
        self.catalog.upsert_material(
            content_id=material_id,
            material_id=material_id,
            filename="",
            title=str(book.get("title") or web_book_id),
            source_kind=SourceKind.WEREAD,
            source_url=str(book.get("web_url") or ""),
            mime="weread",
            render_mode="text",
            content_mode="user_selection",
            cover_url=str(book.get("cover_url") or ""),
            status=IngestionStatus.READY,
        )
        # Persist the resolved material_id back on the book row.
        if str(book.get("material_id") or "") != material_id:
            self.store.upsert_book(
                account_id,
                {"web_book_id": web_book_id, "material_id": material_id, "synced_at": 0},
            )
        if workspace_id:
            try:
                self.catalog.add_material(workspace_id, material_id)
                self.catalog.set_active_material(workspace_id, material_id)
            except Exception:
                logger.debug("workspace activation failed", exc_info=True)
        return {
            "material": material_id,
            "workspace": {"workspace_id": workspace_id, "active_material_id": material_id},
        }

    def coverage(self, account_id: str, web_book_id: str) -> dict[str, Any]:
        """TOC count vs selected-passage count for a book."""
        chapters = self.store.list_chapters(account_id, web_book_id)
        selections = self.store.list_selections(account_id, book_id=web_book_id, limit=10000)
        return {
            "toc_count": len(chapters),
            "selection_count": len(selections) if isinstance(selections, list) else 0,
        }


__all__ = ["WereadReadingBridge", "material_id_for"]
