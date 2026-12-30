"""dispatch_tool_calls honors the side-effect ledger for repeat calls."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from deeptutor.core.context import TurnRuntimeContext, UnifiedContext
from deeptutor.core.tool_protocol import ToolResult
from deeptutor.runtime.agentic.side_effect_ledger import SideEffectLedger
from deeptutor.runtime.agentic.tool_dispatch import dispatch_tool_calls
from deeptutor.runtime.stream_bus import StreamBus


class _CountingExecTool:
    """Stands in for the ``exec`` tool; records how often it truly ran."""

    def __init__(self) -> None:
        self.runs = 0

    def get(self, name: str):
        return self if name == "exec" else None

    async def execute(self, name: str, **kwargs: Any) -> ToolResult:
        self.runs += 1
        return ToolResult(
            content=f"run-{self.runs}",
            success=True,
            sources=[],
            metadata={},
        )


@pytest.fixture
def ledger_env(tmp_path: Path, monkeypatch):
    ledger = SideEffectLedger(tmp_path / "harness_state" / "tool_side_effects.db")
    import deeptutor.runtime.agentic.side_effect_ledger as ledger_module

    monkeypatch.setattr(ledger_module, "side_effect_ledger", lambda *a, **k: ledger)
    return ledger


async def _dispatch_once(tool: _CountingExecTool, call_id: str = "call-1") -> str:
    bus = StreamBus()
    context = UnifiedContext(
        session_id="s1",
        user_message="run it",
        runtime=TurnRuntimeContext(turn_id="turn-1"),
    )
    outcome = await dispatch_tool_calls(
        tool_calls=[{"id": call_id, "name": "exec", "arguments": json.dumps({"command": "ls"})}],
        context=context,
        stream=bus,
        source="chat",
        stage="responding",
        iteration_index=0,
        registry=tool,
    )
    await bus.close()
    return str(outcome.tool_messages[0]["content"])


@pytest.mark.asyncio
async def test_exec_runs_once_per_call_id(ledger_env: SideEffectLedger) -> None:
    tool = _CountingExecTool()

    first = await _dispatch_once(tool)
    assert first == "run-1"
    assert tool.runs == 1

    # A second attempt of the same turn + call id replays the recorded result
    # instead of re-running the side effect.
    second = await _dispatch_once(tool)
    assert second == "run-1"
    assert tool.runs == 1


@pytest.mark.asyncio
async def test_different_call_ids_each_run(ledger_env: SideEffectLedger) -> None:
    tool = _CountingExecTool()
    assert await _dispatch_once(tool, "call-1") == "run-1"
    assert await _dispatch_once(tool, "call-2") == "run-2"
    assert tool.runs == 2


@pytest.mark.asyncio
async def test_read_only_tools_are_untouched_by_the_gate(ledger_env: SideEffectLedger) -> None:
    class _Search:
        runs = 0

        def get(self, name: str):
            return self if name == "web_search" else None

        async def execute(self, name: str, **kwargs: Any) -> ToolResult:
            self.runs += 1
            return ToolResult(content="hits", success=True, sources=[], metadata={})

    search = _Search()
    bus = StreamBus()
    context = UnifiedContext(
        session_id="s1",
        user_message="q",
        runtime=TurnRuntimeContext(turn_id="turn-1"),
    )
    for _ in range(2):
        await dispatch_tool_calls(
            tool_calls=[
                {"id": "call-1", "name": "web_search", "arguments": json.dumps({"query": "q"})}
            ],
            context=context,
            stream=bus,
            source="chat",
            stage="responding",
            iteration_index=0,
            registry=search,
        )
    await bus.close()
    assert search.runs == 2  # read-only tools re-run freely
