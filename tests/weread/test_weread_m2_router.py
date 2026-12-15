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
    assert store.count_books(ACCOUNT) == 1
    assert store.count_books("acct_b") == 0


def test_settings_read_never_requires_opt_in(monkeypatch) -> None:
    """The settings endpoint must stay readable while ``enabled`` is false —
    that is how the UI discovers the switch and turns it on."""
    current = {"enabled": False, "extension_enabled": False}
    monkeypatch.setattr(router_mod, "load_settings", lambda **kw: dict(current))
    monkeypatch.setattr(router_mod, "is_enabled", lambda: False)

    resp = client.get("/api/weread/settings")
    assert resp.status_code == 200, resp.text
    assert resp.json()["enabled"] is False

    # login/sync still refuse the turn while the opt-in is off
    resp = client.post("/api/weread/login/qr")
    assert resp.status_code == 409
    assert resp.json()["detail"] == "weread_disabled"

    status = client.get("/api/weread/status").json()
    assert status["enabled"] is False


def test_settings_put_only_accepts_whitelisted_switches(monkeypatch) -> None:
    current = {"enabled": False, "extension_enabled": False, "browser_proxy": ""}
    patches: list[dict[str, object]] = []

    def fake_save(patch):
        patches.append(dict(patch))
        current.update({k: v for k, v in patch.items() if k in current})
        return dict(current)

    monkeypatch.setattr(router_mod, "load_settings", lambda **kw: dict(current))
    monkeypatch.setattr(router_mod, "save_settings", fake_save)
    monkeypatch.setattr(router_mod, "is_enabled", lambda: bool(current["enabled"]))

    resp = client.put("/api/weread/settings", json={"enabled": True})
    assert resp.status_code == 200, resp.text
    assert resp.json()["enabled"] is True
    assert patches == [{"enabled": True}]

    resp = client.put("/api/weread/settings", json={"extension_enabled": True})
    assert resp.status_code == 200
    assert current["extension_enabled"] is True

    # A bare host:port proxy is normalized to an HTTP(S) URL.
    resp = client.put("/api/weread/settings", json={"browser_proxy": "127.0.0.1:7897"})
    assert resp.status_code == 200
    assert patches[-1] == {"browser_proxy": "http://127.0.0.1:7897"}
    assert current["browser_proxy"] == "http://127.0.0.1:7897"

    # Fields outside the patch surface (credentials/tuning) are rejected rather
    # than silently dropped.
    resp = client.put("/api/weread/settings", json={"login_mode": "cookie"})
    assert resp.status_code == 422
    resp = client.put("/api/weread/settings", json={"browser_proxy": "ftp://127.0.0.1"})
    assert resp.status_code == 422


def test_login_browser_proxy_prefers_the_runtime_setting(monkeypatch) -> None:
    """Chromium ignores ``http(s)_proxy`` on Linux; the browser launch must
    receive the resolved proxy (runtime setting first, then the environment)."""
    from deeptutor.weread import auth as auth_mod
    from deeptutor.weread import settings as weread_settings

    configured = {"browser_proxy": ""}
    monkeypatch.setattr(weread_settings, "load_settings", lambda **kw: dict(configured))
    for key in auth_mod._PROXY_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    assert auth_mod._proxy_settings() is None

    monkeypatch.setenv("HTTPS_PROXY", "http://user:pass@127.0.0.1:7897")
    assert auth_mod._proxy_settings() == {
        "server": "http://127.0.0.1:7897",
        "username": "user",
        "password": "pass",
    }

    configured["browser_proxy"] = "127.0.0.1:7890"
    assert auth_mod._proxy_url() == "http://127.0.0.1:7890"
    assert auth_mod._proxy_settings() == {"server": "http://127.0.0.1:7890"}

    # The landing page is the login entry; ``/web/login`` now 404s.
    assert auth_mod.LOGIN_URL == auth_mod.WEREAD_BASE


def test_check_user_info_accepts_top_level_user_payload() -> None:
    """``/api/userInfo`` returns the user fields at the top level today; the
    old nested ``{"user": ...}`` shape must also still be recognized."""
    import asyncio

    from deeptutor.weread.auth import BrowserSessionManager, extract_user_info

    payload = {"userVid": 399719221, "name": "王聪", "avatar": "x"}
    assert extract_user_info(payload)["name"] == "王聪"
    assert extract_user_info({"user": {"nickName": "A", "vids": ["v1"]}})["nickName"] == "A"
    assert extract_user_info({"errcode": -2012}) == {}

    class FakeResponse:
        status = 200

        async def json(self):
            return payload

    class FakeRequest:
        async def get(self, *args, **kwargs):
            return FakeResponse()

    class FakePage:
        request = FakeRequest()

    manager = BrowserSessionManager("probe", profile_dir=Path(tempfile.mkdtemp()))
    manager._page = FakePage()
    assert asyncio.run(manager._check_user_info()) == payload


def test_login_poll_binds_top_level_user_payload(monkeypatch) -> None:
    class FakeManager:
        async def check_once(self):
            return {
                "status": "confirmed",
                "user_info": {"userVid": 399719221, "name": "王聪"},
            }

        async def stop(self):
            return None

    MonkeyManager = FakeManager()
    monkeypatch.setitem(router_mod._login_sessions, ACCOUNT, MonkeyManager)
    resp = client.get(f"/api/weread/login/qr/{ACCOUNT}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "confirmed"
    account = WereadAccountStore().get_account(ACCOUNT)
    assert account is not None
    assert account["display_name"] == "王聪"
    assert account["status"] == "bound"


def test_shelf_html_state_maps_books_with_dual_ids() -> None:
    """The shelf page is SSR HTML today; the index carries API ids and the
    readerLink carries the 24-char web_book_id used for URLs and materials."""
    from deeptutor.weread.sync import (
        _extract_initial_state,
        _map_shelf_book,
        _shelf_book_ids,
    )

    html = (
        '<script>window.__INITIAL_STATE__={"shelf":{"shelfIndexes":['
        '{"bookId":"3300207233","idx":0},{"bookId":"2","idx":1}]}}</script>'
    )
    state = _extract_initial_state(html)
    assert state is not None
    assert _shelf_book_ids(state["shelf"]) == ["3300207233", "2"]

    book = _map_shelf_book(
        {
            "bookId": "3300207233",
            "title": "Book",
            "readerLink": "https://weread.qq.com/web/reader/18932d30813abb773g013c66",
        },
        {"progress": 12, "readUpdateTime": 99},
    )
    assert book["web_book_id"] == "18932d30813abb773g013c66"
    assert book["api_book_id"] == "3300207233"
    assert book["progress_percent"] == 12
    assert book["last_read_at"] == 99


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
