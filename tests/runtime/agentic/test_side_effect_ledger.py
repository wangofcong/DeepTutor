"""Side-effect ledger: claim/replay policy and tool_dispatch integration."""

from __future__ import annotations

import asyncio

import pytest

from deeptutor.runtime.agentic.side_effect_ledger import (
    SideEffectLedger,
    _replay_stub,
    gate_side_effect_tool,
    is_side_effect_tool,
    settle_side_effect_tool,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture
def ledger(tmp_path) -> SideEffectLedger:
    return SideEffectLedger(tmp_path / "harness_state" / "tool_side_effects.db")


def test_is_side_effect_tool() -> None:
    assert is_side_effect_tool("exec")
    assert is_side_effect_tool("cron")
    assert is_side_effect_tool("workspace_export")
    assert is_side_effect_tool("mcp_github_create_issue")
    assert is_side_effect_tool("cli_gh")
    assert not is_side_effect_tool("web_search")
    assert not is_side_effect_tool("rag")
    assert not is_side_effect_tool("paper_search")
    assert not is_side_effect_tool("mcprefix_lookalike")  # exact prefix "mcp_" only


async def test_first_claim_returns_none_and_executes(ledger: SideEffectLedger) -> None:
    assert await ledger.claim("t1", "call_1", "exec") is None
    entry = await ledger.lookup("t1", "call_1")
    assert entry is not None and entry.state == "claimed"


async def test_same_process_retry_after_own_claim_executes(ledger: SideEffectLedger) -> None:
    """A timed-out call retried under its own retry policy is intentional."""
    assert await ledger.claim("t1", "call_1", "exec") is None
    # Same process claims again → own claim → None → execute.
    assert await ledger.claim("t1", "call_1", "exec") is None


async def test_done_result_is_replayed_never_rerun(ledger: SideEffectLedger) -> None:
    await ledger.claim("t1", "call_1", "exec")
    await ledger.record_done("t1", "call_1", "exec", result_text="ls output", success=True)

    replay = await gate_side_effect_tool("t1", "call_1", "exec", ledger=ledger)
    assert replay is not None
    assert replay["result_text"] == "ls output"
    assert replay["success"] is True
    assert replay["metadata"]["side_effect_replay"] is True


async def test_failed_record_does_not_block(ledger: SideEffectLedger) -> None:
    await ledger.claim("t1", "call_1", "exec")
    await ledger.record_failed("t1", "call_1")
    # A clean raise usually means nothing happened; re-execution allowed.
    assert await gate_side_effect_tool("t1", "call_1", "exec", ledger=ledger) is None


async def test_read_only_tools_bypass_the_ledger(ledger: SideEffectLedger) -> None:
    replay = await gate_side_effect_tool("t1", "call_1", "web_search", ledger=ledger)
    assert replay is None
    assert await ledger.lookup("t1", "call_1") is None


async def test_missing_keys_bypass_the_ledger(ledger: SideEffectLedger) -> None:
    assert await gate_side_effect_tool("", "call_1", "exec", ledger=ledger) is None
    assert await gate_side_effect_tool("t1", "", "exec", ledger=ledger) is None
    assert await ledger.lookup("t1", "call_1") is None


async def test_claim_persists_across_instances(tmp_path, monkeypatch) -> None:
    first = SideEffectLedger(tmp_path / "harness_state" / "db.sqlite")
    await first.claim("t1", "call_1", "exec")
    # A new instance (e.g. after a process restart) sees the claim from the
    # old process identity and must not execute over it.
    import deeptutor.runtime.agentic.side_effect_ledger as ledger_module

    monkeypatch.setattr(ledger_module, "PROCESS_IDENTITY", "restarted-host:9:9")
    second = SideEffectLedger(tmp_path / "harness_state" / "db.sqlite")
    entry = await second.claim("t1", "call_1", "exec")
    assert entry is not None
    assert entry.state == "claimed"
    assert entry.worker_id != "restarted-host:9:9"


async def test_done_row_replays_even_for_the_same_process(ledger: SideEffectLedger) -> None:
    await ledger.claim("t1", "call_1", "exec")
    await ledger.record_done("t1", "call_1", "exec", result_text="cached", success=True)
    # Same process re-entering the same call still replays: done is final.
    assert await ledger.claim("t1", "call_1", "exec") is not None


async def test_unconfirmed_claim_stub_tells_model_to_reissue(ledger: SideEffectLedger) -> None:
    await ledger.claim("t1", "call_1", "exec")
    # Simulate a previous process holding the claim.
    import sqlite3

    with sqlite3.connect(ledger._db_path) as conn:
        conn.execute(
            "UPDATE tool_side_effects SET worker_id = 'other-host:1:1' WHERE tool_call_id = 'call_1'"
        )
    replay = await gate_side_effect_tool("t1", "call_1", "exec", ledger=ledger)
    assert replay is not None
    assert replay["success"] is False
    assert replay["metadata"]["replay_state"] == "claimed"
    assert "NOT run again" in replay["result_text"]
    assert "new tool_call id" in replay["result_text"]


async def test_settle_records_done_and_failed(ledger: SideEffectLedger) -> None:
    await ledger.claim("t1", "call_1", "exec")
    await settle_side_effect_tool("t1", "call_1", "exec", result_text="ok", success=True, ledger=ledger)
    entry = await ledger.lookup("t1", "call_1")
    assert entry.state == "done" and entry.success and entry.result_text == "ok"

    await ledger.claim("t1", "call_2", "exec")
    await settle_side_effect_tool("t1", "call_2", "exec", result_text="", success=False, ledger=ledger)
    entry = await ledger.lookup("t1", "call_2")
    assert entry.state == "failed"


async def test_settle_is_silent_for_untracked_tools(ledger: SideEffectLedger) -> None:
    await settle_side_effect_tool("t1", "call_1", "web_search", result_text="x", success=True, ledger=ledger)
    assert await ledger.lookup("t1", "call_1") is None


async def test_stub_result_never_terminates_or_pauses(ledger: SideEffectLedger) -> None:
    await ledger.claim("t1", "call_1", "exec")
    import sqlite3

    with sqlite3.connect(ledger._db_path) as conn:
        conn.execute("UPDATE tool_side_effects SET worker_id = 'x:1:1'")
    entry = await ledger.lookup("t1", "call_1")
    stub = _replay_stub("exec", entry)
    assert stub["terminate_turn"] is False
    assert stub["pause_for_user"] is None
