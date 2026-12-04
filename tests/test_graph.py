from app.agents.registry import AgentCard, AgentRegistry
from app.config import get_settings
from app.orchestration.graph import build_graph


class FakeAgent:
    def __init__(self, card: AgentCard) -> None:
        self.card = card

    async def run(self, messages):
        return {
            "agent_id": self.card.id,
            "output": "fake reply",
            "status": "ok",
            "usage": {"completion_tokens": 1},
        }


class FakeFactory:
    def build(self, card: AgentCard) -> FakeAgent:
        return FakeAgent(card)


async def test_graph_routes_explicit_agent():
    registry = AgentRegistry.load(get_settings().agents_dir)
    graph = build_graph(registry, FakeFactory())

    result = await graph.ainvoke(
        {
            "request_id": "req-1",
            "conversation_id": "conv-1",
            "messages": [{"role": "user", "content": "hello"}],
            "agent_id": "general_assistant",
        },
        config={"configurable": {"thread_id": "conv-1"}},
    )

    assert result["route"]["reason"] == "explicit"
    assert result["agent_id"] == "general_assistant"
    assert result["final"] == "fake reply"
    assert result["status"] == "ok"
    assert result["agent_results"][0]["usage"] == {"completion_tokens": 1}


async def test_graph_falls_back_to_priority_agent():
    registry = AgentRegistry.load(get_settings().agents_dir)
    graph = build_graph(registry, FakeFactory())

    result = await graph.ainvoke(
        {
            "request_id": "req-2",
            "conversation_id": "conv-2",
            "messages": [{"role": "user", "content": "hello there"}],
        },
        config={"configurable": {"thread_id": "conv-2"}},
    )

    assert result["route"]["reason"] == "priority_fallback"
    assert result["agent_id"] == "general_assistant"
    assert result["final"] == "fake reply"
