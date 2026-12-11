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
    """Reference to a secret; credentials are never stored in the registry.

    ``token_env`` names the env var (injected from the Secret) holding the token;
    ``env_name`` is the child env var for a stdio server (defaults to the server's
    own convention, e.g. ``PULLINI_TOKEN``).
    """

    secret_ref: str | None = None
    token_env: str | None = None
    env_name: str | None = None


class McpServer(BaseModel):
    """Declared MCP server metadata (live clients land in Phase 4).

    Remote transports use ``endpoint``; ``stdio`` uses ``command``/``args`` and
    inherits the Brass process environment plus any declared ``env``.
    """

    id: str
    name: str
    description: str = ""
    transport: Transport = "streamable-http"
    endpoint: str | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True
    auth: AuthRef = Field(default_factory=AuthRef)


class McpRegistry:
    """Enabled MCP servers, keyed by logical id (`servers:` map in YAML)."""

    def __init__(self, servers: list[McpServer]) -> None:
        self._servers = {server.id: server for server in servers}

    @classmethod
    def load(cls, path: Path, *, include_disabled: bool = False) -> "McpRegistry":
        path = Path(path)
        raw = load_mapping(path, "servers")

        servers: list[McpServer] = []
        for server_id, fields in raw.items():
            sid = str(server_id)
            server = McpServer(id=sid, **entry_fields(path, "server", sid, fields))
            if server.transport in _REMOTE_TRANSPORTS:
                if not server.endpoint:
                    raise ValueError(
                        f"{path}: server {sid!r} uses {server.transport!r} but has no endpoint"
                    )
                if server.command:
                    raise ValueError(f"{path}: server {sid!r} is remote but declares a command")
            if server.transport == "stdio":
                if not server.command:
                    raise ValueError(f"{path}: server {sid!r} uses 'stdio' but has no command")
                if server.endpoint:
                    raise ValueError(f"{path}: server {sid!r} is stdio but declares an endpoint")
                if server.auth.token_env and not server.auth.env_name:
                    raise ValueError(
                        f"{path}: server {sid!r} uses stdio with token_env but no "
                        "auth.env_name (the child env var to inject it as)"
                    )
            servers.append(server)

        if include_disabled:
            return cls(servers)
        return cls([server for server in servers if server.enabled])

    def get(self, server_id: str) -> McpServer | None:
        return self._servers.get(server_id)

    def all(self) -> list[McpServer]:
        return list(self._servers.values())

    def __len__(self) -> int:
        return len(self._servers)
