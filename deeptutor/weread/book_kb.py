"""``WereadBookKbService`` — per-book ``weread_book`` knowledge base lifecycle.

One account + one book = one locally generated, system-managed KB (design
§8.6, §10.5). It indexes only user-derived content — highlights, thoughts,
DeepTutor discussions, notes and book metadata — never chapter text.

Lifecycle state machine (``weread_book_kbs.status``):

    absent ── first highlight/thought/discussion/selection or explicit create
        ──► building ── index complete ──► ready
                        │ failure
                        ▼
                     error / stale ── rebuild ──► building

* Lazy creation: a shelf book with no user interaction stays ``absent``; the
  first piece of user content (or an explicit ``/kb/create``) creates it.
* Incremental sync: source writes mark the affected documents dirty, a 3–5s
  debounce (``schedule_kb_sync`` + the module-service drain loop) rewrites the
  Markdown and incrementally indexes.
* Delete only removes ``data/knowledge_bases/<kb_id>/`` and the index entry —
  ``weread_notes`` / ``weread_selections`` / ``weread_discussions`` survive.
"""

from __future__ import annotations

import logging
import shutil
import threading
from pathlib import Path
from typing import Any

from deeptutor.knowledge.manager import KnowledgeBaseManager
from deeptutor.knowledge.naming import validate_knowledge_base_name
from deeptutor.weread import kb_docs
from deeptutor.weread.account_store import WereadAccountStore, now
from deeptutor.weread.kb_index import WereadKbIndexer
from deeptutor.weread.reading_bridge import material_id_for
from deeptutor.weread.settings import load_settings

logger = logging.getLogger(__name__)

# Debounce window between a source write and the KB re-index (design §10.5).
KB_DEBOUNCE_SECONDS = 3.5

# Internal source-document scan caps. 10k is a hard ceiling that keeps the
# response bounded on the pathological side while covering a heavy highlighter.
_DOC_SCAN_LIMIT = 10000

# Module-level debounce registry: (account_id, web_book_id) -> deadline.
_PENDING: dict[tuple[str, str], float] = {}
_PENDING_LOCK = threading.Lock()

_service: "WereadBookKbService | None" = None


def get_book_kb_service(*, base_dir: Path | str | None = None) -> "WereadBookKbService":
    """Return the shared service (or one bound to ``base_dir`` for tests)."""
    global _service
    if base_dir is not None:
        return WereadBookKbService(base_dir=base_dir)
    if _service is None:
        _service = WereadBookKbService()
    return _service


def schedule_kb_sync(account_id: str, web_book_id: str, *, delay: float | None = None) -> None:
    """Register a debounced KB sync for one book (idempotent, coalesced)."""
    deadline = now() + (delay if delay is not None else KB_DEBOUNCE_SECONDS)
    with _PENDING_LOCK:
        _PENDING[(str(account_id), str(web_book_id))] = deadline


def pending_kb_syncs() -> int:
    with _PENDING_LOCK:
        return len(_PENDING)


def due_kb_syncs() -> list[tuple[str, str]]:
    """Snapshot and clear all (account, book) pairs past their deadline."""
    ts = now()
    due: list[tuple[str, str]] = []
    with _PENDING_LOCK:
        for key, deadline in list(_PENDING.items()):
            if deadline <= ts:
                due.append(key)
                del _PENDING[key]
    return due


def drop_kb_sync(account_id: str, web_book_id: str) -> bool:
    """Remove one pending sync entry; returns whether it existed."""
    key = (str(account_id), str(web_book_id))
    with _PENDING_LOCK:
        return _PENDING.pop(key, None) is not None


def clear_kb_syncs() -> int:
    """Drop every pending entry (test/setup hygiene); returns the count."""
    with _PENDING_LOCK:
        count = len(_PENDING)
        _PENDING.clear()
    return count


def _kb_base_dir_for(account_id: str) -> Path:
    """Resolve the owner's knowledge-base root for ``account_id``.

    Works both inside a request (the current user matches the account) and from
    the background sync loop (no request scope → the account's own workspace).
    """
    from deeptutor.multi_user.context import get_current_user_or_none
    from deeptutor.multi_user.paths import (
        get_account_path_service,
        get_path_service_for_scope,
        scope_for_user,
    )

    user = get_current_user_or_none()
    if user is not None and str(user.id or "") == str(account_id):
        return get_account_path_service().get_knowledge_bases_root()
    scope = scope_for_user(str(account_id), is_admin=False)
    return get_path_service_for_scope(scope).get_knowledge_bases_root()


class WereadBookKbService:
    """Lifecycle service for per-book ``weread_book`` knowledge bases."""

    def __init__(
        self,
        *,
        store: WereadAccountStore | None = None,
        base_dir: Path | str | None = None,
    ):
        self.store = store or WereadAccountStore()
        # ``None`` resolves the owner's workspace per account (request or loop).
        self._base_dir = Path(base_dir) if base_dir is not None else None

    # -- identity -----------------------------------------------------------

    def kb_id_for(self, account_id: str, web_book_id: str) -> str:
        return f"weread_book_{material_id_for(account_id, web_book_id)}"

    def _base_dir_for(self, account_id: str) -> Path:
        if self._base_dir is not None:
            return self._base_dir
        return _kb_base_dir_for(account_id)

    # -- reads --------------------------------------------------------------

    def get_status(self, account_id: str, web_book_id: str) -> dict[str, Any]:
        kb = self.store.get_book_kb(account_id, web_book_id)
        if kb is None:
            return {"book_kb_id": None, "status": "absent", "counts": {}, "last_indexed_at": 0}
        return self._row_view(kb)

    def list_for_account(self, account_id: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for kb in self.store.list_book_kbs(account_id):
            view = self._row_view(kb)
            book = self.store.get_book(account_id, view["web_book_id"])
            view["title"] = str((book or {}).get("title") or "")
            rows.append(view)
        return rows

    @staticmethod
    def _row_view(kb: dict[str, Any]) -> dict[str, Any]:
        import json

        counts = kb.get("counts_json")
        if isinstance(counts, str):
            try:
                counts = json.loads(counts)
            except Exception:
                counts = {}
        return {
            "book_kb_id": kb.get("book_kb_id"),
            "kb_id": kb.get("book_kb_id"),
            "kb_name": kb.get("kb_name", ""),
            "account_id": kb.get("account_id", ""),
            "web_book_id": kb.get("web_book_id", ""),
            "material_id": kb.get("material_id", ""),
            "status": kb.get("status", "absent"),
            "counts": counts if isinstance(counts, dict) else {},
            "last_indexed_at": kb.get("last_indexed_at", 0),
            "auto_index_discussions": bool(kb.get("auto_index_discussions", 1)),
            "error": kb.get("last_error", ""),
        }

    # -- triggers -----------------------------------------------------------

    def on_selection(
        self,
        *,
        account_id: str,
        web_book_id: str,
        chapter_id: str = "",
        selection_id: str = "",
    ) -> None:
        """A user-selected passage was written; lazy-create / dirty + debounce."""
        del chapter_id, selection_id
        settings = load_settings()
        if not settings.get("book_kb_enabled", True):
            return
        schedule_kb_sync(account_id, web_book_id)

    def on_notes_synced(self, *, account_id: str, web_book_id: str, chapter_ids: list[str]) -> None:
        """Highlights/thoughts synced from WeRead; dirty + debounce."""
        del chapter_ids
        settings = load_settings()
        if not settings.get("book_kb_enabled", True):
            return
        schedule_kb_sync(account_id, web_book_id)

    def on_discussion(
        self, *, account_id: str, web_book_id: str, discussion_id: str, chapter_id: str = ""
    ) -> None:
        """A DeepTutor discussion was recorded; dirty + debounce (if enabled)."""
        del chapter_id
        kb = self.store.get_book_kb(account_id, web_book_id)
        auto = bool((kb or {}).get("auto_index_discussions", 1))
        if not auto:
            return
        settings = load_settings()
        if not settings.get("book_kb_enabled", True):
            return
        schedule_kb_sync(account_id, web_book_id)

    def on_selection_deleted(self, *, account_id: str, web_book_id: str, selection_id: str) -> None:
        """A selection was deleted; re-sync drops its note doc.

        The ledger row is left intact so the sync's stale-diff removes the raw
        file (an immediate ``delete_kb_document`` here would orphan the file).
        """
        del selection_id
        kb = self.store.get_book_kb(account_id, web_book_id)
        if kb is None:
            return
        schedule_kb_sync(account_id, web_book_id)

    def on_note_removed(self, *, account_id: str, web_book_id: str, note_id: str) -> None:
        """A WeRead highlight/thought was removed externally; re-sync drops it."""
        del note_id
        kb = self.store.get_book_kb(account_id, web_book_id)
        if kb is None:
            return
        schedule_kb_sync(account_id, web_book_id)

    def on_discussion_deleted(self, *, account_id: str, web_book_id: str, discussion_id: str) -> None:
        """A discussion was deleted; re-sync drops its doc."""
        del discussion_id
        kb = self.store.get_book_kb(account_id, web_book_id)
        if kb is None:
            return
        schedule_kb_sync(account_id, web_book_id)

    # -- create / sync / rebuild -------------------------------------------

    async def create(self, account_id: str, web_book_id: str) -> dict[str, Any]:
        """Explicit creation (user clicked 创建本书知识库). Idempotent."""
        return await self.sync_book(account_id, web_book_id, create=True)

    async def sync_book(
        self,
        account_id: str,
        web_book_id: str,
        *,
        create: bool = False,
    ) -> dict[str, Any]:
        """Rewrite dirty documents and incrementally index (debounce / /kb/sync).

        When the KB is absent and ``create`` is true, or the book has user
        content, the KB is created lazily. Never raises for the caller's sake —
        index failures surface as ``status=stale``.
        """
        kb = self.store.get_book_kb(account_id, web_book_id)
        if kb is None and not create:
            if not self._has_user_content(account_id, web_book_id):
                return {"book_kb_id": None, "status": "absent", "counts": {}}
        book = self.store.get_book(account_id, web_book_id)
        if book is None:
            return {"book_kb_id": None, "status": "absent", "counts": {}}

        kb_id = self.kb_id_for(account_id, web_book_id)
        material_id = material_id_for(account_id, web_book_id)
        base_dir = self._base_dir_for(account_id)
        indexer = WereadKbIndexer(kb_id, base_dir)

        # Register the generated-KB entry + directory structure on first touch.
        kb = self._ensure_kb_entry(
            account_id, web_book_id, kb_id, material_id, book, indexer
        )

        include_discussions = bool(kb.get("auto_index_discussions", 1))
        max_chars = int(
            load_settings().get("book_kb_discussion_max_chars", 4000)
        )
        docs = self._generate_docs(
            account_id,
            web_book_id,
            book,
            indexer,
            include_discussions=include_discussions,
            max_discussion_chars=max_chars,
        )

        # Diff against the persisted document ledger.
        existing = {
            str(r["doc_id"]): r for r in self.store.list_kb_documents(kb_id)
        }
        new_doc_ids: set[str] = set()
        changed_files: list[Path] = []
        for doc in docs:
            new_doc_ids.add(doc["doc_id"])
            row = existing.get(doc["doc_id"])
            if (
                row is None
                or str(row.get("content_hash") or "") != doc["content_hash"]
                or row.get("index_state") == "pending"
            ):
                path = indexer.write_document(doc["relative_path"], doc["content"])
                changed_files.append(path)
                self.store.upsert_kb_document(
                    {
                        "book_kb_id": kb_id,
                        "doc_id": doc["doc_id"],
                        "source_kind": doc["source_kind"],
                        "source_id": doc["source_id"],
                        "relative_path": doc["relative_path"],
                        "content_hash": doc["content_hash"],
                        "index_state": "pending",
                        "indexed_at": 0,
                        "error": "",
                    }
                )

        # Stale documents (sources deleted) drop their raw file + ledger row.
        removed = False
        for doc_id, row in existing.items():
            if doc_id in new_doc_ids:
                continue
            rel = str(row.get("relative_path") or "")
            if rel and indexer.document_exists(rel):
                indexer.delete_document(rel)
            self.store.delete_kb_document(kb_id, doc_id)
            removed = True

        # Index changed files. A removal means the provider must republish
        # without the deleted document → re-index the full raw tree.
        to_index = changed_files if not removed else indexer.list_raw_documents()
        try:
            processed = await indexer.index_files(to_index)
        except Exception as exc:
            logger.debug("weread book KB index failed for %s", kb_id, exc_info=True)
            self._set_status(
                kb_id, account_id, web_book_id, kb, indexer,
                status="stale", last_error=str(exc)[:500], counts=_counts(docs),
            )
            return {"book_kb_id": kb_id, "status": "stale", "indexed": 0, "error": str(exc)[:500]}

        # Ledger: the docs in the current set are now indexed.
        self.store.mark_kb_documents_indexed(kb_id, list(new_doc_ids), indexed_at=now())
        self._set_status(
            kb_id, account_id, web_book_id, kb, indexer,
            status="ready", last_error="", counts=_counts(docs),
            last_indexed_at=now(),
        )
        return {"book_kb_id": kb_id, "status": "ready", "indexed": processed, "counts": _counts(docs)}

    async def rebuild(self, account_id: str, web_book_id: str) -> dict[str, Any]:
        """Rebuild the index from the same raw tree (never deletes sources)."""
        kb = self.store.get_book_kb(account_id, web_book_id)
        if kb is None:
            return await self.create(account_id, web_book_id)
        kb_id = kb["book_kb_id"]
        base_dir = self._base_dir_for(account_id)
        indexer = WereadKbIndexer(kb_id, base_dir)
        files = indexer.list_raw_documents()
        if not files:
            return {"book_kb_id": kb_id, "status": "absent", "indexed": 0}
        try:
            processed = await indexer.index_files(files)
        except Exception as exc:
            logger.debug("weread book KB rebuild failed for %s", kb_id, exc_info=True)
            self._set_status(
                kb_id, account_id, web_book_id, kb, indexer,
                status="stale", last_error=str(exc)[:500],
            )
            return {"book_kb_id": kb_id, "status": "stale", "indexed": 0, "error": str(exc)[:500]}
        docs = self._generate_docs(
            account_id, web_book_id, self.store.get_book(account_id, web_book_id), indexer,
            include_discussions=bool(kb.get("auto_index_discussions", 1)),
            max_discussion_chars=int(load_settings().get("book_kb_discussion_max_chars", 4000)),
        )
        self._set_status(
            kb_id, account_id, web_book_id, kb, indexer,
            status="ready", last_error="", counts=_counts(docs), last_indexed_at=now(),
        )
        return {"book_kb_id": kb_id, "status": "ready", "indexed": processed, "counts": _counts(docs)}

    # -- delete / settings ---------------------------------------------------

    def delete(self, account_id: str, web_book_id: str) -> bool:
        """Delete the KB directory + index entry; sources/notes/discussions stay."""
        kb = self.store.get_book_kb(account_id, web_book_id)
        if kb is None:
            return False
        kb_id = kb["book_kb_id"]
        base_dir = self._base_dir_for(account_id)
        try:
            kb_dir = base_dir / kb_id
            if kb_dir.exists():
                shutil.rmtree(kb_dir)
        except OSError:
            logger.debug("weread KB dir removal failed for %s", kb_id, exc_info=True)
        try:
            indexer = WereadKbIndexer(kb_id, base_dir)
            indexer.unregister()
        except Exception:
            logger.debug("weread KB config unregister failed for %s", kb_id, exc_info=True)
        self.store.delete_book_kb(account_id, web_book_id)
        # Clear the book's pointer so the shelf stops advertising a dead KB.
        book = self.store.get_book(account_id, web_book_id)
        if book and book.get("book_kb_id"):
            self.store.upsert_book(account_id, {"web_book_id": web_book_id, "book_kb_id": ""})
        return True

    def update_settings(
        self, account_id: str, web_book_id: str, patch: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Whitelist-patch book-level KB settings (e.g. auto_index_discussions)."""
        kb = self.store.get_book_kb(account_id, web_book_id)
        if kb is None:
            return None
        fields: dict[str, Any] = {}
        if "auto_index_discussions" in patch:
            fields["auto_index_discussions"] = 1 if patch["auto_index_discussions"] else 0
        if not fields:
            return self._row_view(kb)
        fields.update(
            {
                "book_kb_id": kb["book_kb_id"],
                "account_id": account_id,
                "web_book_id": web_book_id,
                "material_id": kb.get("material_id", ""),
                "kb_name": kb.get("kb_name", ""),
                "status": kb.get("status", "absent"),
                "counts_json": kb.get("counts_json", {}),
                "last_indexed_at": kb.get("last_indexed_at", 0),
                "last_error": kb.get("last_error", ""),
                "updated_at": now(),
            }
        )
        self.store.upsert_book_kb(fields)
        if "auto_index_discussions" in fields and fields["auto_index_discussions"] and not bool(
            kb.get("auto_index_discussions", 1)
        ):
            # Only a disable→enable transition pulls existing discussions into
            # the KB; disabling or a no-op change needs no re-sync.
            schedule_kb_sync(account_id, web_book_id)
        return self._row_view(self.store.get_book_kb(account_id, web_book_id) or kb)

    # -- internals -----------------------------------------------------------

    def _has_user_content(self, account_id: str, web_book_id: str) -> bool:
        """Any highlight/thought, discussion or selection for this book."""
        if self.store.list_notes(account_id, book_id=web_book_id, limit=1):
            return True
        if self.store.list_discussions(account_id, web_book_id=web_book_id, limit=1):
            return True
        return bool(self.store.list_selections(account_id, book_id=web_book_id, limit=1))

    def _ensure_kb_entry(
        self,
        account_id: str,
        web_book_id: str,
        kb_id: str,
        material_id: str,
        book: dict[str, Any],
        indexer: WereadKbIndexer,
    ) -> dict[str, Any]:
        """Register the generated KB in kb_config.json and create dirs."""
        kb = self.store.get_book_kb(account_id, web_book_id)
        if kb is None:
            kb = {
                "book_kb_id": kb_id,
                "account_id": account_id,
                "web_book_id": web_book_id,
                "material_id": material_id,
                "kb_name": f"《{str(book.get('title') or web_book_id)[:80]}》",
                "status": "building",
                "auto_index_discussions": 1,
                "counts_json": {},
                "last_indexed_at": 0,
                "last_error": "",
                "created_at": now(),
                "updated_at": now(),
            }
            self.store.upsert_book_kb(kb)

        # Refresh the display name so an existing row (or a re-title) shows the
        # current 《书名》 (design §10.4), never the raw ``weread_book_`` id.
        display = f"《{str(book.get('title') or web_book_id)[:80]}》"
        if kb.get("kb_name") != display:
            kb = {**kb, "kb_name": display, "updated_at": now()}
            self.store.upsert_book_kb(kb)

        validate_knowledge_base_name(kb_id)
        kb_dir = self._base_dir_for(account_id) / kb_id
        (kb_dir / "raw").mkdir(parents=True, exist_ok=True)

        entry = {
            "type": "weread_book",
            "generated": True,
            "managed_by": "weread",
            "description": f"微信读书书级知识库：{str(book.get('title') or web_book_id)[:80]}",
            "rag_provider": indexer.provider,
            "status": "building",
            "owner_account_id": account_id,
            "web_book_id": web_book_id,
            "api_book_id": str(book.get("api_book_id") or ""),
            "material_id": material_id,
            "created_at": datetime_iso(),
            "updated_at": datetime_iso(),
        }
        indexer.ensure_registered(entry)

        # Advertise the KB on the book row so tools/shelf show it.
        if book.get("book_kb_id") != kb_id:
            self.store.upsert_book(account_id, {"web_book_id": web_book_id, "book_kb_id": kb_id})
        return self.store.get_book_kb(account_id, web_book_id) or kb

    def _generate_docs(
        self,
        account_id: str,
        web_book_id: str,
        book: dict[str, Any] | None,
        indexer: WereadKbIndexer,
        *,
        include_discussions: bool,
        max_discussion_chars: int,
    ) -> list[dict[str, Any]]:
        """Generate the full document set for one book (never chapter text)."""
        docs: list[dict[str, Any]] = []
        for note in self.store.list_notes(account_id, book_id=web_book_id, limit=_DOC_SCAN_LIMIT):
            kind = str(note.get("kind") or "")
            if kind == "highlight":
                docs.append(kb_docs.build_highlight_doc(book, note))
            elif kind == "thought":
                docs.append(kb_docs.build_thought_doc(book, note))
        if include_discussions:
            for discussion in self.store.list_discussions(
                account_id, web_book_id=web_book_id, limit=_DOC_SCAN_LIMIT
            ):
                docs.append(
                    kb_docs.build_discussion_doc(book, discussion, max_chars=max_discussion_chars)
                )
        for selection in self.store.list_selections(
            account_id, book_id=web_book_id, limit=_DOC_SCAN_LIMIT
        ):
            if str(selection.get("note") or "").strip():
                docs.append(kb_docs.build_note_doc(book, selection))
        docs.append(kb_docs.build_book_meta_doc(book, self.store.list_chapters(account_id, web_book_id)))
        return docs

    def _set_status(
        self,
        kb_id: str,
        account_id: str,
        web_book_id: str,
        kb: dict[str, Any],
        indexer: WereadKbIndexer,
        *,
        status: str,
        last_error: str = "",
        counts: dict[str, int] | None = None,
        last_indexed_at: float = 0,
    ) -> None:
        self.store.upsert_book_kb(
            {
                "book_kb_id": kb_id,
                "account_id": account_id,
                "web_book_id": web_book_id,
                "material_id": kb.get("material_id", ""),
                "kb_name": kb.get("kb_name", kb_id),
                "status": status,
                "auto_index_discussions": kb.get("auto_index_discussions", 1),
                "counts_json": counts or _counts_from_json(kb),
                "last_indexed_at": last_indexed_at or kb.get("last_indexed_at", 0),
                "last_error": last_error,
                "updated_at": now(),
            }
        )
        # Mirror the status into the kb_config entry so the KB manager's UI and
        # the ``rag`` gate see the same lifecycle.
        if last_indexed_at:
            try:
                indexer.ensure_registered(
                    {
                        "status": status,
                        "updated_at": datetime_iso(),
                        "last_indexed_at": datetime_iso(),
                        "last_error": last_error or None,
                    }
                )
            except Exception:
                logger.debug("weread KB config status mirror failed", exc_info=True)


def _counts(docs: list[dict[str, Any]]) -> dict[str, int]:
    out = {
        "highlights": 0,
        "thoughts": 0,
        "discussions": 0,
        "notes": 0,
        "book": 0,
        "documents": len(docs),
    }
    for doc in docs:
        kind = str(doc.get("source_kind") or "")
        key = {
            kb_docs.WEREAD_HIGHLIGHT: "highlights",
            kb_docs.WEREAD_THOUGHT: "thoughts",
            kb_docs.DEEP_TUTOR_DISCUSSION: "discussions",
            kb_docs.DEEP_TUTOR_NOTE: "notes",
            kb_docs.WEREAD_BOOK_META: "book",
        }.get(kind)
        if key is not None:
            out[key] = out.get(key, 0) + 1
    return out


def _counts_from_json(kb: dict[str, Any]) -> dict[str, int]:
    import json

    raw = kb.get("counts_json")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return raw if isinstance(raw, dict) else {}


def datetime_iso() -> str:
    from datetime import datetime

    return datetime.now().isoformat()


__all__ = [
    "KB_DEBOUNCE_SECONDS",
    "WereadBookKbService",
    "clear_kb_syncs",
    "drop_kb_sync",
    "due_kb_syncs",
    "get_book_kb_service",
    "pending_kb_syncs",
    "schedule_kb_sync",
]
