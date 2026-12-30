"""HTTP tests for the Web Push subscription API."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from deeptutor.api.routers import push as push_router


@pytest.fixture
def client(tmp_path: Path, monkeypatch) -> TestClient:
    from deeptutor.services.path_service import PathService

    service = PathService(workspace_root=tmp_path)
    monkeypatch.setattr(
        "deeptutor.services.path_service.get_path_service", lambda: service, raising=True
    )
    app = FastAPI()
    app.include_router(push_router.router)
    return TestClient(app)


def test_vapid_public_key_is_stable_across_calls(client: TestClient) -> None:
    first = client.get("/vapid-public-key")
    assert first.status_code == 200
    key = first.json()["public_key"]
    assert isinstance(key, str) and key

    second = client.get("/vapid-public-key")
    assert second.json()["public_key"] == key


def test_subscribe_unsubscribe_round_trip(client: TestClient, tmp_path: Path) -> None:
    body = {
        "endpoint": "https://push.example/abc",
        "keys": {"p256dh": "k", "auth": "a"},
    }
    created = client.post("/subscribe", json=body, headers={"User-Agent": "pytest"})
    assert created.status_code == 200
    assert created.json() == {"ok": True, "devices": 1}

    # Duplicate endpoint re-subscribes instead of duplicating.
    rotated = {**body, "keys": {"p256dh": "k2", "auth": "a2"}}
    assert client.post("/subscribe", json=rotated).json()["devices"] == 1

    stored = json.loads((tmp_path / "user" / "push_subscriptions.json").read_text())
    assert len(stored) == 1
    assert stored[0]["keys"]["p256dh"] == "k2"
    assert stored[0]["user_agent"]  # User-Agent header is recorded

    removed = client.post("/unsubscribe", json={"endpoint": "https://push.example/abc"})
    assert removed.json() == {"ok": True, "removed": True}
    assert client.post("/unsubscribe", json={"endpoint": "https://push.example/abc"}).json()[
        "removed"
    ] is False


def test_subscribe_rejects_non_https_endpoint(client: TestClient) -> None:
    response = client.post(
        "/subscribe",
        json={"endpoint": "http://evil.example/push", "keys": {"p256dh": "k", "auth": "a"}},
    )
    assert response.status_code == 200
    assert response.json()["ok"] is False
