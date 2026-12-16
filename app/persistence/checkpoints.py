"""Checkpointer lifecycle: PostgreSQL when configured, in-memory otherwise."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from ..config import get_settings
from ..services.redaction import scrub_approval_secrets

_EPHEMERAL_KEYS = {"messages", "approval", "approval_resume"}
_MAX_CHECKPOINT_STRING = 2000


def _compact_value(value: Any) -> Any:
    if isinstance(value, str):
        value = scrub_approval_secrets(value)
        if len(value) <= _MAX_CHECKPOINT_STRING:
            return value
        over = len(value) - _MAX_CHECKPOINT_STRING
        return f"{value[:_MAX_CHECKPOINT_STRING]}...[checkpoint truncated {over} chars]"
    if isinstance(value, dict):
        return {
            key: _compact_value(item)
            for key, item in value.items()
            if key not in _EPHEMERAL_KEYS
        }
    if isinstance(value, list):
        return [_compact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_compact_value(item) for item in value)
    return value


class CompactingCheckpointer(BaseCheckpointSaver):
    """Keep large/ephemeral payloads out of persisted checkpoints."""

    _OWN_ATTRS = {
        "_inner",
        "_sanitize_checkpoint",
        "_sanitize_writes",
        "aput",
        "aput_writes",
        "put",
        "put_writes",
    }

    def __init__(self, inner: BaseCheckpointSaver) -> None:
        object.__setattr__(self, "_inner", inner)

    def __getattribute__(self, name: str) -> Any:
        if name.startswith("__") or name in CompactingCheckpointer._OWN_ATTRS:
            return object.__getattribute__(self, name)
        inner = object.__getattribute__(self, "_inner")
        return getattr(inner, name)

    def _sanitize_checkpoint(self, checkpoint: Any, metadata: Any = None) -> tuple[Any, Any]:
        if not isinstance(checkpoint, dict):
            return checkpoint, metadata
        values = checkpoint.get("channel_values")
        if not isinstance(values, dict):
            return checkpoint, metadata
        cleaned = {
            key: _compact_value(value)
            for key, value in values.items()
            if key not in _EPHEMERAL_KEYS
        }
        sanitized = dict(checkpoint)
        sanitized["channel_values"] = cleaned
        if isinstance(metadata, dict):
            metadata = _compact_value(metadata)
        return sanitized, metadata

    @staticmethod
    def _sanitize_writes(
        writes: Sequence[tuple[str, Any]],
    ) -> list[tuple[str, Any]]:
        return [
            (channel, _compact_value(value))
            for channel, value in writes
            if channel not in _EPHEMERAL_KEYS
        ]

    async def aput(self, config, checkpoint, metadata, new_versions):
        checkpoint, metadata = self._sanitize_checkpoint(checkpoint, metadata)
        return await self._inner.aput(config, checkpoint, metadata, new_versions)

    async def aput_writes(self, config, writes, task_id, task_path=""):
        return await self._inner.aput_writes(
            config, self._sanitize_writes(writes), task_id, task_path
        )

    def put(self, config, checkpoint, metadata, new_versions):
        checkpoint, metadata = self._sanitize_checkpoint(checkpoint, metadata)
        return self._inner.put(config, checkpoint, metadata, new_versions)

    def put_writes(self, config, writes, task_id, task_path=""):
        return self._inner.put_writes(
            config, self._sanitize_writes(writes), task_id, task_path
        )


@asynccontextmanager
async def make_checkpointer() -> AsyncIterator[BaseCheckpointSaver]:
    """Yield the configured checkpointer for the app lifespan.

    `DATABASE_URL` present -> PostgreSQL (schema ensured on startup).
    Absent -> MemorySaver, so local dev and tests need no database.
    """
    settings = get_settings()
    if not settings.database_url:
        yield CompactingCheckpointer(MemorySaver())
        return

    async with AsyncPostgresSaver.from_conn_string(settings.database_url) as saver:
        await saver.setup()
        yield CompactingCheckpointer(saver)
