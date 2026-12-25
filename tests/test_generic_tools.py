import re
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock, patch

import pytest

from app.agents.generic import _MAX_SKILL_CHARS, GenericAgent, _expose_name
from app.agents.registry import AgentCard, Execution
from app.agents.resolver import ResourceBundle
from app.registries.mcp_registry import McpServer
from app.registries.skill_registry import Skill
from app.services.citations import MAX_CITATIONS, MAX_CITATIONS_PER_RESULT, Citation
from app.services.mcp import McpError, McpTool, McpToolResult
from app.services.tool_selection import ToolSelector


def _server() -> McpServer:
    return McpServer(
        id="ragatool",
        name="Ragatool",
        transport="streamable-http",
        endpoint="http://ragatool/mcp",
    )


def _tool(name: str = "ping") -> McpTool:
    return McpTool(
        name=name,
        description="Ping",
        input_schema={"type": "object", "properties": {}},
    )


def _tool_call(name: str = "ragatool__ping", arguments="{}", call_id: str = "call-1"):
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
        response = self._responses.pop(0)
        if kwargs.get("stream"):
            return _response_stream(response)
        return response


async def _response_stream(response):
    message = response.choices[0].message
    tool_calls = list(getattr(message, "tool_calls", None) or [])
    if tool_calls:
        deltas = [
            {
                "index": index,
                "id": tool_call.id,
                "type": tool_call.type,
                "function": {
                    "name": tool_call.function.name,
                    "arguments": tool_call.function.arguments,
                },
            }
            for index, tool_call in enumerate(tool_calls)
        ]
        chunk = {"choices": [{"index": 0, "delta": {"tool_calls": deltas}}]}
        yield SimpleNamespace(model_dump=lambda chunk=chunk: chunk)
    elif message.content is not None:
        for char in message.content:
            chunk = {"choices": [{"index": 0, "delta": {"content": char}}]}
            yield SimpleNamespace(model_dump=lambda chunk=chunk: chunk)
    if response.usage:
        usage_chunk = {"choices": [], "usage": response.usage}
        yield SimpleNamespace(model_dump=lambda chunk=usage_chunk: chunk)


class _Client:
    def __init__(self, responses):
        self.chat = SimpleNamespace(completions=_Completions(responses))


def _skill(body: str = "Run kubectl describe pod.") -> Skill:
    return Skill(
        id="k8s-triage",
        name="Kubernetes Triage",
        description="Diagnose pods.",
        file="skills/k8s-triage.md",
        body=body,
    )


def _agent(
    responses,
    max_iterations: int = 3,
    *,
    mcp: list[McpServer] | None = None,
    skills: list[Skill] | None = None,
    citations: Literal["inline", "footer", "off"] = "inline",
    tool_protocol: Literal["native", "text_json"] = "native",
    resources: dict | None = None,
    tool_selection: dict | None = None,
    tool_selector: ToolSelector | None = None,
    stop_on_duplicate_tool_call: bool = False,
) -> GenericAgent:
    card = AgentCard(
        id="general_assistant",
        name="General",
        resources=resources or {},
        execution=Execution(
            max_iterations=max_iterations,
            citations=citations,
            tool_protocol=tool_protocol,
            stop_on_duplicate_tool_call=stop_on_duplicate_tool_call,
            tool_selection=tool_selection or {},
        ),
    )
    bundle = ResourceBundle(
        agent_id=card.id,
        prompt="system",
        model="fake-model",
        mcp=[_server()] if mcp is None else mcp,
        skills=skills or [],
    )
    return GenericAgent(card, _Client(responses), bundle, tool_selector=tool_selector)


def test_expose_name_sanitizes_and_caps():
    used: set[str] = set()
    name = _expose_name("srv", "a.b/c " + "x" * 80, used)

    assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
    assert used == {name}


@pytest.mark.asyncio
async def test_agent_tool_allowlist_filters_mcp_and_skill_tools():
    agent = _agent(
        [_response(content="done")],
        mcp=[_server()],
        skills=[_skill()],
        resources={"tools": ["ragatool:ping", "brass:load_skill"]},
    )
    with patch(
        "app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])
    ):
        await agent.run([{"role": "user", "content": "ping"}])

    first_call = agent._client.chat.completions.calls[0]
    names = [tool["function"]["name"] for tool in first_call["tools"]]
    assert names == ["brass__load_skill", "ragatool__ping"]
    system_prompt = first_call["messages"][0]["content"]
    assert "brass__load_skill" in system_prompt
    assert "ragatool__ping" in system_prompt


@pytest.mark.asyncio
async def test_agent_tool_allowlist_hides_skill_catalog_when_load_skill_excluded():
    agent = _agent(
        [_response(content="done")],
        mcp=[_server()],
        skills=[_skill()],
        resources={"tools": ["ragatool:ping"]},
    )
    with patch(
        "app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])
    ):
        await agent.run([{"role": "user", "content": "ping"}])

    first_call = agent._client.chat.completions.calls[0]
    names = [tool["function"]["name"] for tool in first_call["tools"]]
    assert names == ["ragatool__ping"]
    system_prompt = first_call["messages"][0]["content"]
    assert "## Skills" not in system_prompt
    assert "brass__load_skill" not in system_prompt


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
    system_prompt = calls[0]["messages"][0]["content"]
    assert "## Tools" in system_prompt
    assert "ragatool__ping" in system_prompt
    followup = calls[1]["messages"]
    assert followup[-2]["role"] == "assistant"
    assert followup[-2]["tool_calls"][0]["id"] == "call-1"
    assert followup[-1] == {"role": "tool", "tool_call_id": "call-1", "content": "42"}


@pytest.mark.asyncio
async def test_parallel_tool_calls_are_serialized_to_one():
    agent = _agent(
        [
            _response(
                tool_calls=[
                    _tool_call(call_id="call-1"),
                    _tool_call(call_id="call-2"),
                ]
            ),
            _response(content="done"),
        ]
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch("app.agents.generic.call_tool", AsyncMock(return_value=McpToolResult("42"))) as call,
    ):
        await agent.run([{"role": "user", "content": "ping"}])

    assert call.await_count == 1
    first_call = agent._client.chat.completions.calls[0]
    assert first_call["parallel_tool_calls"] is False
    followup = agent._client.chat.completions.calls[1]["messages"]
    assistant = next(message for message in followup if message["role"] == "assistant")
    assert [tool_call["id"] for tool_call in assistant["tool_calls"]] == ["call-1"]
    tool_messages = [message for message in followup if message["role"] == "tool"]
    assert [message["tool_call_id"] for message in tool_messages] == ["call-1"]


@pytest.mark.asyncio
async def test_run_stops_at_iteration_limit_with_final_synthesis():
    agent = _agent(
        [
            _response(tool_calls=[_tool_call(call_id="call-1")]),
            _response(tool_calls=[_tool_call(call_id="call-2")]),
            _response(content="Synthesized from the last result."),
        ],
        max_iterations=2,
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch("app.agents.generic.call_tool", AsyncMock(return_value=McpToolResult("42"))),
    ):
        result = await agent.run([{"role": "user", "content": "ping"}])

    assert result["status"] == "max_iterations"
    assert result["output"] == "Synthesized from the last result."
    final_call = agent._client.chat.completions.calls[-1]
    assert final_call.get("tools") is None
    assert final_call["messages"][-1]["role"] == "system"
    assert any(message.get("content") == "42" for message in final_call["messages"])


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
async def test_tool_is_error_result_is_marked():
    agent = _agent(
        [
            _response(tool_calls=[_tool_call()]),
            _response(content="ok"),
        ]
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("bad input", is_error=True)),
        ),
    ):
        await agent.run([{"role": "user", "content": "ping"}])

    tool_message = agent._client.chat.completions.calls[1]["messages"][-1]
    assert tool_message["content"] == "ERROR: bad input"


@pytest.mark.asyncio
async def test_unknown_tool_is_reported_to_the_model():
    agent = _agent(
        [
            _response(tool_calls=[_tool_call(name="ragatool__nope")]),
            _response(content="ok"),
        ]
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch("app.agents.generic.call_tool", AsyncMock()) as call,
    ):
        await agent.run([{"role": "user", "content": "ping"}])

    call.assert_not_awaited()
    tool_message = agent._client.chat.completions.calls[1]["messages"][-1]
    assert "unknown tool" in tool_message["content"]


@pytest.mark.asyncio
async def test_dict_arguments_are_reported_as_invalid():
    agent = _agent(
        [
            _response(tool_calls=[_tool_call(arguments={"namespace": "default"})]),
            _response(content="ok"),
        ]
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch("app.agents.generic.call_tool", AsyncMock()) as call,
    ):
        await agent.run([{"role": "user", "content": "ping"}])

    call.assert_not_awaited()
    tool_message = agent._client.chat.completions.calls[1]["messages"][-1]
    assert "invalid arguments" in tool_message["content"]


@pytest.mark.asyncio
async def test_streaming_tool_loop_streams_content_then_stop_and_usage():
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
        patch("app.agents.generic.call_tool", AsyncMock(return_value=McpToolResult("42"))) as call,
    ):
        frames = [frame async for frame in agent.astream_chunks([])]

    content_frames = [
        frame
        for frame in frames
        if frame["choices"] and frame["choices"][0]["delta"].get("content")
    ]
    assert "".join(frame["choices"][0]["delta"]["content"] for frame in content_frames) == (
        "Final answer"
    )
    # Content arrives token by token, not as one buffered frame.
    assert len(content_frames) == len("Final answer")
    assert frames[-2]["choices"][0]["finish_reason"] == "stop"
    assert frames[-1]["choices"] == []
    assert frames[-1]["usage"]["completion_tokens"] == 3
    call.assert_awaited_once_with(_server(), "ping", {})


@pytest.mark.asyncio
async def test_streaming_truncates_parallel_tool_calls():
    agent = _agent(
        [
            _response(
                tool_calls=[
                    _tool_call(call_id="call-1"),
                    _tool_call(call_id="call-2"),
                ]
            ),
            _response(content="done"),
        ]
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch("app.agents.generic.call_tool", AsyncMock(return_value=McpToolResult("42"))) as call,
    ):
        [frame async for frame in agent.astream_chunks([])]

    assert call.await_count == 1
    assert agent._client.chat.completions.calls[0]["parallel_tool_calls"] is False
    followup = agent._client.chat.completions.calls[1]["messages"]
    assistant = next(message for message in followup if message["role"] == "assistant")
    assert [tool_call["id"] for tool_call in assistant["tool_calls"]] == ["call-1"]


@pytest.mark.asyncio
async def test_discovery_failure_falls_back_to_plain_chat():
    agent = _agent([_response(content="plain answer")])

    with patch("app.agents.generic.list_tools_cached", AsyncMock(side_effect=McpError("down"))):
        result = await agent.run([{"role": "user", "content": "hi"}])

    assert result["output"] == "plain answer"
    assert agent._client.chat.completions.calls[0].get("tools") is None


@pytest.mark.asyncio
async def test_load_skill_returns_body_to_model():
    agent = _agent(
        [
            _response(
                tool_calls=[
                    _tool_call(name="brass__load_skill", arguments='{"id": "k8s-triage"}')
                ]
            ),
            _response(content="Pod is OOMKilled."),
        ],
        mcp=[],
        skills=[_skill()],
    )

    result = await agent.run([{"role": "user", "content": "pod crashes"}])

    assert result["output"] == "Pod is OOMKilled."
    assert result["status"] == "ok"
    calls = agent._client.chat.completions.calls
    tools = calls[0]["tools"]
    assert [tool["function"]["name"] for tool in tools] == ["brass__load_skill"]
    assert tools[0]["function"]["parameters"]["properties"]["id"]["enum"] == ["k8s-triage"]
    system = calls[0]["messages"][0]["content"]
    assert "## Skills" in system
    assert "Run kubectl describe pod." not in system
    tool_message = calls[1]["messages"][-1]
    assert tool_message["role"] == "tool"
    assert "Run kubectl describe pod." in tool_message["content"]


@pytest.mark.asyncio
async def test_load_skill_unknown_id_returns_error():
    agent = _agent(
        [
            _response(
                tool_calls=[_tool_call(name="brass__load_skill", arguments='{"id": "nope"}')]
            ),
            _response(content="done"),
        ],
        mcp=[],
        skills=[_skill()],
    )

    await agent.run([{"role": "user", "content": "hi"}])

    tool_message = agent._client.chat.completions.calls[1]["messages"][-1]
    assert tool_message["content"].startswith("ERROR:")
    assert "Unknown skill" in tool_message["content"]


@pytest.mark.asyncio
async def test_load_skill_twice_marks_already_loaded():
    agent = _agent(
        [
            _response(
                tool_calls=[
                    _tool_call(
                        name="brass__load_skill",
                        arguments='{"id": "k8s-triage"}',
                        call_id="call-1",
                    )
                ]
            ),
            _response(
                tool_calls=[
                    _tool_call(
                        name="brass__load_skill",
                        arguments='{"id": "k8s-triage"}',
                        call_id="call-2",
                    )
                ]
            ),
            _response(content="done"),
        ],
        max_iterations=5,
        mcp=[],
        skills=[_skill(body="UNIQUE_BODY")],
    )

    await agent.run([{"role": "user", "content": "hi"}])

    third_call = agent._client.chat.completions.calls[2]["messages"]
    joined = " ".join(str(message.get("content", "")) for message in third_call)
    assert joined.count("UNIQUE_BODY") == 1
    assert "already loaded" in third_call[-1]["content"]


@pytest.mark.asyncio
async def test_skill_tool_coexists_with_mcp():
    agent = _agent([_response(content="ok")], skills=[_skill()])

    with patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])):
        await agent.run([{"role": "user", "content": "hi"}])

    first_call = agent._client.chat.completions.calls[0]
    names = [tool["function"]["name"] for tool in first_call["tools"]]
    assert names == ["brass__load_skill", "ragatool__ping"]
    system = first_call["messages"][0]["content"]
    assert "## Skills" in system
    available = system.split("Available tools (callable now):", 1)[1].splitlines()[0]
    assert "brass__load_skill" not in available
    assert "ragatool__ping" in available


@pytest.mark.asyncio
async def test_skill_body_is_capped():
    agent = _agent(
        [
            _response(
                tool_calls=[
                    _tool_call(name="brass__load_skill", arguments='{"id": "k8s-triage"}')
                ]
            ),
            _response(content="done"),
        ],
        mcp=[],
        skills=[_skill(body="x" * (_MAX_SKILL_CHARS + 50))],
    )

    await agent.run([{"role": "user", "content": "hi"}])

    tool_message = agent._client.chat.completions.calls[1]["messages"][-1]
    assert "[truncated" in tool_message["content"]
    assert len(tool_message["content"]) < _MAX_SKILL_CHARS + 200


@pytest.mark.asyncio
async def test_streaming_load_skill_returns_body_to_model():
    agent = _agent(
        [
            _response(
                tool_calls=[
                    _tool_call(name="brass__load_skill", arguments='{"id": "k8s-triage"}')
                ]
            ),
            _response(content="answer"),
        ],
        mcp=[],
        skills=[_skill()],
    )

    frames = [frame async for frame in agent.astream_chunks([])]

    content = "".join(
        frame["choices"][0]["delta"].get("content", "")
        for frame in frames
        if frame["choices"]
    )
    assert content == "answer"
    tool_message = agent._client.chat.completions.calls[1]["messages"][-1]
    assert "Run kubectl describe pod." in tool_message["content"]


def _citation(
    document_id: str = "runbook.md_1_3",
    *,
    server: str = "ragatool",
    tool: str = "query_collection",
    title: str = "runbook.md",
) -> Citation:
    return Citation(
        server=server,
        tool=tool,
        document_id=document_id,
        title=title,
        source=title,
        metadata={"chunk": 3},
    )


@pytest.mark.asyncio
async def test_tool_sources_reach_model_and_result():
    agent = _agent(
        [
            _response(tool_calls=[_tool_call(name="ragatool__ping")]),
            _response(content="Use the runbook."),
        ]
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("chunk body", citations=[_citation()])),
        ),
    ):
        result = await agent.run([{"role": "user", "content": "pod crash"}])

    tool_message = agent._client.chat.completions.calls[1]["messages"][-1]
    assert tool_message["role"] == "tool"
    assert tool_message["content"].startswith(
        "[Sources]\n[S1] runbook.md (chunk: 3)\n\nchunk body"
    )
    system = agent._client.chat.completions.calls[0]["messages"][0]["content"]
    assert "cite the matching id inline like [S1]" in system
    assert result["citations"][0]["id"] == "S1"
    assert result["citations"][0]["document_id"] == "runbook.md_1_3"
    assert result["citations"][0]["metadata"] == {"chunk": 3}
    assert result["output"].startswith("Use the runbook.")
    assert "Sources:\n- [S1] runbook.md (chunk: 3)" in result["output"]


@pytest.mark.asyncio
async def test_citations_are_deduped_and_numbered_across_calls():
    agent = _agent(
        [
            _response(tool_calls=[_tool_call(call_id="call-1")]),
            _response(tool_calls=[_tool_call(call_id="call-2")]),
            _response(content="Answer."),
        ],
        max_iterations=4,
    )
    first = McpToolResult("first", citations=[_citation()])
    second = McpToolResult(
        "second",
        citations=[
            _citation(),
            _citation(
                "arch.md_2_0",
                server="pullini",
                tool="get_artifact",
                title="Architecture",
            ),
        ],
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch("app.agents.generic.call_tool", AsyncMock(side_effect=[first, second])),
    ):
        result = await agent.run([{"role": "user", "content": "q"}])

    assert [citation["id"] for citation in result["citations"]] == ["S1", "S2"]
    assert [citation["server"] for citation in result["citations"]] == ["ragatool", "pullini"]
    third_call_tools = [
        message["content"]
        for message in agent._client.chat.completions.calls[2]["messages"]
        if message["role"] == "tool"
    ]
    assert "[S1]" in third_call_tools[1]
    assert "[S2]" in third_call_tools[1]


@pytest.mark.asyncio
async def test_streaming_tool_sources_footer_and_citations():
    agent = _agent(
        [
            _response(tool_calls=[_tool_call(name="ragatool__ping")]),
            _response(
                content="Final answer",
                usage={"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
            ),
        ]
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("chunk body", citations=[_citation()])),
        ),
    ):
        frames = [frame async for frame in agent.astream_chunks([])]

    assert agent.citations[0]["document_id"] == "runbook.md_1_3"
    content = "".join(
        frame["choices"][0]["delta"].get("content", "")
        for frame in frames
        if frame["choices"]
    )
    assert content.startswith("Final answer\n\nSources:")
    assert "- [S1] runbook.md (chunk: 3)" in content
    assert frames[-2]["choices"][0]["finish_reason"] == "stop"
    assert frames[-1]["choices"] == []
    assert "chunk body" in agent._client.chat.completions.calls[1]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_citation_caps_keep_tool_blocks_and_footer_bounded():
    many = [
        Citation(
            server="ragatool",
            tool="query_collection",
            document_id=f"doc-{i}",
            title=f"doc-{i}.md",
            source=f"doc-{i}.md",
        )
        for i in range(50)
    ]
    agent = _agent(
        [
            _response(tool_calls=[_tool_call(call_id="call-1")]),
            _response(tool_calls=[_tool_call(call_id="call-2")]),
            _response(content="Answer."),
        ],
        max_iterations=4,
    )
    first = McpToolResult("first", citations=many[:10])
    second = McpToolResult(
        "second",
        citations=[
            Citation(
                server="ragatool",
                tool="query_collection",
                document_id=f"extra-{i}",
                title=f"extra-{i}.md",
            )
            for i in range(10)
        ],
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch("app.agents.generic.call_tool", AsyncMock(side_effect=[first, second])),
    ):
        result = await agent.run([{"role": "user", "content": "q"}])

    assert len(result["citations"]) == MAX_CITATIONS
    final_messages = agent._client.chat.completions.calls[2]["messages"]
    tool_messages = [message["content"] for message in final_messages if message["role"] == "tool"]
    first_source_lines = [
        line
        for line in tool_messages[0].splitlines()
        if line.startswith("[S") and not line.startswith("[Sources]")
    ]
    second_source_lines = [
        line
        for line in tool_messages[1].splitlines()
        if line.startswith("[S") and not line.startswith("[Sources]")
    ]
    assert len(first_source_lines) == MAX_CITATIONS_PER_RESULT
    assert len(second_source_lines) == MAX_CITATIONS - MAX_CITATIONS_PER_RESULT
    footer_lines = [
        line for line in result["output"].splitlines() if line.startswith("- [S")
    ]
    assert len(footer_lines) == MAX_CITATIONS
    assert len(result["output"]) < 2_000


@pytest.mark.asyncio
async def test_footer_citations_mode_skips_tool_sources_block_but_keeps_footer():
    agent = _agent(
        [
            _response(tool_calls=[_tool_call(name="ragatool__ping")]),
            _response(content="Use the runbook."),
        ],
        citations="footer",
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("chunk body", citations=[_citation()])),
        ),
    ):
        result = await agent.run([{"role": "user", "content": "pod crash"}])

    tool_message = agent._client.chat.completions.calls[1]["messages"][-1]
    assert tool_message["content"] == "chunk body"
    system = agent._client.chat.completions.calls[0]["messages"][0]["content"]
    assert "cite the matching id inline like [S1]" not in system
    assert result["citations"][0]["id"] == "S1"
    assert result["output"].startswith("Use the runbook.")
    assert "Sources:\n- [S1] runbook.md (chunk: 3)" in result["output"]


@pytest.mark.asyncio
async def test_citations_off_omits_sources_from_context_and_output():
    agent = _agent(
        [
            _response(tool_calls=[_tool_call(name="ragatool__ping")]),
            _response(content="Use the runbook."),
        ],
        citations="off",
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("chunk body", citations=[_citation()])),
        ),
    ):
        result = await agent.run([{"role": "user", "content": "pod crash"}])

    tool_message = agent._client.chat.completions.calls[1]["messages"][-1]
    assert tool_message["content"] == "chunk body"
    system = agent._client.chat.completions.calls[0]["messages"][0]["content"]
    assert "cite the matching id inline like [S1]" not in system
    assert result["output"] == "Use the runbook."
    assert "Sources:" not in result["output"]
    assert result["citations"][0]["id"] == "S1"


@pytest.mark.asyncio
async def test_citations_off_turns_on_when_user_asks():
    agent = _agent(
        [
            _response(tool_calls=[_tool_call(name="ragatool__ping")]),
            _response(content="Use the runbook [S1]."),
        ],
        citations="off",
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("chunk body", citations=[_citation()])),
        ),
    ):
        result = await agent.run(
            [{"role": "user", "content": "pod crash - include sources please"}]
        )

    tool_message = agent._client.chat.completions.calls[1]["messages"][-1]
    assert tool_message["content"].startswith("[Sources]\n[S1]")
    system = agent._client.chat.completions.calls[0]["messages"][0]["content"]
    assert "cite the matching id inline like [S1]" in system
    assert "Sources:\n- [S1] runbook.md (chunk: 3)" in result["output"]


@pytest.mark.asyncio
async def test_citations_off_streaming_omits_footer():
    agent = _agent(
        [
            _response(tool_calls=[_tool_call(name="ragatool__ping")]),
            _response(content="Final answer"),
        ],
        citations="off",
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("chunk body", citations=[_citation()])),
        ),
    ):
        frames = [frame async for frame in agent.astream_chunks([])]

    content = "".join(
        frame["choices"][0]["delta"].get("content", "")
        for frame in frames
        if frame["choices"]
    )
    assert content == "Final answer"
    assert "Sources:" not in content


@pytest.mark.asyncio
async def test_streaming_empty_answer_has_no_leading_blank_footer_lines():
    agent = _agent(
        [
            _response(tool_calls=[_tool_call(name="ragatool__ping")]),
            _response(content=""),
        ]
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("chunk body", citations=[_citation()])),
        ),
    ):
        frames = [frame async for frame in agent.astream_chunks([])]

    content = "".join(
        frame["choices"][0]["delta"].get("content", "")
        for frame in frames
        if frame["choices"]
    )
    assert content.startswith("Sources:\n- [S1]")
    assert not content.startswith("\n")


@pytest.mark.asyncio
async def test_text_json_protocol_parses_fenced_tool_call_without_tools_param():
    agent = _agent(
        [
            _response(
                content='```json\n{"name": "ragatool__ping", "arguments": {}}\n```'
            ),
            _response(content="The answer is 42."),
        ],
        tool_protocol="text_json",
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
    call.assert_awaited_once_with(_server(), "ping", {})

    calls = agent._client.chat.completions.calls
    assert "tools" not in calls[0]
    system_prompt = calls[0]["messages"][0]["content"]
    assert "<tool_call>" in system_prompt
    assert "ragatool__ping" in system_prompt
    followup = calls[1]["messages"]
    assert followup[-2]["role"] == "assistant"
    assert "ragatool__ping" in followup[-2]["content"]
    assert followup[-1]["role"] == "user"
    assert followup[-1]["content"].startswith("Tool result for ragatool__ping:\n42")


@pytest.mark.asyncio
async def test_text_json_protocol_accepts_tagged_tool_call():
    agent = _agent(
        [
            _response(
                content=(
                    '<tool_call>{"name": "ragatool__ping", "arguments": {}}</tool_call>'
                )
            ),
            _response(content="done"),
        ],
        tool_protocol="text_json",
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("ok")),
        ) as call,
    ):
        result = await agent.run([{"role": "user", "content": "ping"}])

    assert result["output"] == "done"
    call.assert_awaited_once()


@pytest.mark.asyncio
async def test_text_json_streaming_buffers_tool_call_and_streams_final_answer():
    agent = _agent(
        [
            _response(content='{"name": "ragatool__ping", "arguments": {}}'),
            _response(content="Final answer"),
        ],
        tool_protocol="text_json",
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("42")),
        ) as call,
    ):
        frames = [frame async for frame in agent.astream_chunks([])]

    content = "".join(
        frame["choices"][0]["delta"].get("content", "")
        for frame in frames
        if frame["choices"]
    )
    assert content == "Final answer"
    call.assert_awaited_once()
    assert "tools" not in agent._client.chat.completions.calls[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        '<tool_call>{"name": "ragatool__ping", "arguments": {</tool_call>',
        '<tool_call>{"arguments": {}}</tool_call>',
        '<tool_call>{"name": "ragatool__ping", "arguments": [1, 2]}</tool_call>',
    ],
)
async def test_text_json_malformed_tool_call_returns_tool_error_and_continues(content):
    agent = _agent(
        [_response(content=content), _response(content="Recovered answer.")],
        tool_protocol="text_json",
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch("app.agents.generic.call_tool", AsyncMock()) as call,
    ):
        result = await agent.run([{"role": "user", "content": "ping"}])

    assert result["output"] == "Recovered answer."
    call.assert_not_awaited()
    followup = agent._client.chat.completions.calls[1]["messages"]
    assert "Tool error: invalid tool call:" in followup[-1]["content"]


@pytest.mark.asyncio
async def test_text_json_unknown_tool_returns_tool_error_and_continues():
    agent = _agent(
        [
            _response(
                content=(
                    '<tool_call>{"name": "ragatool__nope", "arguments": {}}</tool_call>'
                )
            ),
            _response(content="Recovered answer."),
        ],
        tool_protocol="text_json",
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch("app.agents.generic.call_tool", AsyncMock()) as call,
    ):
        result = await agent.run([{"role": "user", "content": "ping"}])

    assert result["output"] == "Recovered answer."
    call.assert_not_awaited()
    followup = agent._client.chat.completions.calls[1]["messages"]
    assert "unknown tool 'ragatool__nope'" in followup[-1]["content"]


@pytest.mark.asyncio
async def test_text_json_injects_skill_tool_schema_without_mcp_servers():
    agent = _agent(
        [_response(content="ok")],
        mcp=[],
        skills=[_skill()],
        tool_protocol="text_json",
    )

    result = await agent.run([{"role": "user", "content": "hi"}])

    assert result["output"] == "ok"
    system = agent._client.chat.completions.calls[0]["messages"][0]["content"]
    assert "<tool_call>" in system
    assert "brass__load_skill" in system
    assert '"enum": ["k8s-triage"]' in system


@pytest.mark.asyncio
async def test_agent_passes_max_output_tokens_as_max_tokens():
    card = AgentCard(
        id="general_assistant",
        name="General",
        model={"name": "fake-model", "max_output_tokens": 123},
    )
    bundle = ResourceBundle(
        agent_id=card.id,
        prompt="system",
        model="fake-model",
        mcp=[_server()],
    )
    agent = GenericAgent(card, _Client([_response(content="ok")]), bundle)

    with patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])):
        await agent.run([{"role": "user", "content": "ping"}])

    assert agent._client.chat.completions.calls[0]["max_tokens"] == 123


@pytest.mark.asyncio
async def test_text_json_protocol_accepts_literal_newlines_in_arguments():
    agent = _agent(
        [
            _response(
                content=(
                    '<tool_call>{"name": "ragatool__ping", '
                    '"arguments": {"x": "line1\nline2"}}</tool_call>'
                )
            ),
            _response(content="done"),
        ],
        tool_protocol="text_json",
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("ok")),
        ) as call,
    ):
        result = await agent.run([{"role": "user", "content": "ping"}])

    assert result["output"] == "done"
    call.assert_awaited_once_with(_server(), "ping", {"x": "line1\nline2"})


@pytest.mark.asyncio
async def test_context_compaction_preserves_task_and_elides_old_text_tool_result():
    card = AgentCard(
        id="local",
        name="Local",
        model={"name": "small", "context_tokens": 600, "max_output_tokens": 100},
    )
    bundle = ResourceBundle(agent_id="local", prompt="system", model="small")
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace()))
    agent = GenericAgent(card, client, bundle)
    original = "ORIGINAL TASK " * 20
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": original},
        {"role": "assistant", "content": '<tool_call>{"name":"sandbox__read_file"}</tool_call>'},
        {"role": "user", "content": "Tool result for sandbox__read_file:\n" + "A" * 3000},
        {"role": "user", "content": "Tool result for sandbox__read_file:\nLATEST"},
    ]
    fitted = agent._fit_context(messages)
    assert fitted[1]["content"] == original
    assert "elided" in fitted[3]["content"]
    assert fitted[-1]["content"].endswith("LATEST")


@pytest.mark.asyncio
async def test_text_json_protocol_accepts_trailing_data_after_tool_call():
    agent = _agent(
        [
            _response(
                content=(
                    '{"name": "ragatool__ping", "arguments": {}}\n'
                    "</tool_call>"
                )
            ),
            _response(content="done"),
        ],
        tool_protocol="text_json",
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("ok")),
        ) as call,
    ):
        result = await agent.run([{"role": "user", "content": "ping"}])

    assert result["output"] == "done"
    call.assert_awaited_once_with(_server(), "ping", {})


class _KeywordEmbeddings:
    """Deterministic 3-d embeddings: artifact/wiki/ping axes."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.document_calls = 0

    @staticmethod
    def _vec(text: str) -> list[float]:
        lowered = text.lower()
        if "artifact" in lowered:
            return [1.0, 0.0, 0.0]
        if "wiki" in lowered:
            return [0.0, 1.0, 0.0]
        return [0.0, 0.0, 1.0]

    async def embed_documents(self, texts):
        if self.fail:
            raise RuntimeError("embedding down")
        self.document_calls += 1
        return [self._vec(text) for text in texts]

    async def embed_query(self, text):
        if self.fail:
            raise RuntimeError("embedding down")
        return self._vec(text)


def _named_tool(name: str, description: str) -> McpTool:
    return McpTool(
        name=name,
        description=description,
        input_schema={"type": "object", "properties": {}},
    )


def _selection_tools() -> list[McpTool]:
    return [
        _named_tool("ping", "Ping a service"),
        _named_tool("save_artifact", "Save an artifact to Pullini"),
        _named_tool("get_wiki_page", "Read a wiki page"),
    ]


@pytest.mark.asyncio
async def test_duplicate_tool_call_is_skipped_and_final_answer_streamed():
    agent = _agent(
        [
            _response(tool_calls=[_tool_call(name="ragatool__ping", call_id="call-1")]),
            _response(tool_calls=[_tool_call(name="ragatool__ping", call_id="call-2")]),
            _response(content="Pong result."),
        ],
        tool_selection={"mode": "off"},
        stop_on_duplicate_tool_call=True,
    )
    with (
        patch(
            "app.agents.generic.list_tools_cached",
            AsyncMock(return_value=_selection_tools()),
        ),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("pong")),
        ) as call,
    ):
        frames = [
            frame
            async for frame in agent.astream_chunks(
                [{"role": "user", "content": "ping"}]
            )
        ]

    text = "".join(
        frame["choices"][0]["delta"]["content"]
        for frame in frames
        if frame["choices"] and frame["choices"][0]["delta"].get("content")
    )
    assert text == "Pong result."
    assert call.await_count == 1
    calls = agent._client.chat.completions.calls
    assert "tools" in calls[0]
    assert "tools" in calls[1]
    assert "tools" not in calls[2]


@pytest.mark.asyncio
async def test_dynamic_tool_selection_sends_only_selected_schemas():
    embeddings = _KeywordEmbeddings()
    agent = _agent(
        [_response(content="done")],
        tool_selection={"mode": "hybrid", "top_k": 1},
        tool_selector=ToolSelector(embeddings),
    )
    with patch(
        "app.agents.generic.list_tools_cached",
        AsyncMock(return_value=_selection_tools()),
    ):
        await agent.run([{"role": "user", "content": "save an artifact"}])

    first = agent._client.chat.completions.calls[0]
    names = [tool["function"]["name"] for tool in first["tools"]]
    assert names == ["ragatool__save_artifact"]
    system = first["messages"][0]["content"]
    assert "Available tools (callable now): ragatool__save_artifact" in system
    assert "## MCP tool catalog" in system
    assert "ragatool__ping" in system
    assert "ragatool__get_wiki_page" in system
    assert embeddings.document_calls <= 1


@pytest.mark.asyncio
async def test_search_meta_tool_activates_tools_for_next_turn():
    embeddings = _KeywordEmbeddings()
    agent = _agent(
        [
            _response(
                tool_calls=[
                    _tool_call(
                        name="brass__search_tools",
                        arguments='{"query": "artifact"}',
                    )
                ]
            ),
            _response(
                tool_calls=[
                    _tool_call(name="ragatool__save_artifact", call_id="call-2")
                ]
            ),
            _response(content="Saved."),
        ],
        tool_selection={
            "mode": "hybrid",
            "top_k": 1,
            "meta_tool": True,
            "meta_tool_k": 1,
        },
        tool_selector=ToolSelector(embeddings),
    )
    with (
        patch(
            "app.agents.generic.list_tools_cached",
            AsyncMock(return_value=_selection_tools()),
        ),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("saved")),
        ) as call,
    ):
        result = await agent.run([{"role": "user", "content": "ping"}])

    assert result["output"] == "Saved."
    calls = agent._client.chat.completions.calls
    first_names = [tool["function"]["name"] for tool in calls[0]["tools"]]
    assert set(first_names) == {"ragatool__ping", "brass__search_tools"}
    assert "ragatool__save_artifact" not in first_names

    second_names = [tool["function"]["name"] for tool in calls[1]["tools"]]
    assert "ragatool__save_artifact" in second_names
    assert "ragatool__get_wiki_page" not in second_names
    assert "ragatool__save_artifact" in calls[1]["messages"][0]["content"]

    tool_contents = [
        message.get("content")
        for message in calls[1]["messages"]
        if message.get("role") == "tool"
    ]
    assert any(
        isinstance(content, str) and "ragatool__save_artifact" in content
        for content in tool_contents
    )
    call.assert_awaited_once_with(_server(), "save_artifact", {})


@pytest.mark.asyncio
async def test_lexical_selection_list_request_uses_plain_path_with_catalog():
    agent = _agent(
        [_response(content="ragatool__ping, ragatool__save_artifact")],
        tool_selection={"mode": "lexical", "top_k": 3, "min_similarity": 0.25},
        tool_selector=ToolSelector(None),
    )
    with patch(
        "app.agents.generic.list_tools_cached",
        AsyncMock(return_value=_selection_tools()),
    ):
        result = await agent.run(
            [
                {
                    "role": "user",
                    "content": (
                        "tell me what mcp tools do you have. "
                        "just give me a list. don't call tools"
                    ),
                }
            ]
        )

    assert result["output"] == "ragatool__ping, ragatool__save_artifact"
    call = agent._client.chat.completions.calls[0]
    assert "tools" not in call
    system = call["messages"][0]["content"]
    assert "## MCP tool catalog" in system
    assert "ragatool__ping" in system
    assert "ragatool__save_artifact" in system
    assert "ragatool__get_wiki_page" in system
    assert "## Tools" not in system


@pytest.mark.asyncio
async def test_dynamic_tool_selection_uses_lexical_when_embeddings_fail(caplog):
    agent = _agent(
        [_response(content="done")],
        tool_selection={"mode": "hybrid", "top_k": 1},
        tool_selector=ToolSelector(_KeywordEmbeddings(fail=True)),
    )
    caplog.set_level("INFO")
    with patch(
        "app.agents.generic.list_tools_cached",
        AsyncMock(return_value=_selection_tools()),
    ):
        result = await agent.run([{"role": "user", "content": "save an artifact"}])

    assert result["output"] == "done"
    names = {
        tool["function"]["name"]
        for tool in agent._client.chat.completions.calls[0]["tools"]
    }
    assert names == {"ragatool__save_artifact"}


@pytest.mark.asyncio
async def test_dynamic_tool_selection_text_json_uses_active_catalog():
    agent = _agent(
        [
            _response(
                content=(
                    '<tool_call>{"name": "ragatool__save_artifact", '
                    '"arguments": {}}</tool_call>'
                )
            ),
            _response(content="done"),
        ],
        tool_protocol="text_json",
        tool_selection={"mode": "hybrid", "top_k": 1},
        tool_selector=ToolSelector(_KeywordEmbeddings()),
    )
    with (
        patch(
            "app.agents.generic.list_tools_cached",
            AsyncMock(return_value=_selection_tools()),
        ),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("ok")),
        ),
    ):
        result = await agent.run([{"role": "user", "content": "save an artifact"}])

    assert result["output"] == "done"
    first = agent._client.chat.completions.calls[0]
    system = first["messages"][0]["content"]
    assert "## MCP tool catalog" in system
    assert "ragatool__save_artifact" in system
    assert "ragatool__ping" in system
    assert "ragatool__get_wiki_page" in system
    assert "- `ragatool__save_artifact`" in system
    assert "- `ragatool__ping`" not in system
    assert "- `ragatool__get_wiki_page`" not in system


@pytest.mark.asyncio
async def test_streaming_dynamic_selection_and_meta_activation():
    agent = _agent(
        [
            _response(
                tool_calls=[
                    _tool_call(
                        name="brass__search_tools",
                        arguments='{"query": "artifact"}',
                        call_id="call-meta",
                    )
                ]
            ),
            _response(
                tool_calls=[
                    _tool_call(name="ragatool__save_artifact", call_id="call-save")
                ]
            ),
            _response(content="Streamed done"),
        ],
        tool_selection={
            "mode": "hybrid",
            "top_k": 1,
            "meta_tool": True,
            "meta_tool_k": 1,
        },
        tool_selector=ToolSelector(_KeywordEmbeddings()),
    )
    with (
        patch(
            "app.agents.generic.list_tools_cached",
            AsyncMock(return_value=_selection_tools()),
        ),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("saved")),
        ) as call,
    ):
        frames = [
            frame
            async for frame in agent.astream_chunks(
                [{"role": "user", "content": "ping"}]
            )
        ]

    text = "".join(
        frame["choices"][0]["delta"]["content"]
        for frame in frames
        if frame["choices"] and frame["choices"][0]["delta"].get("content")
    )
    assert text == "Streamed done"
    calls = agent._client.chat.completions.calls
    first_names = [tool["function"]["name"] for tool in calls[0]["tools"]]
    assert set(first_names) == {"ragatool__ping", "brass__search_tools"}
    second_names = [tool["function"]["name"] for tool in calls[1]["tools"]]
    assert "ragatool__save_artifact" in second_names
    call.assert_awaited_once_with(_server(), "save_artifact", {})


@pytest.mark.asyncio
async def test_dynamic_selection_always_include_keeps_tool_active():
    agent = _agent(
        [_response(content="done")],
        tool_selection={
            "mode": "hybrid",
            "top_k": 1,
            "always_include": ["ragatool:ping"],
        },
        tool_selector=ToolSelector(_KeywordEmbeddings()),
    )
    with patch(
        "app.agents.generic.list_tools_cached",
        AsyncMock(return_value=_selection_tools()),
    ):
        await agent.run([{"role": "user", "content": "save an artifact"}])

    names = {
        tool["function"]["name"]
        for tool in agent._client.chat.completions.calls[0]["tools"]
    }
    assert names == {"ragatool__ping", "ragatool__save_artifact"}
