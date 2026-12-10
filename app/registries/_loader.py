"""Shared YAML loading/validation for the registries (Phase 2, P2-M1).

Kept in one place so the MCP and Skill loaders cannot drift: both read a single
top-level mapping of id -> configuration, reject duplicate ids and inline `id`
keys, and filter to enabled entries.

PyYAML silently collapses duplicate mapping keys (`a: 1\na: 2` -> `a: 2`), so a
dedicated loader raises instead. That makes duplicate ids fail closed.
"""

from pathlib import Path
from typing import Any

import yaml


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys instead of collapsing them."""


def _construct_mapping(
    loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            line = key_node.start_mark.line + 1
            raise ValueError(f"duplicate key {key!r} (line {line})")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
)


def load_mapping(path: Path, key: str) -> dict[str, Any]:
    """Return the mapping under `key`; empty when the file is absent.

    Raises `ValueError` on invalid YAML, duplicate keys, a non-mapping document,
    or a non-mapping `key` section.
    """
    path = Path(path)
    if not path.exists():
        return {}
    try:
        data = yaml.load(path.read_text(), Loader=_UniqueKeyLoader)
    except yaml.YAMLError as exc:
        raise ValueError(f"{path}: invalid YAML: {exc}") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top-level YAML must be a mapping")
    raw = data.get(key) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: {key!r} must be a mapping of id -> configuration")
    return raw


def entry_fields(path: Path, kind: str, entry_id: str, value: Any) -> dict[str, Any]:
    """Validate one registry entry and return its fields for model construction.

    The map key is the id, so an inline `id:` would collide with it; reject it
    with a clean error instead of a raw TypeError.
    """
    if not isinstance(value, dict):
        raise ValueError(f"{path}: {kind} {entry_id!r} must be a mapping")
    if "id" in value:
        raise ValueError(
            f"{path}: {kind} {entry_id!r} must not set 'id' (the map key is the id)"
        )
    return dict(value)
