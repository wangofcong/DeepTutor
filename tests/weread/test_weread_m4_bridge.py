"""M4 router tests: the desktop capture bridge's selection endpoint.

Run: `.venv/bin/python -I tests/weread/test_weread_m4_bridge.py`
or `.venv/bin/python -m pytest tests/weread/test_weread_m4_bridge.py -q`.

The bridge POSTs user-selected passages to ``/api/weread/selections`` with
``source="desktop_browser"``, the current reader URL, chapter title and the
numeric ``api_book_id`` it parsed from the reader's own ``readInfo`` traffic.
These tests pin the endpoint contract and the best-effort ``api_book_id``
recording (M4-1 step 4; the id is cached on ``weread_books`` without a probe
and never guessed).

Isolation mirrors the other weread router tests: ``WereadAccountStore`` is
redirected to a fresh temp SQLite, the owner-secrets root and the reading
workspace are redirected to temp dirs, and the constructor patch is undone
after each test so weread test modules never chain temp DBs.
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, "/home/wc/project/DeepTutor")

import pytest
from fastapi import FastAPI, Depends
from fastapi.testclient import TestClient

from deeptutor.weread.account_store import WereadAccountStore, now

# The real constructor, stashed once per process (whichever weread test module
# imports first). The per-test patch below restores it after each test, so the
# modules in `tests/weread/` never chain each other's temp DBs.
if not hasattr(WereadAccountStore, "_pristine_init"):
    WereadAccountStore._pristine_init = WereadAccountStore.__init__
_PRISTINE_INIT = WereadAccountStore._pristine_init

from deeptutor.api.routers import weread as router_mod  # noqa: E402
from deeptutor.api.routers.auth import require_auth, require_learning_surface  # noqa: E402
from deeptutor.multi_user.context import set_current_user  # noqa: E402
from deeptutor.multi_user.models import CurrentUser, UserScope  # noqa: E402

ACCOUNT = "acct_a"
BOOK = "abc123456789012345678901"
READER_URL = f"https://weread.qq.com/web/reader/{BOOK}"

_SCOPE_ROOT = Path(tempfile.mkdtemp(prefix="m4_scope_"))


def _scope() -> UserScope:
    return UserScope(kind="user", user_id=ACCOUNT, root=_SCOPE_ROOT)


async def auth_override() -> None:
    set_current_user(CurrentUser(id=ACCOUNT, username="a", role="user", scope=_scope()))


router_mod.is_enabled = lambda: True

app = FastAPI()
app.include_router(
    router_mod.router,
    prefix="/api/weread",
    dependencies=[Depends(require_learning_surface)],
)
app.dependency_overrides[require_auth] = auth_override
client = TestClient(app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """Fresh weread DB + owner-secrets + reading workspace per test."""
    global _SCOPE_ROOT
    _SCOPE_ROOT = tmp_path / "scope"
    _SCOPE_ROOT.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "weread.sqlite3"
    WereadAccountStore.__init__ = lambda self, _db_path=None: _PRISTINE_INIT(
        self, db_path=db_path
    )
    from deeptutor.multi_user import paths

    monkeypatch.setattr(paths, "SYSTEM_ROOT", tmp_path / "system")
    yield
    WereadAccountStore.__init__ = _PRISTINE_INIT


def seed_book(*, api_book_id: str = "") -> None:
    store = WereadAccountStore()
    store.upsert_account(
        ACCOUNT, {"display_name": "A", "status": "bound", "session_mode": "http_session"}
    )
    store.upsert_book(
        ACCOUNT,
        {
            "web_book_id": BOOK,
            "api_book_id": api_book_id,
            "title": "Book",
            "web_url": READER_URL,
            "synced_at": now(),
        },
    )


def bridge_payload(**overrides) -> dict:
    payload = {
        "quote": "一段选中的文字",
        "book_id": BOOK,
        "chapter_id": "c1",
        "chapter_title": "第一章",
        "source": "desktop_browser",
        "source_url": READER_URL,
        "api_book_id": "123456",
    }
    payload.update(overrides)
    return payload


def test_create_selection_desktop_browser() -> None:
    seed_book(api_book_id="9999")
    response = client.post("/api/weread/selections", json=bridge_payload())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["book_id"] == BOOK
    assert body["deduped"] is False
    assert body["quote_hash"]
    # The bridge-provided api_book_id is cached back on the book row.
    store = WereadAccountStore()
    assert store.get_book(ACCOUNT, BOOK)["api_book_id"] == "123456"


def test_create_selection_caches_api_book_id_when_row_exists() -> None:
    seed_book(api_book_id="")
    response = client.post("/api/weread/selections", json=bridge_payload())
    assert response.status_code == 200, response.text
    store = WereadAccountStore()
    assert store.get_book(ACCOUNT, BOOK)["api_book_id"] == "123456"


def test_create_selection_without_api_book_id_keeps_row_unchanged() -> None:
    seed_book(api_book_id="9999")
    payload = bridge_payload()
    del payload["api_book_id"]
    response = client.post("/api/weread/selections", json=payload)
    assert response.status_code == 200, response.text
    store = WereadAccountStore()
    assert store.get_book(ACCOUNT, BOOK)["api_book_id"] == "9999"


def test_create_selection_unknown_book_is_tolerated() -> None:
    # A book the bridge is reading but that is not on the synced shelf: the
    # selection persists, the api_book_id cache update touches no row.
    store = WereadAccountStore()
    store.upsert_account(
        ACCOUNT, {"display_name": "A", "status": "bound", "session_mode": "http_session"}
    )
    response = client.post("/api/weread/selections", json=bridge_payload())
    assert response.status_code == 200, response.text
    rows = store.list_selections(ACCOUNT, book_id=BOOK)
    assert len(rows) == 1


def test_create_selection_dedupes_same_quote() -> None:
    seed_book()
    first = client.post("/api/weread/selections", json=bridge_payload())
    assert first.status_code == 200 and first.json()["deduped"] is False
    second = client.post("/api/weread/selections", json=bridge_payload())
    assert second.status_code == 200 and second.json()["deduped"] is True


def test_create_selection_rejects_unknown_source() -> None:
    seed_book()
    response = client.post(
        "/api/weread/selections", json=bridge_payload(source="evil_source")
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "fix_quote"


def test_create_selection_rejects_non_weread_source_url() -> None:
    seed_book()
    response = client.post(
        "/api/weread/selections",
        json=bridge_payload(source_url="https://evil.com/web/reader/abc"),
    )
    assert response.status_code == 422


def test_create_selection_requires_book_id() -> None:
    seed_book()
    payload = bridge_payload(book_id="")
    response = client.post("/api/weread/selections", json=payload)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "fix_quote"


def test_create_selection_requires_nonempty_quote() -> None:
    seed_book()
    response = client.post("/api/weread/selections", json=bridge_payload(quote="   "))
    assert response.status_code == 422


def _run_all() -> None:
    import traceback

    from deeptutor.multi_user import paths

    cases = [
        test_create_selection_desktop_browser,
        test_create_selection_caches_api_book_id_when_row_exists,
        test_create_selection_without_api_book_id_keeps_row_unchanged,
        test_create_selection_unknown_book_is_tolerated,
        test_create_selection_dedupes_same_quote,
        test_create_selection_rejects_unknown_source,
        test_create_selection_rejects_non_weread_source_url,
        test_create_selection_requires_book_id,
        test_create_selection_requires_nonempty_quote,
    ]
    real_system_root = paths.SYSTEM_ROOT
    failures = 0
    for case in cases:
        base = Path(tempfile.mkdtemp(prefix="weread_m4_"))
        global _SCOPE_ROOT
        _SCOPE_ROOT = base / "scope"
        _SCOPE_ROOT.mkdir(parents=True, exist_ok=True)
        WereadAccountStore.__init__ = lambda self, _db_path=None: _PRISTINE_INIT(
            self, db_path=base / "weread.sqlite3"
        )
        paths.SYSTEM_ROOT = base / "system"
        try:
            case()
            print(f"PASS {case.__name__}")
        except Exception:
            failures += 1
            print(f"FAIL {case.__name__}")
            traceback.print_exc()
        finally:
            WereadAccountStore.__init__ = _PRISTINE_INIT
            paths.SYSTEM_ROOT = real_system_root
    print(f"\n{len(cases) - failures}/{len(cases)} passed")
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    _run_all()
