"""HTTP tests for the session folders API (two-level grouping)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from deeptutor.api.routers import sessions as sessions_router
from deeptutor.services.session.sqlite_store import SQLiteSessionStore


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    from deeptutor.services.path_service import PathService

    service = PathService(workspace_root=tmp_path)
    monkeypatch.setattr(
        "deeptutor.services.path_service.get_path_service", lambda: service, raising=True
    )
    store = SQLiteSessionStore(db_path=tmp_path / "folders-api.db")
    monkeypatch.setattr(sessions_router, "get_session_store", lambda: store)
    app = FastAPI()
    app.include_router(sessions_router.router, prefix="/sessions")
    return {"client": TestClient(app), "store": store}


def test_folder_crud_round_trip(env) -> None:
    client = env["client"]
    created = client.post("/sessions/folders", json={"name": "量化研究"})
    assert created.status_code == 200
    folder = created.json()
    assert folder["name"] == "量化研究" and folder["parent_id"] is None

    child = client.post(
        "/sessions/folders", json={"name": "布林带", "parent_id": folder["id"]}
    ).json()
    assert child["parent_id"] == folder["id"]

    listing = client.get("/sessions/folders")
    assert listing.status_code == 200
    names = {f["name"] for f in listing.json()["folders"]}
    assert names == {"量化研究", "布林带"}

    renamed = client.patch(f"/sessions/folders/{folder['id']}", json={"name": "量化"})
    assert renamed.status_code == 200

    moved = client.patch(f"/sessions/folders/{child['id']}", json={"parent_id": None})
    assert moved.status_code == 200

    deleted = client.delete(f"/sessions/folders/{folder['id']}")
    assert deleted.status_code == 200
    assert client.get("/sessions/folders").json()["folders"][0]["name"] == "布林带"


def test_folder_depth_and_duplicates_rejected(env) -> None:
    client = env["client"]
    root = client.post("/sessions/folders", json={"name": "量化研究"}).json()
    child = client.post("/sessions/folders", json={"name": "布林带", "parent_id": root["id"]}).json()

    assert client.post(
        "/sessions/folders", json={"name": "x", "parent_id": child["id"]}
    ).status_code == 400
    assert client.post("/sessions/folders", json={"name": "量化研究"}).status_code == 400
    assert client.post("/sessions/folders", json={"name": "  "}).status_code == 400


def test_reorder_and_session_assignment(env) -> None:
    client = env["client"]
    store: SQLiteSessionStore = env["store"]

    first = client.post("/sessions/folders", json={"name": "a"}).json()
    second = client.post("/sessions/folders", json={"name": "b"}).json()

    assert (
        client.post(
            "/sessions/folders/reorder", json={"ordered_ids": [second["id"], first["id"]]}
        ).status_code
        == 200
    )
    folders = client.get("/sessions/folders").json()["folders"]
    assert [f["name"] for f in folders] == ["b", "a"]

    # The store's create_session is async; drive it through the patched
    # store instance via a fresh event loop.
    import asyncio

    session = asyncio.run(store.create_session())
    assert client.patch(
        f"/sessions/{session['id']}/folder", json={"folder_id": first["id"]}
    ).status_code == 200
    assert client.patch(f"/sessions/{session['id']}/folder", json={"folder_id": None}).status_code == 200
    assert client.patch(f"/sessions/{session['id']}/folder", json={"folder_id": "missing"}).status_code == 404
    assert client.patch("/sessions/missing-session/folder", json={"folder_id": None}).status_code == 404
