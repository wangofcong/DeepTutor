"""Turn-terminal Web Push: VAPID keys, dispatch, dead-subscription cleanup.

VAPID keys prove to browser push services that requests originate from this
deployment. They must be stable — rotating them invalidates every existing
subscription — so the pair is generated once and persisted next to the
subscriptions. ``pywebpush`` is optional: without it, every entry point
becomes a logged no-op.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
from pathlib import Path
from typing import Any

from deeptutor.services.push.store import PushSubscriptionStore

logger = logging.getLogger(__name__)

_VAPID_FILE = "push_vapid.json"
_SUBSCRIPTIONS_FILE = "push_subscriptions.json"
# Web push endpoints are always https; anything else is not a real
# PushSubscription (the router also validates, this is the last guard).
_SAFE_ENDPOINT_SCHEMES = ("https://",)
_MAILTO_CONTACT = "mailto:deeptutor@localhost"


def subscriptions_path(user_data_dir: Path) -> Path:
    return Path(user_data_dir) / _SUBSCRIPTIONS_FILE


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def load_or_create_vapid_keys(user_data_dir: Path) -> tuple[str, str]:
    """Return ``(application_server_key, private_key)`` as base64url strings.

    Both values follow the Web Push wire formats: the public key is the
    uncompressed P-256 point (what the client passes as
    ``applicationServerKey``), the private key is the raw 32-byte scalar
    (what ``pywebpush`` accepts as ``vapid_private_key``).
    """
    path = Path(user_data_dir) / _VAPID_FILE
    try:
        data = json.loads(path.read_text("utf-8"))
        if isinstance(data.get("public"), str) and isinstance(data.get("private"), str):
            return data["public"], data["private"]
    except FileNotFoundError:
        pass
    except Exception:
        logger.warning("Unreadable VAPID key file %s; regenerating", path, exc_info=True)

    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    key = ec.generate_private_key(ec.SECP256R1())
    private_raw = key.private_numbers().private_value.to_bytes(32, "big")
    public_raw = key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    record = {"public": _b64url(public_raw), "private": _b64url(private_raw)}

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=1), "utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    logger.info("Generated VAPID key pair for Web Push at %s", path)
    return record["public"], record["private"]


def subscription_store(user_data_dir: Path) -> PushSubscriptionStore:
    return PushSubscriptionStore(subscriptions_path(user_data_dir))


async def notify_turn_terminal(
    user_data_dir: Path,
    *,
    title: str,
    body: str,
    url: str = "/chat",
    tag: str = "deeptutor-turn",
) -> int:
    """Push a turn-terminal notification to every registered device.

    Never raises: a failure to notify must not affect the finished turn.
    Returns the number of successful sends.
    """
    try:
        subs = await subscription_store(user_data_dir).list_all()
        if not subs:
            return 0
        _, private_key = load_or_create_vapid_keys(user_data_dir)
        payload = json.dumps({"title": title, "body": body, "url": url, "tag": tag})
        results = await asyncio.gather(
            *(_push_one(sub, payload, private_key, user_data_dir) for sub in subs)
        )
        return sum(1 for sent in results if sent)
    except Exception:
        logger.warning("Turn-terminal push failed", exc_info=True)
        return 0


async def _push_one(
    sub: dict[str, Any], payload: str, private_key: str, user_data_dir: Path
) -> bool:
    endpoint = str(sub.get("endpoint") or "")
    if not endpoint.startswith(_SAFE_ENDPOINT_SCHEMES):
        return False

    def _send() -> None:
        from pywebpush import webpush  # optional dependency

        webpush(
            subscription_info={
                "endpoint": endpoint,
                "keys": sub.get("keys") or {},
            },
            data=payload,
            vapid_private_key=private_key,
            vapid_claims={"sub": _MAILTO_CONTACT},
        )

    try:
        await asyncio.to_thread(_send)
        return True
    except Exception as exc:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        if status in (404, 410):
            # The subscription is gone (browser data cleared, device rotated).
            # Keep the registry clean or every later turn retries the dead
            # endpoint forever.
            logger.info("Removing dead push subscription (HTTP %s)", status)
            await subscription_store(user_data_dir).remove(endpoint)
        else:
            logger.debug("Push to %s failed: %s", endpoint[:80], exc)
        return False


__all__ = [
    "load_or_create_vapid_keys",
    "notify_turn_terminal",
    "subscription_store",
    "subscriptions_path",
]
