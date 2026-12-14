import asyncio
from unittest.mock import patch

import pytest

from app.agents.registry import AgentCard
from app.agents.runtime import run_agent


class OkAgent:
    citations = [{"id": "S1", "document_id": "doc-1"}]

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


class SlowCitationsAgent:
    citations = [{"id": "S1", "server": "ragatool", "tool": "query_collection",
                  "document_id": "doc-1", "title": "doc.md", "source": "doc.md",
                  "url": None, "metadata": {}}]

    async def run(self, messages):
        await asyncio.sleep(1)
        return {"agent_id": "a", "output": "late", "status": "ok", "usage": {}}

    async def astream_chunks(self, messages):
        await asyncio.sleep(1)
        yield {"choices": []}


class SlowAgent:
    async def run(self, messages):
        await asyncio.sleep(1)
        return {"agent_id": "a", "output": "late", "status": "ok", "usage": {}}

    async def astream_chunks(self, messages):
        await asyncio.sleep(1)
        yield {"choices": []}


class InnerTimeoutAgent:
    async def run(self, messages):
        raise TimeoutError("upstream request timed out")

    async def astream_chunks(self, messages):
        raise TimeoutError("upstream request timed out")
        yield {}


class BoomAgent:
    async def run(self, messages):
        raise RuntimeError("boom")

    async def astream_chunks(self, messages):
        raise RuntimeError("boom")
        yield {}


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
    assert result["citations"] == [{"id": "S1", "document_id": "doc-1"}]


async def test_streaming_timeout_emits_terminal_chunk():
    card = AgentCard(id="a", name="A", execution={"timeout_seconds": 0})
    chunks: list[dict] = []

    result = await run_agent(card, SlowAgent(), [], on_chunk=chunks.append)

    assert result["status"] == "timeout"
    assert len(chunks) == 1
    assert chunks[0]["choices"][0]["finish_reason"] == "length"
    assert chunks[0]["choices"][0]["delta"] == {}


async def test_inner_timeout_is_not_misattributed_to_policy():
    card = AgentCard(id="a", name="A")
    events: list[tuple[str, str | None]] = []

    with patch(
        "app.agents.runtime.emit_event",
        side_effect=lambda name, **fields: events.append((name, fields.get("status"))),
    ):
        with pytest.raises(TimeoutError):
            await run_agent(card, InnerTimeoutAgent(), [])

    assert events[-1] == ("agent_failed", "error")


async def test_error_emits_agent_failed_and_reraises():
    card = AgentCard(id="a", name="A")
    events: list[tuple[str, str | None]] = []

    with patch(
        "app.agents.runtime.emit_event",
        side_effect=lambda name, **fields: events.append((name, fields.get("status"))),
    ):
        with pytest.raises(RuntimeError):
            await run_agent(card, BoomAgent(), [])

    assert events[0] == ("agent_started", None)
    assert events[-1] == ("agent_failed", "error")


async def test_streaming_timeout_emits_best_effort_sources_footer():
    card = AgentCard(id="a", name="A", execution={"timeout_seconds": 0})
    chunks: list[dict] = []

    result = await run_agent(card, SlowCitationsAgent(), [], on_chunk=chunks.append)

    assert result["status"] == "timeout"
    assert result["citations"][0]["id"] == "S1"
    assert "Sources:\n- [S1] doc.md" in result["output"]
    assert chunks[0]["choices"][0]["delta"]["content"].startswith("Sources:\n- [S1]")
    assert chunks[1]["choices"][0]["finish_reason"] == "length"


async def test_streaming_timeout_omits_sources_footer_when_citations_off():
    card = AgentCard(
        id="a",
        name="A",
        execution={"timeout_seconds": 0, "citations": "off"},
    )
    chunks: list[dict] = []

    result = await run_agent(card, SlowCitationsAgent(), [], on_chunk=chunks.append)

    assert result["status"] == "timeout"
    assert result["citations"][0]["id"] == "S1"
    assert "Sources:" not in result["output"]
    assert chunks[0]["choices"][0]["finish_reason"] == "length"
