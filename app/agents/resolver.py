"""Resolve an agent card's resource references into a bundle (Phase 2, P2-M5).

This proves the references resolve *before* execution. No live MCP/RAG clients
are created here; that is Phase 4. Skills come back as loaded bodies on the
`Skill` objects and MCP servers as declared metadata.
"""

from dataclasses import dataclass, field

from ..config import get_settings
from ..registries.mcp_registry import McpRegistry, McpServer
from ..registries.skill_registry import Skill, SkillRegistry
from ..services.langfuse import resolve_prompt
from ..services.prompts import PromptRegistry
from ..services.sandbox import SandboxSession
from ..services.tracing import span
from .registry import AgentCard


@dataclass(frozen=True)
class ResourceBundle:
    """Resolved references for a single agent run (no live clients)."""

    agent_id: str
    prompt: str
    model: str
    mcp: list[McpServer] = field(default_factory=list)
    skills: list[Skill] = field(default_factory=list)
    sandbox: SandboxSession | None = None
    sandbox_read_only: bool = False


def resolve_dependencies(
    card: AgentCard,
    mcp_registry: McpRegistry | None = None,
    skill_registry: SkillRegistry | None = None,
    prompt_registry: PromptRegistry | None = None,
) -> ResourceBundle:
    mcp_registry = mcp_registry or McpRegistry([])
    skill_registry = skill_registry or SkillRegistry([])

    missing: list[str] = []
    mcp: list[McpServer] = []
    for mid in card.resources.mcp:
        server = mcp_registry.get(mid)
        if server is None:
            missing.append(f"mcp:{mid}")
        else:
            mcp.append(server)

    skills: list[Skill] = []
    for sid in card.resources.skills:
        skill = skill_registry.get(sid)
        if skill is None:
            missing.append(f"skills:{sid}")
        else:
            skills.append(skill)

    if missing:
        raise ValueError(
            f"agent {card.id!r} references unknown/disabled resources: {', '.join(missing)}"
        )

    with span(
        "prompt.resolve",
        metadata={
            "provider": card.prompt.provider,
            "name": card.prompt.name or card.id,
            "label": card.prompt.label,
        },
    ) as prompt_span:
        prompt = resolve_prompt(card, prompt_registry)
        prompt_span.update(metadata={"length": len(prompt)})

    return ResourceBundle(
        agent_id=card.id,
        prompt=prompt,
        model=card.model.name or get_settings().default_model,
        mcp=mcp,
        skills=skills,
    )
