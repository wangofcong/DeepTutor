"""WeRead runtime settings (``data/user/settings/weread.json``).

Runtime settings live in ``data/user/settings/*.json``; project-root ``.env``
files are intentionally ignored (see ``deeptutor/services/config/runtime_settings.py``).
No cookie / credential value is ever a config item.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from deeptutor.services.config.runtime_settings import get_runtime_settings_service
from deeptutor.services.file_io import atomic_write_json

DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": False,
    "login_mode": "browser_qr",
    # Optional HTTP(S) proxy for the QR login browser. Empty means "use the
    # standard HTTPS_PROXY/HTTP_PROXY environment variables if present".
    "browser_proxy": "",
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
    # Embedded desktop browser/capture is desktop-only and on by default;
    # users can turn it off in WeRead settings.
    "desktop_bridge_enabled": True,
    "extension_enabled": False,
    "retention_days": 0,
    "log_content": False,
}

# Keys that are safe to persist / expose through the API. Credentials never are.
WHITELISTED_KEYS = frozenset(DEFAULT_SETTINGS)


def settings_path() -> Path:
    """Path to ``weread.json`` under the runtime settings directory."""
    return get_runtime_settings_service().path_for("weread")


def _merge(raw: dict[str, Any]) -> dict[str, Any]:
    merged = {**DEFAULT_SETTINGS, **raw}
    # Drop unknown keys so a stale file cannot smuggle unexpected settings.
    return {key: merged[key] for key in DEFAULT_SETTINGS if key in merged}


def load_settings(*, create_if_missing: bool = True) -> dict[str, Any]:
    """Load and (if missing) create the weread settings document.

    Returns the merged defaults; a corrupt/unreadable document yields defaults
    rather than raising, matching the runtime-settings convention.
    """
    path = settings_path()
    if not path.exists():
        if create_if_missing:
            atomic_write_json(path, DEFAULT_SETTINGS)
        return {**DEFAULT_SETTINGS}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {**DEFAULT_SETTINGS}
    if not isinstance(raw, dict):
        return {**DEFAULT_SETTINGS}
    return _merge(raw)


def save_settings(patch: dict[str, Any]) -> dict[str, Any]:
    """Merge a whitelisted patch and persist it atomically."""
    current = load_settings()
    sanitized = {key: value for key, value in patch.items() if key in WHITELISTED_KEYS}
    merged = _merge({**current, **sanitized})
    atomic_write_json(settings_path(), merged)
    return merged


def is_enabled() -> bool:
    return bool(load_settings().get("enabled", False))


def extension_enabled() -> bool:
    """The Chrome-extension bridge (M5-1) is opt-in, default off (design §16)."""
    return bool(load_settings().get("extension_enabled", False))
