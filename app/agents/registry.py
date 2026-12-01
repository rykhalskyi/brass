from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field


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


class Execution(BaseModel):
    max_iterations: int = 5
    timeout_seconds: int = 120
    allow_delegation: bool = False


class AgentCard(BaseModel):
    id: str
    kind: str = "generic"
    name: str
    description: str = ""
    enabled: bool = True
    activation: Activation = Field(default_factory=Activation)
    prompt: PromptRef = Field(default_factory=PromptRef)
    model: ModelRef = Field(default_factory=ModelRef)
    resources: dict[str, Any] = Field(default_factory=dict)
    execution: Execution = Field(default_factory=Execution)


class AgentRegistry:
    """Generic loader over `config/agents/*.yaml` (D-04). No agent ids in code."""

    def __init__(self, cards: list[AgentCard]) -> None:
        self._cards = {card.id: card for card in cards}
        self._routable = [self._lift(card) for card in cards]

    @classmethod
    def load(cls, directory: Path) -> "AgentRegistry":
        if not directory.exists():
            return cls([])
        cards: list[AgentCard] = []
        for path in sorted(directory.glob("*.yaml")):
            data = yaml.safe_load(path.read_text()) or {}
            cards.append(AgentCard.model_validate(data))
        enabled = [card for card in cards if card.enabled]
        ids = [card.id for card in enabled]
        if len(ids) != len(set(ids)):
            raise ValueError(f"duplicate agent ids in {directory}")
        return cls(enabled)

    @staticmethod
    def _lift(card: AgentCard) -> dict[str, Any]:
        # Agent auto-lift into a single-node workflow (D-10). View only, not stored.
        return {"id": f"agent:{card.id}", "source": "auto", "agent_id": card.id}

    def get(self, agent_id: str) -> AgentCard | None:
        return self._cards.get(agent_id)

    def all(self) -> list[AgentCard]:
        return list(self._cards.values())

    def routable(self) -> list[dict[str, Any]]:
        return list(self._routable)
