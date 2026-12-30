"""Web Push: VAPID keygen stability, subscription registry, dead-sub cleanup."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from deeptutor.services.push.service import (
    load_or_create_vapid_keys,
    notify_turn_terminal,
    subscription_store,
)

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# VAPID keys
# ---------------------------------------------------------------------------


def test_vapid_keys_are_stable_and_wire_shaped(tmp_path: Path) -> None:
    public, private = load_or_create_vapid_keys(tmp_path)

    # Regeneration must not happen on second load — rotating the key would
    # invalidate every existing browser subscription.
    assert load_or_create_vapid_keys(tmp_path) == (public, private)

    # applicationServerKey = uncompressed P-256 point (65 bytes), private = 32-byte scalar.
    import base64

    pad = "=" * (-len(public) % 4)
    assert len(base64.urlsafe_b64decode(public + pad)) == 65
    pad = "=" * (-len(private) % 4)
    assert len(base64.urlsafe_b64decode(private + pad)) == 32


def test_vapid_key_file_round_trip_and_corrupt_recovery(tmp_path: Path) -> None:
    public, _ = load_or_create_vapid_keys(tmp_path)
    stored = json.loads((tmp_path / "push_vapid.json").read_text("utf-8"))
    assert stored["public"] == public

    (tmp_path / "push_vapid.json").write_text("not json{", "utf-8")
    regenerated, _ = load_or_create_vapid_keys(tmp_path)
    assert isinstance(regenerated, str) and regenerated


# ---------------------------------------------------------------------------
# Subscription registry
# ---------------------------------------------------------------------------


async def test_subscription_upsert_dedupes_and_persists(tmp_path: Path) -> None:
    store = subscription_store(tmp_path)
    await store.upsert("https://push.example/a", {"p256dh": "k1", "auth": "a1"})
    await store.upsert("https://push.example/b", {"p256dh": "k2", "auth": "a2"})
    await store.upsert("https://push.example/a", {"p256dh": "k1b", "auth": "a1b"})

    subs = await store.list_all()
    assert len(subs) == 2
    by_endpoint = {s["endpoint"]: s for s in subs}
    assert by_endpoint["https://push.example/a"]["keys"]["p256dh"] == "k1b"

    # A fresh store instance sees the same records (JSON on disk).
    fresh = subscription_store(tmp_path)
    assert len(await fresh.list_all()) == 2


async def test_subscription_remove(tmp_path: Path) -> None:
    store = subscription_store(tmp_path)
    await store.upsert("https://push.example/a", {"p256dh": "k", "auth": "a"})
    assert await store.remove("https://push.example/a")
    assert not await store.remove("https://push.example/a")
    assert await store.list_all() == []


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


async def test_notify_is_noop_without_subscriptions(tmp_path: Path) -> None:
    assert await notify_turn_terminal(tmp_path, title="t", body="b") == 0


async def test_notify_unsafe_scheme_is_skipped(tmp_path: Path) -> None:
    import deeptutor.services.push.service as service

    store = subscription_store(tmp_path)
    await store.upsert("http://insecure.example/push", {"p256dh": "k", "auth": "a"})
    public, private = load_or_create_vapid_keys(tmp_path)

    sub = (await store.list_all())[0]
    assert not await service._push_one(sub, "{}", private, tmp_path)


async def test_notify_dead_subscription_is_removed(tmp_path: Path, monkeypatch) -> None:
    store = subscription_store(tmp_path)
    await store.upsert("https://push.example/gone", {"p256dh": "k", "auth": "a"})

    class _FakeResponse:
        status_code = 410

    class _FakeWebPushError(Exception):
        def __init__(self) -> None:
            self.response = _FakeResponse()

    def _fake_send(**_kwargs):
        raise _FakeWebPushError()

    import pywebpush

    monkeypatch.setattr(pywebpush, "webpush", _fake_send, raising=True)
    assert await notify_turn_terminal(tmp_path, title="t", body="b") == 0
    assert await store.list_all() == []


async def test_notify_success_counts_sends(tmp_path: Path, monkeypatch) -> None:
    store = subscription_store(tmp_path)
    await store.upsert("https://push.example/a", {"p256dh": "k", "auth": "a"})
    await store.upsert("https://push.example/b", {"p256dh": "k", "auth": "a"})

    calls: list[dict] = []

    def _fake_send(*, subscription_info, data, vapid_private_key, vapid_claims):
        calls.append({"endpoint": subscription_info["endpoint"], "data": data})
        assert vapid_private_key
        assert vapid_claims.get("sub", "").startswith("mailto:")

    import pywebpush

    monkeypatch.setattr(pywebpush, "webpush", _fake_send, raising=True)
    sent = await notify_turn_terminal(
        tmp_path, title="t", body="b", url="/chat/s1", tag="turn:t1"
    )
    assert sent == 2
    assert {c["endpoint"] for c in calls} == {
        "https://push.example/a",
        "https://push.example/b",
    }
    payload = json.loads(calls[0]["data"])
    assert payload == {"title": "t", "body": "b", "url": "/chat/s1", "tag": "turn:t1"}
