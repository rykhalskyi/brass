import asyncio
import json
import sys
from pathlib import Path

import pytest
from mcp import types

from app.registries.mcp_registry import AuthRef, McpServer
from app.services import mcp as mcp_service
from app.services.citations import MAX_CITATIONS_PER_RESULT
from app.services.mcp import (
    McpError,
    _format_result,
    _to_tools,
    call_tool,
    list_tools,
    resolve_token,
    stdio_env,
)


def _server(**overrides) -> McpServer:
    return McpServer(id="srv", name="Srv", **overrides)


def test_resolve_token_from_env(monkeypatch):
    monkeypatch.setenv("TEST_MCP_TOKEN", "secret")
    server = _server(auth=AuthRef(token_env="TEST_MCP_TOKEN"))
    assert resolve_token(server) == "secret"


def test_resolve_token_missing_raises(monkeypatch):
    monkeypatch.delenv("TEST_MCP_TOKEN", raising=False)
    server = _server(auth=AuthRef(token_env="TEST_MCP_TOKEN"))
    with pytest.raises(McpError):
        resolve_token(server)


def test_resolve_token_without_env_is_none():
    assert resolve_token(_server()) is None


def test_stdio_env_injects_token():
    server = _server(
        transport="stdio",
        command="pullini-mcp",
        env={"PULLINI_URL": "https://wiki.example.com"},
        auth=AuthRef(token_env="TEST_MCP_TOKEN", env_name="PULLINI_TOKEN"),
    )
    assert stdio_env(server, "tok") == {
        "PULLINI_URL": "https://wiki.example.com",
        "PULLINI_TOKEN": "tok",
    }


def test_stdio_env_without_token_is_declared_env_only():
    server = _server(transport="stdio", command="x", env={"A": "b"})
    assert stdio_env(server, None) == {"A": "b"}


def test_format_result_truncates_long_text():
    result = types.CallToolResult(content=[types.TextContent(type="text", text="x" * 25_000)])
    formatted = _format_result(result)
    assert "truncated" in formatted.text
    assert len(formatted.text) < 25_000


def test_format_result_omits_binary_content():
    result = types.CallToolResult(
        content=[types.ImageContent(type="image", data="A" * 1000, mime_type="image/png")]
    )
    formatted = _format_result(result)
    assert "content omitted" in formatted.text
    assert "AAAA" not in formatted.text


def test_format_result_extracts_citations_from_json_content():
    payload = json.dumps(
        {
            "status": "success",
            "results": {
                "ids": [["doc-1"]],
                "metadatas": [[{"source": "doc.md", "chunk": 0}]],
            },
        }
    )
    result = types.CallToolResult(content=[types.TextContent(type="text", text=payload)])

    formatted = _format_result(
        result,
        server_id="ragatool",
        tool_name="query_collection",
        arguments={"collection_name": "infra"},
    )

    assert [citation.document_id for citation in formatted.citations] == ["doc-1"]
    assert formatted.citations[0].metadata == {"collection": "infra", "chunk": 0}


def test_format_result_extracts_citations_before_truncating():
    citations = [
        {"source": f"doc{i}.md", "chunk": i} for i in range(2000)
    ]
    payload = json.dumps(
        {
            "status": "success",
            "results": {
                "ids": [[f"id-{i}" for i in range(2000)]],
                "metadatas": [citations],
            },
        }
    )
    result = types.CallToolResult(content=[types.TextContent(type="text", text=payload)])

    formatted = _format_result(
        result,
        server_id="ragatool",
        tool_name="query_collection",
        arguments={"collection_name": "infra"},
    )

    assert len(formatted.text) < len(payload)
    assert "truncated" in formatted.text
    assert len(formatted.citations) == MAX_CITATIONS_PER_RESULT


def test_to_tools_reads_snake_case_input_schema():
    result = types.ListToolsResult(
        tools=[
            types.Tool(
                name="ping",
                description="Return pong.",
                input_schema={"type": "object", "properties": {}},
            )
        ]
    )
    [tool] = _to_tools(result)
    assert tool.name == "ping"
    assert tool.input_schema == {"type": "object", "properties": {}}


async def test_list_tools_over_stdio_against_fake_server():
    script = Path(__file__).with_name("fake_mcp_stdio_server.py")
    server = _server(
        transport="stdio",
        command=sys.executable,
        args=[str(script)],
    )

    tools = await list_tools(server)

    assert [tool.name for tool in tools] == ["ping"]
    assert isinstance(tools[0].input_schema, dict)


async def test_call_tool_over_stdio_against_fake_server():
    script = Path(__file__).with_name("fake_mcp_stdio_server.py")
    server = _server(
        transport="stdio",
        command=sys.executable,
        args=[str(script)],
    )

    result = await call_tool(server, "ping", {})

    assert result.text == "pong"
    assert result.is_error is False


async def test_tool_cache_reuses_discovery(monkeypatch):
    calls = 0

    async def fake(server):
        nonlocal calls
        calls += 1
        return []

    mcp_service.clear_tool_cache()
    monkeypatch.setattr(mcp_service, "list_tools", fake)
    server = _server(transport="streamable-http", endpoint="http://example/mcp")

    await mcp_service.list_tools_cached(server)
    await mcp_service.list_tools_cached(server)

    assert calls == 1
    mcp_service.clear_tool_cache()


async def test_list_tools_dispatches_sse(monkeypatch):
    async def fake(server, token):
        return []

    monkeypatch.setattr(mcp_service, "_sse_list_tools", fake)
    server = _server(transport="sse", endpoint="http://example/mcp")
    assert await list_tools(server) == []


async def test_list_tools_times_out(monkeypatch):
    async def slow(server, token):
        await asyncio.sleep(1)

    monkeypatch.setattr(mcp_service, "_http_list_tools", slow)
    monkeypatch.setattr(mcp_service, "_DISCOVERY_TIMEOUT_SECONDS", 0.01)
    server = _server(transport="streamable-http", endpoint="http://example/mcp")

    with pytest.raises(McpError, match="timed out"):
        await list_tools(server)


async def test_list_tools_wraps_transport_errors(monkeypatch):
    async def boom(server, token):
        raise RuntimeError("boom")

    monkeypatch.setattr(mcp_service, "_http_list_tools", boom)
    server = _server(transport="streamable-http", endpoint="http://example/mcp")

    with pytest.raises(McpError, match="boom"):
        await list_tools(server)
