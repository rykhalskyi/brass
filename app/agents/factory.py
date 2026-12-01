"""Agent factory: instantiate an implementation by `card.kind` (D-01).

The kernel knows the fixed set of kinds, never specific agent ids.
"""

from openai import AsyncOpenAI

from .generic import GenericAgent
from .registry import AgentCard


class AgentFactory:
    def __init__(self, client: AsyncOpenAI) -> None:
        self._client = client

    def build(self, card: AgentCard):
        if card.kind == "generic":
            return GenericAgent(card, self._client)
        raise ValueError(f"unsupported agent kind: {card.kind!r}")
