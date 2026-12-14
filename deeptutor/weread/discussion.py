"""DeepTutor discussion recorder for per-book ``weread_book`` KBs (M3-4).

Every chat turn that carried a weread binding (a selected passage, an open
WeRead book, or an attached ``weread_book`` KB) publishes a
``CAPABILITY_COMPLETE`` event whose metadata the ``WereadCapability`` forwards
verbatim (``capability_output.event_metadata`` set in ``pre_loop_seed``). This
recorder subscribes to that event and writes the Q&A into
``weread_discussions``; the per-book KB service then indexes it as a
``deep_tutor_discussion`` document (``authority: secondary``).

The answer is the model's final output — untrusted by construction (it is a
model generation, not a user instruction) — but it is still truncated to
``book_kb_discussion_max_chars`` so a long exchange cannot drown the KB.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from deeptutor.events.event_bus import Event, EventType, get_event_bus
from deeptutor.weread.account_store import WereadAccountStore, now
from deeptutor.weread.settings import load_settings

logger = logging.getLogger(__name__)

# Metadata keys ``WereadCapability.pre_loop_seed`` forwards through
# ``capability_output.event_metadata`` (see completion_event_fields).
WEREAD_ACCOUNT_KEY = "weread_account_id"
WEREAD_BOOK_KEY = "weread_web_book_id"
WEREAD_SELECTION_IDS_KEY = "weread_selection_ids"
WEREAD_BOOK_KB_ID_KEY = "weread_book_kb_id"

DEFAULT_MAX_CHARS = 4000

# Module-level recorder, subscribed once by ``module_service.start_sync``.
_recorder: "WereadDiscussionRecorder | None" = None


def get_discussion_recorder() -> "WereadDiscussionRecorder":
    global _recorder
    if _recorder is None:
        _recorder = WereadDiscussionRecorder()
    return _recorder


class WereadDiscussionRecorder:
    """Writes weread-bound turn completions into ``weread_discussions``."""

    def __init__(
        self,
        *,
        store: WereadAccountStore | None = None,
        service: Any = None,
    ):
        self.store = store or WereadAccountStore()
        if service is None:
            from deeptutor.weread.book_kb import get_book_kb_service

            service = get_book_kb_service()
        self.service = service
        self._subscribed = False

    # -- lifecycle -----------------------------------------------------------

    def subscribe(self) -> None:
        if self._subscribed:
            return
        get_event_bus().subscribe(EventType.CAPABILITY_COMPLETE, self._handle)
        self._subscribed = True

    def unsubscribe(self) -> None:
        if not self._subscribed:
            return
        get_event_bus().unsubscribe(EventType.CAPABILITY_COMPLETE, self._handle)
        self._subscribed = False

    # -- handling ------------------------------------------------------------

    async def _handle(self, event: Event) -> None:
        binding = self._binding_from(event)
        if binding is None:
            return
        try:
            self.record(event, **binding)
        except Exception:
            # Never let a recorder failure break the event bus loop.
            logger.debug("weread discussion record failed", exc_info=True)

    def _binding_from(self, event: Event) -> dict[str, Any] | None:
        """The weread binding on the event, or ``None`` for unrelated turns."""
        meta = event.metadata or {}
        account_id = str(meta.get(WEREAD_ACCOUNT_KEY) or "").strip()
        web_book_id = str(meta.get(WEREAD_BOOK_KEY) or "").strip()
        if not account_id or not web_book_id:
            return None
        raw_selection_ids = meta.get(WEREAD_SELECTION_IDS_KEY) or []
        if isinstance(raw_selection_ids, str):
            raw_selection_ids = [raw_selection_ids]
        return {
            "account_id": account_id,
            "web_book_id": web_book_id,
            "selection_ids": [str(x) for x in raw_selection_ids],
            "book_kb_id": str(meta.get(WEREAD_BOOK_KB_ID_KEY) or "").strip(),
            "capability": str(meta.get("capability") or "chat"),
        }

    def record(
        self,
        event: Event,
        *,
        account_id: str,
        web_book_id: str,
        selection_ids: list[str],
        book_kb_id: str,
        capability: str,
    ) -> str | None:
        """Persist one discussion; returns its id or ``None`` when empty."""
        del book_kb_id
        question = str(event.user_input or "").strip()
        answer = str(event.agent_output or "").strip()
        if not question and not answer:
            return None
        settings = load_settings()
        max_chars = int(settings.get("book_kb_discussion_max_chars", DEFAULT_MAX_CHARS))
        if len(answer) > max_chars:
            answer = answer[:max_chars]
        if len(question) > max_chars:
            question = question[:max_chars]

        chapter_id = ""
        chapter_title = ""
        for selection_id in selection_ids:
            row = self.store.get_selection(selection_id)
            if row and str(row.get("book_id") or "") == web_book_id:
                chapter_id = str(row.get("chapter_id") or "")
                chapter_title = str(row.get("chapter_title") or "")
                break

        discussion_id = f"disc_{uuid.uuid4().hex[:12]}"
        self.store.upsert_discussion(
            {
                "discussion_id": discussion_id,
                "account_id": account_id,
                "web_book_id": web_book_id,
                "selection_ids_json": selection_ids,
                "chapter_id": chapter_id,
                "chapter_title": chapter_title,
                "question": question,
                "answer": answer,
                "citations_json": [],
                "capability": capability,
                "index_state": "pending",
                "created_at": now(),
                "updated_at": now(),
            }
        )
        # Debounced KB sync (honours the book's auto_index_discussions flag and
        # lazily creates the KB on the first discussion).
        self.service.on_discussion(
            account_id=account_id,
            web_book_id=web_book_id,
            discussion_id=discussion_id,
            chapter_id=chapter_id,
        )
        return discussion_id


__all__ = ["WereadDiscussionRecorder", "get_discussion_recorder"]
