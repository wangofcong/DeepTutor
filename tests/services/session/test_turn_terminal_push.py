"""Turn-terminal web push scheduling from the turn lifecycle."""

from __future__ import annotations

import asyncio

import pytest

from deeptutor.services.path_service import PathService
from deeptutor.services.session.sqlite_store import SQLiteSessionStore
from deeptutor.services.session.turn_runtime import TurnRuntimeManager, _TurnExecution

pytestmark = pytest.mark.asyncio


async def _runtime_with_running_turn(tmp_path):
    store = SQLiteSessionStore(tmp_path / "chat_history.db")
    runtime = TurnRuntimeManager(store)
    session = await store.ensure_session(None)
    turn = await store.create_turn(session["id"], capability="chat")
    execution = _TurnExecution(
        turn_id=turn["id"],
        session_id=session["id"],
        capability="chat",
        payload={},
    )
    runtime._executions[turn["id"]] = execution
    return store, runtime, session, turn, execution


@pytest.fixture
def push_recorder(monkeypatch, tmp_path):
    """Patch the path service and record notify_turn_terminal calls."""
    calls: list[dict] = []

    async def _fake_notify(user_data_dir, *, title, body, url, tag):
        calls.append(
            {
                "user_data_dir": user_data_dir,
                "title": title,
                "body": body,
                "url": url,
                "tag": tag,
            }
        )
        return 1

    import deeptutor.services.push.service as push_service

    monkeypatch.setattr(push_service, "notify_turn_terminal", _fake_notify, raising=True)
    service = PathService(workspace_root=tmp_path / "ws")
    monkeypatch.setattr(
        "deeptutor.services.path_service.get_path_service", lambda: service, raising=True
    )
    return calls


async def test_terminal_transition_schedules_push_when_nobody_watches(
    tmp_path, push_recorder
) -> None:
    store, runtime, session, turn, execution = await _runtime_with_running_turn(tmp_path)

    assert await runtime._transition_execution(execution, "completed")
    await asyncio.sleep(0.05)

    assert len(push_recorder) == 1
    call = push_recorder[0]
    assert call["url"] == f"/chat/{session['id']}"
    assert call["tag"] == f"turn:{turn['id']}"
    assert "chat" in call["body"]
    assert call["title"].startswith("✅")


async def test_failed_transition_uses_warning_title(tmp_path, push_recorder) -> None:
    store, runtime, session, _turn, execution = await _runtime_with_running_turn(tmp_path)

    assert await runtime._transition_execution(execution, "failed", "boom")
    await asyncio.sleep(0.05)

    assert push_recorder[0]["title"].startswith("⚠️")


async def test_push_skipped_while_a_subscriber_is_watching(
    tmp_path, push_recorder
) -> None:
    store, runtime, _session, _turn, execution = await _runtime_with_running_turn(tmp_path)
    execution.subscribers.append(object())

    assert await runtime._transition_execution(execution, "completed")
    await asyncio.sleep(0.05)

    assert push_recorder == []


async def test_non_terminal_status_never_pushes(tmp_path, push_recorder) -> None:
    store, runtime, _session, _turn, execution = await _runtime_with_running_turn(tmp_path)

    assert await runtime._transition_execution(execution, "waiting_input")
    await asyncio.sleep(0.05)

    assert push_recorder == []
