from pathlib import Path

import pytest

from app.config import get_settings
from app.registries.mcp_registry import McpRegistry


def _write(path: Path, text: str) -> Path:
    path.write_text(text)
    return path


def test_load_valid_filters_disabled(tmp_path: Path):
    cfg = _write(
        tmp_path / "mcp.yaml",
        """
servers:
  a:
    name: A
    transport: streamable-http
    endpoint: http://a/mcp
    enabled: true
  b:
    name: B
    transport: stdio
    command: b
    enabled: false
""",
    )
    registry = McpRegistry.load(cfg)
    assert [server.id for server in registry.all()] == ["a"]
    assert registry.get("a").endpoint == "http://a/mcp"
    assert registry.get("b") is None


def test_missing_file_is_empty(tmp_path: Path):
    assert len(McpRegistry.load(tmp_path / "none.yaml")) == 0


def test_remote_transport_requires_endpoint(tmp_path: Path):
    cfg = _write(
        tmp_path / "mcp.yaml",
        """
servers:
  a:
    name: A
    transport: sse
""",
    )
    with pytest.raises(ValueError):
        McpRegistry.load(cfg)


def test_stdio_requires_command(tmp_path: Path):
    cfg = _write(
        tmp_path / "mcp.yaml",
        """
servers:
  a:
    name: A
    transport: stdio
""",
    )
    with pytest.raises(ValueError):
        McpRegistry.load(cfg)


def test_stdio_with_command_loads(tmp_path: Path):
    cfg = _write(
        tmp_path / "mcp.yaml",
        """
servers:
  a:
    name: A
    transport: stdio
    command: pullini-mcp
    env:
      PULLINI_URL: https://wiki.example.com
""",
    )
    server = McpRegistry.load(cfg).get("a")
    assert server is not None
    assert server.command == "pullini-mcp"
    assert server.env == {"PULLINI_URL": "https://wiki.example.com"}


def test_stdio_with_token_env_requires_env_name(tmp_path: Path):
    cfg = _write(
        tmp_path / "mcp.yaml",
        """
servers:
  a:
    name: A
    transport: stdio
    command: pullini-mcp
    auth:
      token_env: PULLINI_MCP_TOKEN
""",
    )
    with pytest.raises(ValueError):
        McpRegistry.load(cfg)


def test_remote_rejects_command(tmp_path: Path):
    cfg = _write(
        tmp_path / "mcp.yaml",
        """
servers:
  a:
    name: A
    transport: streamable-http
    endpoint: http://a/mcp
    command: nope
""",
    )
    with pytest.raises(ValueError):
        McpRegistry.load(cfg)


def test_stdio_rejects_endpoint(tmp_path: Path):
    cfg = _write(
        tmp_path / "mcp.yaml",
        """
servers:
  a:
    name: A
    transport: stdio
    command: pullini-mcp
    endpoint: http://a/mcp
""",
    )
    with pytest.raises(ValueError):
        McpRegistry.load(cfg)


def test_invalid_transport_rejected(tmp_path: Path):
    cfg = _write(
        tmp_path / "mcp.yaml",
        """
servers:
  a:
    name: A
    transport: carrier-pigeon
    endpoint: x
""",
    )
    with pytest.raises(ValueError):
        McpRegistry.load(cfg)


def test_duplicate_server_id_fails(tmp_path: Path):
    cfg = _write(
        tmp_path / "mcp.yaml",
        """
servers:
  a:
    name: A
    transport: stdio
  a:
    name: B
    transport: stdio
""",
    )
    with pytest.raises(ValueError):
        McpRegistry.load(cfg)


def test_inline_id_rejected(tmp_path: Path):
    cfg = _write(
        tmp_path / "mcp.yaml",
        """
servers:
  a:
    id: b
    name: A
    transport: stdio
""",
    )
    with pytest.raises(ValueError):
        McpRegistry.load(cfg)


def test_shipped_registry_entries_load(tmp_path: Path):
    # Shipped servers are disabled until credentials are applied; flip them on to
    # prove the entries are real and load with their declared ids.
    src = get_settings().registries_dir / "mcp.yaml"
    cfg = _write(tmp_path / "mcp.yaml", src.read_text().replace("enabled: false", "enabled: true"))
    registry = McpRegistry.load(cfg)
    assert {server.id for server in registry.all()} == {"ragatool", "pullini"}
    assert all(server.auth.secret_ref == "brass-mcp" for server in registry.all())
