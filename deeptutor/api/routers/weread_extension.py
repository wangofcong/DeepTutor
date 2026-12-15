"""Chrome extension bridge — pairing + selection ingest (M5-1).

Mounted by ``deeptutor/modules/manifests/weread.json`` with ``auth="extension"``
(a no-op module-level policy; every endpoint guards itself). The extension is
unauthenticated by design — it authenticates with a *device key* issued during
a local pairing flow:

1. The user (authenticated in the DeepTutor web UI) generates a **one-time
   token** via ``POST /api/weread/extension/tokens`` (weread.py router). The
   raw token is returned exactly once; only its hash is stored.
2. The extension calls ``POST /api/weread/extension/pair`` with that token.
   The backend consumes it (single-use, short TTL) and registers a persistent
   device bound to the issuing account. The raw device key is returned once;
   only its hash is stored.
3. The extension submits selections with an ``X-Weread-Device-Key`` header.
   The backend resolves the account from the device row — never from the
   request body — and ingests with ``source="extension"``.

Threat model (design §13.1 "扩展 token 泄露"): one-time token, localhost only,
revocable. Logout and account-data deletion revoke every device. Tokens and
device keys are never logged and never returned through the API after issue.
"""

from __future__ import annotations

import logging
import secrets
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException

from deeptutor.multi_user.context import set_current_user
from deeptutor.multi_user.models import CurrentUser, normalize_role
from deeptutor.multi_user.paths import scope_for_user
from deeptutor.multi_user.session_handoff import hash_secret
from deeptutor.weread.account_store import WereadAccountStore, now
from deeptutor.weread.selection import (
    SelectionIngestService,
    SelectionValidationError,
    refresh_material,
)
from deeptutor.weread.settings import extension_enabled

logger = logging.getLogger(__name__)

router = APIRouter()

EXTENSION_TOKEN_TTL_SECONDS = 600
EXTENSION_KEY_HEADER = "X-Weread-Device-Key"
_DEVICE_NAME_MAX = 80


def _store() -> WereadAccountStore:
    return WereadAccountStore()


def _install_device_user(device: dict[str, Any]) -> None:
    """Install the token-bound user so workspace/path resolution is correct.

    Invariant shared with ``require_auth``: any entry point that resolves an
    identity must set the current-user ContextVar before its handler runs, or
    ``get_path_service()`` would fall back to the admin workspace (root cause
    of #481).
    """
    account_id = str(device["account_id"])
    role = normalize_role(str(device.get("role") or "user"))
    set_current_user(
        CurrentUser(
            id=account_id,
            username=str(device.get("username") or "") or account_id,
            role=role,  # type: ignore[arg-type]
            scope=scope_for_user(account_id, is_admin=role == "admin"),
        )
    )


def require_extension_device(
    x_weread_device_key: str | None = Header(default=None, alias=EXTENSION_KEY_HEADER),
) -> dict[str, Any]:
    """Validate the persistent device key and install its bound user.

    Returns the device row. 401 for a missing, unknown or revoked key. The
    presented key is hashed for lookup — the store only ever holds hashes.
    """
    if not x_weread_device_key:
        raise HTTPException(status_code=401, detail="weread_extension_unauthorized")
    key_hash = hash_secret(x_weread_device_key)
    store = _store()
    device = store.get_extension_device_by_key_hash(key_hash)
    if device is None or device.get("revoked_at"):
        raise HTTPException(status_code=401, detail="weread_extension_unauthorized")
    try:
        store.touch_extension_device(key_hash, at=now())
    except Exception:
        logger.debug("extension device touch failed", exc_info=True)
    _install_device_user(device)
    return device


# -- pairing -------------------------------------------------------------


@router.post("/pair")
async def pair(body: dict[str, Any]) -> dict[str, Any]:
    """Exchange a one-time token for a persistent device key (single use).

    Body: ``{"token": "<one-time token>", "device_name"?: "..."}``. The raw
    device key is returned exactly once; only its hash is persisted.
    """
    if not extension_enabled():
        raise HTTPException(status_code=409, detail="weread_extension_disabled")
    raw_token = str((body or {}).get("token") or "").strip()
    if not raw_token:
        raise HTTPException(status_code=401, detail="weread_extension_token_invalid")
    store = _store()
    token_row = store.consume_extension_token(hash_secret(raw_token), at=now())
    if token_row is None:
        # Same generic code whether the token is unknown, expired, revoked or
        # already consumed — never leak which one.
        raise HTTPException(status_code=401, detail="weread_extension_token_invalid")
    account_id = str(token_row["account_id"])
    username = str(token_row.get("username") or "")
    role = str(token_row.get("role") or "user")

    raw_key = secrets.token_urlsafe(24)
    device_name = str((body or {}).get("device_name") or "Chrome").strip()[:_DEVICE_NAME_MAX]
    device = store.register_extension_device(
        device_id=f"wxd_{secrets.token_hex(6)}",
        device_key_hash=hash_secret(raw_key),
        account_id=account_id,
        username=username,
        role=role,
        device_name=device_name,
    )
    # Install the paired user so any follow-up state resolution in this turn
    # matches the device's owner.
    _install_device_user(device)
    logger.info("weread extension paired device %s for account %s", device["device_id"], account_id)
    return {
        "ok": True,
        "device_key": raw_key,
        "device_id": device["device_id"],
        "account_id": account_id,
        "username": username,
    }


@router.get("/status")
async def status(
    device: dict[str, Any] = Depends(require_extension_device),
) -> dict[str, Any]:
    """Lightweight validity check used by the extension options page."""
    return {
        "ok": True,
        "account_id": str(device["account_id"]),
        "username": str(device.get("username") or ""),
        "device_id": str(device["device_id"]),
        "content_mode": "user_selection",
    }


@router.post("/selections")
async def create_selection(
    body: dict[str, Any],
    device: dict[str, Any] = Depends(require_extension_device),
) -> dict[str, Any]:
    """Ingest a user-selected passage captured on ``weread.qq.com``.

    ``account_id`` is injected from the device row — never the body. The
    ``source`` is forced to ``extension`` so the extension cannot masquerade
    as another source. quote/note remain untrusted data (validated, never
    executed).
    """
    payload = {**body, "source": "extension"}
    account_id = str(device["account_id"])
    try:
        result = SelectionIngestService().ingest(payload, account_id=account_id)
    except SelectionValidationError as exc:
        raise HTTPException(
            status_code=422, detail={"code": exc.code, "message": exc.message}
        ) from exc
    return result


@router.delete("/devices")
async def unpair(
    device: dict[str, Any] = Depends(require_extension_device),
) -> dict[str, Any]:
    """Revoke the caller's own device (unpair from the extension UI)."""
    store = _store()
    store.revoke_extension_device(str(device["device_id"]), at=now())
    logger.info(
        "weread extension unpaired device %s for account %s",
        device["device_id"],
        device["account_id"],
    )
    return {"ok": True, "device_id": str(device.get("device_id") or "")}


@router.delete("/selections/{selection_id}")
async def delete_selection(
    selection_id: str,
    device: dict[str, Any] = Depends(require_extension_device),
) -> dict[str, Any]:
    """Undo: delete a selection this device's account previously sent.

    Owner-checked — a device can only delete its own account's selections.
    Unknown, already-deleted and foreign selections all answer 404 with the
    same code so nothing leaks. The reading-material unit text is rebuilt
    without the removed quote; the per-book KB doc is dropped via the M3 hook
    (same behavior as the web router's delete).
    """
    store = _store()
    row = store.get_selection(selection_id)
    if row is None or str(row["account_id"]) != str(device["account_id"]):
        raise HTTPException(status_code=404, detail="selection_not_found")
    account_id = str(row["account_id"])
    book_id = str(row.get("book_id") or "")
    store.delete_selection(selection_id)
    if book_id:
        try:
            refresh_material(account_id, book_id)
        except Exception:
            logger.debug("material refresh skipped after undo", exc_info=True)
        try:
            from deeptutor.weread.book_kb import get_book_kb_service

            get_book_kb_service().on_selection_deleted(
                account_id=account_id, web_book_id=book_id, selection_id=selection_id
            )
        except Exception:
            logger.debug("KB on_selection_deleted skipped after undo", exc_info=True)
    logger.info(
        "weread extension undone selection %s for account %s",
        selection_id,
        account_id,
    )
    return {"ok": True, "selection_id": selection_id}


__all__ = [
    "router",
    "EXTENSION_TOKEN_TTL_SECONDS",
    "EXTENSION_KEY_HEADER",
    "require_extension_device",
]
