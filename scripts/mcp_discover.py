"""Discover tools from the MCP servers declared in config/registries/mcp.yaml.

Usage:
    uv run python scripts/mcp_discover.py            # enabled servers
    uv run python scripts/mcp_discover.py ragatool   # specific ids (even disabled)

Tokens are read from the env vars named by each server's ``auth.token_env``.
"""

import argparse
import asyncio

from app.config import get_settings
from app.registries.mcp_registry import McpRegistry
from app.services.mcp import list_tools


async def run(ids: list[str]) -> int:
    registry = McpRegistry.load(
        get_settings().registries_dir / "mcp.yaml", include_disabled=True
    )
    servers = registry.all()
    if ids:
        missing = set(ids) - {server.id for server in servers}
        if missing:
            print(f"unknown server id(s): {', '.join(sorted(missing))}")
            return 2
        servers = [server for server in servers if server.id in ids]
    else:
        servers = [server for server in servers if server.enabled]
        if not servers:
            print("no enabled servers; pass an id to probe a disabled one")
            return 1

    failed = False
    for server in servers:
        print(f"== {server.id} ({server.transport}) ==")
        try:
            tools = await list_tools(server)
        except Exception as exc:  # noqa: BLE001 - report and continue
            failed = True
            print(f"  error: {exc}")
            continue
        for tool in tools:
            print(f"  - {tool.name}: {tool.description}")
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("servers", nargs="*", help="server ids (default: enabled servers)")
    args = parser.parse_args()
    return asyncio.run(run(args.servers))


if __name__ == "__main__":
    raise SystemExit(main())
