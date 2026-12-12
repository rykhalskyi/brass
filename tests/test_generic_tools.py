from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.agents.generic import GenericAgent
from app.agents.registry import AgentCard, Execution
from app.agents.resolver import ResourceBundle
from app.registries.mcp_registry import McpServer
from app.services.mcp import McpError, McpTool, McpToolResult


def _server() -> McpServer:
    return McpServer(
        id="ragatool",
        name="Ragatool",
        transport="streamable-http",
        endpoint="http://ragatool/mcp",
    )


def _tool() -> McpTool:
    return McpTool(
        name="ping",
        description="Ping",
        input_schema={"type": "object", "properties": {}},
    )


def _tool_call(name: str = "ragatool__ping", arguments: str = "{}", call_id: str = "call-1"):
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def _response(content=None, tool_calls=None, usage=None):
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage)


class _Completions:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._responses.pop(0)


class _Client:
    def __init__(self, responses):
        self.chat = SimpleNamespace(completions=_Completions(responses))


def _agent(responses, max_iterations: int = 3) -> GenericAgent:
    card = AgentCard(
        id="general_assistant",
        name="General",
        execution=Execution(max_iterations=max_iterations),
    )
    bundle = ResourceBundle(
        agent_id=card.id,
        prompt="system",
        model="fake-model",
        mcp=[_server()],
    )
    return GenericAgent(card, _Client(responses), bundle)


@pytest.mark.asyncio
async def test_run_executes_tool_then_returns_final_answer():
    agent = _agent(
        [
            _response(
                tool_calls=[_tool_call()],
                usage={"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
            ),
            _response(
                content="The answer is 42.",
                usage={"prompt_tokens": 2, "completion_tokens": 4, "total_tokens": 6},
            ),
        ]
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("42")),
        ) as call,
    ):
        result = await agent.run([{"role": "user", "content": "ping"}])

    assert result["output"] == "The answer is 42."
    assert result["status"] == "ok"
    assert result["usage"]["prompt_tokens"] == 5
    call.assert_awaited_once_with(_server(), "ping", {})

    calls = agent._client.chat.completions.calls
    assert calls[0]["tools"][0]["function"]["name"] == "ragatool__ping"
    followup = calls[1]["messages"]
    assert followup[-2]["role"] == "assistant"
    assert followup[-2]["tool_calls"][0]["id"] == "call-1"
    assert followup[-1] == {"role": "tool", "tool_call_id": "call-1", "content": "42"}


@pytest.mark.asyncio
async def test_run_stops_at_iteration_limit():
    agent = _agent(
        [_response(tool_calls=[_tool_call(call_id=f"call-{i}")]) for i in range(3)],
        max_iterations=2,
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch("app.agents.generic.call_tool", AsyncMock(return_value=McpToolResult("42"))),
    ):
        result = await agent.run([{"role": "user", "content": "ping"}])

    assert result["status"] == "max_iterations"
    assert result["output"] == "Reached the tool iteration limit."


@pytest.mark.asyncio
async def test_tool_errors_are_returned_to_the_model():
    agent = _agent(
        [
            _response(tool_calls=[_tool_call()]),
            _response(content="Sorry, the tool failed."),
        ]
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(side_effect=McpError("boom")),
        ),
    ):
        result = await agent.run([{"role": "user", "content": "ping"}])

    assert result["output"] == "Sorry, the tool failed."
    tool_message = agent._client.chat.completions.calls[1]["messages"][-1]
    assert tool_message["role"] == "tool"
    assert "boom" in tool_message["content"]


@pytest.mark.asyncio
async def test_streaming_tool_loop_emits_final_content_and_usage():
    agent = _agent(
        [
            _response(tool_calls=[_tool_call()]),
            _response(
                content="Final answer",
                usage={"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
            ),
        ]
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch("app.agents.generic.call_tool", AsyncMock(return_value=McpToolResult("42"))),
    ):
        frames = [frame async for frame in agent.astream_chunks([])]

    assert frames[0]["choices"][0]["delta"]["content"] == "Final answer"
    assert frames[1]["choices"] == []
    assert frames[1]["usage"]["completion_tokens"] == 3


@pytest.mark.asyncio
async def test_discovery_failure_falls_back_to_plain_chat():
    agent = _agent([_response(content="plain answer")])

    with patch("app.agents.generic.list_tools_cached", AsyncMock(side_effect=McpError("down"))):
        result = await agent.run([{"role": "user", "content": "hi"}])

    assert result["output"] == "plain answer"
    assert agent._client.chat.completions.calls[0].get("tools") is None
