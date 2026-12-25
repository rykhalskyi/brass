import math
import re
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

if TYPE_CHECKING:
    from ..registries.mcp_registry import McpRegistry
    from ..registries.skill_registry import SkillRegistry


class Activation(BaseModel):
    description: str = ""
    keywords: list[str] = Field(default_factory=list)
    intent_categories: list[str] = Field(default_factory=list)
    priority: int = 0


class PromptRef(BaseModel):
    provider: str = "local"
    name: str | None = None
    label: str = "production"


class ModelRef(BaseModel):
    provider: str = "litellm"
    name: str | None = None
    context_tokens: int | None = None
    max_output_tokens: int | None = None


_TOOL_PATTERN_RE = re.compile(r"^[A-Za-z0-9_.*?\[\]-]+:[A-Za-z0-9_.*?\[\]-]+$")


def _validate_tool_patterns(
    value: list[str] | None, *, field_name: str = "tool"
) -> list[str] | None:
    if value is None:
        return None
    sandbox_tools: list[str] | None = None
    for pattern in value:
        if not isinstance(pattern, str) or not _TOOL_PATTERN_RE.fullmatch(pattern):
            raise ValueError(
                f"invalid {field_name} pattern {pattern!r}; expected 'server:tool' "
                "(glob patterns are allowed)"
            )
        server, tool = pattern.split(":", 1)
        if server == "sandbox":
            if sandbox_tools is None:
                from ..services.sandbox import SANDBOX_TOOLS

                sandbox_tools = [spec.name for spec in SANDBOX_TOOLS]
            if not any(fnmatchcase(name, tool) for name in sandbox_tools):
                raise ValueError(
                    f"invalid sandbox {field_name} pattern {pattern!r}; "
                    f"known tools: {', '.join(sorted(sandbox_tools))}"
                )
        elif server == "brass" and not any(
            fnmatchcase(name, tool) for name in ("load_skill", "search_tools")
        ):
            raise ValueError(
                f"invalid brass {field_name} pattern {pattern!r}; "
                "known tools: load_skill, search_tools"
            )
    return value


class ToolSelection(BaseModel):
    """Per-request dynamic MCP tool selection and optional search meta-tool."""

    mode: Literal["off", "lexical", "embedding", "hybrid"] = "off"
    top_k: int = 6
    min_similarity: float = 0.0
    always_include: list[str] = Field(default_factory=list)
    meta_tool: bool = False
    meta_tool_k: int = 8

    @field_validator("top_k", "meta_tool_k")
    @classmethod
    def _validate_positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("must be >= 1")
        return value

    @field_validator("min_similarity")
    @classmethod
    def _validate_similarity(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("must be a finite number")
        return value

    @field_validator("always_include")
    @classmethod
    def _validate_always_include(cls, value: list[str]) -> list[str]:
        return _validate_tool_patterns(value, field_name="always_include") or []


class Execution(BaseModel):
    max_iterations: int = 5
    timeout_seconds: int = 120
    allow_delegation: bool = False
    citations: Literal["inline", "footer", "off"] = "inline"
    tool_protocol: Literal["native", "text_json"] = "native"
    stop_on_duplicate_tool_call: bool = False
    tool_selection: ToolSelection = Field(default_factory=ToolSelection)


class Resources(BaseModel):
    """Typed resource references (Phase 2, D-25/D-26).

    `rag` was folded into MCP, so stale `rag:` keys are ignored for one release.
    """

    model_config = ConfigDict(extra="ignore")

    mcp: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    sandbox: str | None = None
    # Optional per-agent allowlist of `server:tool` glob patterns. None means
    # inherit all tools allowed by the security policy; an explicit empty list
    # denies all tools.
    tools: list[str] | None = None

    @field_validator("tools")
    @classmethod
    def _validate_tools(cls, value: list[str] | None) -> list[str] | None:
        return _validate_tool_patterns(value)


class AgentCard(BaseModel):
    id: str
    kind: str = "generic"
    name: str
    description: str = ""
    enabled: bool = True
    # Only routable agents auto-lift into `agent:<id>` and can be selected
    # directly by the router. Workflow-only agents leave this false.
    routable: bool = False
    activation: Activation = Field(default_factory=Activation)
    prompt: PromptRef = Field(default_factory=PromptRef)
    model: ModelRef = Field(default_factory=ModelRef)
    resources: Resources = Field(default_factory=Resources)
    execution: Execution = Field(default_factory=Execution)

    @property
    def is_routable(self) -> bool:
        """Enabled agents that opted into direct routing."""
        return self.enabled and self.routable


class AgentRegistry:
    """Generic loader over `config/agents/*.yaml` (D-04). No agent ids in code."""

    def __init__(self, cards: list[AgentCard]) -> None:
        self._cards = {card.id: card for card in cards}
        self._routable_cards = [card for card in cards if card.is_routable]
        self._routable = [self._lift(card) for card in self._routable_cards]

    @classmethod
    def from_cards(
        cls,
        cards: list[AgentCard],
        *,
        mcp_registry: "McpRegistry | None" = None,
        skill_registry: "SkillRegistry | None" = None,
        include_disabled: bool = False,
    ) -> "AgentRegistry":
        enabled = [card for card in cards if card.enabled]
        ids = [card.id for card in enabled]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate agent ids")
        for card in enabled:
            cls._validate_execution(card)
        if mcp_registry is not None or skill_registry is not None:
            for card in enabled:
                cls._validate_resources(card, mcp_registry, skill_registry)
        selected = cards if include_disabled else enabled
        return cls(selected)

    @classmethod
    def load(
        cls,
        directory: Path,
        *,
        mcp_registry: "McpRegistry | None" = None,
        skill_registry: "SkillRegistry | None" = None,
        include_disabled: bool = False,
    ) -> "AgentRegistry":
        if not directory.exists():
            return cls([])
        cards: list[AgentCard] = []
        for path in sorted(directory.glob("*.yaml")):
            data = yaml.safe_load(path.read_text()) or {}
            cards.append(AgentCard.model_validate(data))
        return cls.from_cards(
            cards,
            mcp_registry=mcp_registry,
            skill_registry=skill_registry,
            include_disabled=include_disabled,
        )

    @staticmethod
    def _validate_execution(card: AgentCard) -> None:
        if card.execution.max_iterations < 1:
            raise ValueError(
                f"agent {card.id!r} has invalid max_iterations={card.execution.max_iterations}"
            )
        if card.execution.timeout_seconds <= 0:
            raise ValueError(
                f"agent {card.id!r} has invalid timeout_seconds={card.execution.timeout_seconds}"
            )

    @staticmethod
    def _validate_resources(
        card: AgentCard,
        mcp_registry: "McpRegistry | None",
        skill_registry: "SkillRegistry | None",
    ) -> None:
        # Fail closed: every referenced id must exist and be enabled (the
        # registries are enabled-only, so presence is the check).
        missing: list[str] = []
        if mcp_registry is not None:
            missing.extend(
                f"mcp:{mid}" for mid in card.resources.mcp if mcp_registry.get(mid) is None
            )
        if skill_registry is not None:
            missing.extend(
                f"skills:{sid}"
                for sid in card.resources.skills
                if skill_registry.get(sid) is None
            )
        if mcp_registry is not None:
            for pattern in [
                *(card.resources.tools or []),
                *card.execution.tool_selection.always_include,
            ]:
                server = pattern.split(":", 1)[0]
                if any(char in server for char in "*?["):
                    continue
                if server in {"sandbox", "brass"}:
                    continue
                if mcp_registry.get(server) is None:
                    missing.append(f"tools:{pattern}")
        if missing:
            refs = ", ".join(missing)
            raise ValueError(f"agent {card.id!r} references unknown/disabled resources: {refs}")

    @staticmethod
    def _lift(card: AgentCard) -> dict[str, Any]:
        # Routable agent auto-lift into a single-node workflow (D-10/D-46).
        # View only, not stored.
        return {"id": f"agent:{card.id}", "source": "auto", "agent_id": card.id}

    def get(self, agent_id: str) -> AgentCard | None:
        return self._cards.get(agent_id)

    def all(self) -> list[AgentCard]:
        return list(self._cards.values())

    def routable_cards(self) -> list[AgentCard]:
        return list(self._routable_cards)

    def routable(self) -> list[dict[str, Any]]:
        return list(self._routable)
