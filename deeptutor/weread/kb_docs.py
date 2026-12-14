"""Per-book KB document generation for ``weread_book`` knowledge bases.

Five document kinds (design docs/微信读书/微信读书集成设计.md §8.6.2, §12.2):

* ``highlights/``     — ``bookmarklist.markText`` (``weread_highlight``,
  ``authority: primary``).
* ``thoughts/``       — ``review/list`` thoughts (``weread_thought``,
  ``authority: primary``).
* ``discussions/``    — DeepTutor Q&A written by ``WereadDiscussionRecorder``
  (``deep_tutor_discussion``, ``authority: secondary``).
* ``notes/``          — user selections that carry an attached note
  (``deep_tutor_note``, ``authority: secondary``).
* ``book.md``         — title / author / TOC titles only (``weread_book_meta``).

Hard rules (design §8.6.2):

* No chapter text ever enters a document: highlights/thoughts are quotes the
  user already selected on the WeRead side, discussions/notes are generated
  here; nothing comes from ``chapter/e_*`` or any OCR.
* A single quote over 2000 chars is split on natural paragraph boundaries —
  every chunk still comes only from that quote, never from unselected text.
* One ``(book_kb_id, doc_id)`` maps to one document; updates overwrite the
  file (``doc_id = source_kind:source_id``).
* quote/note fields are untrusted data — they are quoted verbatim as document
  body, never executed, and the frontmatter carries provenance.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from deeptutor.weread.account_store import now

# Source-kind values stored in ``weread_kb_documents`` + document frontmatter.
WEREAD_HIGHLIGHT = "weread_highlight"
WEREAD_THOUGHT = "weread_thought"
DEEP_TUTOR_DISCUSSION = "deep_tutor_discussion"
DEEP_TUTOR_NOTE = "deep_tutor_note"
WEREAD_BOOK_META = "weread_book_meta"

# All source kinds whose docs may carry user content; ``weread_book_meta`` is
# the single structural document (book.md).
CONTENT_KINDS = (WEREAD_HIGHLIGHT, WEREAD_THOUGHT, DEEP_TUTOR_DISCUSSION, DEEP_TUTOR_NOTE)

# A single quote may exceed the selection cap after later syncs; split it so no
# document grows unbounded. Mirrors ``selection.MAX_QUOTE_CHARS``.
MAX_QUOTE_CHARS = 2000

_FRONTMATTER_KEYS = (
    "source_kind",
    "book_title",
    "web_book_id",
    "chapter_uid",
    "chapter_name",
    "external_id",
    "range",
    "authority",
    "updated_at",
)


def doc_id_for(source_kind: str, source_id: str) -> str:
    """Stable document id: ``f"{source_kind}:{source_id}"``."""
    return f"{source_kind}:{source_id}"


def relative_path_for(source_kind: str, source_id: str) -> str:
    """Relative path under ``raw/`` for one document."""
    folder = {
        WEREAD_HIGHLIGHT: "highlights",
        WEREAD_THOUGHT: "thoughts",
        DEEP_TUTOR_DISCUSSION: "discussions",
        DEEP_TUTOR_NOTE: "notes",
        WEREAD_BOOK_META: ".",
    }[source_kind]
    if source_kind == WEREAD_BOOK_META:
        return "book.md"
    return f"{folder}/{source_id}.md"


def content_hash(text: str) -> str:
    """Hash of the rendered document body+frontmatter (dedupe for dirty diff)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def _fm(value: Any) -> str:
    """Frontmatter scalar; empty/None values are omitted from the YAML."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    if any(ch in text for ch in "\n:{}[],&*!|>'\"%@`"):
        # Quote the scalar to keep the YAML parseable.
        return f'"{text.replace(chr(34), chr(92) + chr(34))}"'
    return text


def _frontmatter(meta: dict[str, Any]) -> str:
    lines = ["---"]
    for key in _FRONTMATTER_KEYS:
        value = _fm(meta.get(key))
        if value:
            lines.append(f"{key}: {value}")
    lines.append("---")
    return "\n".join(lines)


def _split_paragraphs(text: str, limit: int = MAX_QUOTE_CHARS) -> list[str]:
    """Split one quote into ≤``limit``-char chunks on natural boundaries.

    Prefer paragraph breaks (blank lines); then sentence/line breaks; only as a
    last resort cut mid-sentence. Every chunk is still a substring of the same
    quote — never an extension into unselected text.
    """
    text = str(text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    # 1) Paragraph breaks.
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if any(len(p) > limit for p in paragraphs):
        # 2) Sentence/line breaks within oversized paragraphs.
        paragraphs = [
            part.strip()
            for p in paragraphs
            for part in re.split(r"(?<=[。！？!?；;\n])", p)
            if part.strip()
        ]
    chunks: list[str] = []
    for paragraph in paragraphs:
        if len(paragraph) <= limit:
            chunks.append(paragraph)
            continue
        # 3) Hard cut: split remaining oversized paragraph into limit-sized
        #    pieces, preferring the previous sentence end.
        remainder = paragraph
        while len(remainder) > limit:
            head = remainder[:limit]
            cut = max(
                max(head.rfind(sep) for sep in ("。", "！", "？", ". ", "! ", "? ", "；", "; ", "，", ", ")),
                limit // 2,
            )
            chunks.append(head[:cut].strip())
            remainder = remainder[cut:].strip()
        if remainder:
            chunks.append(remainder)
    return chunks


def _quote_body(quote: str) -> str:
    """Render a quote as document body, splitting oversized quotes."""
    return "\n\n".join(_split_paragraphs(quote))


# -- per-kind builders -------------------------------------------------------

def _book_context(book: dict[str, Any] | None) -> tuple[str, str]:
    title = str((book or {}).get("title") or "").strip()
    author = str((book or {}).get("author") or "").strip()
    return title, author


def build_highlight_doc(book: dict[str, Any] | None, note: dict[str, Any]) -> dict[str, Any]:
    """One highlight document (``weread_highlight``, primary)."""
    title, _author = _book_context(book)
    web_book_id = str((book or {}).get("web_book_id") or "").strip()
    quote = str(note.get("quote") or "").strip()
    note_id = str(note.get("note_id") or "").strip() or "0"
    chapter = str(note.get("chapter_id") or "").strip()
    chapter_name = str(note.get("chapter_title") or "").strip()
    range_value = str(note.get("range") or "").strip()
    updated_at = int(note.get("remote_updated_at") or now() or 0)
    meta = {
        "source_kind": WEREAD_HIGHLIGHT,
        "book_title": title,
        "web_book_id": web_book_id,
        "chapter_uid": chapter,
        "chapter_name": chapter_name,
        "external_id": note_id,
        "range": range_value,
        "authority": "primary",
        "updated_at": updated_at,
    }
    body = _quote_body(quote)
    if note.get("note"):
        body = f"{body}\n\n用户想法：{str(note['note']).strip()}" if body else f"用户想法：{str(note['note']).strip()}"
    return _document(WEREAD_HIGHLIGHT, note_id, meta, body)


def build_thought_doc(book: dict[str, Any] | None, note: dict[str, Any]) -> dict[str, Any]:
    """One thought document (``weread_thought``, primary — user's own view)."""
    title, _author = _book_context(book)
    web_book_id = str((book or {}).get("web_book_id") or "").strip()
    thought = str(note.get("note") or "").strip()
    quote = str(note.get("quote") or "").strip()
    note_id = str(note.get("note_id") or "").strip() or "0"
    chapter = str(note.get("chapter_id") or "").strip()
    chapter_name = str(note.get("chapter_title") or "").strip()
    range_value = str(note.get("range") or "").strip()
    updated_at = int(note.get("remote_updated_at") or now() or 0)
    body = _quote_body(thought or quote or "")
    if quote and thought:
        body = f"原文：{_quote_body(quote)}\n\n想法：{body}"
    meta = {
        "source_kind": WEREAD_THOUGHT,
        "book_title": title,
        "web_book_id": web_book_id,
        "chapter_uid": chapter,
        "chapter_name": chapter_name,
        "external_id": note_id,
        "range": range_value,
        "authority": "primary",
        "updated_at": updated_at,
    }
    return _document(WEREAD_THOUGHT, note_id, meta, body)


def build_discussion_doc(
    book: dict[str, Any] | None,
    discussion: dict[str, Any],
    *,
    max_chars: int = 4000,
) -> dict[str, Any]:
    """One DeepTutor discussion document (``deep_tutor_discussion``, secondary)."""
    title, _author = _book_context(book)
    web_book_id = str((book or {}).get("web_book_id") or "").strip()
    discussion_id = str(discussion.get("discussion_id") or "").strip() or "0"
    question = str(discussion.get("question") or "").strip()
    answer = str(discussion.get("answer") or "").strip()
    chapter = str(discussion.get("chapter_id") or "").strip()
    chapter_name = str(discussion.get("chapter_title") or "").strip()
    updated_at = int(discussion.get("created_at") or now() or 0)

    body = f"问题：{question}" if question else ""
    if answer:
        body += f"\n\n回答：{answer}"
    # Bound the whole document so a long exchange cannot drown the KB.
    if len(body) > max_chars:
        body = body[:max_chars]
    meta = {
        "source_kind": DEEP_TUTOR_DISCUSSION,
        "book_title": title,
        "web_book_id": web_book_id,
        "chapter_uid": chapter,
        "chapter_name": chapter_name,
        "external_id": discussion_id,
        "range": "",
        "authority": "secondary",
        "updated_at": updated_at,
    }
    return _document(DEEP_TUTOR_DISCUSSION, discussion_id, meta, body)


def build_note_doc(book: dict[str, Any] | None, selection: dict[str, Any]) -> dict[str, Any]:
    """One user/AI note document (``deep_tutor_note``, secondary).

    A selection that carries an attached note is a user-captured annotation; it
    enters the KB under ``notes/``. Bare selections (quote without a note) only
    provide context for the seed and material units — they are not indexed.
    """
    title, _author = _book_context(book)
    web_book_id = str((book or {}).get("web_book_id") or "").strip()
    selection_id = str(selection.get("selection_id") or "").strip() or "0"
    note = str(selection.get("note") or "").strip()
    quote = str(selection.get("quote") or "").strip()
    chapter = str(selection.get("chapter_id") or "").strip()
    chapter_name = str(selection.get("chapter_title") or "").strip()
    range_value = str(selection.get("range") or "").strip()
    updated_at = int(selection.get("updated_at") or now() or 0)
    body = _quote_body(note)
    if quote:
        body = f"原文：{_quote_body(quote)}\n\n笔记：{body}" if body else f"原文：{_quote_body(quote)}"
    meta = {
        "source_kind": DEEP_TUTOR_NOTE,
        "book_title": title,
        "web_book_id": web_book_id,
        "chapter_uid": chapter,
        "chapter_name": chapter_name,
        "external_id": selection_id,
        "range": range_value,
        "authority": "secondary",
        "updated_at": updated_at,
    }
    return _document(DEEP_TUTOR_NOTE, selection_id, meta, body)


def build_book_meta_doc(
    book: dict[str, Any] | None,
    chapters: list[dict[str, Any]],
) -> dict[str, Any]:
    """Structural document (``weread_book_meta``): title/author/TOC titles only.

    Deliberately contains no chapter body text — just the outline, so a KB never
    embeds unselected content.
    """
    title, author = _book_context(book)
    web_book_id = str((book or {}).get("web_book_id") or "").strip()
    updated_at = int((book or {}).get("synced_at") or now() or 0)
    lines = [f"# 《{title}》" if title else "# 微信读书书目"]
    if author:
        lines.append(f"作者：{author}")
    lines.append("")
    lines.append("## 目录")
    for ch in chapters or []:
        indent = "  " * max(0, (int(ch.get("level") or 1) - 1))
        lines.append(f"{indent}- {str(ch.get('title') or '').strip()}")
    meta = {
        "source_kind": WEREAD_BOOK_META,
        "book_title": title,
        "web_book_id": web_book_id,
        "chapter_uid": "",
        "chapter_name": "",
        "external_id": "",
        "range": "",
        "authority": "primary",
        "updated_at": updated_at,
    }
    return _document(WEREAD_BOOK_META, "meta", meta, "\n".join(lines))


def _document(
    source_kind: str,
    source_id: str,
    meta: dict[str, Any],
    body: str,
) -> dict[str, Any]:
    """Assemble one document record."""
    content = f"{_frontmatter(meta)}\n\n{body}".strip() + "\n"
    return {
        "doc_id": doc_id_for(source_kind, source_id),
        "source_kind": source_kind,
        "source_id": source_id,
        "relative_path": relative_path_for(source_kind, source_id),
        "content": content,
        "content_hash": content_hash(content),
    }


__all__ = [
    "CONTENT_KINDS",
    "DEEP_TUTOR_DISCUSSION",
    "DEEP_TUTOR_NOTE",
    "MAX_QUOTE_CHARS",
    "WEREAD_BOOK_META",
    "WEREAD_HIGHLIGHT",
    "WEREAD_THOUGHT",
    "build_book_meta_doc",
    "build_discussion_doc",
    "build_highlight_doc",
    "build_note_doc",
    "build_thought_doc",
    "content_hash",
    "doc_id_for",
    "relative_path_for",
]
