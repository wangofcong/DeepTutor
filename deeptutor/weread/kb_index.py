"""Incremental index / delete for ``weread_book`` KBs.

Wraps the existing KB pipeline (``DocumentAdder`` + the bound RAG provider)
instead of building a second retrieval path. Rules (design §8.6.3, §10.5):

* Dirty documents are added incrementally through the provider's own index.
* Deleting a source removes the raw file and the provider publishes a fresh
  snapshot on the next add (LlamaIndex publishes a full snapshot per call), so
  the deleted document's vectors disappear without a manual reindex.
* Index failure never deletes the raw sources — the KB is marked ``stale`` by
  the caller and a rebuild re-indexes from the same ``raw/`` tree.
* The owning service may write into a generated KB; the manual-upload guard
  lives in ``add_documents`` and in the HTTP layer, not here.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from deeptutor.knowledge.add_documents import DocumentAdder, remove_raw_document
from deeptutor.knowledge.manager import KnowledgeBaseManager
from deeptutor.services.rag.provider_binding import resolve_bound_provider

logger = logging.getLogger(__name__)


def resolve_book_kb_provider(base_dir: Path | str, kb_id: str) -> str:
    """The provider bound to this KB (kb_config → metadata → default)."""
    return resolve_bound_provider(base_dir, kb_id)


class WereadKbIndexer:
    """One per-book indexer bound to a ``weread_book`` KB directory."""

    def __init__(self, kb_id: str, base_dir: Path | str):
        self.kb_id = kb_id
        self.base_dir = Path(base_dir)
        self.kb_dir = self.base_dir / kb_id
        self.raw_dir = self.kb_dir / "raw"
        self.manager = KnowledgeBaseManager(base_dir=str(self.base_dir))
        self.provider = resolve_book_kb_provider(self.base_dir, kb_id)

    # -- raw file helpers ---------------------------------------------------

    def _resolve_raw(self, relative_path: str) -> Path:
        """Sandbox-resolve a relative path under this KB's raw/ dir."""
        raw_root = self.raw_dir.resolve()
        target = (self.raw_dir / relative_path).resolve()
        if not target.is_relative_to(raw_root):
            raise ValueError(f"path escapes KB raw dir: {relative_path}")
        return target

    def write_document(self, relative_path: str, content: str) -> Path:
        """Write one document, creating its folder; returns the absolute path."""
        target = self._resolve_raw(relative_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def document_exists(self, relative_path: str) -> bool:
        target = self._resolve_raw(relative_path)
        return target.exists()

    def delete_document(self, relative_path: str) -> bool:
        """Remove one raw document; returns whether it was previously indexed."""
        target = self._resolve_raw(relative_path)
        if not target.exists():
            return False
        removal = remove_raw_document(self.kb_dir, target)
        return bool(removal.was_indexed)

    def list_raw_documents(self) -> list[Path]:
        """All indexable files under raw/ (book.md + highlights/thoughts/…)."""
        if not self.raw_dir.exists():
            return []
        from deeptutor.utils.file_types import FileTypeRouter

        return sorted(FileTypeRouter.collect_supported_files(self.raw_dir, recursive=True))

    # -- indexing -----------------------------------------------------------

    def stage_files(self, files: list[Path]) -> list[Path]:
        """Stage already-written raw files through the adder (in-place)."""
        adder = DocumentAdder(self.kb_id, base_dir=str(self.base_dir))
        return adder.add_documents([str(f) for f in files], allow_duplicates=True)

    async def index_files(self, files: list[Path]) -> int:
        """Incrementally index the given raw files; returns processed count."""
        if not files:
            return 0
        adder = DocumentAdder(self.kb_id, base_dir=str(self.base_dir))
        new_files = adder.add_documents([str(f) for f in files], allow_duplicates=True)
        if not new_files:
            return 0
        result = await adder.process_new_documents(new_files)
        if result.has_failures:
            raise RuntimeError(
                f"indexing failed for {result.failed_count}/{len(new_files)} file(s): "
                f"{result.failure_summary()}"
            )
        adder.update_metadata(result.processed_count)
        return result.processed_count

    def ensure_registered(self, entry: dict[str, Any]) -> None:
        """Create/refresh the generated-KB entry in kb_config.json."""
        config = self.manager._load_config()
        knowledge_bases = config.setdefault("knowledge_bases", {})
        existing = knowledge_bases.get(self.kb_id)
        merged = {**(existing or {}), **entry, "path": self.kb_id}
        knowledge_bases[self.kb_id] = merged
        self.manager.config = config
        self.manager._save_config()

    def unregister(self) -> bool:
        """Drop the kb_config entry; returns True when it existed."""
        config = self.manager._load_config()
        knowledge_bases = config.setdefault("knowledge_bases", {})
        if self.kb_id not in knowledge_bases:
            return False
        del knowledge_bases[self.kb_id]
        self.manager.config = config
        self.manager._save_config()
        return True


__all__ = ["WereadKbIndexer", "resolve_book_kb_provider"]
