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


def test_stdio_allows_no_endpoint(tmp_path: Path):
    cfg = _write(
        tmp_path / "mcp.yaml",
        """
servers:
  a:
    name: A
    transport: stdio
""",
    )
    assert McpRegistry.load(cfg).get("a") is not None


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


def test_shipped_registry_loads():
    registry = McpRegistry.load(get_settings().registries_dir / "mcp.yaml")
    # Shipped examples are disabled until the servers are deployed.
    assert isinstance(registry.all(), list)
