from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.agents.generic import GenericAgent
from app.agents.registry import AgentCard
from app.agents.resolver import ResourceBundle
from app.registries.skill_registry import Skill


class _FakeCompletions:
    def __init__(self, chunks):
        self._chunks = chunks
        self.kwargs = None

    async def create(self, **kwargs):
        self.kwargs = kwargs

        async def stream():
            for chunk in self._chunks:
                yield SimpleNamespace(model_dump=lambda chunk=chunk: chunk)

        return stream()


class _FakeClient:
    def __init__(self, chunks):
        self.chat = SimpleNamespace(completions=_FakeCompletions(chunks))


@pytest.mark.asyncio
async def test_astream_chunks_requests_usage_and_reports_it():
    chunks = [
        {"choices": [{"index": 0, "delta": {"content": "hi"}}]},
        {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 3}},
    ]
    client = _FakeClient(chunks)
    card = AgentCard(id="test", name="Test")
    updates: list[dict] = []

    @contextmanager
    def fake_generation(name, *, model, input, metadata=None):
        class _Span:
            def update(self, **kwargs):
                updates.append(kwargs)

        yield _Span()

    with (
        patch("app.agents.generic.resolve_prompt", return_value="prompt"),
        patch("app.agents.generic.generation", fake_generation),
    ):
        agent = GenericAgent(card, client)
        frames = [frame async for frame in agent.astream_chunks([])]

    assert client.chat.completions.kwargs["stream_options"] == {"include_usage": True}
    assert [frame["choices"] for frame in frames] == [chunks[0]["choices"], []]
    assert updates[-1]["output"] == "hi"
    assert updates[-1]["usage_details"] == {"input": 5, "output": 3}


def _skill(body: str = "SECRET STEPS: kubectl describe pod.") -> Skill:
    return Skill(
        id="k8s-triage",
        name="Kubernetes Triage",
        description="Diagnose pods.",
        file="skills/k8s-triage.md",
        body=body,
    )


def _bundle(prompt: str = "base prompt", skills: list[Skill] | None = None) -> ResourceBundle:
    return ResourceBundle(
        agent_id="test",
        prompt=prompt,
        model="model",
        mcp=[],
        skills=skills or [],
    )


def test_skills_catalog_in_system_prompt_without_body():
    agent = GenericAgent(
        AgentCard(id="test", name="Test"), _FakeClient([]), _bundle(skills=[_skill()])
    )

    messages = agent._chat_messages([{"role": "user", "content": "hi"}])

    assert messages[0]["role"] == "system"
    system = messages[0]["content"]
    assert "base prompt" in system
    assert "## Skills" in system
    assert "k8s-triage" in system
    assert "Diagnose pods." in system
    assert "SECRET STEPS" not in system


def test_no_skills_leaves_prompt_unchanged():
    agent = GenericAgent(AgentCard(id="test", name="Test"), _FakeClient([]), _bundle())

    messages = agent._chat_messages([])

    assert messages == [{"role": "system", "content": "base prompt"}]


def test_skills_inject_with_empty_prompt():
    agent = GenericAgent(
        AgentCard(id="test", name="Test"),
        _FakeClient([]),
        _bundle(prompt="", skills=[_skill()]),
    )

    messages = agent._chat_messages([])

    assert messages[0]["role"] == "system"
    assert "## Skills" in messages[0]["content"]
