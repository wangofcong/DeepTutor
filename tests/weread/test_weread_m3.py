"""M3 tests: per-book ``weread_book`` KB lifecycle, documents, discussions, API.

Run: `.venv/bin/python -I tests/weread/test_weread_m3.py`
or `.venv/bin/python -m pytest tests/weread/test_weread_m3.py -q`.

Covers:
- kb_docs document builders (five kinds, frontmatter, authority, splitting).
- ``WereadBookKbService`` lifecycle: absent → lazy create → ready, incremental
  sync, stale-doc removal on selection/note/discussion deletion, delete keeps
  sources, settings toggle, debounce scheduling.
- ``WereadDiscussionRecorder``: binding extraction + persistence.
- Router endpoints: /kb status/create/sync/rebuild/settings/delete,
  /book-kbs, /discussions list/delete.

Isolation: ``WereadAccountStore`` is redirected to a fresh temp SQLite per test
and the constructor patch is undone after each test, so modules in
``tests/weread/`` never chain each other's temp DBs. ``load_settings`` is
patched to return defaults (no writes to ``data/user/settings``), and
``WereadKbIndexer.index_files`` is faked so no real embedding model is needed.
"""

import asyncio
import json
import sys
import tempfile
import traceback
from pathlib import Path

sys.path.insert(0, "/home/wc/project/DeepTutor")

import pytest
from fastapi import FastAPI, Depends
from fastapi.testclient import TestClient

from deeptutor.weread.account_store import WereadAccountStore, now
from deeptutor.weread.models import quote_hash

if not hasattr(WereadAccountStore, "_pristine_init"):
    WereadAccountStore._pristine_init = WereadAccountStore.__init__
_PRISTINE_INIT = WereadAccountStore._pristine_init

# Mirrors DEFAULT_SETTINGS; avoids importing load_settings (which writes files).
_FAKE_SETTINGS = {
    "enabled": False,
    "login_mode": "browser_qr",
    "session_mode": "http_session",
    "content_mode": "user_selection",
    "selection_max_chars": 2000,
    "notes_sync_interval_seconds": 300,
    "book_kb_enabled": True,
    "book_kb_auto_create": True,
    "book_kb_auto_index_discussions": True,
    "book_kb_rag_provider": "",
    "book_kb_retrieval_top_k": 6,
    "book_kb_discussion_max_chars": 4000,
    "desktop_bridge_enabled": False,
    "extension_enabled": False,
    "retention_days": 0,
    "log_content": False,
}

ACCOUNT = "acct_a"
BOOK = "abc123456789012345678901"


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    db_path = tmp_path / "weread.sqlite3"
    WereadAccountStore.__init__ = lambda self, _db_path=None: _PRISTINE_INIT(
        self, db_path=db_path
    )
    monkeypatch.setattr(
        "deeptutor.weread.settings.load_settings", lambda **kw: dict(_FAKE_SETTINGS)
    )
    # Fake the incremental indexer: no real embeddings, record what is indexed.
    from deeptutor.weread.kb_index import WereadKbIndexer

    calls: list[list[str]] = []
    async def _fake_index_files(self, files):
        calls.append(sorted(str(f) for f in files))
        return len(files)

    monkeypatch.setattr(WereadKbIndexer, "index_files", _fake_index_files)
    yield {"tmp": tmp_path, "indexed_calls": calls}
    # Clear the module-level debounce registry so no pending entry leaks into
    # the next test (the recorder tests schedule syncs that never drain).
    from deeptutor.weread.book_kb import clear_kb_syncs

    clear_kb_syncs()
    WereadAccountStore.__init__ = _PRISTINE_INIT


def _store() -> WereadAccountStore:
    return WereadAccountStore()


def _service(tmp_path: Path) -> Any:
    from deeptutor.weread.book_kb import WereadBookKbService

    return WereadBookKbService(base_dir=tmp_path / "kbs", store=_store())


def _seed_book(
    store: WereadAccountStore,
    book_id: str = BOOK,
    title: str = "测试书",
    api_book_id: str = "12345",
) -> None:
    store.upsert_book(
        ACCOUNT,
        {
            "web_book_id": book_id,
            "api_book_id": api_book_id,
            "title": title,
            "author": "作者",
            "synced_at": now(),
        },
    )
    store.replace_chapters(
        ACCOUNT,
        book_id,
        [
            {"chapter_id": "c1", "chapter_index": 1, "title": "第一章", "level": 1},
            {"chapter_id": "c2", "chapter_index": 2, "title": "第二章", "level": 1},
        ],
    )


def _seed_highlight(
    store: WereadAccountStore,
    note_id: str = "bm_1",
    quote: str = "这是用户选中的段落",
    chapter_id: str = "c1",
) -> None:
    store.upsert_note(
        {
            "account_id": ACCOUNT,
            "note_id": note_id,
            "book_id": BOOK,
            "chapter_id": chapter_id,
            "chapter_title": "第一章" if chapter_id == "c1" else "第二章",
            "kind": "highlight",
            "quote": quote,
            "note": "",
            "color": "",
            "range": "r1",
            "position_json": {},
            "remote_created_at": now(),
            "remote_updated_at": now(),
            "sync_state": "synced",
        }
    )


def _seed_selection(
    store: WereadAccountStore,
    selection_id: str = "sel_1",
    note: str = "",
    quote: str = "选中片段",
) -> None:
    store.upsert_selection(
        {
            "selection_id": selection_id,
            "account_id": ACCOUNT,
            "book_id": BOOK,
            "chapter_id": "c1",
            "chapter_title": "第一章",
            "quote": quote,
            "quote_hash": quote_hash(quote),
            "note": note,
            "source": "clipboard",
            "source_url": "",
            "note_id": "",
            "locator": "",
            "range": "",
            "color": "",
            "created_at": now(),
            "updated_at": now(),
        }
    )


def _run(coro) -> Any:
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# kb_docs builders
# ---------------------------------------------------------------------------

def test_doc_ids_and_paths() -> None:
    from deeptutor.weread import kb_docs

    assert kb_docs.doc_id_for("weread_highlight", "bm_1") == "weread_highlight:bm_1"
    assert kb_docs.relative_path_for("weread_highlight", "bm_1") == "highlights/bm_1.md"
    assert kb_docs.relative_path_for("deep_tutor_discussion", "d1") == "discussions/d1.md"
    assert kb_docs.relative_path_for("deep_tutor_note", "s1") == "notes/s1.md"
    assert kb_docs.relative_path_for("weread_book_meta", "meta") == "book.md"


def test_highlight_doc_primary_with_quote() -> None:
    from deeptutor.weread import kb_docs

    store = _store()
    _seed_book(store)
    _seed_highlight(store)
    note = store.list_notes(ACCOUNT, book_id=BOOK)[0]
    doc = kb_docs.build_highlight_doc(store.get_book(ACCOUNT, BOOK), note)
    assert doc["source_kind"] == kb_docs.WEREAD_HIGHLIGHT
    assert doc["relative_path"] == "highlights/bm_1.md"
    assert "这是用户选中的段落" in doc["content"]
    assert "authority: primary" in doc["content"]
    assert "chapter_name: 第一章" in doc["content"]
    assert "external_id: bm_1" in doc["content"]


def test_discussion_doc_secondary_and_truncated() -> None:
    from deeptutor.weread import kb_docs

    store = _store()
    _seed_book(store)
    store.upsert_discussion(
        {
            "discussion_id": "disc_1",
            "account_id": ACCOUNT,
            "web_book_id": BOOK,
            "selection_ids_json": ["sel_1"],
            "chapter_id": "c1",
            "chapter_title": "第一章",
            "question": "什么意思",
            "answer": "回答" * 3000,
            "citations_json": [],
            "capability": "chat",
            "index_state": "pending",
            "created_at": now(),
            "updated_at": now(),
        }
    )
    discussion = store.list_discussions(ACCOUNT, web_book_id=BOOK)[0]
    doc = kb_docs.build_discussion_doc(
        store.get_book(ACCOUNT, BOOK), discussion, max_chars=4000
    )
    assert doc["source_kind"] == kb_docs.DEEP_TUTOR_DISCUSSION
    assert "authority: secondary" in doc["content"]
    assert len(doc["content"]) <= 4000 + 400  # frontmatter + truncation bound


def test_book_meta_doc_has_no_chapter_text() -> None:
    from deeptutor.weread import kb_docs

    store = _store()
    _seed_book(store)
    doc = kb_docs.build_book_meta_doc(
        store.get_book(ACCOUNT, BOOK), store.list_chapters(ACCOUNT, BOOK)
    )
    assert doc["source_kind"] == kb_docs.WEREAD_BOOK_META
    assert doc["relative_path"] == "book.md"
    assert "《测试书》" in doc["content"]
    assert "作者：作者" in doc["content"]
    assert "- 第一章" in doc["content"]
    # Never any chapter body text — only titles.
    assert "这是用户选中的段落" not in doc["content"]


def test_long_quote_is_split_but_never_extended() -> None:
    from deeptutor.weread import kb_docs

    store = _store()
    _seed_book(store)
    long_quote = "段落甲。" * 500 + "\n\n" + "段落乙。" * 500  # > 2000 chars
    _seed_highlight(store, note_id="bm_long", quote=long_quote)
    note = store.get_note(ACCOUNT, "bm_long")
    assert note is not None
    doc = kb_docs.build_highlight_doc(store.get_book(ACCOUNT, BOOK), note)
    body = doc["content"]
    chunks = kb_docs._split_paragraphs(long_quote)
    for chunk in chunks:
        assert chunk in body
    assert len(chunks[0]) <= kb_docs.MAX_QUOTE_CHARS


# ---------------------------------------------------------------------------
# WereadBookKbService lifecycle
# ---------------------------------------------------------------------------

def test_absent_when_book_has_no_user_content(tmp_path) -> None:
    store = _store()
    _seed_book(store)  # book on shelf, no highlights/selections/discussions
    svc = _service(tmp_path)
    result = _run(svc.sync_book(ACCOUNT, BOOK))
    assert result["status"] == "absent"
    assert store.get_book_kb(ACCOUNT, BOOK) is None
    assert not (tmp_path / "kbs" / svc.kb_id_for(ACCOUNT, BOOK)).exists()


def test_lazy_create_on_first_highlight(tmp_path) -> None:
    store = _store()
    _seed_book(store)
    _seed_highlight(store)
    svc = _service(tmp_path)
    kb_id = svc.kb_id_for(ACCOUNT, BOOK)

    result = _run(svc.sync_book(ACCOUNT, BOOK))
    assert result["status"] == "ready", result
    assert result["indexed"] >= 2  # highlight + book.md

    kb = store.get_book_kb(ACCOUNT, BOOK)
    assert kb["status"] == "ready"
    # Display name is the 《书名》, the registered KB id stays stable.
    assert kb["kb_name"] == "《测试书》"
    counts = json.loads(kb["counts_json"])
    assert counts["highlights"] == 1
    assert counts["book"] == 1
    assert counts["documents"] == 2

    kb_dir = tmp_path / "kbs" / kb_id
    assert (kb_dir / "raw" / "highlights" / "bm_1.md").exists()
    assert (kb_dir / "raw" / "book.md").exists()
    # Ledger rows exist and are marked indexed.
    docs = {r["doc_id"]: r for r in store.list_kb_documents(kb_id)}
    assert "weread_highlight:bm_1" in docs
    assert docs["weread_highlight:bm_1"]["index_state"] == "indexed"
    assert docs["weread_book_meta:meta"]["index_state"] == "indexed"
    # Config entry registered.
    config = json.loads((tmp_path / "kbs" / "kb_config.json").read_text(encoding="utf-8"))
    entry = config["knowledge_bases"][kb_id]
    assert entry["type"] == "weread_book"
    assert entry["generated"] is True
    # Book row advertises the KB.
    assert store.get_book(ACCOUNT, BOOK)["book_kb_id"] == kb_id


def test_incremental_sync_adds_only_new_docs(tmp_path) -> None:
    store = _store()
    _seed_book(store)
    _seed_highlight(store, note_id="bm_1")
    svc = _service(tmp_path)
    _run(svc.sync_book(ACCOUNT, BOOK))
    kb_id = svc.kb_id_for(ACCOUNT, BOOK)
    first_indexed = sorted(str(f) for f in (tmp_path / "kbs" / kb_id / "raw").rglob("*") if f.is_file())

    _seed_highlight(store, note_id="bm_2", quote="第二段")
    result = _run(svc.sync_book(ACCOUNT, BOOK))
    assert result["status"] == "ready"
    counts = svc.get_status(ACCOUNT, BOOK)["counts"]
    assert counts["highlights"] == 2
    docs = store.list_kb_documents(kb_id)
    assert len(docs) == 3
    states = {r["doc_id"]: r["index_state"] for r in docs}
    assert states["weread_highlight:bm_2"] == "indexed"
    second_indexed = sorted(
        str(f) for f in (tmp_path / "kbs" / kb_id / "raw").rglob("*") if f.is_file()
    )
    assert len(second_indexed) == len(first_indexed) + 1


def test_deletion_removes_doc_and_ledger(tmp_path) -> None:
    store = _store()
    _seed_book(store)
    _seed_highlight(store, note_id="bm_1")
    _seed_selection(store, selection_id="sel_1", note="我的笔记")
    svc = _service(tmp_path)
    _run(svc.sync_book(ACCOUNT, BOOK))
    kb_id = svc.kb_id_for(ACCOUNT, BOOK)
    assert (tmp_path / "kbs" / kb_id / "raw" / "notes" / "sel_1.md").exists()

    # Delete the selection; the next sync must drop its note doc (file + row).
    store.delete_selection("sel_1")
    svc.on_selection_deleted(account_id=ACCOUNT, web_book_id=BOOK, selection_id="sel_1")
    result = _run(svc.sync_book(ACCOUNT, BOOK))
    assert result["status"] == "ready"
    assert not (tmp_path / "kbs" / kb_id / "raw" / "notes" / "sel_1.md").exists()
    doc_ids = {r["doc_id"] for r in store.list_kb_documents(kb_id)}
    assert "deep_tutor_note:sel_1" not in doc_ids
    assert "weread_highlight:bm_1" in doc_ids


def test_explicit_create_on_empty_book(tmp_path) -> None:
    store = _store()
    _seed_book(store)  # no user content
    svc = _service(tmp_path)
    result = _run(svc.create(ACCOUNT, BOOK))
    # Explicit create builds the structural book.md even without content.
    assert result["status"] == "ready", result
    kb_id = svc.kb_id_for(ACCOUNT, BOOK)
    assert (tmp_path / "kbs" / kb_id / "raw" / "book.md").exists()
    counts = svc.get_status(ACCOUNT, BOOK)["counts"]
    assert counts["documents"] == 1
    assert counts["book"] == 1
    # /book-kbs listing carries the display name and the shelf title.
    rows = svc.list_for_account(ACCOUNT)
    assert len(rows) == 1
    assert rows[0]["kb_name"] == "《测试书》"
    assert rows[0]["title"] == "测试书"
    assert rows[0]["book_kb_id"] == kb_id


def test_delete_removes_kb_keeps_sources(tmp_path) -> None:
    store = _store()
    _seed_book(store)
    _seed_highlight(store)
    _seed_selection(store, selection_id="sel_1", note="n")
    svc = _service(tmp_path)
    _run(svc.sync_book(ACCOUNT, BOOK))
    kb_id = svc.kb_id_for(ACCOUNT, BOOK)
    assert (tmp_path / "kbs" / kb_id).exists()

    assert svc.delete(ACCOUNT, BOOK) is True
    assert not (tmp_path / "kbs" / kb_id).exists()
    assert store.get_book_kb(ACCOUNT, BOOK) is None
    assert store.list_kb_documents(kb_id) == []
    config = json.loads((tmp_path / "kbs" / "kb_config.json").read_text(encoding="utf-8"))
    assert kb_id not in config["knowledge_bases"]
    # Sources survive.
    assert len(store.list_notes(ACCOUNT, book_id=BOOK)) == 1
    assert len(store.list_selections(ACCOUNT, book_id=BOOK)) == 1
    # Book pointer cleared.
    assert store.get_book(ACCOUNT, BOOK)["book_kb_id"] == ""
    # Idempotent.
    assert svc.delete(ACCOUNT, BOOK) is False


def test_generated_kb_rejects_manual_uploads(tmp_path) -> None:
    """M3 acceptance 8: a ``weread_book`` KB is generated/read-only — the upload
    path refuses user files (``generated_kb_read_only``), so a PDF or a whole
    book can never be stuffed into it (design §8.6.2, §13.2)."""
    from deeptutor.knowledge.kb_types import is_connected_kb, is_generated_kb

    store = _store()
    _seed_book(store)
    _seed_highlight(store)
    svc = _service(tmp_path)
    _run(svc.sync_book(ACCOUNT, BOOK))

    kb_id = svc.kb_id_for(ACCOUNT, BOOK)
    config = json.loads(
        (tmp_path / "kbs" / "kb_config.json").read_text(encoding="utf-8")
    )
    entry = config["knowledge_bases"][kb_id]
    # The KB is generated (system-managed) — never a connected pointer.
    assert is_generated_kb(entry)
    assert not is_connected_kb(entry)

    # The knowledge router guard maps the same predicate to a 409.
    from deeptutor.api.routers.knowledge import _assert_not_generated_kb
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        _assert_not_generated_kb(kb_id, entry)
    assert exc.value.status_code == 409
    assert "generated_kb_read_only" in str(exc.value.detail)


def test_update_settings_toggles_discussion_indexing(tmp_path) -> None:
    store = _store()
    _seed_book(store)
    _seed_highlight(store)
    svc = _service(tmp_path)
    _run(svc.sync_book(ACCOUNT, BOOK))

    view = svc.update_settings(ACCOUNT, BOOK, {"auto_index_discussions": False})
    assert view["auto_index_discussions"] is False
    kb = store.get_book_kb(ACCOUNT, BOOK)
    assert kb["auto_index_discussions"] == 0
    # With the flag off, a discussion does not schedule a sync.
    from deeptutor.weread.book_kb import pending_kb_syncs, due_kb_syncs

    pending_before = pending_kb_syncs()
    svc.on_discussion(account_id=ACCOUNT, web_book_id=BOOK, discussion_id="d1")
    assert pending_kb_syncs() == pending_before
    # Re-enable → schedules again.
    svc.update_settings(ACCOUNT, BOOK, {"auto_index_discussions": True})
    svc.on_discussion(account_id=ACCOUNT, web_book_id=BOOK, discussion_id="d1")
    assert pending_kb_syncs() > pending_before
    due_kb_syncs()  # drain


def test_debounce_scheduling_and_drain(tmp_path) -> None:
    from deeptutor.weread.book_kb import due_kb_syncs, pending_kb_syncs, schedule_kb_sync

    store = _store()
    _seed_book(store)
    _seed_highlight(store)
    svc = _service(tmp_path)
    _run(svc.sync_book(ACCOUNT, BOOK))
    # A fresh highlight schedules a debounce.
    assert pending_kb_syncs() == 0
    svc.on_notes_synced(account_id=ACCOUNT, web_book_id=BOOK, chapter_ids=["c1"])
    assert pending_kb_syncs() == 1
    # Coalesced: a second notify keeps one entry.
    svc.on_selection(account_id=ACCOUNT, web_book_id=BOOK, chapter_id="c1", selection_id="s2")
    assert pending_kb_syncs() == 1
    # Drain (deadline passes) and the sync runs.
    schedule_kb_sync(ACCOUNT, BOOK, delay=0)
    due = due_kb_syncs()
    assert due == [(ACCOUNT, BOOK)]
    result = _run(svc.sync_book(ACCOUNT, BOOK))
    assert result["status"] == "ready"


# ---------------------------------------------------------------------------
# WereadDiscussionRecorder
# ---------------------------------------------------------------------------

def test_recorder_extracts_binding_and_persists(tmp_path) -> None:
    from deeptutor.events.event_bus import Event, EventType
    from deeptutor.weread.discussion import WereadDiscussionRecorder

    store = _store()
    _seed_book(store)
    _seed_selection(store, selection_id="sel_1", note="", quote="选中片段")
    svc = _service(tmp_path)
    recorder = WereadDiscussionRecorder(store=store, service=svc)

    event = Event(
        type=EventType.CAPABILITY_COMPLETE,
        task_id="t1",
        user_input="这个段落什么意思",
        agent_output="它在讨论……",
        metadata={
            "weread_account_id": ACCOUNT,
            "weread_web_book_id": BOOK,
            "weread_selection_ids": ["sel_1"],
            "weread_book_kb_id": svc.kb_id_for(ACCOUNT, BOOK),
            "capability": "chat",
        },
    )
    binding = recorder._binding_from(event)
    assert binding["account_id"] == ACCOUNT
    assert binding["web_book_id"] == BOOK
    assert binding["selection_ids"] == ["sel_1"]

    disc_id = recorder.record(event, **binding)
    assert disc_id is not None
    row = store.get_discussion(disc_id)
    assert row["account_id"] == ACCOUNT
    assert row["web_book_id"] == BOOK
    assert row["question"] == "这个段落什么意思"
    assert "它在讨论" in row["answer"]
    assert row["chapter_id"] == "c1"  # from the bound selection

    # Unrelated events (no weread binding) are ignored.
    other = Event(
        type=EventType.CAPABILITY_COMPLETE,
        task_id="t2",
        user_input="你好",
        agent_output="你好",
        metadata={"capability": "chat"},
    )
    assert recorder._binding_from(other) is None


def test_recorder_through_event_bus(tmp_path) -> None:
    import asyncio

    from deeptutor.events.event_bus import Event, EventType, get_event_bus
    from deeptutor.weread.discussion import WereadDiscussionRecorder

    store = _store()
    _seed_book(store)
    svc = _service(tmp_path)
    recorder = WereadDiscussionRecorder(store=store, service=svc)

    async def run() -> None:
        recorder.subscribe()
        bus = get_event_bus()
        await bus.publish(
            Event(
                type=EventType.CAPABILITY_COMPLETE,
                task_id="t1",
                user_input="解释一下",
                agent_output="好的，这段的意思是……",
                metadata={
                    "weread_account_id": ACCOUNT,
                    "weread_web_book_id": BOOK,
                    "weread_selection_ids": [],
                    "capability": "chat",
                },
            )
        )
        await bus.flush()
        recorder.unsubscribe()
        await bus.stop()

    asyncio.run(run())
    rows = store.list_discussions(ACCOUNT, web_book_id=BOOK)
    assert len(rows) == 1
    assert rows[0]["question"] == "解释一下"


# ---------------------------------------------------------------------------
# Router API
# ---------------------------------------------------------------------------

from deeptutor.api.routers import weread as router_mod  # noqa: E402
from deeptutor.api.routers.auth import require_auth, require_learning_surface  # noqa: E402
from deeptutor.multi_user.context import set_current_user  # noqa: E402
from deeptutor.multi_user.models import CurrentUser, UserScope  # noqa: E402


async def auth_override() -> None:
    set_current_user(
        CurrentUser(
            id=ACCOUNT,
            username="a",
            role="user",
            scope=UserScope(kind="user", user_id=ACCOUNT, root=Path("/tmp/weread_m3_scope")),
        )
    )


router_mod.is_enabled = lambda: True

app = FastAPI()
app.include_router(
    router_mod.router,
    prefix="/api/weread",
    dependencies=[Depends(require_learning_surface)],
)
app.dependency_overrides[require_auth] = auth_override
client = TestClient(app)


def test_api_book_kb_lifecycle(tmp_path, monkeypatch) -> None:
    store = _store()
    _seed_book(store)
    _seed_highlight(store)
    svc = _service(tmp_path)
    monkeypatch.setattr(router_mod, "_kb_service", lambda: svc)

    # absent first
    resp = client.get(f"/api/weread/books/{BOOK}/kb")
    assert resp.status_code == 200
    assert resp.json()["status"] == "absent"

    # create → ready
    resp = client.post(f"/api/weread/books/{BOOK}/kb")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ready"
    assert body["book_kb_id"] == svc.kb_id_for(ACCOUNT, BOOK)
    assert body["counts"]["highlights"] == 1

    # GET status
    resp = client.get(f"/api/weread/books/{BOOK}/kb")
    assert resp.json()["status"] == "ready"

    # manual sync (idempotent)
    resp = client.post(f"/api/weread/books/{BOOK}/kb/sync")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ready"

    # rebuild
    resp = client.post(f"/api/weread/books/{BOOK}/kb/rebuild")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ready"

    # settings toggle
    resp = client.patch(f"/api/weread/books/{BOOK}/kb", json={"auto_index_discussions": False})
    assert resp.status_code == 200
    assert resp.json()["auto_index_discussions"] is False

    # list
    resp = client.get("/api/weread/book-kbs")
    assert resp.status_code == 200
    assert resp.json()["count"] == 1

    # delete
    resp = client.delete(f"/api/weread/books/{BOOK}/kb")
    assert resp.status_code == 200
    resp = client.get(f"/api/weread/books/{BOOK}/kb")
    assert resp.json()["status"] == "absent"


def test_api_discussions_list_and_delete(tmp_path, monkeypatch) -> None:
    store = _store()
    _seed_book(store)
    store.upsert_discussion(
        {
            "discussion_id": "disc_api",
            "account_id": ACCOUNT,
            "web_book_id": BOOK,
            "selection_ids_json": [],
            "chapter_id": "c1",
            "chapter_title": "第一章",
            "question": "问",
            "answer": "答",
            "citations_json": [],
            "capability": "chat",
            "index_state": "pending",
            "created_at": now(),
            "updated_at": now(),
        }
    )
    svc = _service(tmp_path)
    monkeypatch.setattr(router_mod, "_kb_service", lambda: svc)

    resp = client.get(f"/api/weread/discussions?book_id={BOOK}")
    assert resp.status_code == 200
    assert resp.json()["count"] == 1

    resp = client.delete("/api/weread/discussions/disc_api")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert store.get_discussion("disc_api") is None

    resp = client.get(f"/api/weread/discussions?book_id={BOOK}")
    assert resp.json()["count"] == 0


def test_api_selection_delete_notifies_kb(tmp_path, monkeypatch) -> None:
    store = _store()
    _seed_book(store)
    _seed_selection(store, selection_id="sel_1", note="n")
    svc = _service(tmp_path)
    monkeypatch.setattr(router_mod, "_kb_service", lambda: svc)
    _run(svc.sync_book(ACCOUNT, BOOK))
    kb_id = svc.kb_id_for(ACCOUNT, BOOK)
    assert (tmp_path / "kbs" / kb_id / "raw" / "notes" / "sel_1.md").exists()

    resp = client.delete("/api/weread/selections/sel_1")
    assert resp.status_code == 200
    _run(svc.sync_book(ACCOUNT, BOOK))
    assert not (tmp_path / "kbs" / kb_id / "raw" / "notes" / "sel_1.md").exists()


if __name__ == "__main__":
    import deeptutor.weread.settings as wsettings
    from deeptutor.weread.kb_index import WereadKbIndexer

    wsettings.load_settings = lambda **kw: dict(_FAKE_SETTINGS)
    async def _fake_index_files(self, files):
        return len(files)

    WereadKbIndexer.index_files = _fake_index_files

    class _MP:
        def setattr(self, target, name, value):
            setattr(target, name, value)

    # Each case gets a fresh temp DB (mirrors the pytest autouse fixture) so the
    # doc-builder tests that seed highlights/discussions cannot pollute the
    # shared shelf state of the lifecycle tests that follow.
    cases = [
        lambda base: test_doc_ids_and_paths(),
        lambda base: test_highlight_doc_primary_with_quote(),
        lambda base: test_discussion_doc_secondary_and_truncated(),
        lambda base: test_book_meta_doc_has_no_chapter_text(),
        lambda base: test_long_quote_is_split_but_never_extended(),
        test_absent_when_book_has_no_user_content,
        test_lazy_create_on_first_highlight,
        test_incremental_sync_adds_only_new_docs,
        test_deletion_removes_doc_and_ledger,
        test_explicit_create_on_empty_book,
        test_delete_removes_kb_keeps_sources,
        test_generated_kb_rejects_manual_uploads,
        test_update_settings_toggles_discussion_indexing,
        test_debounce_scheduling_and_drain,
        test_recorder_extracts_binding_and_persists,
        test_recorder_through_event_bus,
        lambda base: test_api_book_kb_lifecycle(base, _MP()),
        lambda base: test_api_discussions_list_and_delete(base, _MP()),
        lambda base: test_api_selection_delete_notifies_kb(base, _MP()),
    ]
    failures = 0
    for case in cases:
        base = Path(tempfile.mkdtemp(prefix="weread_m3_"))
        WereadAccountStore.__init__ = lambda self, _db_path=None, __db=base / "weread.sqlite3": _PRISTINE_INIT(
            self, db_path=__db
        )
        name = getattr(case, "__name__", "case")
        try:
            case(base)
            print(f"PASS {name}")
        except Exception:
            failures += 1
            print(f"FAIL {name}")
            traceback.print_exc()
        finally:
            # Mirror the pytest autouse fixture: no pending KB-sync entry may
            # leak into the next case (the recorder/debounce tests schedule
            # syncs that never drain).
            from deeptutor.weread.book_kb import clear_kb_syncs

            clear_kb_syncs()
            WereadAccountStore.__init__ = _PRISTINE_INIT
    print(f"\n{len(cases) - failures}/{len(cases)} passed")
    raise SystemExit(1 if failures else 0)
