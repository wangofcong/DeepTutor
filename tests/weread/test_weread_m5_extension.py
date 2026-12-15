"""M5-1 router tests: Chrome extension pairing + selection ingest.

Run: `.venv/bin/python -I tests/weread/test_weread_m5_extension.py`
or `.venv/bin/python -m pytest tests/weread/test_weread_m5_extension.py -q`.

The Chrome extension「发送到 DeepTutor」authenticates with a device key issued
during a local pairing flow (design §6.4.4, §13.1):

1. ``POST /api/weread/extension/tokens`` (session-gated) issues a one-time
   token; only its hash is stored.
2. ``POST /api/weread/extension/pair`` consumes the token (single use, TTL)
   and registers a persistent device bound to the issuing account.
3. ``POST /api/weread/extension/selections`` validates an
   ``X-Weread-Device-Key`` header, installs the device's user, and ingests
   with ``source="extension"`` (forced — the client cannot masquerade).

Isolation mirrors the other weread router tests: ``WereadAccountStore`` is
redirected to a fresh temp SQLite, the owner-secrets root is redirected, and
the constructor patch is undone after each test so weread test modules never
chain temp DBs.
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, "/home/wc/project/DeepTutor")

import pytest
from fastapi import FastAPI, Depends
from fastapi.testclient import TestClient

from deeptutor.weread.account_store import WereadAccountStore, now

if not hasattr(WereadAccountStore, "_pristine_init"):
    WereadAccountStore._pristine_init = WereadAccountStore.__init__
_PRISTINE_INIT = WereadAccountStore._pristine_init

from deeptutor.api.routers import weread as router_mod  # noqa: E402
from deeptutor.api.routers import weread_extension as we_mod  # noqa: E402
from deeptutor.api.routers.auth import require_auth, require_learning_surface  # noqa: E402
from deeptutor.multi_user.context import set_current_user  # noqa: E402
from deeptutor.multi_user.models import CurrentUser, UserScope  # noqa: E402

ACCOUNT = "acct_a"
OTHER_ACCOUNT = "acct_b"
BOOK = "abc123456789012345678901"
READER_URL = f"https://weread.qq.com/web/reader/{BOOK}"

_SCOPE_ROOT = Path(tempfile.mkdtemp(prefix="m5_scope_"))

# Which account the (overridden) auth dependency represents. Tests that need a
# different session swap this in and restore it, mirroring a real login.
ACTIVE_ACCOUNT = ACCOUNT


def _scope() -> UserScope:
    return UserScope(kind="user", user_id=ACTIVE_ACCOUNT, root=_SCOPE_ROOT)


async def auth_override() -> None:
    set_current_user(
        CurrentUser(id=ACTIVE_ACCOUNT, username=ACTIVE_ACCOUNT, role="user", scope=_scope())
    )


router_mod.is_enabled = lambda: True
router_mod.extension_enabled = lambda: True
we_mod.extension_enabled = lambda: True

app = FastAPI()
app.include_router(
    router_mod.router,
    prefix="/api/weread",
    dependencies=[Depends(require_learning_surface)],
)
app.include_router(we_mod.router, prefix="/api/weread/extension")
app.dependency_overrides[require_auth] = auth_override
client = TestClient(app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """Fresh weread DB + owner-secrets root per test."""
    global _SCOPE_ROOT
    _SCOPE_ROOT = tmp_path / "scope"
    _SCOPE_ROOT.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "weread.sqlite3"
    WereadAccountStore.__init__ = lambda self, _db_path=None: _PRISTINE_INIT(
        self, db_path=db_path
    )
    from deeptutor.multi_user import paths

    monkeypatch.setattr(paths, "SYSTEM_ROOT", tmp_path / "system")
    # The extension device dependency resolves the bound user's workspace via
    # scope_for_user → USERS_ROOT; redirect it too so nothing touches the real
    # data tree (same guarantee the weread test modules already rely on).
    monkeypatch.setattr(paths, "USERS_ROOT", tmp_path / "users")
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


def issue_token() -> str:
    """Use the real session-gated endpoint to get a one-time token."""
    response = client.post("/api/weread/extension/tokens")
    assert response.status_code == 200, response.text
    return response.json()["token"]


def pair_device(token: str, *, device_name: str = "Chrome test") -> dict:
    response = client.post(
        "/api/weread/extension/pair", json={"token": token, "device_name": device_name}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["account_id"] == ACCOUNT
    return body


def selection_payload(**overrides) -> dict:
    payload = {
        "quote": "一段选中的文字",
        "book_id": BOOK,
        "chapter_id": "c1",
        "chapter_title": "第一章",
        "source": "extension",
        "source_url": READER_URL,
    }
    payload.update(overrides)
    return payload


def send_selection(device_key: str, payload: dict) -> tuple[int, dict]:
    response = client.post(
        "/api/weread/extension/selections",
        json=payload,
        headers={"X-Weread-Device-Key": device_key},
    )
    return response.status_code, response.json()


# -- token issue (session-gated) -------------------------------------------

def test_token_issue_requires_extension_enabled() -> None:
    we_mod.extension_enabled = lambda: False
    router_mod.extension_enabled = lambda: False
    try:
        response = client.post("/api/weread/extension/tokens")
        assert response.status_code == 409
        assert response.json()["detail"] == "weread_extension_disabled"
    finally:
        we_mod.extension_enabled = lambda: True
        router_mod.extension_enabled = lambda: True


def test_token_issue_returns_once_and_stores_hash() -> None:
    raw = issue_token()
    assert len(raw) >= 20
    store = WereadAccountStore()
    # Only the hash is stored; the raw token is never persisted.
    rows = store.list_extension_devices(ACCOUNT)
    assert rows == []
    conn = store.connect()
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM weread_extension_tokens WHERE account_id = ?",
            (ACCOUNT,),
        ).fetchone()[0]
    finally:
        conn.close()
    assert count == 1


# -- pairing ---------------------------------------------------------------

def test_pair_exchanges_token_for_device_key() -> None:
    from deeptutor.multi_user.session_handoff import hash_secret

    raw = issue_token()
    body = pair_device(raw)
    store = WereadAccountStore()
    devices = store.list_extension_devices(ACCOUNT)
    assert len(devices) == 1
    # The stored hash matches the returned key; the raw key is never persisted.
    assert devices[0]["device_key_hash"] == hash_secret(body["device_key"])
    assert len(body["device_key"]) >= 20


def test_pair_token_is_single_use() -> None:
    raw = issue_token()
    pair_device(raw)
    # Reusing the consumed token must fail with the generic 401.
    response = client.post("/api/weread/extension/pair", json={"token": raw})
    assert response.status_code == 401
    assert response.json()["detail"] == "weread_extension_token_invalid"


def test_pair_rejects_unknown_token() -> None:
    response = client.post("/api/weread/extension/pair", json={"token": "bogus-token"})
    assert response.status_code == 401
    assert response.json()["detail"] == "weread_extension_token_invalid"


def test_pair_rejects_expired_token() -> None:
    from deeptutor.multi_user.session_handoff import hash_secret

    store = WereadAccountStore()
    store.issue_extension_token(
        ACCOUNT,
        token_hash=hash_secret("expired-token"),
        expires_at=now() - 1,
        username="a",
        role="user",
    )
    response = client.post("/api/weread/extension/pair", json={"token": "expired-token"})
    assert response.status_code == 401


def test_pair_gated_on_extension_enabled() -> None:
    we_mod.extension_enabled = lambda: False
    try:
        response = client.post("/api/weread/extension/pair", json={"token": "x"})
        assert response.status_code == 409
        assert response.json()["detail"] == "weread_extension_disabled"
    finally:
        we_mod.extension_enabled = lambda: True


# -- selections ------------------------------------------------------------

def test_selection_with_valid_device_key_ingests() -> None:
    seed_book()
    raw = issue_token()
    device = pair_device(raw)
    status_code, body = send_selection(device["device_key"], selection_payload())
    assert status_code == 200, body
    assert body["book_id"] == BOOK
    assert body["deduped"] is False
    store = WereadAccountStore()
    rows = store.list_selections(ACCOUNT, book_id=BOOK)
    assert len(rows) == 1
    assert rows[0]["source"] == "extension"
    assert rows[0]["account_id"] == ACCOUNT


def test_selection_source_is_forced_to_extension() -> None:
    seed_book()
    raw = issue_token()
    device = pair_device(raw)
    status_code, body = send_selection(
        device["device_key"], selection_payload(source="clipboard")
    )
    assert status_code == 200, body
    store = WereadAccountStore()
    rows = store.list_selections(ACCOUNT, book_id=BOOK)
    assert rows[0]["source"] == "extension"


def test_selection_requires_device_key() -> None:
    seed_book()
    response = client.post("/api/weread/extension/selections", json=selection_payload())
    assert response.status_code == 401
    assert response.json()["detail"] == "weread_extension_unauthorized"


def test_selection_rejects_unknown_device_key() -> None:
    seed_book()
    status_code, body = send_selection("not-a-real-key", selection_payload())
    assert status_code == 401


def test_selection_rejects_revoked_device() -> None:
    seed_book()
    raw = issue_token()
    device = pair_device(raw)
    # Revoke through the session-gated management endpoint.
    store = WereadAccountStore()
    store.revoke_extension_device(device["device_id"], at=now())
    status_code, body = send_selection(device["device_key"], selection_payload())
    assert status_code == 401


def test_selection_binds_account_from_device_not_body() -> None:
    # The extension cannot steer which account owns the selection: it is
    # resolved from the device row, and the payload account_id field is
    # ignored.
    seed_book()
    raw = issue_token()
    device = pair_device(raw)
    payload = selection_payload()
    payload["account_id"] = OTHER_ACCOUNT
    status_code, body = send_selection(device["device_key"], payload)
    assert status_code == 200, body
    store = WereadAccountStore()
    rows = store.list_selections(ACCOUNT, book_id=BOOK)
    assert len(rows) == 1
    assert rows[0]["account_id"] == ACCOUNT
    assert store.list_selections(OTHER_ACCOUNT, book_id=BOOK) == []


def test_selection_validation_errors_map_to_422() -> None:
    seed_book()
    raw = issue_token()
    device = pair_device(raw)
    status_code, body = send_selection(device["device_key"], selection_payload(quote="   "))
    assert status_code == 422
    assert body["detail"]["code"] == "fix_quote"


# -- device management (session-gated) --------------------------------------

def test_device_list_and_revoke() -> None:
    raw = issue_token()
    device = pair_device(raw, device_name="My Chrome")
    response = client.get("/api/weread/extension/devices")
    assert response.status_code == 200, response.text
    devices = response.json()["devices"]
    assert len(devices) == 1
    assert devices[0]["device_id"] == device["device_id"]
    assert devices[0]["device_name"] == "My Chrome"
    assert "device_key_hash" not in devices[0]

    response = client.delete(f"/api/weread/extension/devices/{device['device_id']}")
    assert response.status_code == 200, response.text
    store = WereadAccountStore()
    row = store.get_extension_device_by_id(device["device_id"])
    assert row["revoked_at"] > 0
    # Revoked device stops working for the extension.
    status_code, _ = send_selection(device["device_key"], selection_payload())
    assert status_code == 401


def test_revoke_all_devices() -> None:
    first = pair_device(issue_token())
    second = pair_device(issue_token())
    response = client.delete("/api/weread/extension/devices")
    assert response.status_code == 200, response.text
    store = WereadAccountStore()
    assert store.get_extension_device_by_id(first["device_id"])["revoked_at"] > 0
    assert store.get_extension_device_by_id(second["device_id"])["revoked_at"] > 0


def test_device_revoke_requires_owner() -> None:
    global ACTIVE_ACCOUNT
    raw = issue_token()
    device = pair_device(raw)
    ACTIVE_ACCOUNT = OTHER_ACCOUNT
    try:
        response = client.delete(f"/api/weread/extension/devices/{device['device_id']}")
        assert response.status_code == 404
    finally:
        ACTIVE_ACCOUNT = ACCOUNT


def test_self_unpair_revokes_device() -> None:
    seed_book()
    raw = issue_token()
    device = pair_device(raw)
    response = client.delete(
        "/api/weread/extension/devices",
        headers={"X-Weread-Device-Key": device["device_key"]},
    )
    assert response.status_code == 200, response.text
    store = WereadAccountStore()
    assert store.get_extension_device_by_id(device["device_id"])["revoked_at"] > 0
    status_code, _ = send_selection(device["device_key"], selection_payload())
    assert status_code == 401


def test_extension_status_endpoint() -> None:
    raw = issue_token()
    device = pair_device(raw)
    response = client.get(
        "/api/weread/extension/status",
        headers={"X-Weread-Device-Key": device["device_key"]},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["account_id"] == ACCOUNT
    assert body["username"] == ACCOUNT


# -- selection undo (extension) ----------------------------------------------

def _pair_and_send() -> tuple[str, str]:
    """Pair a device and send one selection; returns (device_key, selection_id)."""
    seed_book()
    device = pair_device(issue_token())
    status_code, body = send_selection(device["device_key"], selection_payload())
    assert status_code == 200, body
    return device["device_key"], body["selection_id"]


def test_undo_deletes_own_selection() -> None:
    device_key, selection_id = _pair_and_send()
    response = client.delete(
        f"/api/weread/extension/selections/{selection_id}",
        headers={"X-Weread-Device-Key": device_key},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["selection_id"] == selection_id
    store = WereadAccountStore()
    # Soft-deleted: get_selection (which filters deleted_at = 0) no longer sees it.
    assert store.get_selection(selection_id) is None


def test_undo_requires_device_key() -> None:
    response = client.delete("/api/weread/extension/selections/sel_x")
    assert response.status_code == 401
    assert response.json()["detail"] == "weread_extension_unauthorized"


def test_undo_unknown_selection_404() -> None:
    device_key, _ = _pair_and_send()
    response = client.delete(
        "/api/weread/extension/selections/sel_does_not_exist",
        headers={"X-Weread-Device-Key": device_key},
    )
    assert response.status_code == 404
    assert response.json()["detail"] == "selection_not_found"


def test_undo_already_deleted_404() -> None:
    device_key, selection_id = _pair_and_send()
    first = client.delete(
        f"/api/weread/extension/selections/{selection_id}",
        headers={"X-Weread-Device-Key": device_key},
    )
    assert first.status_code == 200
    second = client.delete(
        f"/api/weread/extension/selections/{selection_id}",
        headers={"X-Weread-Device-Key": device_key},
    )
    assert second.status_code == 404


def test_undo_foreign_selection_404() -> None:
    """A device can only delete its own account's selections."""
    global ACTIVE_ACCOUNT
    seed_book()
    store = WereadAccountStore()
    store.upsert_account(
        OTHER_ACCOUNT,
        {"display_name": "B", "status": "bound", "session_mode": "http_session"},
    )
    store.upsert_book(
        OTHER_ACCOUNT,
        {
            "web_book_id": BOOK,
            "api_book_id": "",
            "title": "Book",
            "web_url": READER_URL,
            "synced_at": now(),
        },
    )
    device_a = pair_device(issue_token())
    ACTIVE_ACCOUNT = OTHER_ACCOUNT
    try:
        raw_b = issue_token()
    finally:
        ACTIVE_ACCOUNT = ACCOUNT
    response = client.post("/api/weread/extension/pair", json={"token": raw_b})
    assert response.status_code == 200, response.text
    device_b = response.json()
    assert device_b["account_id"] == OTHER_ACCOUNT
    status_code, body = send_selection(device_b["device_key"], selection_payload())
    assert status_code == 200, body
    foreign_id = body["selection_id"]

    response = client.delete(
        f"/api/weread/extension/selections/{foreign_id}",
        headers={"X-Weread-Device-Key": device_a["device_key"]},
    )
    assert response.status_code == 404
    assert response.json()["detail"] == "selection_not_found"
    # The owner's copy is untouched.
    assert store.get_selection(foreign_id) is not None


# -- logout / delete-account purge ------------------------------------------

def test_logout_purges_tokens_and_revokes_devices() -> None:
    seed_book()
    raw = issue_token()
    device = pair_device(raw)
    response = client.post("/api/weread/logout")
    assert response.status_code == 200, response.text
    store = WereadAccountStore()
    conn = store.connect()
    try:
        tokens = conn.execute(
            "SELECT COUNT(*) FROM weread_extension_tokens WHERE account_id = ?",
            (ACCOUNT,),
        ).fetchone()[0]
    finally:
        conn.close()
    assert tokens == 0
    assert store.get_extension_device_by_id(device["device_id"])["revoked_at"] > 0
    status_code, _ = send_selection(device["device_key"], selection_payload())
    assert status_code == 401


def test_delete_account_purges_extension_rows() -> None:
    seed_book()
    raw = issue_token()
    device = pair_device(raw)
    response = client.delete("/api/weread/account/data")
    assert response.status_code == 200, response.text
    store = WereadAccountStore()
    assert store.list_extension_devices(ACCOUNT) == []
    conn = store.connect()
    try:
        tokens = conn.execute(
            "SELECT COUNT(*) FROM weread_extension_tokens WHERE account_id = ?",
            (ACCOUNT,),
        ).fetchone()[0]
    finally:
        conn.close()
    assert tokens == 0


# -- manual runner -----------------------------------------------------------

def _run_all() -> None:
    import traceback

    from deeptutor.multi_user import paths

    cases = [
        test_token_issue_requires_extension_enabled,
        test_token_issue_returns_once_and_stores_hash,
        test_pair_exchanges_token_for_device_key,
        test_pair_token_is_single_use,
        test_pair_rejects_unknown_token,
        test_pair_rejects_expired_token,
        test_pair_gated_on_extension_enabled,
        test_selection_with_valid_device_key_ingests,
        test_selection_source_is_forced_to_extension,
        test_selection_requires_device_key,
        test_selection_rejects_unknown_device_key,
        test_selection_rejects_revoked_device,
        test_selection_binds_account_from_device_not_body,
        test_selection_validation_errors_map_to_422,
        test_device_list_and_revoke,
        test_revoke_all_devices,
        test_device_revoke_requires_owner,
        test_self_unpair_revokes_device,
        test_extension_status_endpoint,
        test_undo_deletes_own_selection,
        test_undo_requires_device_key,
        test_undo_unknown_selection_404,
        test_undo_already_deleted_404,
        test_undo_foreign_selection_404,
        test_logout_purges_tokens_and_revokes_devices,
        test_delete_account_purges_extension_rows,
    ]
    real_system_root = paths.SYSTEM_ROOT
    real_users_root = paths.USERS_ROOT
    failures = 0
    for case in cases:
        base = Path(tempfile.mkdtemp(prefix="weread_m5_"))
        global _SCOPE_ROOT
        _SCOPE_ROOT = base / "scope"
        _SCOPE_ROOT.mkdir(parents=True, exist_ok=True)
        WereadAccountStore.__init__ = lambda self, _db_path=None: _PRISTINE_INIT(
            self, db_path=base / "weread.sqlite3"
        )
        paths.SYSTEM_ROOT = base / "system"
        paths.USERS_ROOT = base / "users"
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
            paths.USERS_ROOT = real_users_root
    print(f"\n{len(cases) - failures}/{len(cases)} passed")
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    _run_all()
