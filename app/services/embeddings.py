"""Embeddings via LiteLLM `/v1/embeddings` (Phase A, D-17/D-20).

The embedding backend is the dedicated llama.cpp bge-m3 server exposed as the
LiteLLM alias ``embedding-default`` (1024-dim, CLS pooling, no prefixes).
"""

import math
from collections.abc import Sequence

from openai import AsyncOpenAI

from ..config import RoutingSettings
from .tracing import generation

_BATCH_SIZE = 32


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Cosine similarity of two equal-length vectors."""
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class EmbeddingDimensionError(RuntimeError):
    """Raised when the alias returns vectors of an unexpected dimension."""


class Embeddings:
    def __init__(self, client: AsyncOpenAI, settings: RoutingSettings) -> None:
        self._client = client
        self._settings = settings

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        prefixed = [f"{self._settings.document_prefix}{text}" for text in texts]
        for start in range(0, len(prefixed), _BATCH_SIZE):
            vectors.extend(await self._embed(prefixed[start : start + _BATCH_SIZE]))
        return vectors

    async def embed_query(self, text: str) -> list[float]:
        vectors = await self._embed([f"{self._settings.query_prefix}{text}"])
        return vectors[0]

    async def _embed(self, inputs: list[str]) -> list[list[float]]:
        if not inputs:
            return []
        model = self._settings.embedding_model
        with generation("embeddings", model=model, input=inputs) as span:
            response = await self._client.embeddings.create(model=model, input=inputs)
            vectors = [list(item.embedding) for item in response.data]
            span.update(metadata={"count": len(vectors)})
        for vector in vectors:
            if len(vector) != self._settings.embedding_dim:
                raise EmbeddingDimensionError(
                    f"expected {self._settings.embedding_dim}-dim embedding from "
                    f"{model!r}, got {len(vector)}"
                )
        return vectors
