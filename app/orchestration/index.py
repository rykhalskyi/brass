"""Card embedding index for Tier-1 routing (Phase A, D-20).

Phase A is in-memory: card activation texts are embedded once at startup and
matched by cosine similarity. Phase B swaps in a pgvector-backed implementation
of the same ``EmbeddingIndex`` protocol (no caller changes).
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from ..agents.registry import AgentCard, AgentRegistry
from ..services.embeddings import Embeddings
from .workflows import WorkflowCard, WorkflowRegistry


@dataclass(frozen=True)
class VectorHit:
    workflow_id: str
    similarity: float


class EmbeddingIndex(Protocol):
    async def build(self, items: Mapping[str, str]) -> None: ...
    async def top_k(self, embedding: Sequence[float], k: int) -> list[VectorHit]: ...
    def __len__(self) -> int: ...


def activation_text(card: AgentCard | WorkflowCard) -> str:
    return "\n".join(
        [
            card.name or card.id,
            card.activation.description,
            "keywords: " + ", ".join(card.activation.keywords),
            "intents: " + ", ".join(card.activation.intent_categories),
        ]
    )


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class InMemoryIndex:
    def __init__(self, embeddings: Embeddings) -> None:
        self._embeddings = embeddings
        self._vectors: dict[str, list[float]] = {}

    async def build(self, items: Mapping[str, str]) -> None:
        if not items:
            self._vectors = {}
            return
        ids = list(items)
        vectors = await self._embeddings.embed_documents([items[item_id] for item_id in ids])
        self._vectors = dict(zip(ids, vectors, strict=True))

    async def top_k(self, embedding: Sequence[float], k: int) -> list[VectorHit]:
        hits = [
            VectorHit(workflow_id=workflow_id, similarity=_cosine(embedding, vector))
            for workflow_id, vector in self._vectors.items()
        ]
        hits.sort(key=lambda hit: hit.similarity, reverse=True)
        return hits[:k]

    def __len__(self) -> int:
        return len(self._vectors)


async def index_registry(
    registry: AgentRegistry,
    embeddings: Embeddings,
    index: EmbeddingIndex,
    workflows: WorkflowRegistry | None = None,
) -> None:
    """Embed routable agent cards under ``agent:<id>`` and workflows by bare id (D-10)."""
    items = {
        f"agent:{card.id}": activation_text(card)
        for card in registry.routable_cards()
    }
    if workflows is not None:
        items.update({card.id: activation_text(card) for card in workflows.all()})
    await index.build(items)
