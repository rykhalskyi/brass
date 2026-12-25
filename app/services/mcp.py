"""MCP client helpers: tokens, tool discovery and tool execution (Phase 4).

Discovery and execution work for HTTP (streamable-http or SSE) and spawned stdio
connectors. Authz/auditing stay in the agent/orchestration layer.
"""

import asyncio
import json
import os
from dataclasses import dataclass, field
from typing import Any

from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

from ..registries.mcp_registry import McpServer
from .citations import Citation, extract_citations

_DISCOVERY_TIMEOUT_SECONDS = 30.0
_CALL_TIMEOUT_SECONDS = 60.0
_MAX_RESULT_CHARS = 20_000


class McpError(RuntimeError):
    """Raised when an MCP server cannot be configured or reached."""


@dataclass(frozen=True)
class McpTool:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(frozen=True)
class McpToolResult:
    text: str
    is_error: bool = False
    citations: list[Citation] = field(default_factory=list)
    # Internal meta-tools (e.g. brass__search_tools) can ask the agent loop to
    # make matching tools active for the next model turn.
    activate_tools: tuple[str, ...] = ()


_TOOL_CACHE: dict[str, list[McpTool]] = {}


def resolve_token(server: McpServer) -> str | None:
    """Read the server's token from the env var named by ``auth.token_env``."""
    if not server.auth.token_env:
        return None
    token = os.environ.get(server.auth.token_env)
    if not token:
        raise McpError(f"MCP server {server.id!r}: {server.auth.token_env} is not set")
    return token


def stdio_env(server: McpServer, token: str | None) -> dict[str, str]:
    """Child env for a stdio server: declared env plus the token, if any."""
    env = dict(server.env)
    if token and server.auth.env_name:
        env[server.auth.env_name] = token
    return env


async def list_tools(server: McpServer) -> list[McpTool]:
    """Connect to a server and return its tools. Caller decides if it is enabled."""
    token = resolve_token(server)
    try:
        async with asyncio.timeout(_DISCOVERY_TIMEOUT_SECONDS):
            return await _dispatch_list(server, token)
    except McpError:
        raise
    except TimeoutError as exc:
        raise McpError(
            f"MCP server {server.id!r}: discovery timed out after {_DISCOVERY_TIMEOUT_SECONDS:.0f}s"
        ) from exc
    except Exception as exc:  # noqa: BLE001 - normalise SDK/transport failures
        raise McpError(f"MCP server {server.id!r}: {exc}") from exc


def clear_tool_cache() -> None:
    """Drop the process-wide tool cache (tests, or after a config reload)."""
    _TOOL_CACHE.clear()


async def list_tools_cached(server: McpServer) -> list[McpTool]:
    """Discover tools once per process; server config is static at runtime."""
    cached = _TOOL_CACHE.get(server.id)
    if cached is not None:
        return cached
    tools = await list_tools(server)
    _TOOL_CACHE[server.id] = tools
    return tools


async def call_tool(
    server: McpServer, name: str, arguments: dict[str, Any] | None = None
) -> McpToolResult:
    """Execute one tool on a server and return its text content."""
    token = resolve_token(server)
    try:
        async with asyncio.timeout(_CALL_TIMEOUT_SECONDS):
            return await _dispatch_call(server, token, name, arguments or {})
    except McpError:
        raise
    except TimeoutError as exc:
        raise McpError(
            f"MCP server {server.id!r}: tool {name!r} timed out after {_CALL_TIMEOUT_SECONDS:.0f}s"
        ) from exc
    except Exception as exc:  # noqa: BLE001 - normalise SDK/transport failures
        raise McpError(f"MCP server {server.id!r}: tool {name!r} failed: {exc}") from exc


async def _dispatch_list(server: McpServer, token: str | None) -> list[McpTool]:
    if server.transport == "stdio":
        return await _stdio_list_tools(server, token)
    if server.transport == "streamable-http":
        return await _http_list_tools(server, token)
    if server.transport == "sse":
        return await _sse_list_tools(server, token)
    raise McpError(f"MCP server {server.id!r}: unsupported transport {server.transport!r}")


async def _dispatch_call(
    server: McpServer, token: str | None, name: str, arguments: dict[str, Any]
) -> McpToolResult:
    if server.transport == "stdio":
        return await _stdio_call_tool(server, token, name, arguments)
    if server.transport == "streamable-http":
        return await _http_call_tool(server, token, name, arguments)
    if server.transport == "sse":
        return await _sse_call_tool(server, token, name, arguments)
    raise McpError(f"MCP server {server.id!r}: unsupported transport {server.transport!r}")


def _auth_headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


async def _http_list_tools(server: McpServer, token: str | None) -> list[McpTool]:
    if not server.endpoint:
        raise McpError(f"MCP server {server.id!r}: no endpoint")
    async with create_mcp_http_client(headers=_auth_headers(token)) as http_client:
        async with streamable_http_client(server.endpoint, http_client=http_client) as (
            read,
            write,
        ):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return _to_tools(await session.list_tools())


async def _sse_list_tools(server: McpServer, token: str | None) -> list[McpTool]:
    if not server.endpoint:
        raise McpError(f"MCP server {server.id!r}: no endpoint")
    async with sse_client(server.endpoint, headers=_auth_headers(token) or None) as (
        read,
        write,
    ):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return _to_tools(await session.list_tools())


async def _stdio_list_tools(server: McpServer, token: str | None) -> list[McpTool]:
    if not server.command:
        raise McpError(f"MCP server {server.id!r}: no command")
    params = StdioServerParameters(
        command=server.command,
        args=server.args,
        env=stdio_env(server, token),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return _to_tools(await session.list_tools())


async def _http_call_tool(
    server: McpServer, token: str | None, name: str, arguments: dict[str, Any]
) -> McpToolResult:
    if not server.endpoint:
        raise McpError(f"MCP server {server.id!r}: no endpoint")
    async with create_mcp_http_client(headers=_auth_headers(token)) as http_client:
        async with streamable_http_client(server.endpoint, http_client=http_client) as (
            read,
            write,
        ):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return _format_result(
                    await session.call_tool(name, arguments),
                    server_id=server.id,
                    tool_name=name,
                    arguments=arguments,
                )


async def _sse_call_tool(
    server: McpServer, token: str | None, name: str, arguments: dict[str, Any]
) -> McpToolResult:
    if not server.endpoint:
        raise McpError(f"MCP server {server.id!r}: no endpoint")
    async with sse_client(server.endpoint, headers=_auth_headers(token) or None) as (
        read,
        write,
    ):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return _format_result(
                await session.call_tool(name, arguments),
                server_id=server.id,
                tool_name=name,
                arguments=arguments,
            )


async def _stdio_call_tool(
    server: McpServer, token: str | None, name: str, arguments: dict[str, Any]
) -> McpToolResult:
    if not server.command:
        raise McpError(f"MCP server {server.id!r}: no command")
    params = StdioServerParameters(
        command=server.command,
        args=server.args,
        env=stdio_env(server, token),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return _format_result(
                await session.call_tool(name, arguments),
                server_id=server.id,
                tool_name=name,
                arguments=arguments,
            )


def _to_tools(result: Any) -> list[McpTool]:
    return [
        McpTool(
            name=tool.name,
            description=tool.description or "",
            input_schema=tool.input_schema or {},
        )
        for tool in result.tools
    ]


def _format_result(
    result: Any,
    *,
    server_id: str = "",
    tool_name: str = "",
    arguments: dict[str, Any] | None = None,
) -> McpToolResult:
    parts: list[str] = []
    for block in result.content or []:
        text = getattr(block, "text", None)
        if text is not None:
            parts.append(text)
            continue
        kind = getattr(block, "type", type(block).__name__)
        mime = getattr(block, "mime_type", None) or getattr(block, "mimeType", None)
        detail = f"{kind}, {mime}" if mime else str(kind)
        parts.append(f"[{detail} content omitted]")
    structured = getattr(result, "structured_content", None)
    if structured is None:
        structured = getattr(result, "structuredContent", None)
    if not parts and structured is not None:
        parts.append(json.dumps(structured, default=str))
    raw_text = "\n".join(part for part in parts if part)
    citations = extract_citations(
        server_id,
        tool_name,
        arguments,
        text=raw_text,
        structured=structured,
    )
    text = raw_text
    if len(text) > _MAX_RESULT_CHARS:
        over = len(text) - _MAX_RESULT_CHARS
        text = f"{text[:_MAX_RESULT_CHARS]}\n... [truncated {over} chars]"
    return McpToolResult(text=text, is_error=bool(result.is_error), citations=citations)
