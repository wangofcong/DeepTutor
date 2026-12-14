"""M2 router tests: account/data deletion, logout clearing, local-only views.

Run: `.venv/bin/python -I -m pytest tests/weread/test_weread_m2_router.py -q`
or (no pytest in the dev venv) `.venv/bin/python -I tests/weread/test_weread_m2_router.py`.

Notes on the harness:
- The weread router is mounted with ``Depends(require_learning_surface)`` (the
  manifest ``auth: "learning"`` policy, see ``module_routes.py``); tests
  override ``require_auth`` to install a user and mount the same dependency.
- ``WereadAccountStore`` is redirected to a tmp SQLite; the reading catalog is
  workspace-scoped, so the catalog store must be constructed *inside* the user
  context (its ``db_path`` is resolved at construction time).
"""
import sys
import tempfile
from pathlib import Path

from fastapi import FastAPI, Depends
from fastapi.testclient import TestClient

sys.path.insert(0, "/home/wc/project/DeepTutor")

import pytest

from deeptutor.weread.account_store import WereadAccountStore, now

# The real constructor, stashed once per process (whichever weread test module
# imports first). The per-test patch below restores it after each test, so the
# modules in `tests/weread/` never chain each other's temp DBs.
if not hasattr(WereadAccountStore, "_pristine_init"):
    WereadAccountStore._pristine_init = WereadAccountStore.__init__
_PRISTINE_INIT = WereadAccountStore._pristine_init


@pytest.fixture(autouse=True)
def _isolate_store(tmp_path, monkeypatch):
    """Point ``WereadAccountStore`` at a fresh temp DB for this test, then
    restore the pristine constructor so nothing leaks to other tests."""
    db_path = tmp_path / "weread.sqlite3"
    WereadAccountStore.__init__ = lambda self, _db_path=None: _PRISTINE_INIT(
        self, db_path=db_path
    )
    # The logout / account-data-deletion endpoints construct a
    # BrowserSessionManager, whose profile dir lives under the real owner-secrets
    # tree — redirect it so the test never mkdirs the developer's tree (the root
    # conftest guard only detects files, not empty directories).
    from deeptutor.multi_user import paths

    monkeypatch.setattr(paths, "SYSTEM_ROOT", tmp_path / "system")
    yield
    WereadAccountStore.__init__ = _PRISTINE_INIT


from deeptutor.api.routers import weread as router_mod  # noqa: E402
from deeptutor.api.routers.auth import require_auth, require_learning_surface  # noqa: E402
from deeptutor.multi_user.context import set_current_user  # noqa: E402
from deeptutor.multi_user.models import CurrentUser, UserScope  # noqa: E402

ACCOUNT = "acct_a"
BOOK = "abc123456789012345678901"
SCOPE = UserScope(kind="user", user_id=ACCOUNT, root=Path("/tmp/weread_scope"))
USER = CurrentUser(id=ACCOUNT, username="a", role="user", scope=SCOPE)


async def auth_override() -> None:
    set_current_user(USER)


router_mod.is_enabled = lambda: True

app = FastAPI()
app.include_router(
    router_mod.router,
    prefix="/api/weread",
    dependencies=[Depends(require_learning_surface)],
)
app.dependency_overrides[require_auth] = auth_override
client = TestClient(app)


def seed() -> None:
    store = WereadAccountStore()
    store.upsert_account(
        ACCOUNT, {"display_name": "A", "status": "bound", "session_mode": "http_session"}
    )
    store.upsert_book(
        ACCOUNT,
        {"web_book_id": BOOK, "api_book_id": "9999", "title": "Book", "synced_at": now()},
    )
    store.upsert_selection(
        {
            "selection_id": "sel_1",
            "account_id": ACCOUNT,
            "book_id": BOOK,
            "chapter_id": "c1",
            "chapter_title": "Ch1",
            "quote": "selected quote",
            "quote_hash": "fe3289e3429fdde7",
            "note": "",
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
    store.upsert_note(
        {
            "account_id": ACCOUNT,
            "note_id": "bm_1",
            "book_id": BOOK,
            "chapter_id": "c1",
            "chapter_title": "Ch1",
            "kind": "highlight",
            "quote": "selected quote",
            "note": "",
            "color": "",
            "range": "r1",
            "position_json": {},
            "remote_created_at": now(),
            "remote_updated_at": now(),
            "sync_state": "synced",
        }
    )


def test_account_data_delete() -> None:
    seed()
    store = WereadAccountStore()
    resp = client.delete("/api/weread/account/data")
    assert resp.status_code == 200, resp.text
    assert resp.json()["ok"] is True
    assert store.get_book(ACCOUNT, BOOK) is None
    assert store.get_account(ACCOUNT) is None


def test_account_data_delete_with_materials() -> None:
    from deeptutor.reading.catalog_models import IngestionStatus, SourceKind
    from deeptutor.reading.catalog_store import ReadingCatalogStore
    from deeptutor.weread.reading_bridge import material_id_for

    seed()
    mid = material_id_for(ACCOUNT, BOOK)
    tok = set_current_user(USER)  # catalog db_path is resolved at construction
    catalog = ReadingCatalogStore()
    catalog.upsert_material(
        content_id=mid,
        material_id=mid,
        filename="",
        title="Book",
        source_kind=SourceKind.WEREAD,
        source_url="",
        mime="weread",
        render_mode="text",
        content_mode="user_selection",
        cover_url="",
        status=IngestionStatus.READY,
    )
    set_current_user(None)
    store = WereadAccountStore()
    store.upsert_book(ACCOUNT, {"web_book_id": BOOK, "material_id": mid})

    resp = client.delete(
        "/api/weread/account/data", params={"delete_materials": "true"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["deleted_materials"] == [mid], resp.json()
    assert store.get_book(ACCOUNT, BOOK) is None


def test_logout_keeps_local_data_unbinds() -> None:
    seed()
    store = WereadAccountStore()
    resp = client.post("/api/weread/logout")
    assert resp.status_code == 200, resp.text
    assert resp.json()["ok"] is True
    assert store.get_book(ACCOUNT, BOOK) is not None
    assert store.get_account(ACCOUNT)["status"] == "unbound"


def test_account_isolation() -> None:
    seed()
    store = WereadAccountStore()
    assert store.get_book("acct_b", BOOK) is None
    assert store.list_selections("acct_b", book_id=BOOK, limit=10) == []


def test_module_service_idempotent() -> None:
    import asyncio

    from deeptutor.weread.module_service import _sync_once, start_sync, stop_sync

    async def run() -> None:
        await start_sync(None)
        await stop_sync(None)
        await _sync_once()  # no saved sessions -> safe no-op

    asyncio.run(run())


if __name__ == "__main__":
    base = Path(tempfile.mkdtemp(prefix="weread_router_"))
    WereadAccountStore.__init__ = lambda self, _db_path=None: _PRISTINE_INIT(
        self, db_path=base / "weread.sqlite3"
    )
    try:
        test_account_data_delete()
        test_account_data_delete_with_materials()
        test_logout_keeps_local_data_unbinds()
        test_account_isolation()
        test_module_service_idempotent()
        print("ALL WEREAD M2 ROUTER TESTS PASS")
    finally:
        WereadAccountStore.__init__ = _PRISTINE_INIT
