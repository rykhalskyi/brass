from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.agents.registry import AgentCard, PromptRef
from app.services import tracing
from app.services.langfuse import resolve_prompt
from app.services.tracing import generation, get_tracing_client, request_trace, span


def test_tracing_helpers_are_noop_when_disabled():
    assert get_tracing_client() is None

    with request_trace("chat.completion", session_id="conv-1", input=[]) as trace:
        trace.update(output="done")
        with span("route", input=[]) as route_span:
            route_span.update(output={"agent_id": "general_assistant"})
        with generation("litellm.chat", model="test", input=[]) as generation_span:
            generation_span.update(output="hi")


class _FakeObservation:
    def __init__(self, kwargs):
        self.kwargs = kwargs
        self.updates: list[dict] = []

    def update(self, **kwargs):
        self.updates.append(kwargs)


class _FakeClient:
    def __init__(self):
        self.observations: list[_FakeObservation] = []

    @contextmanager
    def start_as_current_observation(self, **kwargs):
        observation = _FakeObservation(kwargs)
        self.observations.append(observation)
        yield observation


def test_tracing_helpers_emit_observations_when_enabled(monkeypatch):
    client = _FakeClient()
    propagated: dict = {}

    @contextmanager
    def fake_propagate_attributes(**kwargs):
        propagated.update(kwargs)
        yield

    monkeypatch.setattr(tracing, "get_tracing_client", lambda: client)
    monkeypatch.setattr(tracing, "propagate_attributes", fake_propagate_attributes)

    with request_trace("chat.completion", session_id="conv-1", input=[], tags=["t"]) as trace:
        trace.update(output="done")
        with span("route", input=[]) as route_span:
            route_span.update(output={"agent_id": "general_assistant"})
        with generation("litellm.chat", model="m", input=[]) as gen_span:
            gen_span.update(output="hi", usage_details={"input": 1, "output": 2})

    assert [o.kwargs["name"] for o in client.observations] == [
        "chat.completion",
        "route",
        "litellm.chat",
    ]
    assert client.observations[2].kwargs["as_type"] == "generation"
    assert propagated["session_id"] == "conv-1"
    assert propagated["tags"] == ["t"]
    assert client.observations[0].updates[-1] == {"output": "done"}
    assert client.observations[2].updates[-1] == {
        "output": "hi",
        "usage_details": {"input": 1, "output": 2},
    }


def test_resolve_prompt_uses_shared_tracing_client(monkeypatch):
    client = MagicMock()
    client.get_prompt.return_value = SimpleNamespace(prompt="from langfuse")
    monkeypatch.setattr("app.services.langfuse.get_tracing_client", lambda: client)

    card = AgentCard(
        id="infra",
        name="Infra",
        prompt=PromptRef(provider="langfuse", name="infra-prompt", label="production"),
    )

    assert resolve_prompt(card) == "from langfuse"
    client.get_prompt.assert_called_once_with("infra-prompt", label="production")


def test_resolve_prompt_falls_back_to_local_file(monkeypatch, tmp_path):
    (tmp_path / "infra.md").write_text("local prompt")
    monkeypatch.setattr("app.services.langfuse.get_tracing_client", lambda: None)
    monkeypatch.setattr(
        "app.services.langfuse.get_settings",
        lambda: SimpleNamespace(prompts_dir=tmp_path),
    )

    card = AgentCard(id="infra", name="Infra", prompt=PromptRef(provider="langfuse"))

    assert resolve_prompt(card) == "local prompt"
