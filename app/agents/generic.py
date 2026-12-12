"""Config-driven generic agent (`kind: generic`).

Agents with MCP resources run a bounded tool loop: discover tools, let the model
call them, feed results back, and stream only the final answer. Agents without
tools keep the previous single-call behaviour.
"""

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast

from openai import AsyncOpenAI, AsyncStream
from openai.types.chat import (
    ChatCompletionChunk,
    ChatCompletionFunctionToolParam,
    ChatCompletionMessageParam,
)

from ..config import get_settings
from ..registries.mcp_registry import McpServer
from ..services.langfuse import resolve_prompt
from ..services.mcp import McpTool, call_tool, list_tools_cached
from ..services.tracing import generation, span
from .registry import AgentCard
from .resolver import ResourceBundle
from .runtime import emit_event

logger = logging.getLogger(__name__)

_EMPTY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}


def _usage_details(usage: Any) -> dict[str, int] | None:
    if not usage:
        return None
    if isinstance(usage, dict):
        prompt = usage.get("prompt_tokens", 0)
        completion = usage.get("completion_tokens", 0)
    else:
        prompt = getattr(usage, "prompt_tokens", 0)
        completion = getattr(usage, "completion_tokens", 0)
    return {"input": prompt, "output": completion}


def _merge_usage(total: dict[str, int], usage: Any) -> None:
    if not usage:
        return
    data = usage.model_dump() if hasattr(usage, "model_dump") else dict(usage)
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = data.get(key)
        if isinstance(value, int):
            total[key] = total.get(key, 0) + value


@dataclass(frozen=True)
class _ToolBinding:
    server: McpServer
    tool: McpTool
    name: str  # namespaced function name exposed to the model


_TOOL_NAME_INVALID = re.compile(r"[^A-Za-z0-9_-]+")


def _expose_name(server_id: str, tool_name: str, used: set[str]) -> str:
    """OpenAI-safe, <=64-char, unique function name for an MCP tool."""
    raw = f"{server_id}__{tool_name}"
    safe = _TOOL_NAME_INVALID.sub("_", raw) or "tool"
    if len(safe) > 64:
        safe = f"{safe[:55]}_{hashlib.sha1(raw.encode()).hexdigest()[:8]}"
    candidate = safe
    index = 1
    while candidate in used:
        suffix = f"_{index}"
        candidate = f"{safe[: 64 - len(suffix)]}{suffix}"
        index += 1
    used.add(candidate)
    return candidate


class GenericAgent:
    def __init__(
        self,
        card: AgentCard,
        client: AsyncOpenAI,
        bundle: ResourceBundle | None = None,
    ) -> None:
        self.card = card
        self._client = client
        self.bundle = bundle
        self._tool_bindings: list[_ToolBinding] | None = None
        if bundle is not None:
            self._system_prompt = bundle.prompt
            return
        with span(
            "prompt.resolve",
            metadata={
                "provider": card.prompt.provider,
                "name": card.prompt.name or card.id,
                "label": card.prompt.label,
            },
        ) as prompt_span:
            self._system_prompt = resolve_prompt(card)
            prompt_span.update(metadata={"length": len(self._system_prompt)})

    def _model(self) -> str:
        if self.bundle is not None:
            return self.bundle.model
        return self.card.model.name or get_settings().default_model

    def _tool_system_section(self, bindings: list[_ToolBinding]) -> str:
        servers = sorted({binding.server.id for binding in bindings})
        names = ", ".join(binding.name for binding in bindings)
        return "\n".join(
            [
                "## Tools",
                "You have external MCP tools available through function calling.",
                f"Servers: {', '.join(servers)}. Tool names are `<server>__<tool>`.",
                f"Available tools: {names}",
                "Use a tool when the request needs external or current data (for example "
                "ragatool collections or Pullini artifacts/wiki pages). Never claim that "
                "you do not have access to these tools.",
            ]
        )

    def _chat_messages(
        self,
        messages: list[dict[str, Any]],
        tool_bindings: list[_ToolBinding] | None = None,
    ) -> list[ChatCompletionMessageParam]:
        base = cast(list[ChatCompletionMessageParam], list(messages))
        system = self._system_prompt
        if tool_bindings:
            system = (
                f"{system}\n\n{self._tool_system_section(tool_bindings)}"
                if system
                else (self._tool_system_section(tool_bindings))
            )
        if system:
            return [{"role": "system", "content": system}, *base]
        return base

    def _has_tools(self) -> bool:
        return bool(self.bundle is not None and self.bundle.mcp)

    async def _catalog(self) -> list[_ToolBinding]:
        if self._tool_bindings is not None:
            return self._tool_bindings
        bindings: list[_ToolBinding] = []
        used: set[str] = set()
        failed = False
        for server in self.bundle.mcp if self.bundle else []:
            try:
                tools = await list_tools_cached(server)
            except Exception as exc:  # noqa: BLE001 - isolation: skip broken servers
                failed = True
                logger.warning("MCP discovery failed for %s: %s", server.id, exc)
                emit_event(
                    "tool_discovery_failed",
                    agent_id=self.card.id,
                    server=server.id,
                    error=str(exc),
                )
                continue
            bindings.extend(
                _ToolBinding(server, tool, _expose_name(server.id, tool.name, used))
                for tool in tools
            )
        if bindings or not failed:
            self._tool_bindings = bindings
        return bindings

    def _tool_schemas(self, bindings: list[_ToolBinding]) -> list[ChatCompletionFunctionToolParam]:
        return cast(
            list[ChatCompletionFunctionToolParam],
            [
                {
                    "type": "function",
                    "function": {
                        "name": binding.name,
                        "description": binding.tool.description,
                        "parameters": binding.tool.input_schema or _EMPTY_SCHEMA,
                    },
                }
                for binding in bindings
            ],
        )

    async def run(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        if not self._has_tools():
            return await self._run_plain(messages)
        bindings = await self._catalog()
        if not bindings:
            return await self._run_plain(messages)
        return await self._run_with_tools(messages, bindings)

    async def _run_plain(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        chat_messages = self._chat_messages(messages)
        with generation(
            "litellm.chat", model=self._model(), input=chat_messages
        ) as generation_span:
            response = await self._client.chat.completions.create(
                model=self._model(),
                messages=chat_messages,
            )
            output = response.choices[0].message.content or ""
            generation_span.update(output=output, usage_details=_usage_details(response.usage))
        return {
            "agent_id": self.card.id,
            "output": output,
            "status": "ok",
            "usage": response.usage.model_dump() if response.usage else {},
        }

    async def _run_with_tools(
        self, messages: list[dict[str, Any]], bindings: list[_ToolBinding]
    ) -> dict[str, Any]:
        chat_messages = self._chat_messages(messages, bindings)
        usage: dict[str, int] = {}
        with generation(
            "litellm.chat", model=self._model(), input=chat_messages
        ) as generation_span:
            output, status = await self._tool_loop(chat_messages, bindings, usage)
            generation_span.update(output=output, usage_details=_usage_details(usage))
        return {
            "agent_id": self.card.id,
            "output": output,
            "status": status,
            "usage": usage,
        }

    async def _tool_loop(
        self,
        chat_messages: list[ChatCompletionMessageParam],
        bindings: list[_ToolBinding],
        usage: dict[str, int],
    ) -> tuple[str, str]:
        schemas = self._tool_schemas(bindings)
        by_name = {binding.name: binding for binding in bindings}
        max_steps = max(1, self.card.execution.max_iterations)
        for _ in range(max_steps):
            response = await self._client.chat.completions.create(
                model=self._model(),
                messages=chat_messages,
                tools=schemas,
                tool_choice="auto",
                parallel_tool_calls=False,
            )
            _merge_usage(usage, response.usage)
            message = response.choices[0].message
            tool_calls = list(getattr(message, "tool_calls", None) or [])
            if not tool_calls:
                return message.content or "", "ok"
            # Some models (e.g. llama.cpp templates) reject multiple tool calls in a
            # single turn; keep only the first so history stays compatible.
            if len(tool_calls) > 1:
                emit_event(
                    "tool_calls_truncated",
                    agent_id=self.card.id,
                    requested=len(tool_calls),
                    executed=1,
                )
            tool_calls = tool_calls[:1]
            chat_messages.append(
                cast(ChatCompletionMessageParam, _assistant_tool_message(message, tool_calls))
            )
            for tool_call in tool_calls:
                chat_messages.append(
                    cast(
                        ChatCompletionMessageParam,
                        await self._execute_tool_call(tool_call, by_name),
                    )
                )
        # Budget exhausted: one final call without tools so the last tool result
        # still reaches the model.
        chat_messages.append(
            cast(
                ChatCompletionMessageParam,
                {
                    "role": "system",
                    "content": "Tool budget exhausted. Answer using the tool results above.",
                },
            )
        )
        response = await self._client.chat.completions.create(
            model=self._model(),
            messages=chat_messages,
        )
        _merge_usage(usage, response.usage)
        output = response.choices[0].message.content or "Reached the tool iteration limit."
        return output, "max_iterations"

    async def _execute_tool_call(
        self, tool_call: Any, by_name: dict[str, _ToolBinding]
    ) -> dict[str, Any]:
        name = tool_call.function.name
        call_id = getattr(tool_call, "id", None)
        binding = by_name.get(name)
        if binding is None:
            emit_event(
                "tool_execution_failed",
                agent_id=self.card.id,
                tool=name,
                reason="unknown_tool",
            )
            return _tool_message(call_id, f"Tool error: unknown tool {name!r}.")

        try:
            arguments = json.loads(tool_call.function.arguments or "{}")
            if not isinstance(arguments, dict):
                raise ValueError("arguments must be a JSON object")
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            emit_event(
                "tool_execution_failed",
                agent_id=self.card.id,
                server=binding.server.id,
                tool=binding.tool.name,
                reason="invalid_arguments",
                error=str(exc),
            )
            return _tool_message(call_id, f"Tool error: invalid arguments: {exc}")

        emit_event(
            "tool_execution_started",
            agent_id=self.card.id,
            server=binding.server.id,
            tool=binding.tool.name,
        )
        try:
            result = await call_tool(binding.server, binding.tool.name, arguments)
        except Exception as exc:  # noqa: BLE001 - return the error to the model
            emit_event(
                "tool_execution_failed",
                agent_id=self.card.id,
                server=binding.server.id,
                tool=binding.tool.name,
                error=str(exc),
            )
            return _tool_message(call_id, f"Tool error: {exc}")

        emit_event(
            "tool_execution_completed",
            agent_id=self.card.id,
            server=binding.server.id,
            tool=binding.tool.name,
            status="error" if result.is_error else "ok",
        )
        text = f"ERROR: {result.text}" if result.is_error else result.text
        return _tool_message(call_id, text)

    async def astream(self, messages: list[dict[str, Any]]):
        async for chunk in self.astream_chunks(messages):
            choices = chunk.get("choices") or []
            if choices and choices[0].get("delta", {}).get("content"):
                yield choices[0]["delta"]["content"]

    async def astream_chunks(self, messages: list[dict[str, Any]]):
        """Yield raw OpenAI chunks (SSE, D-14).

        The plain path forwards upstream chunks unchanged. The tool path streams
        the model's answer tokens as they arrive, buffering only the tool-call
        turns, then emits a stop frame and usage. Nothing is emitted before the
        first upstream call, so an early failure still yields a 502.
        """
        if not self._has_tools():
            async for chunk in self._astream_plain(messages):
                yield chunk
            return
        bindings = await self._catalog()
        if not bindings:
            async for chunk in self._astream_plain(messages):
                yield chunk
            return
        async for chunk in self._astream_with_tools(messages, bindings):
            yield chunk

    async def _astream_with_tools(
        self, messages: list[dict[str, Any]], bindings: list[_ToolBinding]
    ):
        chat_messages = self._chat_messages(messages, bindings)
        schemas = self._tool_schemas(bindings)
        by_name = {binding.name: binding for binding in bindings}
        usage: dict[str, int] = {}
        max_steps = max(1, self.card.execution.max_iterations)
        with generation(
            "litellm.chat", model=self._model(), input=chat_messages
        ) as generation_span:
            output_parts: list[str] = []
            for _ in range(max_steps):
                sink: dict[str, Any] = {}
                content_parts: list[str] = []
                async for content in self._astream_turn(
                    chat_messages, tools=schemas, sink=sink
                ):
                    content_parts.append(content)
                    output_parts.append(content)
                    yield _content_chunk(self.card, content)
                _merge_usage(usage, sink.get("usage"))
                tool_calls = sink.get("tool_calls") or []
                if not tool_calls:
                    generation_span.update(
                        output="".join(output_parts), usage_details=_usage_details(usage)
                    )
                    yield _stop_chunk(self.card)
                    if usage:
                        yield _usage_chunk(self.card, usage)
                    return
                if len(tool_calls) > 1:
                    emit_event(
                        "tool_calls_truncated",
                        agent_id=self.card.id,
                        requested=len(tool_calls),
                        executed=1,
                    )
                tool_calls = tool_calls[:1]
                chat_messages.append(
                    cast(
                        ChatCompletionMessageParam,
                        _assistant_tool_message(
                            SimpleNamespace(content="".join(content_parts) or None),
                            tool_calls,
                        ),
                    )
                )
                for tool_call in tool_calls:
                    chat_messages.append(
                        cast(
                            ChatCompletionMessageParam,
                            await self._execute_tool_call(tool_call, by_name),
                        )
                    )
            # Budget exhausted: stream one final answer without tools.
            chat_messages.append(
                cast(
                    ChatCompletionMessageParam,
                    {
                        "role": "system",
                        "content": "Tool budget exhausted. Answer using the tool results above.",
                    },
                )
            )
            sink = {}
            async for content in self._astream_turn(chat_messages, tools=None, sink=sink):
                output_parts.append(content)
                yield _content_chunk(self.card, content)
            _merge_usage(usage, sink.get("usage"))
            generation_span.update(
                output="".join(output_parts), usage_details=_usage_details(usage)
            )
            yield _stop_chunk(self.card)
            if usage:
                yield _usage_chunk(self.card, usage)

    async def _astream_turn(
        self,
        chat_messages: list[ChatCompletionMessageParam],
        *,
        tools: list[ChatCompletionFunctionToolParam] | None,
        sink: dict[str, Any],
    ):
        """Stream one completion, yielding content tokens and filling ``sink``.

        ``sink["tool_calls"]`` and ``sink["usage"]`` are populated from the
        streamed deltas so the caller can decide whether to run tools or finish.
        """
        kwargs: dict[str, Any] = {
            "model": self._model(),
            "messages": chat_messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools is not None:
            kwargs.update(tools=tools, tool_choice="auto", parallel_tool_calls=False)
        stream = cast(
            AsyncStream[ChatCompletionChunk],
            await self._client.chat.completions.create(**kwargs),
        )
        tool_call_deltas: dict[int, dict[str, Any]] = {}
        try:
            async for chunk in stream:
                data = chunk.model_dump()
                if data.get("usage"):
                    sink["usage"] = data["usage"]
                choices = data.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                for tool_delta in delta.get("tool_calls") or []:
                    _merge_tool_call_delta(tool_call_deltas, tool_delta)
                content = delta.get("content")
                if content:
                    yield content
        finally:
            sink["tool_calls"] = _tool_calls_from_deltas(tool_call_deltas)
            close = getattr(stream, "close", None) or getattr(stream, "aclose", None)
            if close is not None:
                await close()

    async def _astream_plain(self, messages: list[dict[str, Any]]):
        chat_messages = self._chat_messages(messages)
        parts: list[str] = []
        usage: dict[str, Any] | None = None
        with generation(
            "litellm.chat", model=self._model(), input=chat_messages
        ) as generation_span:
            stream = cast(
                AsyncStream[ChatCompletionChunk],
                await self._client.chat.completions.create(
                    model=self._model(),
                    messages=chat_messages,
                    stream=True,
                    stream_options={"include_usage": True},
                ),
            )
            try:
                async for chunk in stream:
                    data = chunk.model_dump()
                    choices = data.get("choices") or []
                    content = (choices[0].get("delta") or {}).get("content") if choices else None
                    if content:
                        parts.append(content)
                    if data.get("usage"):
                        usage = data["usage"]
                    yield data
            finally:
                # Tear down the upstream stream promptly on cancellation (timeout).
                close = getattr(stream, "close", None) or getattr(stream, "aclose", None)
                if close is not None:
                    await close()
            generation_span.update(
                output="".join(parts),
                usage_details=(
                    {
                        "input": usage.get("prompt_tokens", 0),
                        "output": usage.get("completion_tokens", 0),
                    }
                    if usage
                    else None
                ),
            )


def _merge_tool_call_delta(
    acc: dict[int, dict[str, Any]], delta: dict[str, Any]
) -> None:
    """Fold one streamed ``tool_calls`` delta into the per-index accumulator."""
    index = delta.get("index", 0)
    slot = acc.setdefault(
        index,
        {"id": None, "type": "function", "function": {"name": "", "arguments": ""}},
    )
    if delta.get("id"):
        slot["id"] = delta["id"]
    if delta.get("type"):
        slot["type"] = delta["type"]
    function = delta.get("function") or {}
    if function.get("name"):
        slot["function"]["name"] = function["name"]
    if function.get("arguments"):
        slot["function"]["arguments"] += function["arguments"]


def _tool_calls_from_deltas(acc: dict[int, dict[str, Any]]) -> list[Any]:
    return [
        SimpleNamespace(
            id=slot["id"],
            type=slot["type"],
            function=SimpleNamespace(
                name=slot["function"]["name"],
                arguments=slot["function"]["arguments"],
            ),
        )
        for _, slot in sorted(acc.items())
    ]


def _assistant_tool_message(message: Any, tool_calls: list[Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "role": "assistant",
        "tool_calls": [
            {
                "id": tool_call.id,
                "type": "function",
                "function": {
                    "name": tool_call.function.name,
                    "arguments": tool_call.function.arguments,
                },
            }
            for tool_call in tool_calls
        ],
    }
    if message.content:
        payload["content"] = message.content
    return payload


def _tool_message(call_id: str | None, content: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def _content_chunk(card: AgentCard, content: str) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-{card.id}",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": None}],
    }


def _stop_chunk(card: AgentCard) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-{card.id}",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }


def _usage_chunk(card: AgentCard, usage: dict[str, int]) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-{card.id}",
        "object": "chat.completion.chunk",
        "choices": [],
        "usage": usage,
    }
