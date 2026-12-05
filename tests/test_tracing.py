from app.services.tracing import generation, get_tracing_client, request_trace, span


def test_tracing_helpers_are_noop_when_disabled():
    assert get_tracing_client() is None

    with request_trace("chat.completion", session_id="conv-1", input=[]) as trace:
        trace.update(output="done")
        with span("route", input=[]) as route_span:
            route_span.update(output={"agent_id": "general_assistant"})
        with generation("litellm.chat", model="test", input=[]) as generation_span:
            generation_span.update(output="hi")
