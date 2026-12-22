import pytest

from app.agents.registry import AgentCard, AgentRegistry
from app.config import get_settings
from app.orchestration.router import select_agent
from app.registries.skill_registry import SkillRegistry


def test_agent_routable_defaults_false():
    card = AgentCard(id="workflow_only", name="Workflow Only")
    assert card.routable is False
    assert card.is_routable is False


def test_agent_is_routable_requires_enabled_and_flag():
    assert AgentCard(id="a", name="A", routable=True).is_routable is True
    assert AgentCard(id="a", name="A", routable=False).is_routable is False
    assert (
        AgentCard(id="a", name="A", enabled=False, routable=True).is_routable is False
    )


def test_registry_exposes_only_routable_agents():
    registry = AgentRegistry(
        [
            AgentCard(id="routable", name="Routable", routable=True),
            AgentCard(id="workflow_only", name="Workflow Only"),
            AgentCard(id="disabled", name="Disabled", enabled=False, routable=True),
        ]
    )
    assert [card.id for card in registry.routable_cards()] == ["routable"]
    assert registry.routable() == [
        {"id": "agent:routable", "source": "auto", "agent_id": "routable"}
    ]
    assert registry.get("workflow_only") is not None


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


def test_builtin_agents_disable_citations():
    registry = AgentRegistry.load(get_settings().agents_dir)
    assert all(card.execution.citations == "off" for card in registry.all())


def test_execution_citations_rejects_unknown_mode():
    with pytest.raises(ValueError):
        AgentCard.model_validate(
            {"id": "a", "name": "A", "execution": {"citations": "sometimes"}}
        )


def test_resources_are_typed_and_rag_is_ignored():
    card = AgentCard.model_validate(
        {
            "id": "a",
            "name": "A",
            "resources": {"mcp": ["kubernetes"], "skills": ["k8s-triage"], "rag": ["legacy"]},
        }
    )
    assert card.resources.mcp == ["kubernetes"]
    assert card.resources.skills == ["k8s-triage"]
    assert not hasattr(card.resources, "rag")


def test_resources_tools_accepts_glob_patterns():
    card = AgentCard.model_validate(
        {
            "id": "a",
            "name": "A",
            "resources": {
                "tools": [
                    "sandbox:*",
                    "sandbox:read_*",
                    "pullini:*delete*",
                    "brass:load_skill",
                ]
            },
        }
    )
    assert card.resources.tools == [
        "sandbox:*",
        "sandbox:read_*",
        "pullini:*delete*",
        "brass:load_skill",
    ]


@pytest.mark.parametrize(
    "pattern",
    [
        "sandbox__read_file",
        "sandbox:read-file",
        "sandbox:",
        "sandbox",
        "pullini",
        "brass:unknown",
    ],
)
def test_resources_tools_rejects_invalid_patterns(pattern):
    with pytest.raises(ValueError):
        AgentCard.model_validate(
            {"id": "a", "name": "A", "resources": {"tools": [pattern]}}
        )


def test_load_fails_closed_on_unknown_skill(tmp_path):
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.yaml").write_text(
        "id: a\nname: A\nresources:\n  skills: [missing]\n"
    )
    skills = SkillRegistry.load(tmp_path / "skills.yaml", tmp_path)
    with pytest.raises(ValueError):
        AgentRegistry.load(tmp_path / "agents", skill_registry=skills)


def test_load_accepts_known_skill(tmp_path):
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.yaml").write_text(
        "id: a\nname: A\nresources:\n  skills: [s]\n"
    )
    (tmp_path / "skills").mkdir()
    (tmp_path / "skills" / "s.md").write_text("Do X.")
    (tmp_path / "skills.yaml").write_text("skills:\n  s:\n    name: S\n    file: skills/s.md\n")
    skills = SkillRegistry.load(tmp_path / "skills.yaml", tmp_path)
    registry = AgentRegistry.load(tmp_path / "agents", skill_registry=skills)
    card = registry.get("a")
    assert card is not None
    assert card.resources.skills == ["s"]


def test_load_rejects_invalid_execution_limits(tmp_path):
    (tmp_path / "a.yaml").write_text("id: a\nname: A\nexecution:\n  timeout_seconds: 0\n")
    with pytest.raises(ValueError):
        AgentRegistry.load(tmp_path)
