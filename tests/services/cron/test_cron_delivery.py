"""Cron delivery forwards: push a finished reply to a partner channel."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from deeptutor.services.cron.executor import _forward_delivery
from deeptutor.services.cron.service import (
    CronDelivery,
    CronJob,
    CronOwner,
    CronSchedule,
)


def _job(**overrides) -> CronJob:
    delivery = overrides.pop("delivery", None)
    owner = overrides.pop("owner", CronOwner(kind="chat", user_id="u1"))
    return CronJob(
        id="job1",
        name="daily recap",
        message="summarize",
        schedule=CronSchedule(kind="every", every_seconds=60),
        owner=owner,
        delivery=delivery,
    )


class RecordingManager:
    def __init__(self, channels: dict):
        self.channels = channels
        self.sent = []

    async def send_with_retry(self, channel, msg):
        self.sent.append((channel, msg))


class FakeChannel:
    def __init__(self, notify_prefix=True):
        self.config = SimpleNamespace(notify_source_prefix=notify_prefix)


class FakeInstance:
    def __init__(self, running=True, channels=None):
        self.running = running
        self.channel_manager = RecordingManager(channels or {})


@pytest.fixture
def patch_manager(monkeypatch):
    """Patch the manager the executor resolves at call time; returns the fake."""
    import deeptutor.services.partners as partners_pkg

    holder: dict = {"instance": FakeInstance(running=False)}

    def get(partner_id=None):
        return holder["instance"] if partner_id is None else holder["instance"]

    class FakeManager:
        def get_partner(self, partner_id):
            return holder["instance"]

    monkeypatch.setattr(partners_pkg, "get_partner_manager", lambda: FakeManager())
    return holder


@pytest.mark.asyncio
async def test_no_delivery_is_noop(patch_manager):
    assert await _forward_delivery(_job(), "hello") is None


@pytest.mark.asyncio
async def test_stopped_partner_is_an_error(patch_manager):
    delivery = CronDelivery(partner_id="ada", channel="weixin", chat_id="wx1")
    reason = await _forward_delivery(_job(delivery=delivery), "hello")
    assert reason is not None and "not running" in reason


@pytest.mark.asyncio
async def test_forward_prepends_source_prefix(patch_manager):
    channel = FakeChannel(notify_prefix=True)
    patch_manager["instance"] = FakeInstance(running=True, channels={"weixin": channel})
    delivery = CronDelivery(partner_id="ada", channel="weixin", chat_id="wx1")
    reason = await _forward_delivery(_job(delivery=delivery), "hello world")
    assert reason is None
    manager = patch_manager["instance"].channel_manager
    assert len(manager.sent) == 1
    _, msg = manager.sent[0]
    assert msg.content.startswith("⏰ daily recap")
    assert "hello world" in msg.content
    assert msg.metadata["_cron_forwarded"] is True


@pytest.mark.asyncio
async def test_forward_without_prefix(patch_manager):
    channel = FakeChannel(notify_prefix=False)
    patch_manager["instance"] = FakeInstance(running=True, channels={"weixin": channel})
    delivery = CronDelivery(partner_id="ada", channel="weixin", chat_id="wx1")
    reason = await _forward_delivery(_job(delivery=delivery), "hello")
    assert reason is None
    _, msg = patch_manager["instance"].channel_manager.sent[0]
    assert msg.content == "hello"


@pytest.mark.asyncio
async def test_owner_riding_same_channel_is_not_resent(patch_manager):
    channel = FakeChannel()
    patch_manager["instance"] = FakeInstance(running=True, channels={"weixin": channel})
    owner = CronOwner(kind="partner", partner_id="ada", channel="weixin", chat_id="wx1")
    delivery = CronDelivery(partner_id="ada", channel="weixin", chat_id="wx1")
    reason = await _forward_delivery(_job(owner=owner, delivery=delivery), "hello")
    assert reason is None
    assert patch_manager["instance"].channel_manager.sent == []


@pytest.mark.asyncio
async def test_missing_channel_is_an_error(patch_manager):
    patch_manager["instance"] = FakeInstance(running=True, channels={})
    delivery = CronDelivery(partner_id="ada", channel="telegram", chat_id="42")
    reason = await _forward_delivery(_job(delivery=delivery), "hello")
    assert reason is not None and "not enabled" in reason
