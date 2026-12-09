"""MCP server registry (Phase 2, D-25).

Declarative metadata for external tool providers. RAG is served by MCP servers
too, so there is no separate RAG registry. Live connections, tool discovery and
execution are Phase 4; this module only loads and validates the declaration.
"""

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

Transport = Literal["streamable-http", "sse", "stdio"]

_REMOTE_TRANSPORTS = {"streamable-http", "sse"}


class AuthRef(BaseModel):
    """Reference to a secret; credentials are never stored in the registry."""

    secret_ref: str | None = None


class McpServer(BaseModel):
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
        if not path.exists():
            return cls([])
        data = yaml.safe_load(path.read_text()) or {}
        raw = data.get("servers") or {}
        if not isinstance(raw, dict):
            raise ValueError(f"{path}: 'servers' must be a mapping of id -> configuration")

        servers: list[McpServer] = []
        for server_id, fields in raw.items():
            if not isinstance(fields, dict):
                raise ValueError(f"{path}: server {server_id!r} must be a mapping")
            server = McpServer(id=str(server_id), **fields)
            if server.transport in _REMOTE_TRANSPORTS and not server.endpoint:
                raise ValueError(
                    f"{path}: server {server_id!r} uses {server.transport!r} "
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
