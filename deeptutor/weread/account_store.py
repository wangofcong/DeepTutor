"""Owner-private WeRead synchronisation store (``weread.sqlite3``).

The database lives under ``get_owner_secrets_dir()/weread/`` next to the
credentials directory, so it is already owner-isolated: every API/tool query
still filters by ``account_id`` to keep multiple bound WeRead accounts apart.

Schema: docs/微信读书/微信读书集成设计.md §12.1. Tables are created idempotently
so later milestones (notes in M2, per-book KB in M3) need no migration here.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
import threading
from typing import Any
import uuid

from deeptutor.multi_user.paths import get_owner_secrets_dir

_SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS weread_accounts (
  account_id TEXT PRIMARY KEY,
  display_name TEXT NOT NULL DEFAULT '',
  remote_user_hint TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'unbound',
  session_mode TEXT NOT NULL DEFAULT '',
  content_mode TEXT NOT NULL DEFAULT 'user_selection',
  created_at REAL NOT NULL,
  last_sync_at REAL NOT NULL DEFAULT 0,
  last_error TEXT NOT NULL DEFAULT '',
  settings_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS weread_books (
  account_id TEXT NOT NULL,
  web_book_id TEXT NOT NULL,
  api_book_id TEXT NOT NULL DEFAULT '',
  book_kb_id TEXT NOT NULL DEFAULT '',
  id_source TEXT NOT NULL DEFAULT '',
  id_resolved_at REAL NOT NULL DEFAULT 0,
  title TEXT NOT NULL DEFAULT '',
  author TEXT NOT NULL DEFAULT '',
  cover_url TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'shelf',
  progress_percent REAL NOT NULL DEFAULT 0,
  last_read_at REAL NOT NULL DEFAULT 0,
  chapter_count INTEGER NOT NULL DEFAULT 0,
  web_url TEXT NOT NULL DEFAULT '',
  material_id TEXT NOT NULL DEFAULT '',
  metadata_json TEXT NOT NULL DEFAULT '{}',
  synced_at REAL NOT NULL DEFAULT 0,
  notes_sync_key TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (account_id, web_book_id)
);

CREATE TABLE IF NOT EXISTS weread_chapters (
  account_id TEXT NOT NULL,
  book_id TEXT NOT NULL,
  chapter_id TEXT NOT NULL,
  chapter_index INTEGER NOT NULL DEFAULT 0,
  title TEXT NOT NULL DEFAULT '',
  level INTEGER NOT NULL DEFAULT 1,
  word_count INTEGER NOT NULL DEFAULT 0,
  parent_id TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (account_id, book_id, chapter_id)
);

CREATE TABLE IF NOT EXISTS weread_notes (
  account_id TEXT NOT NULL,
  note_id TEXT NOT NULL,
  book_id TEXT NOT NULL DEFAULT '',
  chapter_id TEXT NOT NULL DEFAULT '',
  chapter_title TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT 'highlight',
  quote TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  color TEXT NOT NULL DEFAULT '',
  range TEXT NOT NULL DEFAULT '',
  position_json TEXT NOT NULL DEFAULT '{}',
  remote_created_at REAL NOT NULL DEFAULT 0,
  remote_updated_at REAL NOT NULL DEFAULT 0,
  sync_state TEXT NOT NULL DEFAULT 'synced',
  PRIMARY KEY (account_id, note_id)
);

CREATE TABLE IF NOT EXISTS weread_selections (
  selection_id TEXT PRIMARY KEY,
  account_id TEXT NOT NULL,
  book_id TEXT NOT NULL,
  chapter_id TEXT NOT NULL DEFAULT '',
  chapter_title TEXT NOT NULL DEFAULT '',
  quote TEXT NOT NULL,
  quote_hash TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT 'clipboard',
  source_url TEXT NOT NULL DEFAULT '',
  note_id TEXT NOT NULL DEFAULT '',
  locator TEXT NOT NULL DEFAULT '',
  range TEXT NOT NULL DEFAULT '',
  color TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  deleted_at REAL NOT NULL DEFAULT 0,
  UNIQUE (account_id, book_id, chapter_id, quote_hash)
);

CREATE TABLE IF NOT EXISTS weread_jobs (
  job_id TEXT PRIMARY KEY,
  account_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  book_id TEXT NOT NULL DEFAULT '',
  book_kb_id TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'queued',
  progress INTEGER NOT NULL DEFAULT 0,
  total INTEGER NOT NULL DEFAULT 0,
  cursor TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS weread_book_kbs (
  book_kb_id TEXT PRIMARY KEY,
  account_id TEXT NOT NULL,
  web_book_id TEXT NOT NULL,
  material_id TEXT NOT NULL DEFAULT '',
  kb_name TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'absent',
  auto_index_discussions INTEGER NOT NULL DEFAULT 1,
  counts_json TEXT NOT NULL DEFAULT '{}',
  last_indexed_at REAL NOT NULL DEFAULT 0,
  last_error TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  UNIQUE (account_id, web_book_id)
);

CREATE TABLE IF NOT EXISTS weread_discussions (
  discussion_id TEXT PRIMARY KEY,
  account_id TEXT NOT NULL,
  web_book_id TEXT NOT NULL,
  selection_ids_json TEXT NOT NULL DEFAULT '[]',
  chapter_id TEXT NOT NULL DEFAULT '',
  chapter_title TEXT NOT NULL DEFAULT '',
  question TEXT NOT NULL,
  answer TEXT NOT NULL,
  citations_json TEXT NOT NULL DEFAULT '[]',
  capability TEXT NOT NULL DEFAULT 'chat',
  index_state TEXT NOT NULL DEFAULT 'pending',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS weread_kb_documents (
  book_kb_id TEXT NOT NULL,
  doc_id TEXT NOT NULL,
  source_kind TEXT NOT NULL,
  source_id TEXT NOT NULL,
  relative_path TEXT NOT NULL,
  content_hash TEXT NOT NULL DEFAULT '',
  index_state TEXT NOT NULL DEFAULT 'pending',
  indexed_at REAL NOT NULL DEFAULT 0,
  error TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (book_kb_id, doc_id)
);

-- M5-1: Chrome extension pairing. Tokens are one-time (consumed_at) and
-- short-lived (expires_at); only their hashes are stored. Devices are the
-- extension's persistent identity; a raw device key is returned exactly once
-- at pair time and only its hash is kept in the DB (design §13.1 threat
-- "扩展 token 泄露": 一次性 token; 仅 localhost; 可撤销).
CREATE TABLE IF NOT EXISTS weread_extension_tokens (
  token_id TEXT PRIMARY KEY,
  account_id TEXT NOT NULL,
  token_hash TEXT NOT NULL UNIQUE,
  username TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL DEFAULT 'user',
  created_at REAL NOT NULL,
  expires_at REAL NOT NULL,
  consumed_at REAL NOT NULL DEFAULT 0,
  revoked_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS weread_extension_devices (
  device_id TEXT PRIMARY KEY,
  device_key_hash TEXT NOT NULL UNIQUE,
  account_id TEXT NOT NULL,
  username TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL DEFAULT 'user',
  device_name TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  last_used_at REAL NOT NULL DEFAULT 0,
  revoked_at REAL NOT NULL DEFAULT 0
);
"""


def now() -> float:
    import time

    return time.time()


def _serialize_json(value: Any) -> str:
    """Store dicts as JSON text so reads round-trip through json.loads."""
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False, default=str)
        except Exception:
            return "{}"
    if value is None:
        return "{}"
    return str(value)


def _conn(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _lock(path: Path) -> None:
    """Ensure a directory exists and is 0700 for owner secrets."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass


class WereadAccountStore:
    """SQLite access layer for the owner's WeRead synchronised data."""

    def __init__(self, db_path: Path | None = None):
        if db_path is None:
            db_path = get_owner_secrets_dir() / "weread" / "weread.sqlite3"
        self.db_path = Path(db_path)
        self._init_lock = threading.Lock()
        self._init_done = False

    def _init(self) -> None:
        if self._init_done:
            return
        with self._init_lock:
            if self._init_done:
                return
            _lock(self.db_path)
            conn = _conn(self.db_path)
            try:
                conn.executescript(_SCHEMA)
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS weread_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
                )
                # Incremental column migrations for pre-existing databases.
                book_columns = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(weread_books)").fetchall()
                }
                if "notes_sync_key" not in book_columns:
                    conn.execute(
                        "ALTER TABLE weread_books "
                        "ADD COLUMN notes_sync_key TEXT NOT NULL DEFAULT ''"
                    )
                conn.execute(
                    "INSERT OR IGNORE INTO weread_meta(key, value) VALUES ('schema_version', ?)",
                    (str(_SCHEMA_VERSION),),
                )
                conn.commit()
            finally:
                conn.close()
            self._init_done = True

    def connect(self) -> sqlite3.Connection:
        self._init()
        return _conn(self.db_path)

    # -- accounts --------------------------------------------------------

    def upsert_account(self, account_id: str, fields: dict[str, Any]) -> None:
        self._init()
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT account_id FROM weread_accounts WHERE account_id = ?", (account_id,)
            ).fetchone()
            if row:
                sets = ", ".join(f"{k} = ?" for k in fields)
                conn.execute(
                    f"UPDATE weread_accounts SET {sets} WHERE account_id = ?",
                    (*fields.values(), account_id),
                )
            else:
                base = {
                    "account_id": account_id,
                    "display_name": "",
                    "remote_user_hint": "",
                    "status": "unbound",
                    "session_mode": "",
                    "content_mode": "user_selection",
                    "created_at": now(),
                    "last_sync_at": 0,
                    "last_error": "",
                    "settings_json": "{}",
                }
                base.update(fields)
                conn.execute(
                    "INSERT INTO weread_accounts (account_id, display_name, remote_user_hint, "
                    "status, session_mode, content_mode, created_at, last_sync_at, last_error, "
                    "settings_json) VALUES (:account_id, :display_name, :remote_user_hint, "
                    ":status, :session_mode, :content_mode, :created_at, :last_sync_at, "
                    ":last_error, :settings_json)",
                    base,
                )
            conn.commit()
        finally:
            conn.close()

    def get_account(self, account_id: str) -> dict[str, Any] | None:
        self._init()
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM weread_accounts WHERE account_id = ?", (account_id,)
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_accounts(self) -> list[dict[str, Any]]:
        """All registered accounts; the sync loop uses this to fan out."""
        self._init()
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM weread_accounts ORDER BY created_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def delete_account(self, account_id: str) -> None:
        self._init()
        conn = self.connect()
        try:
            # weread_kb_documents has no account_id column; remove it through
            # the account's book_kb_ids first.
            kb_ids = [
                r["book_kb_id"]
                for r in conn.execute(
                    "SELECT book_kb_id FROM weread_book_kbs WHERE account_id = ?",
                    (account_id,),
                ).fetchall()
            ]
            for kb_id in kb_ids:
                conn.execute("DELETE FROM weread_kb_documents WHERE book_kb_id = ?", (kb_id,))
            for table in (
                "weread_accounts",
                "weread_books",
                "weread_chapters",
                "weread_notes",
                "weread_selections",
                "weread_book_kbs",
                "weread_discussions",
                "weread_jobs",
                "weread_extension_tokens",
                "weread_extension_devices",
            ):
                conn.execute(f"DELETE FROM {table} WHERE account_id = ?", (account_id,))
            conn.commit()
        finally:
            conn.close()

    # -- books -----------------------------------------------------------

    def upsert_book(self, account_id: str, book: dict[str, Any]) -> None:
        """Insert or merge a book row.

        Only the fields the caller supplies are written — a partial dict (e.g.
        ``sync_notes`` carrying just ``notes_sync_key``) must not wipe the
        title/author/api_book_id that a previous shelf sync stored, so this
        uses ``ON CONFLICT ... DO UPDATE`` over the supplied columns instead of
        ``INSERT OR REPLACE``.
        """
        self._init()
        conn = self.connect()
        try:
            data = {k: v for k, v in book.items() if k not in ("account_id", "web_book_id")}
            data.setdefault("synced_at", now())
            fields = sorted(data)
            columns = ["account_id", "web_book_id", *fields]
            values: list[Any] = [account_id, book.get("web_book_id", "")]
            for key in fields:
                value = data[key]
                if key == "metadata_json":
                    value = _serialize_json(value)
                values.append(value if value is not None else "")
            placeholders = ", ".join("?" for _ in columns)
            updates = ", ".join(f"{col} = excluded.{col}" for col in fields)
            conn.execute(
                f"INSERT INTO weread_books ({', '.join(columns)}) "
                f"VALUES ({placeholders}) "
                f"ON CONFLICT(account_id, web_book_id) DO UPDATE SET {updates}",
                values,
            )
            conn.commit()
        finally:
            conn.close()

    def get_book(self, account_id: str, web_book_id: str) -> dict[str, Any] | None:
        self._init()
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM weread_books WHERE account_id = ? AND web_book_id = ?",
                (account_id, web_book_id),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_books(
        self,
        account_id: str,
        *,
        query: str = "",
        status: str = "",
        cursor: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        self._init()
        conn = self.connect()
        try:
            sql = "SELECT * FROM weread_books WHERE account_id = ?"
            args: list[Any] = [account_id]
            if query:
                sql += " AND title LIKE ?"
                args.append(f"%{query}%")
            if status:
                sql += " AND status = ?"
                args.append(status)
            if cursor:
                sql += " AND web_book_id > ?"
                args.append(cursor)
            sql += " ORDER BY web_book_id ASC LIMIT ?"
            args.append(max(1, min(int(limit), 200)))
            rows = conn.execute(sql, args).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def count_books(self, account_id: str) -> int:
        if not account_id:
            return 0
        self._init()
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM weread_books WHERE account_id = ?",
                (account_id,),
            ).fetchone()
            return int(row["n"]) if row is not None else 0
        finally:
            conn.close()

    def update_book_api_id(
        self, account_id: str, web_book_id: str, api_book_id: str, id_source: str
    ) -> None:
        self._init()
        conn = self.connect()
        try:
            conn.execute(
                "UPDATE weread_books SET api_book_id = ?, id_source = ?, id_resolved_at = ? "
                "WHERE account_id = ? AND web_book_id = ?",
                (api_book_id, id_source, now(), account_id, web_book_id),
            )
            conn.commit()
        finally:
            conn.close()

    # -- chapters --------------------------------------------------------

    def replace_chapters(self, account_id: str, book_id: str, chapters: list[dict[str, Any]]) -> None:
        self._init()
        conn = self.connect()
        try:
            conn.execute("DELETE FROM weread_chapters WHERE account_id = ? AND book_id = ?", (account_id, book_id))
            conn.executemany(
                "INSERT OR REPLACE INTO weread_chapters (account_id, book_id, chapter_id, "
                "chapter_index, title, level, word_count, parent_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        account_id,
                        book_id,
                        ch.get("chapter_id", ""),
                        ch.get("chapter_index", 0),
                        ch.get("title", ""),
                        ch.get("level", 1),
                        ch.get("word_count", 0),
                        ch.get("parent_id", ""),
                    )
                    for ch in chapters
                ],
            )
            conn.commit()
        finally:
            conn.close()

    def list_chapters(self, account_id: str, book_id: str) -> list[dict[str, Any]]:
        self._init()
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM weread_chapters WHERE account_id = ? AND book_id = ? "
                "ORDER BY chapter_index ASC",
                (account_id, book_id),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # -- selections ------------------------------------------------------

    def upsert_selection(self, row: dict[str, Any]) -> dict[str, Any]:
        """Insert or return the existing selection on (account, book, chapter, quote_hash)."""
        self._init()
        conn = self.connect()
        try:
            existing = conn.execute(
                "SELECT * FROM weread_selections WHERE account_id = ? AND book_id = ? "
                "AND chapter_id = ? AND quote_hash = ? AND deleted_at = 0",
                (row["account_id"], row["book_id"], row.get("chapter_id", ""), row["quote_hash"]),
            ).fetchone()
            if existing:
                return dict(existing)
            conn.execute(
                "INSERT INTO weread_selections (selection_id, account_id, book_id, chapter_id, "
                "chapter_title, quote, quote_hash, note, source, source_url, note_id, locator, "
                "range, color, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["selection_id"],
                    row["account_id"],
                    row["book_id"],
                    row.get("chapter_id", ""),
                    row.get("chapter_title", ""),
                    row["quote"],
                    row["quote_hash"],
                    row.get("note", ""),
                    row.get("source", "clipboard"),
                    row.get("source_url", ""),
                    row.get("note_id", ""),
                    row.get("locator", ""),
                    row.get("range", ""),
                    row.get("color", ""),
                    row.get("created_at", now()),
                    row.get("updated_at", now()),
                ),
            )
            conn.commit()
            return row
        finally:
            conn.close()

    def list_selections(
        self,
        account_id: str,
        *,
        book_id: str = "",
        chapter_id: str = "",
        source: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        self._init()
        conn = self.connect()
        try:
            sql = "SELECT * FROM weread_selections WHERE account_id = ? AND deleted_at = 0"
            args: list[Any] = [account_id]
            if book_id:
                sql += " AND book_id = ?"
                args.append(book_id)
            if chapter_id:
                sql += " AND chapter_id = ?"
                args.append(chapter_id)
            if source:
                sql += " AND source = ?"
                args.append(source)
            sql += " ORDER BY updated_at DESC LIMIT ?"
            # Internal callers (the reading bridge) materialise every selection
            # of a book, so the cap must cover a heavy highlighter; the router
            # still asks for a page-sized slice. 10k is a hard ceiling that
            # keeps the response bounded on the pathological side.
            args.append(max(1, min(int(limit), 10000)))
            rows = conn.execute(sql, args).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_selection(self, selection_id: str) -> dict[str, Any] | None:
        self._init()
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM weread_selections WHERE selection_id = ? AND deleted_at = 0",
                (selection_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def delete_selection(self, selection_id: str) -> None:
        self._init()
        conn = self.connect()
        try:
            conn.execute(
                "UPDATE weread_selections SET deleted_at = ? WHERE selection_id = ?",
                (now(), selection_id),
            )
            conn.commit()
        finally:
            conn.close()

    # -- notes (M2) ------------------------------------------------------

    def upsert_note(self, row: dict[str, Any]) -> None:
        self._init()
        conn = self.connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO weread_notes (account_id, note_id, book_id, chapter_id, "
                "chapter_title, kind, quote, note, color, range, position_json, "
                "remote_created_at, remote_updated_at, sync_state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["account_id"],
                    row["note_id"],
                    row.get("book_id", ""),
                    row.get("chapter_id", ""),
                    row.get("chapter_title", ""),
                    row.get("kind", "highlight"),
                    row.get("quote", ""),
                    row.get("note", ""),
                    row.get("color", ""),
                    row.get("range", ""),
                    _serialize_json(row.get("position_json")),
                    row.get("remote_created_at", 0),
                    row.get("remote_updated_at", 0),
                    row.get("sync_state", "synced"),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def search_notes(
        self,
        account_id: str,
        query: str,
        *,
        book_id: str = "",
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        self._init()
        conn = self.connect()
        try:
            sql = (
                "SELECT * FROM weread_notes WHERE account_id = ? "
                "AND (quote LIKE ? OR note LIKE ?) AND sync_state != 'external_removed'"
            )
            args: list[Any] = [account_id, f"%{query}%", f"%{query}%"]
            if book_id:
                sql += " AND book_id = ?"
                args.append(book_id)
            sql += " ORDER BY remote_updated_at DESC LIMIT ?"
            args.append(max(1, min(int(limit), 100)))
            rows = conn.execute(sql, args).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def list_notes(
        self,
        account_id: str,
        *,
        book_id: str = "",
        kind: str = "",
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        self._init()
        conn = self.connect()
        try:
            sql = "SELECT * FROM weread_notes WHERE account_id = ? AND sync_state != 'external_removed'"
            args: list[Any] = [account_id]
            if book_id:
                sql += " AND book_id = ?"
                args.append(book_id)
            if kind:
                sql += " AND kind = ?"
                args.append(kind)
            sql += " ORDER BY remote_updated_at DESC LIMIT ?"
            # Internal callers (the per-book KB generator) scan every note of a
            # book; the router still asks for a page-sized slice. 10k is a hard
            # ceiling that keeps the response bounded on the pathological side,
            # mirroring the selection scan cap below.
            args.append(max(1, min(int(limit), 10000)))
            rows = conn.execute(sql, args).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_note(self, account_id: str, note_id: str) -> dict[str, Any] | None:
        self._init()
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM weread_notes WHERE account_id = ? AND note_id = ?",
                (account_id, note_id),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def mark_note_external_removed(self, account_id: str, note_id: str) -> None:
        self._init()
        conn = self.connect()
        try:
            conn.execute(
                "UPDATE weread_notes SET sync_state = 'external_removed' WHERE account_id = ? AND note_id = ?",
                (account_id, note_id),
            )
            conn.commit()
        finally:
            conn.close()

    # -- per-book KB (M3) --------------------------------------------------

    def upsert_book_kb(self, row: dict[str, Any]) -> None:
        self._init()
        conn = self.connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO weread_book_kbs (book_kb_id, account_id, web_book_id, "
                "material_id, kb_name, status, auto_index_discussions, counts_json, "
                "last_indexed_at, last_error, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["book_kb_id"],
                    row["account_id"],
                    row["web_book_id"],
                    row.get("material_id", ""),
                    row.get("kb_name", ""),
                    row.get("status", "absent"),
                    row.get("auto_index_discussions", 1),
                    _serialize_json(row.get("counts_json")),
                    row.get("last_indexed_at", 0),
                    row.get("last_error", ""),
                    row.get("created_at", now()),
                    row.get("updated_at", now()),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def get_book_kb(self, account_id: str, web_book_id: str) -> dict[str, Any] | None:
        self._init()
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM weread_book_kbs WHERE account_id = ? AND web_book_id = ?",
                (account_id, web_book_id),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_book_kbs(self, account_id: str) -> list[dict[str, Any]]:
        self._init()
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM weread_book_kbs WHERE account_id = ? ORDER BY updated_at DESC",
                (account_id,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def delete_book_kb(self, account_id: str, web_book_id: str) -> None:
        self._init()
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT book_kb_id FROM weread_book_kbs WHERE account_id = ? AND web_book_id = ?",
                (account_id, web_book_id),
            ).fetchone()
            if row:
                conn.execute(
                    "DELETE FROM weread_kb_documents WHERE book_kb_id = ?", (row["book_kb_id"],)
                )
            conn.execute(
                "DELETE FROM weread_book_kbs WHERE account_id = ? AND web_book_id = ?",
                (account_id, web_book_id),
            )
            conn.commit()
        finally:
            conn.close()

    # -- discussions (M3) ---------------------------------------------------

    def upsert_discussion(self, row: dict[str, Any]) -> None:
        self._init()
        conn = self.connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO weread_discussions (discussion_id, account_id, web_book_id, "
                "selection_ids_json, chapter_id, chapter_title, question, answer, citations_json, "
                "capability, index_state, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["discussion_id"],
                    row["account_id"],
                    row["web_book_id"],
                    str(row.get("selection_ids_json") or []),
                    row.get("chapter_id", ""),
                    row.get("chapter_title", ""),
                    row.get("question", ""),
                    row.get("answer", ""),
                    str(row.get("citations_json") or []),
                    row.get("capability", "chat"),
                    row.get("index_state", "pending"),
                    row.get("created_at", now()),
                    row.get("updated_at", now()),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def list_discussions(
        self, account_id: str, *, web_book_id: str = "", limit: int = 20
    ) -> list[dict[str, Any]]:
        self._init()
        conn = self.connect()
        try:
            sql = "SELECT * FROM weread_discussions WHERE account_id = ?"
            args: list[Any] = [account_id]
            if web_book_id:
                sql += " AND web_book_id = ?"
                args.append(web_book_id)
            sql += " ORDER BY created_at DESC LIMIT ?"
            # Internal callers (the per-book KB generator) scan every
            # discussion of a book; the router still asks for a page-sized
            # slice. 10k is the same hard ceiling as the other scans.
            args.append(max(1, min(int(limit), 10000)))
            rows = conn.execute(sql, args).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_discussion(self, discussion_id: str) -> dict[str, Any] | None:
        self._init()
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM weread_discussions WHERE discussion_id = ?", (discussion_id,)
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def delete_discussion(self, discussion_id: str) -> None:
        self._init()
        conn = self.connect()
        try:
            conn.execute("DELETE FROM weread_discussions WHERE discussion_id = ?", (discussion_id,))
            conn.commit()
        finally:
            conn.close()

    # -- KB documents (M3) ----------------------------------------------------

    def upsert_kb_document(self, row: dict[str, Any]) -> None:
        self._init()
        conn = self.connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO weread_kb_documents (book_kb_id, doc_id, source_kind, "
                "source_id, relative_path, content_hash, index_state, indexed_at, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["book_kb_id"],
                    row["doc_id"],
                    row["source_kind"],
                    row["source_id"],
                    row["relative_path"],
                    row.get("content_hash", ""),
                    row.get("index_state", "pending"),
                    row.get("indexed_at", 0),
                    row.get("error", ""),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def delete_kb_document(self, book_kb_id: str, doc_id: str) -> None:
        self._init()
        conn = self.connect()
        try:
            conn.execute(
                "DELETE FROM weread_kb_documents WHERE book_kb_id = ? AND doc_id = ?",
                (book_kb_id, doc_id),
            )
            conn.commit()
        finally:
            conn.close()

    def list_kb_documents(self, book_kb_id: str) -> list[dict[str, Any]]:
        self._init()
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM weread_kb_documents WHERE book_kb_id = ?", (book_kb_id,)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def mark_kb_documents_dirty(self, book_kb_id: str, source_ids: list[str]) -> None:
        """Mark matching KB documents pending so the debounce re-indexes them."""
        if not source_ids:
            return
        self._init()
        conn = self.connect()
        try:
            conn.executemany(
                "UPDATE weread_kb_documents SET index_state = 'pending' WHERE book_kb_id = ? AND doc_id = ?",
                [(book_kb_id, doc_id) for doc_id in source_ids],
            )
            conn.commit()
        finally:
            conn.close()

    def mark_kb_documents_indexed(
        self, book_kb_id: str, doc_ids: list[str], indexed_at: float = 0
    ) -> None:
        """Mark the given documents indexed after a successful re-index."""
        if not doc_ids:
            return
        self._init()
        conn = self.connect()
        try:
            conn.executemany(
                "UPDATE weread_kb_documents SET index_state = 'indexed', indexed_at = ?, "
                "error = '' WHERE book_kb_id = ? AND doc_id = ?",
                [(indexed_at, book_kb_id, doc_id) for doc_id in doc_ids],
            )
            conn.commit()
        finally:
            conn.close()


    # -- Chrome extension pairing (M5-1) -------------------------------------

    def issue_extension_token(
        self,
        account_id: str,
        *,
        token_hash: str,
        expires_at: float,
        username: str = "",
        role: str = "user",
    ) -> dict[str, Any]:
        """Record a one-time pairing token (hash only) for the account.

        ``username``/``role`` are captured at issue time from the authenticated
        session so the extension's device row can rebuild the exact user
        identity at pair time (works even when AUTH_ENABLED=false).
        """
        self._init()
        conn = self.connect()
        try:
            token_id = f"wxt_{uuid.uuid4().hex[:12]}"
            conn.execute(
                "INSERT INTO weread_extension_tokens (token_id, account_id, token_hash, "
                "username, role, created_at, expires_at, consumed_at, revoked_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0)",
                (token_id, account_id, token_hash, username, role, now(), expires_at),
            )
            conn.commit()
            return {
                "token_id": token_id,
                "account_id": account_id,
                "username": username,
                "role": role,
                "created_at": now(),
                "expires_at": expires_at,
                "consumed_at": 0,
                "revoked_at": 0,
            }
        finally:
            conn.close()

    def consume_extension_token(self, token_hash: str, *, at: float) -> dict[str, Any] | None:
        """Atomically consume a one-time token.

        Returns the token row when it exists, is unexpired, unrevoked and
        unconsumed; consumes it in the same statement. ``None`` for a missing,
        expired, revoked or already-used token — callers map that to a 401.
        """
        self._init()
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM weread_extension_tokens WHERE token_hash = ? "
                "AND consumed_at = 0 AND revoked_at = 0 AND expires_at > ?",
                (token_hash, at),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE weread_extension_tokens SET consumed_at = ? WHERE token_id = ?",
                (at, row["token_id"]),
            )
            conn.commit()
            return dict(row)
        finally:
            conn.close()

    def purge_extension_tokens(self, account_id: str) -> None:
        """Delete every pending token for the account (logout path)."""
        self._init()
        conn = self.connect()
        try:
            conn.execute(
                "DELETE FROM weread_extension_tokens WHERE account_id = ?", (account_id,)
            )
            conn.commit()
        finally:
            conn.close()

    def register_extension_device(
        self,
        *,
        device_id: str,
        device_key_hash: str,
        account_id: str,
        username: str,
        role: str,
        device_name: str,
    ) -> dict[str, Any]:
        """Register a paired extension device (device key hash only)."""
        self._init()
        conn = self.connect()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO weread_extension_devices (device_id, device_key_hash, "
                "account_id, username, role, device_name, created_at, last_used_at, revoked_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0)",
                (
                    device_id,
                    device_key_hash,
                    account_id,
                    username,
                    role,
                    device_name,
                    now(),
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM weread_extension_devices WHERE device_key_hash = ?",
                (device_key_hash,),
            ).fetchone()
            return dict(row)
        finally:
            conn.close()

    def get_extension_device_by_key_hash(
        self, device_key_hash: str,
    ) -> dict[str, Any] | None:
        self._init()
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM weread_extension_devices WHERE device_key_hash = ?",
                (device_key_hash,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_extension_device_by_id(self, device_id: str) -> dict[str, Any] | None:
        self._init()
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM weread_extension_devices WHERE device_id = ?",
                (device_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_extension_devices(self, account_id: str) -> list[dict[str, Any]]:
        self._init()
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM weread_extension_devices WHERE account_id = ? "
                "ORDER BY created_at DESC",
                (account_id,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def touch_extension_device(self, device_key_hash: str, *, at: float) -> None:
        self._init()
        conn = self.connect()
        try:
            conn.execute(
                "UPDATE weread_extension_devices SET last_used_at = ? WHERE device_key_hash = ?",
                (at, device_key_hash),
            )
            conn.commit()
        finally:
            conn.close()

    def revoke_extension_device(self, device_id: str, *, at: float) -> None:
        self._init()
        conn = self.connect()
        try:
            conn.execute(
                "UPDATE weread_extension_devices SET revoked_at = ? WHERE device_id = ?",
                (at, device_id),
            )
            conn.commit()
        finally:
            conn.close()

    def revoke_all_extension_devices(self, account_id: str, *, at: float) -> None:
        """Revoke every device of an account (logout path; keys stop working)."""
        self._init()
        conn = self.connect()
        try:
            conn.execute(
                "UPDATE weread_extension_devices SET revoked_at = ? WHERE account_id = ? "
                "AND revoked_at = 0",
                (at, account_id),
            )
            conn.commit()
        finally:
            conn.close()


__all__ = ["WereadAccountStore"]
