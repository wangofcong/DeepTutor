"""M2-5: selection-only materials in the reading library.

Run: `.venv/bin/python -I tests/weread/test_weread_m2_5.py`
or `.venv/bin/python -m pytest tests/weread/test_weread_m2_5.py -q`.

Covers the ``WereadReadingBridge.materialize()`` write-through: a real
ReadingStore manifest (outline mirrors the synced WeRead TOC, units hold the
selected passages, unselected chapters stay empty), ``open_book`` leaving no
``MaterialNotFound`` dead zone, and the reading API surfacing
``source_kind/content_mode`` plus the ``weread`` library filter.

Isolation: ``WereadAccountStore`` is pointed at a fresh temp SQLite and the
user's reading workspace at a fresh temp scope, per test. The constructor
patch is undone after every test so other weread test modules in the same
pytest process never chain their temp DBs together.
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, "/home/wc/project/DeepTutor")

import pytest
from fastapi import FastAPI, Depends
from fastapi.testclient import TestClient

import deeptutor.weread.account_store as acs_mod
from deeptutor.weread.account_store import WereadAccountStore, now
from deeptutor.weread.models import quote_hash

# The real constructor, stashed once per process (whichever weread test module
# imports first). The per-test patch below restores it after each test, so the
# modules in `tests/weread/` never chain each other's temp DBs.
if not hasattr(WereadAccountStore, "_pristine_init"):
    WereadAccountStore._pristine_init = WereadAccountStore.__init__
_PRISTINE_INIT = WereadAccountStore._pristine_init

from deeptutor.api.routers import reading, weread as weread_router  # noqa: E402
from deeptutor.api.routers.auth import require_auth, require_learning_surface  # noqa: E402
from deeptutor.multi_user.context import set_current_user  # noqa: E402
from deeptutor.multi_user.models import CurrentUser, UserScope  # noqa: E402

ACCOUNT = "acct_a"
BOOK = "abc123456789012345678901"
EMPTY_BOOK = "def123456789012345678901"

# The authenticated user's reading workspace for the current test; the fixture
# resets this to a fresh temp dir per test.
_SCOPE_ROOT = Path(tempfile.mkdtemp(prefix="m25_scope_"))


def _scope() -> UserScope:
    return UserScope(kind="user", user_id=ACCOUNT, root=_SCOPE_ROOT)


async def auth_override() -> None:
    set_current_user(CurrentUser(id=ACCOUNT, username="a", role="user", scope=_scope()))


weread_router.is_enabled = lambda: True

app = FastAPI()
app.include_router(
    weread_router.router,
    prefix="/api/weread",
    dependencies=[Depends(require_learning_surface)],
)
# The real app runs every reading request inside the authenticated account's
# workspace; here we install the same user context for the reading routes.
app.include_router(
    reading.router,
    prefix="/api/reading",
    dependencies=[Depends(auth_override)],
)
app.dependency_overrides[require_auth] = auth_override
client = TestClient(app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path):
    """Fresh weread DB + reading workspace per test; restore afterwards."""
    global _SCOPE_ROOT
    _SCOPE_ROOT = tmp_path / "scope"
    _SCOPE_ROOT.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "weread.sqlite3"
    WereadAccountStore.__init__ = lambda self, _db_path=None: _PRISTINE_INIT(
        self, db_path=db_path
    )
    yield
    WereadAccountStore.__init__ = _PRISTINE_INIT


def seed(*, chapters: bool = True, selection: bool = True) -> str:
    """Seed one account/book; returns the material_id for the book."""
    store = WereadAccountStore()
    store.upsert_account(
        ACCOUNT, {"display_name": "A", "status": "bound", "session_mode": "http_session"}
    )
    store.upsert_book(
        ACCOUNT,
        {
            "web_book_id": BOOK,
            "api_book_id": "9999",
            "title": "The Design Book",
            "web_url": f"https://weread.qq.com/web/reader/{BOOK}",
            "synced_at": now(),
        },
    )
    if chapters:
        store.replace_chapters(
            ACCOUNT,
            BOOK,
            [
                {
                    "chapter_id": "c1",
                    "chapter_index": 1,
                    "title": "Simplicity",
                    "level": 1,
                    "word_count": 100,
                    "parent_id": "",
                },
                {
                    "chapter_id": "c2",
                    "chapter_index": 2,
                    "title": "Restraint",
                    "level": 1,
                    "word_count": 200,
                    "parent_id": "",
                },
            ],
        )
    if selection:
        store.upsert_selection(
            {
                "selection_id": "sel_1",
                "account_id": ACCOUNT,
                "book_id": BOOK,
                "chapter_id": "c1",
                "chapter_title": "Simplicity",
                "quote": "Simplicity is the ultimate sophistication.",
                "quote_hash": quote_hash("Simplicity is the ultimate sophistication."),
                "note": "Da Vinci",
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
    return mid()


def mid() -> str:
    from deeptutor.weread.reading_bridge import material_id_for

    return material_id_for(ACCOUNT, BOOK)


def test_open_book_materializes() -> None:
    seed()
    resp = client.post(f"/api/weread/books/{BOOK}/open")
    assert resp.status_code == 200, resp.text
    assert resp.json()["material"] == mid()

    detail = client.get(f"/api/reading/materials/{mid()}")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["source_kind"] == "weread"
    assert body["content_mode"] == "user_selection"
    assert body["unit"] == "chapter"
    assert body["unit_count"] == 2
    titles = [row["title"] for row in body["outline"]]
    assert titles == ["Simplicity", "Restraint"]


def test_unit_text_selection_only() -> None:
    seed()
    client.post(f"/api/weread/books/{BOOK}/open")

    unit1 = client.get(f"/api/reading/materials/{mid()}/units/1")
    assert unit1.status_code == 200, unit1.text
    assert "Simplicity is the ultimate sophistication." in unit1.json()["text"]
    assert "Da Vinci" in unit1.json()["text"]  # the user's note travels with it

    # Unselected chapter: empty unit, not a 404.
    unit2 = client.get(f"/api/reading/materials/{mid()}/units/2")
    assert unit2.status_code == 200, unit2.text
    assert unit2.json()["text"] == ""


def test_annotations_grounded_in_selected_text() -> None:
    seed()
    client.post(f"/api/weread/books/{BOOK}/open")
    mid_id = mid()

    saved = client.put(
        f"/api/reading/materials/{mid_id}/annotations",
        json={
            "locator": 1,
            "kind": "highlight",
            "quote": "Simplicity is the ultimate sophistication.",
            "selectors": [
                {"type": "TextQuoteSelector", "exact": "Simplicity is the ultimate sophistication."}
            ],
        },
    )
    assert saved.status_code == 200, saved.text

    # An empty unit has no selectable text: the save fails gracefully.
    rejected = client.put(
        f"/api/reading/materials/{mid_id}/annotations",
        json={
            "locator": 2,
            "kind": "highlight",
            "quote": "nothing here",
            "selectors": [{"type": "TextQuoteSelector", "exact": "nothing here"}],
        },
    )
    assert rejected.status_code == 400, rejected.text


def test_delete_selection_refreshes_units() -> None:
    seed()
    client.post(f"/api/weread/books/{BOOK}/open")

    removed = client.delete("/api/weread/selections/sel_1")
    assert removed.status_code == 200, removed.text

    unit1 = client.get(f"/api/reading/materials/{mid()}/units/1")
    assert unit1.status_code == 200, unit1.text
    assert unit1.json()["text"] == ""


def test_library_filter_weread_and_counts() -> None:
    seed()
    client.post(f"/api/weread/books/{BOOK}/open")

    listing = client.get("/api/reading/library/materials?filter=weread")
    assert listing.status_code == 200, listing.text
    body = listing.json()
    ids = [row["material_id"] for row in body["materials"]]
    assert mid() in ids
    assert body["counts"]["by_kind"]["weread"] == 1
    assert body["counts"]["all"] >= 1

    # The library listing carries weread provenance without a detail call.
    row = [r for r in body["materials"] if r["material_id"] == mid()][0]
    assert row["source_kind"] == "weread"
    assert row["content_mode"] == "user_selection"


def test_empty_book_material() -> None:
    """A shelf book with no TOC and no selections still opens."""
    store = WereadAccountStore()
    store.upsert_account(
        ACCOUNT, {"display_name": "A", "status": "bound", "session_mode": "http_session"}
    )
    store.upsert_book(
        ACCOUNT,
        {
            "web_book_id": EMPTY_BOOK,
            "api_book_id": "8888",
            "title": "Empty Shelf Book",
            "web_url": f"https://weread.qq.com/web/reader/{EMPTY_BOOK}",
            "synced_at": now(),
        },
    )
    resp = client.post(f"/api/weread/books/{EMPTY_BOOK}/open")
    assert resp.status_code == 200, resp.text
    empty_mid = resp.json()["material"]

    detail = client.get(f"/api/reading/materials/{empty_mid}")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["source_kind"] == "weread"
    assert body["unit_count"] == 1
    unit = client.get(f"/api/reading/materials/{empty_mid}/units/1")
    assert unit.status_code == 200, unit.text
    assert unit.json()["text"] == ""


def test_selection_only_without_toc() -> None:
    """Selections but no synced TOC: units are synthesised per chapter."""
    seed(chapters=False, selection=True)
    client.post(f"/api/weread/books/{BOOK}/open")

    detail = client.get(f"/api/reading/materials/{mid()}")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["unit_count"] == 1
    assert body["outline"][0]["title"] == "Simplicity"
    unit = client.get(f"/api/reading/materials/{mid()}/units/1")
    assert unit.status_code == 200, unit.text
    assert "ultimate sophistication" in unit.json()["text"]


if __name__ == "__main__":
    for fn in (
        test_open_book_materializes,
        test_unit_text_selection_only,
        test_annotations_grounded_in_selected_text,
        test_delete_selection_refreshes_units,
        test_library_filter_weread_and_counts,
        test_empty_book_material,
        test_selection_only_without_toc,
    ):
        base = Path(tempfile.mkdtemp(prefix="weread_m25_"))
        _SCOPE_ROOT = base / "scope"
        _SCOPE_ROOT.mkdir(parents=True, exist_ok=True)
        WereadAccountStore.__init__ = lambda self, _db_path=None: _PRISTINE_INIT(
            self, db_path=base / "weread.sqlite3"
        )
        try:
            fn()
        finally:
            WereadAccountStore.__init__ = _PRISTINE_INIT
    print("ALL WEREAD M2-5 TESTS PASS")
