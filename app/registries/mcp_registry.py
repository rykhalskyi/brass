"""MCP server registry (Phase 2, D-25).

Declarative metadata for external tool providers. RAG is served by MCP servers
too, so there is no separate RAG registry. Live connections, tool discovery and
execution are Phase 4; this module only loads and validates the declaration.
"""

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from ._loader import entry_fields, load_mapping

Transport = Literal["streamable-http", "sse", "stdio"]

_REMOTE_TRANSPORTS = {"streamable-http", "sse"}


class AuthRef(BaseModel):
    """Reference to a secret; credentials are never stored in the registry."""

    secret_ref: str | None = None


class McpServer(BaseModel):
    """Declared MCP server metadata.

    `stdio` is reserved/metadata-only for now: command/args needed to launch a
    stdio server are added in Phase 4, together with the live client.
    """

    id: str
    name: str
    description: str = ""
    transport: Transport = "streamable-http"
    endpoint: str | None = None
    enabled: bool = True
    auth: AuthRef = Field(default_factory=AuthRef)


class McpRegistry:
    """Enabled MCP servers, keyed by logical id (`servers:` map in YAML)."""

    def __init__(self, servers: list[McpServer]) -> None:
        self._servers = {server.id: server for server in servers}

    @classmethod
    def load(cls, path: Path) -> "McpRegistry":
        path = Path(path)
        raw = load_mapping(path, "servers")

        servers: list[McpServer] = []
        for server_id, fields in raw.items():
            sid = str(server_id)
            server = McpServer(id=sid, **entry_fields(path, "server", sid, fields))
            if server.transport in _REMOTE_TRANSPORTS and not server.endpoint:
                raise ValueError(
                    f"{path}: server {sid!r} uses {server.transport!r} "
                    "but has no endpoint"
                )
            servers.append(server)

        enabled = [server for server in servers if server.enabled]
        return cls(enabled)

    def get(self, server_id: str) -> McpServer | None:
        return self._servers.get(server_id)

    def all(self) -> list[McpServer]:
        return list(self._servers.values())

    def __len__(self) -> int:
        return len(self._servers)
