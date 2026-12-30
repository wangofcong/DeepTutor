"""Gateway-side native web search over the Anthropic Messages protocol.

Ark Agent Plan (and similar Anthropic-protocol gateways) execute the Anthropic
``web_search`` server tool mid-generation: the response carries
``server_tool_use`` + ``web_search_tool_result`` blocks instead of a function
call, and those blocks must be declared on the request and replayed verbatim
on later rounds.
"""

from __future__ import annotations

from types import SimpleNamespace

from deeptutor.services.llm.provider_core.anthropic_provider import AnthropicProvider
from deeptutor.services.session.provider_response_state import normalize_provider_response_state


def _provider() -> AnthropicProvider:
    return AnthropicProvider(
        api_key="k",
        api_base="https://ark.cn-beijing.volces.com/api/plan",
        default_model="doubao-seed-2.0-mini",
        native_web_search_models=("ark-code-latest", "doubao-seed-2.0-mini"),
    )


def _tools() -> list[dict]:
    return [
        {"type": "function", "function": {"name": "rag", "parameters": {"type": "object"}}},
        {
            "type": "function",
            "function": {
                "name": "web_search",
                "description": "ws",
                "parameters": {"type": "object"},
            },
        },
    ]


def test_native_flag_matches_model_family_and_mounted_tool() -> None:
    provider = _provider()
    assert provider._uses_native_web_search("doubao-seed-2.0-mini", _tools()) is True
    assert provider._uses_native_web_search("doubao-seed-2.0-mini-260428", _tools()) is True
    assert provider._uses_native_web_search("ark-code-latest", _tools()) is True
    assert provider._uses_native_web_search("qwen-max", _tools()) is False
    # No local web_search mounted -> nothing to replace, stay on function tools.
    assert (
        provider._uses_native_web_search(
            "doubao-seed-2.0-mini", [{"type": "function", "function": {"name": "rag"}}]
        )
        is False
    )


def test_convert_tools_replaces_web_search_with_server_tool() -> None:
    provider = _provider()
    converted = provider._convert_tools(_tools(), native_web_search=True)
    names = [tool.get("name") for tool in converted if tool.get("type") != "web_search_20250305"]
    assert names == ["rag"]  # the local web_search function schema is gone
    server = [tool for tool in converted if tool.get("type") == "web_search_20250305"]
    assert len(server) == 1
    assert server[0]["name"] == "web_search" and server[0]["max_uses"] == 5

    plain = provider._convert_tools(_tools(), native_web_search=False)
    assert not any(tool.get("type") == "web_search_20250305" for tool in plain)
    assert [tool["name"] for tool in plain] == ["rag", "web_search"]


def _search_response() -> SimpleNamespace:
    return SimpleNamespace(
        content=[
            SimpleNamespace(type="thinking", thinking="plan", signature="sig-1"),
            SimpleNamespace(
                type="server_tool_use", id="srv-1", name="web_search", input={"query": "布林带"}
            ),
            SimpleNamespace(
                type="web_search_tool_result",
                tool_use_id="srv-1",
                content=[
                    SimpleNamespace(type="web_search_result", title="CSDN 布林带", url="https://b/1"),
                    SimpleNamespace(type="web_search_result", title="arXiv", url="https://a/2"),
                ],
            ),
            SimpleNamespace(
                type="web_search_tool_result",
                tool_use_id="srv-2",
                content=SimpleNamespace(type="web_search_tool_result_error"),
            ),
            SimpleNamespace(type="text", text="答案"),
        ],
        stop_reason="end_turn",
        usage=None,
    )


def test_parse_collects_server_blocks_without_synthetic_tool_calls() -> None:
    response = AnthropicProvider._parse_response(_search_response())
    # No local ToolCallRequest: the gateway already consumed the results.
    assert response.tool_calls == []
    assert response.content == "答案"
    fields = response.provider_specific_fields
    items = fields["native_output_items"]
    assert [item["type"] for item in items] == [
        "server_tool_use",
        "web_search_tool_result",
        "web_search_tool_result",
    ]
    assert items[0]["id"] == "srv-1" and items[0]["input"] == {"query": "布林带"}
    assert items[1]["content"][0]["title"] == "CSDN 布林带"
    # The failed search dumps as its error object, not as rows.
    assert items[2]["content"][0]["type"] == "web_search_tool_result_error"
    assert fields["citations"] == [
        {"url": "https://b/1", "title": "CSDN 布林带"},
        {"url": "https://a/2", "title": "arXiv"},
    ]
    assert response.thinking_blocks[0]["signature"] == "sig-1"


def test_state_normalization_accepts_server_tool_blocks() -> None:
    items = AnthropicProvider._parse_response(_search_response()).provider_specific_fields[
        "native_output_items"
    ]
    state = normalize_provider_response_state({"responses_output_items": items})
    assert state is not None
    assert len(state["responses_output_items"]) == 3


def test_assistant_replay_restores_server_blocks_with_thinking() -> None:
    response = AnthropicProvider._parse_response(_search_response())
    fields = response.provider_specific_fields
    message = {
        "role": "assistant",
        "content": "答案",
        "_provider_response_state": {
            "responses_output_items": fields["native_output_items"],
            "thinking_blocks": response.thinking_blocks,
        },
    }
    blocks = AnthropicProvider._assistant_blocks(message)
    assert [block["type"] for block in blocks] == [
        "thinking",
        "server_tool_use",
        "web_search_tool_result",
        "web_search_tool_result",
        "text",
    ]
    assert blocks[1]["input"] == {"query": "布林带"}
    assert blocks[2]["tool_use_id"] == "srv-1"


def test_plain_response_has_no_provider_fields() -> None:
    response = AnthropicProvider._parse_response(
        SimpleNamespace(
            content=[SimpleNamespace(type="text", text="hi")],
            stop_reason="end_turn",
            usage=None,
        )
    )
    assert response.provider_specific_fields is None
