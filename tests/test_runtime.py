import asyncio
from unittest.mock import patch

from app.agents.registry import AgentCard
from app.agents.runtime import run_agent


class OkAgent:
    async def run(self, messages):
        return {
            "agent_id": "a",
            "output": "hi",
            "status": "ok",
            "usage": {"completion_tokens": 1},
        }

    async def astream_chunks(self, messages):
        for token in ("he", "llo"):
            yield {"choices": [{"index": 0, "delta": {"content": token}}]}
        yield {"choices": [], "usage": {"prompt_tokens": 2, "completion_tokens": 2}}


class SlowAgent:
    async def run(self, messages):
        await asyncio.sleep(1)
        return {"agent_id": "a", "output": "late", "status": "ok", "usage": {}}

    async def astream_chunks(self, messages):
        await asyncio.sleep(1)
        yield {"choices": []}


async def test_timeout_returns_clean_status():
    card = AgentCard(id="a", name="A", execution={"timeout_seconds": 0})

    result = await run_agent(card, SlowAgent(), [])

    assert result["status"] == "timeout"
    assert "timed out" in result["output"]


async def test_success_emits_lifecycle_events():
    card = AgentCard(id="a", name="A")
    events: list[str] = []

    with patch(
        "app.agents.runtime.emit_event",
        side_effect=lambda name, **fields: events.append(name),
    ):
        result = await run_agent(card, OkAgent(), [])

    assert result["status"] == "ok"
    assert events == ["agent_started", "agent_completed"]


async def test_streaming_forwards_chunks_and_collects_usage():
    card = AgentCard(id="a", name="A")
    chunks: list[dict] = []

    result = await run_agent(card, OkAgent(), [], on_chunk=chunks.append)

    assert "".join(c["choices"][0]["delta"]["content"] for c in chunks[:-1]) == "hello"
    assert result["output"] == "hello"
    assert result["usage"] == {"prompt_tokens": 2, "completion_tokens": 2}


async def test_streaming_timeout_stops_cleanly():
    card = AgentCard(id="a", name="A", execution={"timeout_seconds": 0})
    chunks: list[dict] = []

    result = await run_agent(card, SlowAgent(), [], on_chunk=chunks.append)

    assert result["status"] == "timeout"
    assert chunks == []
