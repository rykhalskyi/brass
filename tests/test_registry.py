from app.agents.registry import AgentRegistry
from app.config import get_settings
from app.orchestration.router import select_agent


def test_registry_loads_general_assistant():
    registry = AgentRegistry.load(get_settings().agents_dir)
    card = registry.get("general_assistant")
    assert card is not None
    assert card.kind == "generic"
    assert {"id": "agent:general_assistant", "source": "auto", "agent_id": "general_assistant"} in (
        registry.routable()
    )


def test_registry_loads_infrastructure_expert():
    registry = AgentRegistry.load(get_settings().agents_dir)
    card = registry.get("infrastructure_expert")
    assert card is not None
    assert card.kind == "generic"
    assert {
        "id": "agent:infrastructure_expert",
        "source": "auto",
        "agent_id": "infrastructure_expert",
    } in (registry.routable())


def test_router_selects_infrastructure_expert_by_keyword():
    registry = AgentRegistry.load(get_settings().agents_dir)
    card, decision = select_agent(
        [{"role": "user", "content": "How do I debug a Talos pod?"}], registry
    )
    assert card is not None
    assert card.id == "infrastructure_expert"
    assert decision["reason"] == "keyword"


def test_router_honors_explicit_agent_id():
    registry = AgentRegistry.load(get_settings().agents_dir)
    card, decision = select_agent(
        [{"role": "user", "content": "hello there"}],
        registry,
        explicit_agent_id="infrastructure_expert",
    )
    assert card is not None
    assert card.id == "infrastructure_expert"
    assert decision["reason"] == "explicit"


def test_router_falls_back_to_priority_agent():
    registry = AgentRegistry.load(get_settings().agents_dir)
    card, decision = select_agent([{"role": "user", "content": "hello there"}], registry)
    assert card is not None
    assert card.id == "general_assistant"
    assert decision["reason"] == "priority_fallback"
