"""HTTP bridge for the WeRead companion integration.

Mounted by ``deeptutor/modules/manifests/weread.json`` (routes → ``/api/weread``,
``auth="learning"``). Security invariants (design §6.3, §10, §13.1):

* ``account_id`` is always injected backend-side from the authenticated user —
  never read from the request body.
* Responses never include cookies, tokens or chapter-text snapshots.
* ``POST /web/book/read`` is never called; quotes come only from
  ``bookmarklist.markText`` and user-selected passages.

Scope by milestone:
- M1 (this file): status / QR login / logout / shelf / book / TOC / open /
  coverage / selections.
- M2+: cross-book notes search (``/notes``).
- M3: per-book KB endpoints (``/books/{book_id}/kb`` etc.).

Design: docs/微信读书/微信读书集成设计.md §10.
"""

from __future__ import annotations

import json
import logging
import secrets
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from deeptutor.api.routers.auth import require_auth
from deeptutor.api.routers.weread_extension import (
    EXTENSION_TOKEN_TTL_SECONDS,
)
from deeptutor.multi_user.context import get_current_user
from deeptutor.multi_user.session_handoff import hash_secret
from deeptutor.weread.account_store import WereadAccountStore, now
from deeptutor.weread.auth import (
    BrowserSessionManager,
    WEREAD_BASE,
    extract_user_info,
)
from deeptutor.weread.reading_bridge import WereadReadingBridge, refresh_material
from deeptutor.weread.selection import (
    MAX_QUOTE_CHARS,
    SelectionIngestService,
    SelectionValidationError,
)
from deeptutor.weread.settings import (
    extension_enabled,
    is_enabled,
    load_settings,
    save_settings,
)
from deeptutor.weread.sync import WereadSyncService

logger = logging.getLogger(__name__)

router = APIRouter()
_auth = [Depends(require_auth)]

# Login browser sessions keyed by account_id (challenge_id == account_id, so a
# user can only poll their own QR flow). Never exposed outside the API layer.
_login_sessions: dict[str, BrowserSessionManager] = {}


def _account_id() -> str:
    """The owner's account_id comes from the authenticated user, never the body."""
    return str(get_current_user().id or "").strip()


def _require_enabled() -> None:
    if not is_enabled():
        raise HTTPException(status_code=409, detail="weread_disabled")


class WereadSettingsPatch(BaseModel):
    """Whitelisted runtime switches (``data/user/settings/weread.json``).

    Credentials are never a setting, so the patch surface is only the opt-in
    gates and sync/privacy knobs. ``extra="forbid"`` keeps a typo from being
    silently dropped by ``save_settings`` while looking like it worked.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    extension_enabled: bool | None = None
    desktop_bridge_enabled: bool | None = None
    browser_proxy: str | None = Field(default=None, max_length=512)
    book_kb_enabled: bool | None = None
    book_kb_auto_create: bool | None = None
    book_kb_auto_index_discussions: bool | None = None
    book_kb_retrieval_top_k: int | None = Field(default=None, ge=1, le=50)
    book_kb_discussion_max_chars: int | None = Field(default=None, ge=200, le=20_000)
    notes_sync_interval_seconds: int | None = Field(default=None, ge=10, le=86_400)
    selection_max_chars: int | None = Field(default=None, ge=200, le=5_000)
    retention_days: int | None = Field(default=None, ge=0, le=3_650)
    log_content: bool | None = None

    @field_validator("browser_proxy")
    @classmethod
    def _normalize_browser_proxy(cls, value: str | None) -> str | None:
        """Accept an empty value (clear it) or an HTTP(S) proxy URL/host:port."""
        if value is None:
            return None
        value = value.strip()
        if not value:
            return ""
        candidate = value if "://" in value else f"http://{value}"
        parts = urlsplit(candidate)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("browser_proxy must be an http(s) proxy URL")
        return candidate


def _session() -> BrowserSessionManager:
    account_id = _account_id()
    return _login_sessions.get(account_id) or BrowserSessionManager(account_id)


def _sync(account_id: str) -> WereadSyncService:
    return WereadSyncService(account_id)


def _store() -> WereadAccountStore:
    return WereadAccountStore()


async def _finalize_login(account_id: str, payload: dict[str, Any]) -> None:
    """Persist a confirmed login and warm the read-only session probe."""
    user = extract_user_info(payload)
    display_name = str(user.get("nickName") or user.get("name") or "").strip()
    raw_hint = user.get("vids") or user.get("userName") or user.get("userVid") or ""
    if isinstance(raw_hint, list):
        raw_hint = raw_hint[0] if raw_hint else ""
    hint = "" if isinstance(raw_hint, (dict, list)) else str(raw_hint).strip()
    _store().upsert_account(
        account_id,
        {
            "display_name": display_name,
            "remote_user_hint": hint,
            "status": "bound",
            "session_mode": "http_session",
        },
    )
    # Probe the read-only surface once to warm the mapping.
    try:
        await _sync(account_id).probe()
    except Exception:
        pass


async def _bound_or_409(account_id: str) -> WereadSyncService:
    sync = WereadSyncService(account_id)
    state = await sync.probe()  # cheap: userInfo check only when a session exists
    if state.get("state") != "ok":
        raise HTTPException(status_code=409, detail=state.get("state", "unbound"))
    return sync


def _book_or_404(account_id: str, book_id: str) -> dict[str, Any]:
    book = _store().get_book(account_id, book_id)
    if book is None:
        raise HTTPException(status_code=404, detail="book_not_found")
    return book


# -- status ------------------------------------------------------------

@router.get("/status")
async def status() -> dict[str, Any]:
    """Account status, provider health and sync statistics."""
    account_id = _account_id()
    store = _store()
    sync = WereadSyncService(account_id)
    health = await sync.probe()
    account = store.get_account(account_id) if account_id else None
    book_count = store.count_books(account_id) if account_id else 0
    return {
        "enabled": is_enabled(),
        "state": health.get("state", "unbound"),
        "session_mode": "http_session" if health.get("state") == "ok" else "",
        "content_mode": "user_selection",
        "account": {
            "display_name": (account or {}).get("display_name", ""),
            "remote_user_hint": (account or {}).get("remote_user_hint", ""),
            "status": (account or {}).get("status", "unbound"),
        },
        "capabilities": {
            "shelf": health.get("state") == "ok",
            "book_meta": True,
            "toc": True,
            "chapter_text": False,
            "selections": True,
            "notes": True,
            "book_kb": True,
            "book_kb_rag": True,
            "write_back": False,
            "extension": extension_enabled(),
        },
        "stats": {"books": book_count},
    }


# -- settings ------------------------------------------------------------

@router.get("/settings")
async def get_settings() -> dict[str, Any]:
    """Runtime switches (no credentials). Never gated by ``enabled`` so a
    client can discover why login/sync is refused and turn the integration on.
    """
    return load_settings()


@router.put("/settings")
async def update_settings(payload: WereadSettingsPatch) -> dict[str, Any]:
    """Merge whitelisted switches; changes take effect on the next request."""
    patch = payload.model_dump(exclude_none=True)
    if not patch:
        return load_settings()
    try:
        return save_settings(patch)
    except Exception as exc:
        raise HTTPException(
            status_code=500, detail=f"settings_save_failed: {exc}"
        ) from exc


# -- login / logout ------------------------------------------------------

@router.post("/login/qr")
async def login_qr() -> dict[str, Any]:
    """Start a browser-assisted QR login; returns a QR data-URL to scan."""
    _require_enabled()
    account_id = _account_id()
    existing = _login_sessions.get(account_id)
    if existing is not None:
        await existing.stop()
        _login_sessions.pop(account_id, None)
    manager = BrowserSessionManager(account_id)
    _login_sessions[account_id] = manager
    try:
        opened = await manager.open_login()
    except Exception as exc:
        _login_sessions.pop(account_id, None)
        # The browser/network reason (missing Chromium, proxy, TLS reset) is
        # operator-facing; the API only exposes a stable code.
        logger.warning("weread login start failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"login_start_failed: {exc}") from exc
    if opened.get("status") == "confirmed":
        # The persistent profile was already signed in — finish the login
        # immediately instead of presenting a QR the user cannot scan.
        _login_sessions.pop(account_id, None)
        await manager.stop()
        await _finalize_login(account_id, opened.get("user_info") or {})
        return {
            "challenge_id": account_id,
            "status": "confirmed",
            "qr": None,
            "login_url": opened.get("login_url") or WEREAD_BASE,
            "content_mode": "user_selection",
        }
    return {
        "challenge_id": account_id,
        "status": opened.get("status", "waiting"),
        "qr": opened.get("qr"),
        "login_url": opened.get("login_url") or WEREAD_BASE,
        "content_mode": "user_selection",
    }


@router.get("/login/qr/{challenge_id}")
async def login_qr_poll(challenge_id: str) -> dict[str, Any]:
    """Poll a QR login: ``waiting / confirmed / expired / error``."""
    account_id = _account_id()
    if challenge_id != account_id:
        raise HTTPException(status_code=403, detail="challenge_mismatch")
    manager = _login_sessions.get(account_id)
    if manager is None:
        return {"status": "expired", "detail": "no active login"}
    try:
        result = await manager.check_once()
    except Exception as exc:
        logger.debug("QR poll failed", exc_info=True)
        _login_sessions.pop(account_id, None)
        return {"status": "error", "detail": str(exc)}
    status_now = result.get("status")
    if status_now == "confirmed":
        _login_sessions.pop(account_id, None)
        await manager.stop()
        await _finalize_login(account_id, result.get("user_info") or {})
    return {
        "status": status_now,
        "detail": result.get("detail", ""),
        "content_mode": "user_selection",
    }


@router.post("/logout")
async def logout() -> dict[str, Any]:
    """Log out: delete the browser profile and cookie jar (local data kept).

    M5-1: a logged-out account must not keep live extension pairing. Pending
    one-time tokens are deleted and every paired device is revoked so a device
    key stops working immediately.
    """
    account_id = _account_id()
    manager = _login_sessions.pop(account_id, None) or BrowserSessionManager(account_id)
    await manager.logout()
    store = _store()
    store.upsert_account(account_id, {"status": "unbound", "session_mode": ""})
    store.purge_extension_tokens(account_id)
    store.revoke_all_extension_devices(account_id, at=now())
    return {"ok": True, "content_mode": "user_selection"}


# -- shelf ---------------------------------------------------------------

@router.get("/shelf")
async def shelf(
    query: str = "",
    status: str = "",
    cursor: str = "",
    limit: int = 50,
) -> dict[str, Any]:
    """Local synced bookshelf, paginated and searchable."""
    account_id = _account_id()
    store = _store()
    rows = store.list_books(account_id, query=query, status=status, cursor=cursor, limit=limit)
    return {
        "books": [_shelf_book(account_id, r, store) for r in rows],
        "cursor": rows[-1]["web_book_id"] if rows and len(rows) == limit else "",
        "total": len(rows),
        "content_mode": "user_selection",
    }


@router.post("/shelf/sync")
async def shelf_sync() -> dict[str, Any]:
    """Trigger a bookshelf synchronisation from WeRead."""
    account_id = _account_id()
    _require_enabled()
    sync = await _bound_or_409(account_id)
    try:
        result = await sync.sync_shelf()
    except Exception as exc:
        logger.debug("shelf sync failed", exc_info=True)
        raise HTTPException(status_code=502, detail=f"shelf_sync_failed: {exc}") from exc
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error", "sync_failed"))
    return {"job_id": f"shelf:{account_id}", **result}


@router.get("/shelf/sync/{web_book_id}")
async def shelf_sync_book(web_book_id: str) -> dict[str, Any]:
    """Sync TOC + notes for one book (dual-id resolution first)."""
    account_id = _account_id()
    _require_enabled()
    sync = await _bound_or_409(account_id)
    try:
        toc = await sync.sync_toc(web_book_id)
        notes = await sync.sync_notes(web_book_id)
    except Exception as exc:
        logger.debug("book sync failed", exc_info=True)
        raise HTTPException(status_code=502, detail=f"book_sync_failed: {exc}") from exc
    if not toc.get("ok"):
        raise HTTPException(status_code=409, detail=toc.get("error", "id_unresolved"))
    return {"ok": True, "toc": toc, "notes": notes}


# -- books ----------------------------------------------------------------

@router.get("/books/{book_id}")
async def book(book_id: str) -> dict[str, Any]:
    """Book metadata (local)."""
    account_id = _account_id()
    store = _store()
    row = _book_or_404(account_id, book_id)
    kb = store.get_book_kb(account_id, book_id)
    return {
        "book": _book_view(account_id, row, store),
        "book_kb": _kb_view(kb),
    }


@router.get("/books/{book_id}/toc")
async def book_toc(book_id: str) -> dict[str, Any]:
    """Table of contents (titles only — never chapter text)."""
    account_id = _account_id()
    chapters = _store().list_chapters(account_id, book_id)
    return {"chapters": chapters, "count": len(chapters)}


@router.post("/books/{book_id}/open")
async def book_open(
    book_id: str,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create/activate a selection-only reading material in a workspace."""
    account_id = _account_id()
    body = body or {}
    workspace_id = str(body.get("workspace_id") or "").strip()
    try:
        result = WereadReadingBridge().open_book(account_id, book_id, workspace_id=workspace_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="book_not_found") from exc
    except Exception as exc:
        logger.debug("open_book failed", exc_info=True)
        raise HTTPException(status_code=500, detail=f"open_failed: {exc}") from exc
    return result


@router.get("/books/{book_id}/coverage")
async def book_coverage(book_id: str) -> dict[str, Any]:
    """TOC vs selected-passage coverage."""
    account_id = _account_id()
    return WereadReadingBridge().coverage(account_id, book_id)


@router.get("/books/{book_id}/selections")
async def book_selections(book_id: str, limit: int = 50) -> dict[str, Any]:
    """Recent user-selected passages for one book."""
    account_id = _account_id()
    rows = _store().list_selections(account_id, book_id=book_id, limit=limit)
    return {"selections": rows, "count": len(rows)}


# -- notes (M2) ------------------------------------------------------------

@router.get("/notes")
async def search_notes(
    query: str = "",
    book_id: str = "",
    limit: int = 20,
) -> dict[str, Any]:
    """Cross-book search over the user's own highlights/thoughts/selections."""
    account_id = _account_id()
    store = _store()
    rows = store.search_notes(account_id, query=query, book_id=book_id, limit=limit)
    selections = store.list_selections(account_id, limit=limit) if query else []
    return {
        "notes": rows,
        "selections": [s for s in selections if query in s.get("quote", "")],
        "count": len(rows),
    }


# -- selections -----------------------------------------------------------

@router.post("/selections")
async def create_selection(body: dict[str, Any]) -> dict[str, Any]:
    """Submit a user-selected passage (clipboard / desktop capture / manual)."""
    account_id = _account_id()
    try:
        result = SelectionIngestService().ingest(body, account_id=account_id)
    except SelectionValidationError as exc:
        raise HTTPException(status_code=422, detail={"code": exc.code, "message": exc.message}) from exc
    return result


@router.get("/selections")
async def list_selections(
    book_id: str = "",
    chapter_id: str = "",
    source: str = "",
    limit: int = 50,
) -> dict[str, Any]:
    account_id = _account_id()
    rows = _store().list_selections(
        account_id, book_id=book_id, chapter_id=chapter_id, source=source, limit=limit
    )
    return {"selections": rows, "count": len(rows)}


@router.get("/selections/{selection_id}")
async def get_selection(selection_id: str) -> dict[str, Any]:
    account_id = _account_id()
    row = _store().get_selection(selection_id)
    if row is None or row.get("account_id") != account_id:
        raise HTTPException(status_code=404, detail="selection_not_found")
    return row


@router.delete("/selections/{selection_id}")
async def delete_selection(selection_id: str) -> dict[str, Any]:
    """Delete a local selected passage; WeRead originals are untouched."""
    account_id = _account_id()
    store = _store()
    row = store.get_selection(selection_id)
    if row is None or row.get("account_id") != account_id:
        raise HTTPException(status_code=404, detail="selection_not_found")
    book_id = str(row.get("book_id") or "")
    store.delete_selection(selection_id)
    if book_id:
        refresh_material(account_id, book_id)
        # M3: drop the selection's note doc from the per-book KB (debounced).
        _kb_service().on_selection_deleted(
            account_id=account_id, web_book_id=book_id, selection_id=selection_id
        )
    return {"ok": True, "selection_id": selection_id}


# -- per-book KB (M3) -------------------------------------------------------

def _kb_service():
    from deeptutor.weread.book_kb import get_book_kb_service

    return get_book_kb_service()


@router.get("/books/{book_id}/kb")
async def book_kb(book_id: str) -> dict[str, Any]:
    """Book KB status (absent / building / ready / stale / disabled)."""
    account_id = _account_id()
    return _kb_service().get_status(account_id, book_id)


@router.post("/books/{book_id}/kb")
async def create_book_kb(book_id: str) -> dict[str, Any]:
    """Explicitly create the per-book KB (idempotent; lazy otherwise)."""
    account_id = _account_id()
    _book_or_404(account_id, book_id)
    try:
        result = await _kb_service().create(account_id, book_id)
    except Exception as exc:
        logger.debug("book KB create failed", exc_info=True)
        raise HTTPException(status_code=500, detail=f"book_kb_create_failed: {exc}") from exc
    if result.get("status") == "stale":
        raise HTTPException(status_code=502, detail=result.get("error", "book_kb_index_failed"))
    return result


@router.post("/books/{book_id}/kb/sync")
async def sync_book_kb(book_id: str) -> dict[str, Any]:
    """Manually synchronise the per-book KB (rewrite dirty docs + reindex)."""
    account_id = _account_id()
    _book_or_404(account_id, book_id)
    result = await _kb_service().sync_book(account_id, book_id)
    if result.get("status") == "stale":
        raise HTTPException(status_code=502, detail=result.get("error", "book_kb_index_failed"))
    return result


@router.post("/books/{book_id}/kb/rebuild")
async def rebuild_book_kb(book_id: str) -> dict[str, Any]:
    """Rebuild the per-book KB index from its raw tree (sources kept)."""
    account_id = _account_id()
    _book_or_404(account_id, book_id)
    result = await _kb_service().rebuild(account_id, book_id)
    if result.get("status") == "stale":
        raise HTTPException(status_code=502, detail=result.get("error", "book_kb_index_failed"))
    return result


@router.patch("/books/{book_id}/kb")
async def update_book_kb(book_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """Patch per-book KB settings (whitelist: auto_index_discussions)."""
    account_id = _account_id()
    _book_or_404(account_id, book_id)
    patch = {k: v for k, v in (body or {}).items() if k in {"auto_index_discussions"}}
    view = _kb_service().update_settings(account_id, book_id, patch)
    if view is None:
        raise HTTPException(status_code=404, detail="book_kb_not_found")
    return view


@router.delete("/books/{book_id}/kb")
async def delete_book_kb(book_id: str) -> dict[str, Any]:
    """Delete the per-book KB (directory + index entry; sources kept)."""
    account_id = _account_id()
    _book_or_404(account_id, book_id)
    deleted = _kb_service().delete(account_id, book_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="book_kb_not_found")
    return {"ok": True, "book_kb_id": None, "status": "absent"}


@router.get("/book-kbs")
async def list_book_kbs() -> dict[str, Any]:
    """All per-book KBs for the current account (for the KB picker)."""
    account_id = _account_id()
    rows = _kb_service().list_for_account(account_id)
    return {"book_kbs": rows, "count": len(rows)}


# -- discussions (M3) --------------------------------------------------------

@router.get("/discussions")
async def list_discussions(
    book_id: str = "",
    limit: int = 50,
) -> dict[str, Any]:
    """DeepTutor discussions recorded for the account's books."""
    account_id = _account_id()
    rows = _store().list_discussions(account_id, web_book_id=book_id, limit=limit)
    return {"discussions": rows, "count": len(rows)}


@router.delete("/discussions/{discussion_id}")
async def delete_discussion(discussion_id: str) -> dict[str, Any]:
    """Delete one discussion; its KB document drops on the next debounced sync."""
    account_id = _account_id()
    store = _store()
    row = store.get_discussion(discussion_id)
    if row is None or row.get("account_id") != account_id:
        raise HTTPException(status_code=404, detail="discussion_not_found")
    web_book_id = str(row.get("web_book_id") or "")
    store.delete_discussion(discussion_id)
    if web_book_id:
        _kb_service().on_discussion_deleted(
            account_id=account_id, web_book_id=web_book_id, discussion_id=discussion_id
        )
    return {"ok": True, "discussion_id": discussion_id}


# -- Chrome extension pairing (M5-1, session-gated) ---------------------------

@router.post("/extension/tokens")
async def create_extension_token() -> dict[str, Any]:
    """Issue a one-time pairing token for the Chrome extension.

    The raw token is returned exactly once; only its hash is stored. It is
    consumed by ``POST /api/weread/extension/pair`` (see
    ``deeptutor/api/routers/weread_extension.py``). The extension is opt-in
    (``extension_enabled``), default off.
    """
    _require_enabled()
    if not extension_enabled():
        raise HTTPException(status_code=409, detail="weread_extension_disabled")
    account_id = _account_id()
    raw = secrets.token_urlsafe(18)
    _store().issue_extension_token(
        account_id,
        token_hash=hash_secret(raw),
        expires_at=now() + EXTENSION_TOKEN_TTL_SECONDS,
        username=str(get_current_user().username),
        role=str(get_current_user().role),
    )
    return {
        "token": raw,
        "expires_in": EXTENSION_TOKEN_TTL_SECONDS,
        "content_mode": "user_selection",
    }


@router.get("/extension/devices")
async def list_extension_devices() -> dict[str, Any]:
    """List paired extension devices (metadata only — never key hashes)."""
    account_id = _account_id()
    rows = _store().list_extension_devices(account_id)
    return {"devices": [_extension_device_view(r) for r in rows], "count": len(rows)}


@router.delete("/extension/devices")
async def revoke_all_extension_devices() -> dict[str, Any]:
    """Revoke every paired extension device for the current account."""
    account_id = _account_id()
    _store().revoke_all_extension_devices(account_id, at=now())
    return {"ok": True, "revoked_count": "all", "content_mode": "user_selection"}


@router.delete("/extension/devices/{device_id}")
async def revoke_extension_device(device_id: str) -> dict[str, Any]:
    """Revoke one paired extension device (owner-only)."""
    account_id = _account_id()
    store = _store()
    row = store.get_extension_device_by_id(device_id)
    if row is None or row.get("account_id") != account_id:
        raise HTTPException(status_code=404, detail="extension_device_not_found")
    store.revoke_extension_device(device_id, at=now())
    return {"ok": True, "device_id": device_id, "content_mode": "user_selection"}


# -- helpers ---------------------------------------------------------------

def _extension_device_view(row: dict[str, Any]) -> dict[str, Any]:
    # Never expose the key hash — only display metadata.
    return {
        "device_id": row.get("device_id", ""),
        "account_id": row.get("account_id", ""),
        "username": row.get("username", ""),
        "device_name": row.get("device_name", ""),
        "created_at": row.get("created_at", 0),
        "last_used_at": row.get("last_used_at", 0),
        "revoked_at": row.get("revoked_at", 0),
    }


def _shelf_book(account_id: str, row: dict[str, Any], store: WereadAccountStore) -> dict[str, Any]:
    return {
        "book_id": row.get("web_book_id", ""),
        "api_book_id": row.get("api_book_id", ""),
        "title": row.get("title", ""),
        "author": row.get("author", ""),
        "cover_url": row.get("cover_url", ""),
        "category": row.get("category", ""),
        "status": row.get("status", "shelf"),
        "progress_percent": row.get("progress_percent", 0),
        "last_read_at": row.get("last_read_at", 0),
        "web_url": row.get("web_url", ""),
        "material_id": row.get("material_id", ""),
        "book_kb_id": row.get("book_kb_id", ""),
    }


def _book_view(account_id: str, row: dict[str, Any], store: WereadAccountStore) -> dict[str, Any]:
    view = _shelf_book(account_id, row, store)
    view["chapter_count"] = row.get("chapter_count", 0)
    view["id_resolved_at"] = row.get("id_resolved_at", 0)
    view["id_source"] = row.get("id_source", "")
    view["synced_at"] = row.get("synced_at", 0)
    return view


def _kb_view(kb: dict[str, Any] | None) -> dict[str, Any]:
    if not kb:
        return {"book_kb_id": None, "status": "absent", "counts": {}, "last_indexed_at": 0}
    counts = kb.get("counts_json")
    if isinstance(counts, str):
        try:
            counts = json.loads(counts)
        except Exception:
            counts = {}
    return {
        "book_kb_id": kb.get("book_kb_id"),
        "status": kb.get("status", "absent"),
        "counts": counts if isinstance(counts, dict) else {},
        "last_indexed_at": kb.get("last_indexed_at", 0),
    }


# -- M2-6: multi-user isolation & logout clearing ---------------------------

@router.delete("/account/data")
async def account_data(
    delete_materials: bool = False,
    delete_kb: bool = False,
) -> dict[str, Any]:
    """Delete the current account's WeRead data (design §12.4).

    Credentials/profile are always deleted; reading materials and per-book KBs
    are removed only when the caller opts in, so a user can clear their WeRead
    footprint without disturbing other surfaces.
    """
    account_id = _account_id()
    store = _store()

    # 1. Credentials always: browser profile + cookie jar + account row.
    manager = _login_sessions.pop(account_id, None) or BrowserSessionManager(account_id)
    await manager.logout()

    # 2. Optional: reading materials opened via the weread bridge.
    deleted_materials: list[str] = []
    if delete_materials:
        from deeptutor.reading.catalog_store import ReadingCatalogStore
        from deeptutor.reading.catalog_models import SourceKind

        catalog = ReadingCatalogStore()
        for row in store.list_books(account_id, limit=500):
            material_id = str(row.get("material_id") or "")
            if not material_id:
                continue
            try:
                record = catalog.get_material(material_id)
            except Exception:
                record = None
            if record and record.source_kind == SourceKind.WEREAD:
                catalog.delete_material(material_id)
                deleted_materials.append(material_id)

    # 3. Optional: per-book KBs (weread_book) owned by this account.
    deleted_kb: list[str] = []
    if delete_kb:
        service = _kb_service()
        for kb in store.list_book_kbs(account_id):
            kb_id = str(kb.get("book_kb_id") or "")
            web_book_id = str(kb.get("web_book_id") or "")
            try:
                if web_book_id:
                    service.delete(account_id, web_book_id)
            except Exception:
                logger.debug("weread book KB delete failed", exc_info=True)
            deleted_kb.append(kb_id)

    # 4. Finally drop the local weread.sqlite3 rows for this account.
    store.delete_account(account_id)
    return {
        "ok": True,
        "deleted_materials": deleted_materials,
        "deleted_kb": deleted_kb,
        "content_mode": "user_selection",
    }


__all__ = ["router"]
