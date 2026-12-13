"""Bridge WeRead books into the Immersive Reading library.

WeRead books become ``selection_only`` materials: a catalog record with
``source_kind=weread`` and ``content_mode=user_selection``, a ReadingStore
manifest whose outline mirrors the synced WeRead TOC, and user-selected
passages surfaced from ``weread_selections``. Unselected chapters hold no
text — the reader shows an "open in WeRead" affordance instead of a blank
body. There is no chapter text and ``POST /web/book/read`` is never called.

Design: docs/微信读书/微信读书集成设计.md §7.1–§7.2, §12.3.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any

from deeptutor.reading.catalog_models import IngestionStatus, SourceKind
from deeptutor.reading.catalog_store import ReadingCatalogStore
from deeptutor.reading.models import OutlineEntry, UnitReference
from deeptutor.reading.store import ReadingStore
from deeptutor.weread.account_store import WereadAccountStore

logger = logging.getLogger(__name__)


def material_id_for(account_id: str, web_book_id: str) -> str:
    """Stable material id: ``sha256(f"weread:{account}:{web_book_id}")[:16]``."""
    return hashlib.sha256(f"weread:{account_id}:{web_book_id}".encode("utf-8")).hexdigest()[:16]


def _passage_text(selection: dict[str, Any]) -> str:
    """One selected passage as reader unit text: quote, plus the user's note."""
    quote = str(selection.get("quote") or "").strip()
    note = str(selection.get("note") or "").strip()
    if quote and note:
        return f"{quote}\n\n{note}"
    return quote or note


def refresh_material(account_id: str, web_book_id: str) -> None:
    """Best-effort material refresh for sync/ingest/delete paths.

    Never raises: these callers run in contexts (background sync, quick API
    writes) where a materialization failure must not break the primary
    operation. The bridge's stores resolve to the current owner's reading
    workspace, so a background loop without a request scope writes to the
    deployment owner's library — consistent with the weread store it reads.
    """
    try:
        WereadReadingBridge().materialize(account_id, web_book_id)
    except Exception:
        logger.debug(
            "weread material refresh skipped for %s", web_book_id, exc_info=True
        )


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
        self._ensure_catalog_row(book, material_id)
        # Build/refresh the ReadingStore material so the reader can actually
        # open the book: without a manifest the material detail 404s.
        self.materialize(account_id, web_book_id)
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

    def materialize(self, account_id: str, web_book_id: str) -> dict[str, Any]:
        """Build/refresh the selection-only ReadingStore material for a book.

        Idempotent and local (SQLite + small text files), so it can run after
        every TOC/notes sync, selection ingest and selection delete. The
        catalog row is ensured first so ``ingest_units`` can resolve the
        content directory from it. Returns the counts so callers can log or
        surface them without re-reading the store.
        """
        book = self.store.get_book(account_id, web_book_id)
        if book is None:
            raise KeyError(f"book {web_book_id} not in the synced shelf")
        material_id = material_id_for(account_id, web_book_id)
        self._ensure_catalog_row(book, material_id)

        chapters = self.store.list_chapters(account_id, web_book_id)
        selections = self.store.list_selections(account_id, book_id=web_book_id, limit=10000)
        if not isinstance(selections, list):
            selections = []
        title = str(book.get("title") or web_book_id)

        units, outline, refs = self._build_units(chapters, selections, title)

        manifest = ReadingStore(self.catalog.root).ingest_units(
            material_id,
            filename=title,
            units=units,
            unit="chapter",
            title=title,
            mime="weread",
            extractor="weread",
            render_mode="text",
            content_format="plain_text",
            source_type="weread",
            source_url=str(book.get("web_url") or ""),
            outline=outline,
            unit_refs=refs,
            allow_empty=True,
            byte_size=sum(len(unit.encode("utf-8")) for unit in units),
            keep_revisions=False,
        )
        return {
            "material_id": material_id,
            "unit_count": manifest.unit_count,
            "selection_count": len(selections),
            "toc_count": len(chapters),
        }

    def coverage(self, account_id: str, web_book_id: str) -> dict[str, Any]:
        """TOC count vs selected-passage count for a book."""
        chapters = self.store.list_chapters(account_id, web_book_id)
        selections = self.store.list_selections(account_id, book_id=web_book_id, limit=10000)
        return {
            "toc_count": len(chapters),
            "selection_count": len(selections) if isinstance(selections, list) else 0,
        }

    # -- helpers ------------------------------------------------------------

    def _ensure_catalog_row(self, book: dict[str, Any], material_id: str) -> None:
        """Upsert the selection_only catalog record for a book."""
        self.catalog.upsert_material(
            content_id=material_id,
            material_id=material_id,
            filename="",
            title=str(book.get("title") or material_id),
            source_kind=SourceKind.WEREAD,
            source_url=str(book.get("web_url") or ""),
            mime="weread",
            render_mode="text",
            content_mode="user_selection",
            cover_url=str(book.get("cover_url") or ""),
            status=IngestionStatus.READY,
        )

    @staticmethod
    def _build_units(
        chapters: list[dict[str, Any]],
        selections: list[dict[str, Any]],
        title: str,
    ) -> tuple[list[str], list[OutlineEntry], list[UnitReference]]:
        """Map TOC chapters to units, grouping selected passages by chapter.

        Returns ``(units, outline, unit_refs)``. A chapter with no selected
        passages keeps an empty unit so the reader can render an "open in
        WeRead" affordance instead of a blank body. When no TOC has been
        synced, one unit is synthesised per distinct selected chapter; with
        neither TOC nor selections, a single empty unit keeps the material
        openable.
        """
        by_chapter: dict[str, list[dict[str, Any]]] = {}
        for selection in selections:
            by_chapter.setdefault(str(selection.get("chapter_id") or ""), []).append(selection)

        def passage_text(passages: list[dict[str, Any]]) -> str:
            ordered = sorted(passages, key=lambda s: s.get("created_at") or 0)
            return "\n\n".join(_passage_text(s) for s in ordered)

        units: list[str] = []
        outline: list[OutlineEntry] = []
        refs: list[UnitReference] = []

        if chapters:
            for index, chapter in enumerate(chapters, start=1):
                chapter_id = str(chapter.get("chapter_id") or "")
                chapter_title = str(chapter.get("title") or "").strip()
                label = chapter_title or f"Chapter {index}"
                units.append(passage_text(by_chapter.get(chapter_id, [])))
                outline.append(
                    OutlineEntry(
                        locator=index,
                        title=label,
                        level=max(1, int(chapter.get("level") or 1)),
                        synthesised=not chapter_title,
                    )
                )
                refs.append(UnitReference(locator=index, title=label))
            # Selections without a chapter (manual paste) still surface.
            orphan_passages = by_chapter.pop("", [])
            if orphan_passages:
                index = len(units) + 1
                units.append(passage_text(orphan_passages))
                outline.append(
                    OutlineEntry(locator=index, title="Other passages", synthesised=True)
                )
                refs.append(UnitReference(locator=index, title="Other passages"))
        elif selections:
            ordered: dict[str, list[dict[str, Any]]] = {}
            for selection in sorted(selections, key=lambda s: s.get("created_at") or 0):
                chapter_id = str(selection.get("chapter_id") or "")
                key = chapter_id or f"sel:{len(ordered)}"
                ordered.setdefault(key, []).append(selection)
            for index, passages in enumerate(ordered.values(), start=1):
                chapter_title = str(passages[0].get("chapter_title") or "").strip()
                label = chapter_title or f"Chapter {index}"
                units.append(passage_text(passages))
                outline.append(OutlineEntry(locator=index, title=label, synthesised=True))
                refs.append(UnitReference(locator=index, title=label))
        else:
            units.append("")
            outline.append(OutlineEntry(locator=1, title=title, synthesised=True))
            refs.append(UnitReference(locator=1, title=title))
        return units, outline, refs


__all__ = ["WereadReadingBridge", "material_id_for", "refresh_material"]
