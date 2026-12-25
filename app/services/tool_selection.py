"""Dynamic tool selection (tool RAG) over an agent's authorized MCP catalog.

Tools are embedded once (lazily) from their server/name/description/argument
names and cached by a stable signature. At request time the latest user message
is compared against those vectors; ``hybrid`` mode adds a small lexical overlap
boost so short prompts and server/tool names still match well.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from .embeddings import Embeddings, cosine_similarity

_WORD_RE = re.compile(r"[a-z0-9]+")
_LEXICAL_WEIGHT = 0.15


class ToolSelectionUnavailable(RuntimeError):
    """Raised when embeddings are not configured for tool selection."""


@dataclass(frozen=True)
class ToolEntry:
    name: str
    server_id: str | None
    description: str
    input_schema: dict[str, Any]

    @property
    def server(self) -> str:
        return self.server_id or ""


@dataclass(frozen=True)
class ToolSelectionHit:
    entry: ToolEntry
    score: float
    similarity: float


def _tokens(text: str) -> set[str]:
    return set(_WORD_RE.findall(text.lower()))


def _entry_text(entry: ToolEntry) -> str:
    schema = entry.input_schema or {}
    properties = schema.get("properties") if isinstance(schema, dict) else None
    args = sorted(str(key) for key in properties) if isinstance(properties, dict) else []
    lines = [
        f"server: {entry.server}",
        f"tool: {entry.name}",
        f"description: {entry.description}",
    ]
    if args:
        lines.append("arguments: " + ", ".join(args))
    return "\n".join(lines)


def _signature(entry: ToolEntry) -> str:
    payload = json.dumps(
        {
            "server": entry.server_id,
            "name": entry.name,
            "description": entry.description,
            "schema": entry.input_schema,
        },
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _lexical_score(query: str, entry: ToolEntry) -> float:
    query_tokens = _tokens(query)
    if not query_tokens:
        return 0.0
    name_tokens = _tokens(f"{entry.server} {entry.name}")
    description_tokens = _tokens(f"{entry.description} {_entry_text(entry)}")
    weighted = 0.0
    for token in query_tokens:
        if token in name_tokens:
            weighted += 2.0
        elif token in description_tokens:
            weighted += 1.0
    return min(1.0, weighted / len(query_tokens))


class ToolSelector:
    """Select relevant MCP tools by embedding similarity with optional lexical boost."""

    def __init__(self, embeddings: Embeddings | None = None) -> None:
        self._embeddings = embeddings
        self._vectors: dict[str, tuple[str, list[float]]] = {}
        self._lock = asyncio.Lock()

    def clear(self) -> None:
        self._vectors.clear()

    async def select(
        self,
        query: str,
        tools: Sequence[ToolEntry],
        *,
        mode: Literal["embedding", "hybrid"] = "hybrid",
        top_k: int,
        min_similarity: float = 0.0,
    ) -> list[ToolSelectionHit]:
        if not tools:
            return []
        if self._embeddings is None:
            raise ToolSelectionUnavailable("embeddings are not configured")
        query_vector = await self._embeddings.embed_query(query)
        await self._ensure_vectors(tools)
        hits: list[ToolSelectionHit] = []
        for entry in tools:
            vector = self._vectors[entry.name][1]
            similarity = cosine_similarity(query_vector, vector)
            score = similarity
            if mode == "hybrid":
                score += _LEXICAL_WEIGHT * _lexical_score(query, entry)
            if score < min_similarity:
                continue
            hits.append(
                ToolSelectionHit(entry=entry, score=score, similarity=similarity)
            )
        hits.sort(key=lambda hit: (-hit.score, hit.entry.name))
        return hits[: max(0, top_k)]

    async def search(
        self,
        query: str,
        tools: Sequence[ToolEntry],
        *,
        limit: int,
    ) -> list[ToolSelectionHit]:
        return await self.select(
            query,
            tools,
            mode="hybrid",
            top_k=limit,
            min_similarity=0.0,
        )

    async def _ensure_vectors(self, tools: Sequence[ToolEntry]) -> None:
        if self._embeddings is None:
            raise ToolSelectionUnavailable("embeddings are not configured")
        missing = [
            entry
            for entry in tools
            if self._vectors.get(entry.name, ("", []))[0] != _signature(entry)
        ]
        if not missing:
            return
        async with self._lock:
            missing = [
                entry
                for entry in tools
                if self._vectors.get(entry.name, ("", []))[0] != _signature(entry)
            ]
            if not missing:
                return
            vectors = await self._embeddings.embed_documents(
                [_entry_text(entry) for entry in missing]
            )
            for entry, vector in zip(missing, vectors, strict=True):
                self._vectors[entry.name] = (_signature(entry), vector)
