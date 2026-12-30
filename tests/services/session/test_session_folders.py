"""Two-level session folders (primary → secondary groups) on the SQLite store."""

from __future__ import annotations

from pathlib import Path

import pytest

from deeptutor.services.session.sqlite_store import SQLiteSessionStore

pytestmark = pytest.mark.asyncio


@pytest.fixture
def store(tmp_path: Path) -> SQLiteSessionStore:
    return SQLiteSessionStore(db_path=tmp_path / "folders.db")


async def test_create_and_list_folders_with_counts(store: SQLiteSessionStore) -> None:
    primary = await store.create_folder("量化研究")
    secondary = await store.create_folder("布林带", parent_id=primary["id"])

    folders = await store.list_folders()
    assert [(f["name"], f["parent_id"]) for f in folders] == [
        ("量化研究", None),
        ("布林带", primary["id"]),
    ]
    assert all(f["session_count"] == 0 for f in folders)


async def test_three_levels_rejected(store: SQLiteSessionStore) -> None:
    root = await store.create_folder("root")
    child = await store.create_folder("child", parent_id=root["id"])
    with pytest.raises(ValueError, match="two levels"):
        await store.create_folder("grandchild", parent_id=child["id"])


async def test_duplicate_name_at_same_level_rejected(store: SQLiteSessionStore) -> None:
    await store.create_folder("量化")
    with pytest.raises(ValueError, match="already exists"):
        await store.create_folder("量化")
    # Same name under a different root is fine.
    other = await store.create_folder("other")
    await store.create_folder("量化", parent_id=other["id"])


async def test_rename_conflict_checked_within_level(store: SQLiteSessionStore) -> None:
    a = await store.create_folder("a")
    b = await store.create_folder("b")
    with pytest.raises(ValueError, match="already exists"):
        await store.rename_folder(b["id"], "a")
    assert await store.rename_folder(b["id"], "b2") is True
    # After "a" moves away, "a" becomes free again.
    await store.rename_folder(a["id"], "c")
    assert await store.rename_folder(b["id"], "a") is True
    assert await store.rename_folder("missing", "x") is False


async def test_move_folder_depth_rules(store: SQLiteSessionStore) -> None:
    root_a = await store.create_folder("a")
    root_b = await store.create_folder("b")
    child = await store.create_folder("child", parent_id=root_a["id"])
    child_b = await store.create_folder("child-b", parent_id=root_b["id"])

    # A secondary cannot become another secondary's child (three levels).
    with pytest.raises(ValueError, match="two levels"):
        await store.move_folder(child_b["id"], child["id"])
    with pytest.raises(ValueError, match="cannot contain itself"):
        await store.move_folder(child_b["id"], child_b["id"])

    # Promote a secondary back to primary.
    assert await store.move_folder(child["id"], None) is True
    folders = {f["name"]: f["parent_id"] for f in await store.list_folders()}
    assert folders["child"] is None


async def test_delete_folder_promotes_children_and_unfiles_sessions(
    store: SQLiteSessionStore,
) -> None:
    root = await store.create_folder("量化")
    child = await store.create_folder("布林带", parent_id=root["id"])
    session = await store.create_session()
    session2 = await store.create_session()
    await store.set_session_folder(session["id"], root["id"])
    await store.set_session_folder(session2["id"], child["id"])

    assert await store.delete_folder(root["id"]) is True

    folders = {f["name"]: f for f in await store.list_folders()}
    assert set(folders) == {"布林带"}  # child promoted to root
    assert folders["布林带"]["parent_id"] is None
    assert folders["布林带"]["session_count"] == 1  # its own session survived

    sessions = {s["id"]: s for s in await store.list_sessions()}
    assert sessions[session["id"]]["folder_id"] is None  # unfiled
    assert sessions[session2["id"]]["folder_id"] == child["id"]  # still filed under promoted child


async def test_set_session_folder_validates_and_unsets(store: SQLiteSessionStore) -> None:
    session = await store.create_session()
    folder = await store.create_folder("量化")
    assert await store.set_session_folder(session["id"], folder["id"]) is True
    with pytest.raises(ValueError, match="not found"):
        await store.set_session_folder(session["id"], "missing")
    assert await store.set_session_folder(session["id"], None) is True


async def test_session_summaries_carry_folder_id(store: SQLiteSessionStore) -> None:
    session = await store.create_session()
    folder = await store.create_folder("量化")
    await store.set_session_folder(session["id"], folder["id"])
    sessions = await store.list_sessions()
    assert sessions[0]["folder_id"] == folder["id"]
    await store.set_session_folder(session["id"], None)
    sessions = await store.list_sessions()
    assert sessions[0]["folder_id"] is None


async def test_reorder_folders_persists_position(store: SQLiteSessionStore) -> None:
    a = await store.create_folder("a")
    b = await store.create_folder("b")
    await store.reorder_folders([b["id"], a["id"]])
    folders = await store.list_folders()
    assert [f["name"] for f in folders] == ["b", "a"]


async def test_soft_deleted_sessions_not_counted(store: SQLiteSessionStore) -> None:
    session = await store.create_session()
    folder = await store.create_folder("量化")
    await store.set_session_folder(session["id"], folder["id"])
    await store.soft_delete_session(session["id"])
    folders = await store.list_folders()
    assert folders[0]["session_count"] == 0
