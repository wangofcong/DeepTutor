"""Per-user Web Push subscription registry.

One JSON file in the user data dir, keyed by the browser-generated endpoint
URL. Re-subscribing an endpoint replaces its record, so browsers rotating
their encryption keys simply overwrite. Writes go through a temp file +
``os.replace`` so a crash mid-write cannot corrupt the registry.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class PushSubscriptionStore:
    """Device push subscriptions for one workspace owner."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._lock = asyncio.Lock()

    def _read_sync(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self._path.read_text("utf-8"))
        except FileNotFoundError:
            return []
        except Exception:
            logger.warning(
                "Unreadable push subscription file: %s", self._path, exc_info=True
            )
            return []
        return data if isinstance(data, list) else []

    def _write_sync(self, subs: list[dict[str, Any]]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(subs, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, self._path)

    async def upsert(
        self, endpoint: str, keys: dict[str, str], *, user_agent: str = ""
    ) -> dict[str, Any]:
        async with self._lock:
            subs = await asyncio.to_thread(self._read_sync)
            record: dict[str, Any] = {
                "endpoint": endpoint,
                "keys": {
                    "p256dh": str(keys.get("p256dh") or ""),
                    "auth": str(keys.get("auth") or ""),
                },
                "user_agent": str(user_agent or "")[:200],
                "created_at": time.time(),
            }
            subs = [s for s in subs if s.get("endpoint") != endpoint]
            subs.append(record)
            await asyncio.to_thread(self._write_sync, subs)
            return record

    async def remove(self, endpoint: str) -> bool:
        async with self._lock:
            subs = await asyncio.to_thread(self._read_sync)
            kept = [s for s in subs if s.get("endpoint") != endpoint]
            if len(kept) == len(subs):
                return False
            await asyncio.to_thread(self._write_sync, kept)
            return True

    async def list_all(self) -> list[dict[str, Any]]:
        async with self._lock:
            return await asyncio.to_thread(self._read_sync)


__all__ = ["PushSubscriptionStore"]
