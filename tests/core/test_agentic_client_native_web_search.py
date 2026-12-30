"""Native web search routing: Ark Agent Plan doubao models via the Anthropic adapter.

``native_web_search_models`` on a provider spec steers matching models through
the adapter that can declare the gateway's server-side web_search tool — the
Anthropic Messages adapter for gateways that serve that protocol (Ark Agent
Plan), the Responses adapter for DeepSeek. Sibling models keep the ordinary
Chat Completions path.
"""

from __future__ import annotations

from deeptutor.runtime.agentic import client as agentic_client
from deeptutor.runtime.agentic.client import LLMClientConfig, _build_native_provider_adapter
from deeptutor.services.provider_registry import find_by_name


def test_ark_doubao_routes_through_anthropic_adapter(monkeypatch) -> None:
    captured: dict = {}

    class FakeAnthropicProvider:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(
        "deeptutor.services.llm.provider_core.AnthropicProvider", FakeAnthropicProvider
    )
    spec = find_by_name("volcengine_agent_plan")
    adapter = _build_native_provider_adapter(
        LLMClientConfig(
            binding="volcengine_agent_plan",
            model="doubao-seed-2.0-mini",
            api_key="k",
            base_url="",
            api_format="auto",
        ),
        spec,
        "openai",
    )
    assert adapter is not None
    # Forced onto the gateway's Anthropic Messages endpoint.
    assert captured["api_base"] == "https://ark.cn-beijing.volces.com/api/plan"
    assert captured["native_web_search_models"] == spec.native_web_search_models


def test_ark_sibling_model_keeps_openai_path() -> None:
    spec = find_by_name("volcengine_agent_plan")
    adapter = _build_native_provider_adapter(
        LLMClientConfig(
            binding="volcengine_agent_plan",
            model="some-other-ark-model",
            api_key="k",
            base_url="",
            api_format="auto",
        ),
        spec,
        "openai",
    )
    # No native adapter: the caller falls back to the generic OpenAI client.
    assert adapter is None


def test_deepseek_native_model_keeps_responses_path() -> None:
    spec = find_by_name("deepseek")
    adapter = _build_native_provider_adapter(
        LLMClientConfig(
            binding="deepseek",
            model="deepseek-v4-pro",
            api_key="k",
            base_url="https://api.deepseek.com",
            api_format="auto",
        ),
        spec,
        "openai",
    )
    assert adapter is not None
    assert type(adapter._provider).__name__ == "OpenAICompatProvider"


def test_build_anthropic_adapter_passes_native_models(monkeypatch) -> None:
    captured: dict = {}

    class FakeAnthropicProvider:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(
        "deeptutor.services.llm.provider_core.AnthropicProvider", FakeAnthropicProvider
    )
    spec = find_by_name("anthropic")
    agentic_client._build_anthropic_adapter(
        LLMClientConfig(
            binding="anthropic", model="claude-opus-5-5", api_key="k", base_url=None
        ),
        spec,
    )
    assert captured["native_web_search_models"] == ()
