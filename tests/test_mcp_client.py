import pytest

from app.registries.mcp_registry import AuthRef, McpServer
from app.services.mcp import McpError, resolve_token, stdio_env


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
