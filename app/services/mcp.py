"""MCP client helpers: token resolution and tool discovery (Phase 4).

Live execution (tools/call) and the agent tool loop are separate milestones.
This module only discovers tools from a declared ``McpServer``: HTTP
(streamable-http or SSE) or a spawned stdio connector.
"""

import asyncio
import os
from dataclasses import dataclass
from typing import Any

from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

from ..registries.mcp_registry import McpServer

_DISCOVERY_TIMEOUT_SECONDS = 30.0


class McpError(RuntimeError):
    """Raised when an MCP server cannot be configured or reached."""


@dataclass(frozen=True)
class McpTool:
    name: str
    description: str
    input_schema: dict[str, Any]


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
            return await _dispatch(server, token)
    except McpError:
        raise
    except TimeoutError as exc:
        raise McpError(
            f"MCP server {server.id!r}: discovery timed out after {_DISCOVERY_TIMEOUT_SECONDS:.0f}s"
        ) from exc
    except Exception as exc:  # noqa: BLE001 - normalise SDK/transport failures
        raise McpError(f"MCP server {server.id!r}: {exc}") from exc


async def _dispatch(server: McpServer, token: str | None) -> list[McpTool]:
    if server.transport == "stdio":
        return await _stdio_list_tools(server, token)
    if server.transport == "streamable-http":
        return await _http_list_tools(server, token)
    if server.transport == "sse":
        return await _sse_list_tools(server, token)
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


def _to_tools(result: Any) -> list[McpTool]:
    return [
        McpTool(
            name=tool.name,
            description=tool.description or "",
            input_schema=tool.input_schema or {},
        )
        for tool in result.tools
    ]
