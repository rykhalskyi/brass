import contextvars
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

import app.services.tracing as tracing
from app.main import app
from app.services.citations import Citation
from app.services.mcp import McpTool, McpToolResult


def _completion_response(content: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=None,
    )


def _fake_client(create):
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=create)
    client.close = AsyncMock()
    return client


def test_chat_completion_non_stream():
    async def create(**kwargs):
        return _completion_response("hello from brass")

    with (
        patch("app.main.make_client", return_value=_fake_client(create)),
        patch("app.agents.generic.resolve_prompt", return_value="test prompt"),
    ):
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                json={"messages": [{"role": "user", "content": "hi"}]},
            )

    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "hello from brass"
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["brass"]["route"]["agent_id"] == "general_assistant"


def test_chat_completion_routes_when_model_is_brass():
    async def create(**kwargs):
        return _completion_response("routed reply")

    with (
        patch("app.main.make_client", return_value=_fake_client(create)),
        patch("app.agents.generic.resolve_prompt", return_value="test prompt"),
    ):
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                json={
                    "model": "brass",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )

    assert response.status_code == 200
    # "brass" is not an agent id, so routing (not explicit selection) runs.
    assert response.json()["brass"]["route"]["agent_id"] == "general_assistant"


def test_chat_completion_streams_sse_chunks():
    chunks = [
        {
            "id": "chatcmpl-test",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"content": token}}],
        }
        for token in ("hello", " ", "world")
    ]

    captured: dict = {}

    async def create(**kwargs):
        captured.update(kwargs)

        async def stream():
            for chunk in chunks:
                yield SimpleNamespace(model_dump=lambda chunk=chunk: chunk)

        return stream()

    with (
        patch("app.main.make_client", return_value=_fake_client(create)),
        patch("app.agents.generic.resolve_prompt", return_value="test prompt"),
    ):
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                json={
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                },
            )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.text.endswith("data: [DONE]\n\n")

    frames = [
        json.loads(line.removeprefix("data: "))
        for line in response.text.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    assert all(frame["object"] == "chat.completion.chunk" for frame in frames)
    streamed = "".join(
        (frame["choices"][0].get("delta") or {}).get("content") or ""
        for frame in frames
        if frame["choices"]
    )
    assert streamed == "hello world"
    statuses = [
        frame["brass_status"]
        for frame in frames
        if isinstance(frame.get("brass_status"), dict)
    ]
    assert [status["description"] for status in statuses] == [
        "Agent General Assistant is working…",
        "Agent General Assistant finished",
    ]
    assert captured["stream_options"] == {"include_usage": True}


def test_stream_midstream_error_ends_cleanly():
    first = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {"content": "hello"}}],
    }

    async def create(**kwargs):
        async def stream():
            yield SimpleNamespace(model_dump=lambda: first)
            raise RuntimeError("boom")

        return stream()

    with (
        patch("app.main.make_client", return_value=_fake_client(create)),
        patch("app.agents.generic.resolve_prompt", return_value="test prompt"),
    ):
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                json={
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                },
            )

    assert response.status_code == 200
    assert "hello" in response.text
    assert ": error" in response.text
    assert response.text.endswith("data: [DONE]\n\n")


def test_stream_upstream_failure_before_first_chunk_returns_502():
    async def create(**kwargs):
        raise RuntimeError("boom")

    with (
        patch("app.main.make_client", return_value=_fake_client(create)),
        patch("app.agents.generic.resolve_prompt", return_value="test prompt"),
    ):
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                json={
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                },
            )

    assert response.status_code == 502
    assert response.json() == {"error": "upstream failure"}


def test_stream_with_tracing_enabled_keeps_context_in_one_scope():
    var: contextvars.ContextVar[str | None] = contextvars.ContextVar("trace", default=None)

    class _Observation:
        def update(self, **kwargs):
            pass

    class _Client:
        @contextmanager
        def start_as_current_observation(self, **kwargs):
            token = var.set(kwargs["name"])
            try:
                yield _Observation()
            finally:
                var.reset(token)

    @contextmanager
    def fake_propagate_attributes(**kwargs):
        yield

    chunks = [
        {
            "id": "chatcmpl-test",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"content": "hi"}}],
        }
    ]

    async def create(**kwargs):
        async def stream():
            for chunk in chunks:
                yield SimpleNamespace(model_dump=lambda chunk=chunk: chunk)

        return stream()

    with (
        patch("app.main.make_client", return_value=_fake_client(create)),
        patch("app.agents.generic.resolve_prompt", return_value="test prompt"),
        patch.object(tracing, "get_tracing_client", return_value=_Client()),
        patch.object(tracing, "propagate_attributes", fake_propagate_attributes),
    ):
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                json={
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                },
            )

    assert response.status_code == 200
    assert response.text.endswith("data: [DONE]\n\n")


def test_chat_completion_returns_source_citations():
    tool_call = SimpleNamespace(
        id="call-1",
        type="function",
        function=SimpleNamespace(
            name="ragatool__query_collection",
            arguments='{"collection_name": "infra", "query_text": "pod"}',
        ),
    )
    first = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=None, tool_calls=[tool_call])
            )
        ],
        usage=None,
    )
    second = _completion_response("Check the runbook.")
    responses = [first, second]

    async def create(**kwargs):
        return responses.pop(0)

    async def list_tools(server):
        if server.id == "ragatool":
            return [
                McpTool(
                    name="query_collection",
                    description="Query a collection",
                    input_schema={
                        "type": "object",
                        "properties": {
                            "collection_name": {"type": "string"},
                            "query_text": {"type": "string"},
                        },
                    },
                )
            ]
        return []

    citation = Citation(
        server="ragatool",
        tool="query_collection",
        document_id="runbook.md_1_3",
        title="runbook.md",
        source="runbook.md",
        metadata={"collection": "infra", "chunk": 3},
    )

    with (
        patch("app.main.make_client", return_value=_fake_client(create)),
        patch("app.agents.generic.resolve_prompt", return_value="test prompt"),
        patch("app.agents.generic.list_tools_cached", AsyncMock(side_effect=list_tools)),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("chunk body", citations=[citation])),
        ),
    ):
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                json={
                    "model": "general_assistant",
                    "messages": [{"role": "user", "content": "pod crash"}],
                },
            )

    assert response.status_code == 200
    body = response.json()
    assert body["brass"]["citations"][0]["id"] == "S1"
    assert body["brass"]["citations"][0]["document_id"] == "runbook.md_1_3"
    assert body["choices"][0]["message"]["content"] == "Check the runbook."
