"""Web Push for turn-terminal notifications.

Three pieces, each small on purpose:

- :mod:`.store` — per-user subscription registry (one JSON file in the user
  data dir, keyed by the browser-generated endpoint URL);
- :mod:`.service` — VAPID key management (generated once, stable) and the
  send/dispatch helper used by the turn terminal hook;
- ``deeptutor.api.routers.push`` — subscribe/unsubscribe/key-exchange API.

``pywebpush`` is an optional dependency: without it the service degrades to a
logged no-op and nothing else changes.
"""

from deeptutor.services.push.service import (
    load_or_create_vapid_keys,
    notify_turn_terminal,
    subscriptions_path,
)

__all__ = [
    "load_or_create_vapid_keys",
    "notify_turn_terminal",
    "subscriptions_path",
]
