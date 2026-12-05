import os
import uuid

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from app.agents.registry import AgentRegistry
from app.config import get_settings
from app.orchestration.graph import build_graph
from tests.test_graph import FakeFactory

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="set TEST_DATABASE_URL to run PostgreSQL tests"
)


async def test_postgres_checkpointer_resumes_thread():
    registry = AgentRegistry.load(get_settings().agents_dir)
    thread_id = f"test-{uuid.uuid4().hex}"
    config = {"configurable": {"thread_id": thread_id}}

    async with AsyncPostgresSaver.from_conn_string(TEST_DATABASE_URL) as saver:
        await saver.setup()
        graph = build_graph(registry, FakeFactory(), saver)
        try:
            first = await graph.ainvoke(
                {
                    "request_id": "req-pg-1",
                    "conversation_id": thread_id,
                    "messages": [{"role": "user", "content": "first"}],
                },
                config=config,
            )
            second = await graph.ainvoke(
                {
                    "request_id": "req-pg-2",
                    "conversation_id": thread_id,
                    "messages": [{"role": "user", "content": "second"}],
                },
                config=config,
            )
            state = await graph.aget_state(config)
        finally:
            await saver.adelete_thread(thread_id)

    assert first["final"] == "fake reply"
    assert second["final"] == "fake reply"
    assert len(state.values["agent_results"]) == 2
