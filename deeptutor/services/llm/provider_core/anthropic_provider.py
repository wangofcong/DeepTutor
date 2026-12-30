"""Anthropic provider — direct SDK integration for Claude models.

Handles message format conversion (OpenAI -> Anthropic Messages API),
prompt caching, extended thinking, tool calls, and streaming.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
import re
import secrets
import string
from typing import Any

import json_repair

from deeptutor.services.llm.provider_core.base import LLMProvider, LLMResponse, ToolCallRequest
from deeptutor.services.llm.reasoning_params import minimax_reasoning_kwargs
from deeptutor.services.llm.types import CONTEXT_LENGTH_EXCEEDED_FINISH
from deeptutor.services.provider_registry import ANTHROPIC_EFFORT_BASED_FAMILIES
from deeptutor.services.session.provider_response_state import (
    normalize_provider_response_state,
)

_ALNUM = string.ascii_letters + string.digits

# reasoning_effort values that mean "thinking off" (see services/config
# reasoning_params). On effort-based families the correct off/default
# expression is omitting the `thinking` param entirely — explicit
# `{type: "disabled"}` is itself rejected on Fable 5.
_THINKING_OFF_EFFORTS: frozenset[str] = frozenset({"none", "minimal", "minimum"})


def _gen_tool_id() -> str:
    return "toolu_" + "".join(secrets.choice(_ALNUM) for _ in range(22))


DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-5-5"

# Prefix for a system message that arrives after the conversation has started.
# Anthropic has a single top-level system prompt, so such a message is sent in
# place as user text under this label.
SYSTEM_NOTE_LABEL = "[System note]"


class AnthropicProvider(LLMProvider):
    """LLM provider using the native Anthropic SDK for Claude models."""

    # Class-level defaults keep lightweight constructions (tests, subclasses
    # that skip __init__) working without the gateway-search wiring.
    _native_web_search_models: tuple[str, ...] = ()
    _web_search_max_uses: int = 5

    def __init__(
        self,
        api_key: str | None = None,
        api_base: str | None = None,
        default_model: str = DEFAULT_ANTHROPIC_MODEL,
        extra_headers: dict[str, str] | None = None,
        supports_prompt_caching: bool = True,
        binding: str = "anthropic",
        native_web_search_models: tuple[str, ...] = (),
        web_search_max_uses: int = 5,
    ):
        super().__init__(api_key, api_base)
        self.default_model = default_model
        self.extra_headers = extra_headers or {}
        self._supports_prompt_caching = supports_prompt_caching
        self._binding = binding
        # Models whose gateway executes ``web_search`` server-side on the
        # Messages API (Ark Agent Plan doubao, ...): the tool is declared as
        # the Anthropic server tool instead of a function schema.
        self._native_web_search_models = tuple(
            name.strip().lower() for name in native_web_search_models if str(name).strip()
        )
        self._web_search_max_uses = max(1, int(web_search_max_uses))

        from anthropic import AsyncAnthropic

        from deeptutor.services.llm.utils import sanitize_url

        client_kw: dict[str, Any] = {"max_retries": 0}
        if api_key:
            client_kw["api_key"] = api_key
        if api_base:
            # The Anthropic SDK always appends its own `/v1/...` path. A base_url
            # ending in `/v1` (as shown in Anthropic's REST docs and commonly
            # entered by users) would therefore become `/v1/v1/messages` and
            # 404 with a not_found_error. Strip a trailing `/v1` so the SDK can
            # add its own.
            base = sanitize_url(api_base).rstrip("/")
            if base.endswith("/v1"):
                base = base[: -len("/v1")]
            client_kw["base_url"] = base
        if extra_headers:
            client_kw["default_headers"] = extra_headers
        self._client = AsyncAnthropic(**client_kw)

    @classmethod
    def _handle_error(cls, e: Exception) -> LLMResponse:
        payload = (
            getattr(e, "body", None)
            or getattr(e, "doc", None)
            or getattr(getattr(e, "response", None), "text", None)
        )
        payload_text = (
            payload if isinstance(payload, str) else str(payload) if payload is not None else ""
        )
        msg = (
            f"Error: {payload_text.strip()[:500]}"
            if payload_text.strip()
            else f"Error calling LLM: {e}"
        )
        return LLMResponse(content=msg, finish_reason="error")

    @staticmethod
    def _strip_prefix(model: str) -> str:
        if model.startswith("anthropic/"):
            return model[len("anthropic/") :]
        return model

    # ------------------------------------------------------------------
    # Message conversion: OpenAI chat format -> Anthropic Messages API
    # ------------------------------------------------------------------

    def _convert_messages(
        self,
        messages: list[dict[str, Any]],
    ) -> tuple[str | list[dict[str, Any]], list[dict[str, Any]]]:
        """Return ``(system, anthropic_messages)``.

        Anthropic takes one top-level ``system``, so only the system messages
        that open the conversation become it. A system message further down
        (a solve checkpoint, a lesson notice, a history summary) stays where it
        is as a labelled user text block: lifting it into ``system`` would
        either replace the opening instructions or rewrite the start of every
        later request, and the model would lose where in the conversation it
        was said.
        """
        leading: list[Any] = []
        raw: list[dict[str, Any]] = []

        for msg in messages:
            role = msg.get("role", "")
            content = msg.get("content")

            if role == "system":
                text = self._system_text(content)
                if not text:
                    continue
                if raw:
                    self._append_user_blocks(
                        raw, [{"type": "text", "text": f"{SYSTEM_NOTE_LABEL}\n{text}"}]
                    )
                else:
                    leading.append(content)
                continue

            if role == "tool":
                self._append_user_blocks(raw, [self._tool_result_block(msg)])
                continue

            if role == "assistant":
                raw.append({"role": "assistant", "content": self._assistant_blocks(msg)})
                continue

            if role == "user":
                raw.append(
                    {
                        "role": "user",
                        "content": self._convert_user_content(content),
                    }
                )
                continue

        system: str | list[dict[str, Any]] = ""
        if len(leading) == 1:
            system = leading[0] if isinstance(leading[0], (str, list)) else str(leading[0])
        elif leading:
            system = [
                block
                for content in leading
                for block in (
                    content
                    if isinstance(content, list)
                    else [{"type": "text", "text": str(content)}]
                )
            ]
        return system, self._merge_consecutive(raw)

    @staticmethod
    def _system_text(content: Any) -> str:
        if isinstance(content, list):
            return "\n".join(
                part["text"]
                for part in content
                if isinstance(part, dict)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
                and part["text"]
            )
        return content if isinstance(content, str) else str(content or "")

    @staticmethod
    def _append_user_blocks(raw: list[dict[str, Any]], blocks: list[dict[str, Any]]) -> None:
        """Add *blocks* to the trailing user message, or start one.

        Anthropic requires a user message's ``tool_result`` blocks to come
        before any other content, so a tool result is placed after the leading
        results already there rather than after a system note.
        """
        if not raw or raw[-1]["role"] != "user":
            raw.append({"role": "user", "content": list(blocks)})
            return
        prev_c = raw[-1]["content"]
        if not isinstance(prev_c, list):
            prev_c = [{"type": "text", "text": prev_c or ""}]
            raw[-1]["content"] = prev_c
        for block in blocks:
            if block.get("type") == "tool_result":
                at = 0
                while at < len(prev_c) and prev_c[at].get("type") == "tool_result":
                    at += 1
                prev_c.insert(at, block)
            else:
                prev_c.append(block)

    @staticmethod
    def _tool_id(raw: Any) -> str:
        # Preserve native IDs, but encode foreign IDs without collapsing distinct
        # calls ("a|b" and "a_b"). Reserve the prefix by also encoding raw IDs
        # that start with it, so a native ID cannot collide with an encoded one.
        value = str(raw or "")
        prefix = "dt_encoded_"
        if not value or (re.fullmatch(r"[a-zA-Z0-9_-]+", value) and not value.startswith(prefix)):
            return value
        return prefix + base64.urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")

    @staticmethod
    def _tool_result_block(msg: dict[str, Any]) -> dict[str, Any]:
        content = msg.get("content")
        block: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": AnthropicProvider._tool_id(msg.get("tool_call_id", "")),
        }
        if isinstance(content, (str, list)):
            block["content"] = content
        else:
            block["content"] = str(content) if content else ""
        return block

    @staticmethod
    def _replayable_thinking_blocks(msg: dict[str, Any]) -> list[dict[str, Any]]:
        """The signed thinking blocks to replay for this assistant turn.

        A round still inside the current turn's working set carries them on the
        message itself. A round rebuilt from history carries them in the
        provider-private state instead, which is where they are persisted —
        so read that as the fallback, through the same validation used to
        store it.
        """
        direct = msg.get("thinking_blocks")
        if isinstance(direct, list) and direct:
            return direct
        state = normalize_provider_response_state(msg.get("_provider_response_state"))
        if state is None:
            return []
        blocks = state.get("thinking_blocks")
        return blocks if isinstance(blocks, list) else []

    _SERVER_TOOL_BLOCK_TYPES = frozenset({"server_tool_use", "web_search_tool_result"})

    @classmethod
    def _replayable_server_tool_blocks(cls, msg: dict[str, Any]) -> list[dict[str, Any]]:
        """Server-tool blocks (native web search) to replay for this turn.

        Anthropic keeps ``server_tool_use`` / ``web_search_tool_result`` in the
        assistant message itself, so a multi-round conversation must send them
        back with the replayed thinking/text blocks or the pairing breaks.
        They ride the same provider-private state as the thinking blocks.
        """
        direct = msg.get("native_output_items")
        items = direct if isinstance(direct, list) else []
        if not items:
            state = normalize_provider_response_state(msg.get("_provider_response_state"))
            if state is None:
                return []
            items = state.get("responses_output_items") or []
        return [
            dict(item)
            for item in items
            if isinstance(item, dict) and item.get("type") in cls._SERVER_TOOL_BLOCK_TYPES
        ]

    @staticmethod
    def _assistant_blocks(msg: dict[str, Any]) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        content = msg.get("content")

        for tb in AnthropicProvider._replayable_thinking_blocks(msg):
            if isinstance(tb, dict) and tb.get("type") == "thinking":
                blocks.append(
                    {
                        "type": "thinking",
                        "thinking": tb.get("thinking", ""),
                        "signature": tb.get("signature", ""),
                    }
                )
            elif isinstance(tb, dict) and tb.get("type") == "redacted_thinking":
                blocks.append({"type": "redacted_thinking", "data": tb["data"]})

        blocks.extend(AnthropicProvider._replayable_server_tool_blocks(msg))

        if isinstance(content, str) and content:
            blocks.append({"type": "text", "text": content})
        elif isinstance(content, list):
            for item in content:
                blocks.append(
                    item if isinstance(item, dict) else {"type": "text", "text": str(item)}
                )

        for tc in msg.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            func = tc.get("function", {})
            args = func.get("arguments", "{}")
            if isinstance(args, str):
                args = json_repair.loads(args)
            blocks.append(
                {
                    "type": "tool_use",
                    "id": AnthropicProvider._tool_id(tc.get("id")) or _gen_tool_id(),
                    "name": func.get("name", ""),
                    "input": args,
                }
            )

        return blocks or [{"type": "text", "text": ""}]

    def _convert_user_content(self, content: Any) -> Any:
        if isinstance(content, str) or content is None:
            return content or "(empty)"
        if not isinstance(content, list):
            return str(content)

        result: list[dict[str, Any]] = []
        for item in content:
            if not isinstance(item, dict):
                result.append({"type": "text", "text": str(item)})
                continue
            if item.get("type") == "image_url":
                converted = self._convert_image_block(item)
                if converted:
                    result.append(converted)
                continue
            result.append(item)
        return result or "(empty)"

    @staticmethod
    def _convert_image_block(block: dict[str, Any]) -> dict[str, Any] | None:
        url = (block.get("image_url") or {}).get("url", "")
        if not url:
            return None
        m = re.match(r"data:(image/\w+);base64,(.+)", url, re.DOTALL)
        if m:
            return {
                "type": "image",
                "source": {"type": "base64", "media_type": m.group(1), "data": m.group(2)},
            }
        return {
            "type": "image",
            "source": {"type": "url", "url": url},
        }

    @staticmethod
    def _merge_consecutive(msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Anthropic requires alternating user/assistant roles."""
        merged: list[dict[str, Any]] = []
        for msg in msgs:
            if merged and merged[-1]["role"] == msg["role"]:
                prev_c = merged[-1]["content"]
                cur_c = msg["content"]
                if isinstance(prev_c, str):
                    prev_c = [{"type": "text", "text": prev_c}]
                if isinstance(cur_c, str):
                    cur_c = [{"type": "text", "text": cur_c}]
                if isinstance(cur_c, list):
                    prev_c.extend(cur_c)
                merged[-1]["content"] = prev_c
            else:
                merged.append(msg)
        return merged

    # ------------------------------------------------------------------
    # Tool definition conversion
    # ------------------------------------------------------------------

    def _uses_native_web_search(self, model_name: str, tools: list[dict[str, Any]] | None) -> bool:
        """Whether this request must declare the gateway's server-side web_search.

        Mirrors the Responses-API mechanism (``native_web_search_models`` on the
        provider spec): a matching model plus a mounted ``web_search`` function
        tool means the gateway (Ark Agent Plan doubao, ...) runs the search
        mid-generation and returns ``server_tool_use`` /
        ``web_search_tool_result`` blocks — the local function schema must not
        be sent alongside it.
        """
        if not self._native_web_search_models:
            return False
        bare = (model_name or "").strip().lower().split("/")[-1]
        if not any(bare == pattern or bare.startswith(pattern) for pattern in self._native_web_search_models):
            return False
        return any(
            ((tool.get("function") or tool).get("name") == "web_search")
            for tool in tools or []
            if isinstance(tool, dict)
        )

    def _convert_tools(
        self,
        tools: list[dict[str, Any]] | None,
        native_web_search: bool = False,
    ) -> list[dict[str, Any]] | None:
        if not tools and not native_web_search:
            return None
        result = []
        for tool in tools or []:
            func = tool.get("function", tool)
            name = func.get("name", "")
            if native_web_search and name == "web_search":
                # Replaced by the single server-tool declaration below: the
                # gateway executes the search and never emits a function call.
                continue
            entry: dict[str, Any] = {
                "name": name,
                "input_schema": func.get("parameters", {"type": "object", "properties": {}}),
            }
            desc = func.get("description")
            if desc:
                entry["description"] = desc
            if "cache_control" in tool:
                entry["cache_control"] = tool["cache_control"]
            result.append(entry)
        if native_web_search:
            result.append(
                {
                    "type": "web_search_20250305",
                    "name": "web_search",
                    "max_uses": self._web_search_max_uses,
                }
            )
        return result or None

    @staticmethod
    def _convert_tool_choice(
        tool_choice: str | dict[str, Any] | None,
        thinking_enabled: bool = False,
    ) -> dict[str, Any] | None:
        if tool_choice == "none":
            return {"type": "none"}
        if thinking_enabled:
            return {"type": "auto"}
        if tool_choice is None or tool_choice == "auto":
            return {"type": "auto"}
        if tool_choice == "required":
            return {"type": "any"}
        if isinstance(tool_choice, dict):
            name = tool_choice.get("function", {}).get("name")
            if name:
                return {"type": "tool", "name": name}
        return {"type": "auto"}

    # ------------------------------------------------------------------
    # Prompt caching
    # ------------------------------------------------------------------

    @classmethod
    def _apply_cache_control(
        cls,
        system: str | list[dict[str, Any]],
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
    ) -> tuple[str | list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]] | None]:
        marker = {"type": "ephemeral"}
        # Anthropic rejects a request with more than 4 cache_control breakpoints.
        # Budget them across system + message + tools instead of marking each
        # section independently, which could reach 5+ once enough tools are
        # registered (system + message + 3 tool markers at 11-15 tools).
        budget = 4

        if isinstance(system, str) and system:
            system = [{"type": "text", "text": system, "cache_control": marker}]
            budget -= 1
        elif isinstance(system, list) and system:
            system = list(system)
            system[-1] = {**system[-1], "cache_control": marker}
            budget -= 1

        new_msgs = list(messages)
        if new_msgs:
            m = new_msgs[-1]
            c = m.get("content")
            if isinstance(c, str) and c:
                new_msgs[-1] = {
                    **m,
                    "content": [{"type": "text", "text": c, "cache_control": marker}],
                }
                budget -= 1
            elif (
                isinstance(c, list)
                and c
                and c[-1].get("type") not in {"thinking", "redacted_thinking"}
            ):
                nc = list(c)
                nc[-1] = {**nc[-1], "cache_control": marker}
                new_msgs[-1] = {**m, "content": nc}
                budget -= 1

        new_tools = tools
        if tools and budget > 0:
            new_tools = list(tools)
            for idx in cls._tool_cache_marker_indices(new_tools)[:budget]:
                new_tools[idx] = {**new_tools[idx], "cache_control": marker}

        return system, new_msgs, new_tools

    # ------------------------------------------------------------------
    # Build API kwargs
    # ------------------------------------------------------------------

    def _build_kwargs(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        model: str | None,
        max_tokens: int,
        temperature: float,
        reasoning_effort: str | None,
        tool_choice: str | dict[str, Any] | None,
    ) -> dict[str, Any]:
        model_name = self._strip_prefix(model or self.default_model)
        system, anthropic_msgs = self._convert_messages(self._sanitize_empty_content(messages))
        anthropic_tools = self._convert_tools(
            tools,
            native_web_search=self._uses_native_web_search(model_name, tools),
        )

        if self._supports_prompt_caching:
            system, anthropic_msgs, anthropic_tools = self._apply_cache_control(
                system,
                anthropic_msgs,
                anthropic_tools,
            )

        max_tokens = max(1, max_tokens)
        effort = (reasoning_effort or "").strip().lower()
        # An off-sentinel means "thinking off" on every family, not "an effort
        # level I don't recognise": the budget branch below treats an unknown
        # value as the default budget, so a plain `bool(reasoning_effort)`
        # turned `none` into thinking ON with 4096 tokens.
        thinking_enabled = bool(effort) and effort not in _THINKING_OFF_EFFORTS
        effort_based = any(
            family in model_name.lower() for family in ANTHROPIC_EFFORT_BASED_FAMILIES
        )

        kwargs: dict[str, Any] = {
            "model": model_name,
            "messages": anthropic_msgs,
            "max_tokens": max_tokens,
        }

        if system:
            kwargs["system"] = system

        minimax = (
            minimax_reasoning_kwargs(model_name, effort, anthropic=True)
            if getattr(self, "_binding", "anthropic") in {"minimax", "minimax_anthropic"}
            else None
        )
        if minimax is not None:
            kwargs.update(minimax)
            thinking_enabled = minimax["thinking"]["type"] != "disabled"
        elif thinking_enabled and effort_based:
            # These families reject enabled+budget_tokens with a 400 —
            # adaptive is their only on-mode, so any real effort level maps
            # to adaptive (no budget headroom needed). Off-sentinels omit
            # the param entirely.
            kwargs["thinking"] = {"type": "adaptive"}
        elif thinking_enabled:
            # The older families are the mirror image: they take
            # enabled+budget_tokens and reject `adaptive`, so a stored
            # `adaptive` lands on the default budget rather than a 400.
            budget_map = {"low": 1024, "medium": 4096, "high": max(8192, max_tokens)}
            budget = budget_map.get(effort, 4096)
            kwargs["thinking"] = {"type": "enabled", "budget_tokens": budget}
            kwargs["max_tokens"] = max(max_tokens, budget + 4096)
            kwargs.setdefault("extra_body", {})["temperature"] = 1.0
        elif not effort_based:
            kwargs.setdefault("extra_body", {})["temperature"] = temperature

        if anthropic_tools:
            kwargs["tools"] = anthropic_tools
            tc = self._convert_tool_choice(tool_choice, thinking_enabled)
            if tc:
                kwargs["tool_choice"] = tc

        if self.extra_headers:
            kwargs["extra_headers"] = self.extra_headers

        return kwargs

    # ------------------------------------------------------------------
    # Response parsing
    # ------------------------------------------------------------------

    @staticmethod
    def _dump_web_search_result_content(
        content: Any,
    ) -> tuple[list[Any], list[dict[str, str]]]:
        """Dump a ``web_search_tool_result`` block's content to plain dicts.

        Success content is a list of ``web_search_result`` objects (title/url);
        a failed gateway search carries a ``web_search_tool_result_error``
        object instead. Returns ``(plain_content, citations)``.
        """
        rows: list[Any] = []
        citations: list[dict[str, str]] = []
        items = content if isinstance(content, list) else [content] if content is not None else []
        for item in items:
            if isinstance(item, dict):
                rows.append(item)
                if item.get("type") == "web_search_result" and item.get("url"):
                    citations.append({"url": item["url"], "title": item.get("title", "")})
                continue
            item_type = getattr(item, "type", None)
            if item_type == "web_search_result":
                row = {
                    "type": "web_search_result",
                    "title": getattr(item, "title", "") or "",
                    "url": getattr(item, "url", "") or "",
                }
                rows.append(row)
                if row["url"]:
                    citations.append({"url": row["url"], "title": row["title"]})
            else:
                rows.append({"type": str(item_type or "unknown")})
        return rows, citations

    @staticmethod
    def _parse_response(response: Any) -> LLMResponse:
        content_parts: list[str] = []
        tool_calls: list[ToolCallRequest] = []
        thinking_blocks: list[dict[str, Any]] = []
        server_blocks: list[dict[str, Any]] = []
        citations: list[dict[str, str]] = []

        for block in response.content:
            if block.type == "text":
                content_parts.append(block.text)
            elif block.type == "tool_use":
                tool_calls.append(
                    ToolCallRequest(
                        id=block.id,
                        name=block.name,
                        arguments=block.input if isinstance(block.input, dict) else {},
                    )
                )
            elif block.type == "thinking":
                thinking_blocks.append(
                    {
                        "type": "thinking",
                        "thinking": block.thinking,
                        "signature": getattr(block, "signature", ""),
                    }
                )
            elif block.type == "redacted_thinking":
                thinking_blocks.append({"type": "redacted_thinking", "data": block.data})
            elif block.type == "server_tool_use":
                # The gateway ran a server-side tool (native web search) and
                # already consumed its results before answering: preserve the
                # blocks verbatim for replay, but do NOT synthesize a local
                # ToolCallRequest — that would trigger a fake second loop round.
                server_blocks.append(
                    {
                        "type": "server_tool_use",
                        "id": block.id,
                        "name": block.name,
                        "input": block.input if isinstance(block.input, dict) else {},
                    }
                )
            elif block.type == "web_search_tool_result":
                dumped, block_citations = AnthropicProvider._dump_web_search_result_content(
                    getattr(block, "content", None)
                )
                server_blocks.append(
                    {
                        "type": "web_search_tool_result",
                        "tool_use_id": getattr(block, "tool_use_id", ""),
                        "content": dumped,
                    }
                )
                citations.extend(block_citations)

        stop_map = {
            "tool_use": "tool_calls",
            "end_turn": "stop",
            "stop_sequence": "stop",
            "max_tokens": "length",
            # The *input* context filled up. This is not an output cap, so it must
            # not map to "length": callers read that as "continue the answer",
            # which would resend the same full history.
            "model_context_window_exceeded": CONTEXT_LENGTH_EXCEEDED_FINISH,
            "refusal": "content_filter",
        }
        finish_reason = stop_map.get(response.stop_reason or "", response.stop_reason or "stop")

        usage: dict[str, int] = {}
        if response.usage:
            input_tokens = response.usage.input_tokens
            cache_creation = getattr(response.usage, "cache_creation_input_tokens", 0) or 0
            cache_read = getattr(response.usage, "cache_read_input_tokens", 0) or 0
            total_prompt = input_tokens + cache_creation + cache_read
            usage = {
                "prompt_tokens": total_prompt,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_creation,
                "completion_tokens": response.usage.output_tokens,
                "total_tokens": total_prompt + response.usage.output_tokens,
            }

        provider_specific_fields: dict[str, Any] = {}
        if server_blocks:
            provider_specific_fields["native_output_items"] = server_blocks
        if citations:
            provider_specific_fields["citations"] = citations

        return LLMResponse(
            content="".join(content_parts) or None,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=usage,
            # ``thinking_blocks`` keeps the signed blocks this provider needs
            # to replay; ``reasoning_content`` is the plain text every
            # provider-agnostic consumer reads, including the trace. Without
            # it a non-streaming call reported no reasoning at all.
            reasoning_content="\n".join(
                str(block.get("thinking") or "")
                for block in thinking_blocks
                if block["type"] == "thinking"
            ).strip()
            or None,
            thinking_blocks=thinking_blocks or None,
            provider_specific_fields=provider_specific_fields or None,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning_effort: str | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        **extra_kwargs: Any,
    ) -> LLMResponse:
        kwargs = self._build_kwargs(
            messages,
            tools,
            model,
            max_tokens,
            temperature,
            reasoning_effort,
            tool_choice,
        )
        for key in (
            "deeptutor_session_id",
            "response_format",
            "seed",
            "logit_bias",
            "stream",
            "stream_options",
        ):
            extra_kwargs.pop(key, None)
        kwargs.update({k: v for k, v in extra_kwargs.items() if v is not None})
        try:
            response = await self._client.messages.create(**kwargs)
            return self._parse_response(response)
        except Exception as e:
            return self._handle_error(e)

    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning_effort: str | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        on_content_delta: Callable[[str], Awaitable[None]] | None = None,
        on_reasoning_delta: Callable[[str], Awaitable[None]] | None = None,
        **extra_kwargs: Any,
    ) -> LLMResponse:
        kwargs = self._build_kwargs(
            messages,
            tools,
            model,
            max_tokens,
            temperature,
            reasoning_effort,
            tool_choice,
        )
        for key in (
            "deeptutor_session_id",
            "response_format",
            "seed",
            "logit_bias",
            "stream",
            "stream_options",
        ):
            extra_kwargs.pop(key, None)
        kwargs.update({k: v for k, v in extra_kwargs.items() if v is not None})
        idle_timeout_s = 90
        try:
            async with self._client.messages.stream(**kwargs) as stream:
                # The SDK's accumulated message can be returned after EOF
                # even if the server never finished sending it.
                stream_iter = stream.__aiter__()
                while True:
                    try:
                        event = await asyncio.wait_for(
                            stream_iter.__anext__(),
                            timeout=idle_timeout_s,
                        )
                    except StopAsyncIteration:
                        return LLMResponse(
                            content="Error calling LLM: Anthropic stream ended before message_stop",
                            finish_reason="error",
                        )
                    if event.type == "message_stop":
                        return self._parse_response(event.message)
                    if event.type != "content_block_delta":
                        continue
                    delta = event.delta
                    if delta.type == "text_delta" and on_content_delta and delta.text:
                        await on_content_delta(delta.text)
                    elif delta.type == "thinking_delta" and on_reasoning_delta and delta.thinking:
                        await on_reasoning_delta(delta.thinking)
        except asyncio.TimeoutError:
            return LLMResponse(
                content=f"Error calling LLM: stream stalled for more than {idle_timeout_s} seconds",
                finish_reason="error",
            )
        except Exception as e:
            return self._handle_error(e)

    def get_default_model(self) -> str:
        return self.default_model
