"""Checkpointer lifecycle: PostgreSQL when configured, in-memory otherwise."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from ..config import get_settings


@asynccontextmanager
async def make_checkpointer() -> AsyncIterator[BaseCheckpointSaver]:
    """Yield the configured checkpointer for the app lifespan.

    `DATABASE_URL` present -> PostgreSQL (schema ensured on startup).
    Absent -> MemorySaver, so local dev and tests need no database.
    """
    settings = get_settings()
    if not settings.database_url:
        yield MemorySaver()
        return

    async with AsyncPostgresSaver.from_conn_string(settings.database_url) as saver:
        await saver.setup()
        yield saver
