"""Dynamic tool selection over an agent's authorized MCP catalog.

``lexical`` mode is deterministic and in-process (no embedding service call):
the latest user message is matched against tool names, descriptions and argument
names with light stemming, stop-word filtering and field weights. This is the
recommended mode for small local models and CPU-only deployments.

``embedding`` and ``hybrid`` modes remain available as opt-in modes; tool
vectors are embedded lazily and cached by stable signature. On a cold cache they
fall back to lexical ranking and warm vectors in the background so a chat request
never blocks on the embedding backend.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from .embeddings import Embeddings, cosine_similarity

_WORD_RE = re.compile(r"[a-z0-9]+")
_LEXICAL_WEIGHT = 0.15
logger = logging.getLogger(__name__)

# Conversational filler and capability-listing words should not select tools.
_STOPWORDS = frozenset(
    """
    a an the me my you your yours i we our us it its this that these those
    is are was were be been being do does did done have has had having
    can could would should will shall may might must
    what which who whom whose how why when where
    please just then also and or but if of to in on at for with from by as
    any some more most only very so up out about into over not no
    tell give let know need want use using
    mcp tool tools
    don t doesn isn aren wasn weren haven hasn hadn didn won wouldn couldn shouldn
    """.split()
)

# Action verbs stay in the query but carry less weight than content nouns; a
# query made only of action words (for example "list tools") must not select
# arbitrary write tools just because their names start with "add"/"get".
_ACTION_TOKENS = frozenset(
    """
    get list read fetch find search query lookup show display print return retrieve
    add create save store make new write put update edit modify change delete remove
    drop set run call execute open
    """.split()
)

# Small query expansion table for common request phrasing. Avoids an embedding
# model just to map "get all collections" to the list-style tools.
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "all": ("list",),
    "every": ("list",),
    "everything": ("list",),
    "save": ("store", "create"),
    "store": ("save", "create"),
    "read": ("get", "retrieve"),
    "fetch": ("get", "retrieve"),
    "retrieve": ("get",),
}


def _normalize_token(token: str) -> str:
    if len(token) > 4 and token.endswith("ies"):
        return f"{token[:-3]}y"
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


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
    return {_normalize_token(token) for token in _WORD_RE.findall(text.lower())}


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


def _argument_tokens(entry: ToolEntry) -> set[str]:
    schema = entry.input_schema or {}
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict):
        return set()
    return {_normalize_token(str(key).lower()) for key in properties}


def _lexical_score(query: str, entry: ToolEntry) -> float:
    """Weighted token overlap between a user query and one tool.

    Name matches are strongest, description/argument matches weaker, and a
    server-only match (for example every ragatool tool matching "ragatool") is a
    small tie-breaker. Returns 0 when the query has no actionable content token.
    """
    raw_tokens = [_normalize_token(token) for token in _WORD_RE.findall(query.lower())]
    if not raw_tokens:
        return 0.0

    query_weights: dict[str, float] = {}
    has_content = False
    for token in raw_tokens:
        if token in _STOPWORDS:
            continue
        if token in _ACTION_TOKENS:
            query_weights[token] = max(query_weights.get(token, 0.0), 0.5)
        else:
            has_content = True
            query_weights[token] = max(query_weights.get(token, 0.0), 3.0)
    if not has_content:
        return 0.0
    for token in raw_tokens:
        for synonym in _SYNONYMS.get(token, ()):
            weight = 1.0 if synonym in _ACTION_TOKENS else 2.0
            query_weights[synonym] = max(query_weights.get(synonym, 0.0), weight)

    tool_name = entry.name.split("__", 1)[-1]
    name_tokens = _tokens(tool_name)
    description_tokens = _tokens(entry.description) | _argument_tokens(entry)
    server_tokens = _tokens(entry.server)

    weighted = 0.0
    max_possible = sum(query_weights.values())
    for token, weight in query_weights.items():
        if token in name_tokens:
            weighted += weight
        elif token in description_tokens:
            weighted += 0.4 * weight
        elif token in server_tokens:
            weighted += 0.5
    if not weighted or max_possible <= 0.0:
        return 0.0
    return min(1.0, weighted / max_possible)


class ToolSelector:
    """Select relevant MCP tools by lexical matching or optional embeddings."""

    def __init__(self, embeddings: Embeddings | None = None) -> None:
        self._embeddings = embeddings
        self._vectors: dict[str, tuple[str, list[float]]] = {}
        self._lock = asyncio.Lock()
        self._warm_task: asyncio.Task[None] | None = None

    def clear(self) -> None:
        self._vectors.clear()

    def is_warm(self, tools: Sequence[ToolEntry]) -> bool:
        return not self._missing(tools)

    async def warm(self, tools: Sequence[ToolEntry]) -> None:
        await self._ensure_vectors(tools)

    def _missing(self, tools: Sequence[ToolEntry]) -> list[ToolEntry]:
        return [
            entry
            for entry in tools
            if self._vectors.get(entry.name, ("", []))[0] != _signature(entry)
        ]

    def _schedule_warm(self, tools: Sequence[ToolEntry]) -> None:
        if self._warm_task is not None and not self._warm_task.done():
            return
        entries = list(tools)
        task = asyncio.create_task(self._warm_safe(entries))
        self._warm_task = task
        task.add_done_callback(self._finish_warm)

    async def _warm_safe(self, tools: Sequence[ToolEntry]) -> None:
        try:
            await self._ensure_vectors(tools)
        except Exception as exc:  # noqa: BLE001 - background warmup must not crash
            logger.warning(
                "tool embedding warmup failed: %s: %s",
                type(exc).__name__,
                exc,
            )

    def _finish_warm(self, task: asyncio.Task[None]) -> None:
        if self._warm_task is task:
            self._warm_task = None
        if not task.cancelled():
            task.exception()

    def _lexical_hits(
        self,
        query: str,
        tools: Sequence[ToolEntry],
        *,
        top_k: int,
        min_similarity: float,
    ) -> list[ToolSelectionHit]:
        hits: list[ToolSelectionHit] = []
        for entry in tools:
            score = _lexical_score(query, entry)
            # A zero score means no meaningful token matched; never fill top_k
            # with arbitrary tools (the old min_similarity=0 behavior).
            if score <= 0.0 or score < min_similarity:
                continue
            hits.append(ToolSelectionHit(entry=entry, score=score, similarity=0.0))
        hits.sort(key=lambda hit: (-hit.score, hit.entry.name))
        return hits[: max(0, top_k)]

    async def select(
        self,
        query: str,
        tools: Sequence[ToolEntry],
        *,
        mode: Literal["lexical", "embedding", "hybrid"] = "lexical",
        top_k: int,
        min_similarity: float = 0.0,
    ) -> list[ToolSelectionHit]:
        if not tools:
            return []
        if mode == "lexical":
            return self._lexical_hits(
                query,
                tools,
                top_k=top_k,
                min_similarity=min_similarity,
            )
        if self._embeddings is None:
            raise ToolSelectionUnavailable("embeddings are not configured")
        if self._missing(tools):
            # Never block a chat request on cold tool-vector embedding: on CPU
            # bge-m3 needs ~45s for the full catalog. Use lexical ranking now and
            # warm the vector cache in the background for subsequent requests.
            self._schedule_warm(tools)
            return self._lexical_hits(
                query,
                tools,
                top_k=top_k,
                min_similarity=min_similarity,
            )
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
        mode: Literal["lexical", "embedding", "hybrid"] = "lexical",
    ) -> list[ToolSelectionHit]:
        return await self.select(
            query,
            tools,
            mode=mode,
            top_k=limit,
            min_similarity=0.0,
        )

    async def _ensure_vectors(self, tools: Sequence[ToolEntry]) -> None:
        if self._embeddings is None:
            raise ToolSelectionUnavailable("embeddings are not configured")
        missing = self._missing(tools)
        if not missing:
            return
        async with self._lock:
            missing = self._missing(tools)
            if not missing:
                return
            vectors = await self._embeddings.embed_documents(
                [_entry_text(entry) for entry in missing]
            )
            for entry, vector in zip(missing, vectors, strict=True):
                self._vectors[entry.name] = (_signature(entry), vector)
