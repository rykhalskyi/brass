"""Tiny stdio MCP server used by tests (not collected by pytest)."""

from mcp.server.mcpserver import MCPServer

server = MCPServer("fake")


@server.tool()
def ping() -> str:
    """Return pong."""
    return "pong"


if __name__ == "__main__":
    server.run("stdio")
