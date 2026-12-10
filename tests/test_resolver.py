from pathlib import Path

import pytest

from app.agents.registry import AgentCard
from app.agents.resolver import resolve_dependencies
from app.registries.mcp_registry import McpRegistry
from app.registries.skill_registry import SkillRegistry


def _skill_registry(tmp_path: Path) -> SkillRegistry:
    (tmp_path / "skills").mkdir()
    (tmp_path / "skills" / "s.md").write_text("Do X.")
    (tmp_path / "skills.yaml").write_text(
        "skills:\n  s:\n    name: S\n    file: skills/s.md\n"
    )
    return SkillRegistry.load(tmp_path / "skills.yaml", tmp_path)


def _mcp_registry(tmp_path: Path) -> McpRegistry:
    (tmp_path / "mcp.yaml").write_text(
        "servers:\n"
        "  k:\n"
        "    name: K\n"
        "    transport: streamable-http\n"
        "    endpoint: http://k/mcp\n"
    )
    return McpRegistry.load(tmp_path / "mcp.yaml")


def test_resolves_full_bundle(tmp_path: Path):
    skills = _skill_registry(tmp_path)
    mcp = _mcp_registry(tmp_path)
    card = AgentCard.model_validate(
        {
            "id": "a",
            "name": "A",
            "model": {"name": "m"},
            "resources": {"mcp": ["k"], "skills": ["s"]},
        }
    )

    bundle = resolve_dependencies(card, mcp, skills)

    assert bundle.agent_id == "a"
    assert bundle.model == "m"
    assert bundle.prompt
    assert [server.id for server in bundle.mcp] == ["k"]
    assert [skill.id for skill in bundle.skills] == ["s"]
    assert "Do X." in bundle.skills[0].body


def test_empty_resources_yield_empty_bundle_entries(tmp_path: Path):
    card = AgentCard.model_validate({"id": "a", "name": "A"})

    bundle = resolve_dependencies(card)

    assert bundle.mcp == []
    assert bundle.skills == []


def test_unknown_skill_reference_fails_closed(tmp_path: Path):
    card = AgentCard.model_validate(
        {"id": "a", "name": "A", "resources": {"skills": ["missing"]}}
    )
    with pytest.raises(ValueError):
        resolve_dependencies(card, skill_registry=_skill_registry(tmp_path))
