"""Phase-A routing: explicit -> keyword -> in-memory vector -> fallback.

The walking-skeleton ``select_agent`` is kept for the legacy/degraded path
(``Router`` absent, e.g. routing disabled). ``Router`` adds Tier 0 (explicit +
keyword on the latest user turn) and a cheap in-memory Tier 1 (embedding
nearest-card). The classifier, pgvector, drift and hysteresis are Phase B
(D-19..D-22).
"""

import logging
import re
from dataclasses import dataclass
from typing import Any

from ..agents.registry import AgentCard, AgentRegistry
from ..config import RoutingSettings
from ..services.embeddings import Embeddings
from .index import EmbeddingIndex

logger = logging.getLogger(__name__)


def _text(messages: list[dict[str, Any]]) -> str:
    return " ".join(str(m.get("content", "")) for m in messages).lower()


def _latest_user_text(messages: list[dict[str, Any]]) -> str:
    """Only the most recent user turn drives routing (no transcript-wide hits)."""
    for message in reversed(messages):
        if message.get("role") == "user":
            return str(message.get("content", "")).lower()
    return _text(messages)


def _keyword_score(card: AgentCard, text: str) -> int:
    """Count whole-word keyword hits (optional plural), not substring hits.

    Substring matching double-counts nested keywords ("write" inside "rewrite",
    "story" inside "history") and false-matches ("pod" inside "podcast").
    """
    score = 0
    for keyword in card.activation.keywords:
        if re.search(rf"\b{re.escape(keyword.lower())}(?:e?s)?\b", text):
            score += 1
    return score


def _priority(card: AgentCard) -> int:
    return card.activation.priority


def select_rules(
    messages: list[dict[str, Any]],
    registry: AgentRegistry,
    explicit_agent_id: str | None = None,
    allowed_agent_ids: set[str] | None = None,
) -> tuple[AgentCard | None, str | None, float]:
    """Tier-0 rules: explicit id, then keywords on the latest user turn.

    ``priority`` is the fallback rank, not keyword specificity, so on a
    keyword-score tie prefer a specialist over the fallback card. Otherwise a
    generic keyword wins infra prompts like "explain the pod crash".
    """
    if explicit_agent_id:
        card = registry.get(explicit_agent_id)
        if card is not None and (
            allowed_agent_ids is None or card.id in allowed_agent_ids
        ):
            return card, "explicit", 1.0

    text = _latest_user_text(messages)
    cards = [
        card
        for card in registry.all()
        if allowed_agent_ids is None or card.id in allowed_agent_ids
    ]
    if not cards:
        return None, None, 0.0
    fallback_id = max(cards, key=_priority).id
    scored = sorted(
        ((_keyword_score(card, text), card) for card in cards),
        key=lambda pair: (pair[0], pair[1].id != fallback_id, _priority(pair[1])),
        reverse=True,
    )
    if scored[0][0] > 0:
        return scored[0][1], "keyword", 0.6
    return None, None, 0.0


def select_agent(
    messages: list[dict[str, Any]],
    registry: AgentRegistry,
    explicit_agent_id: str | None = None,
    allowed_agent_ids: set[str] | None = None,
) -> tuple[AgentCard | None, dict[str, Any]]:
    card, reason, confidence = select_rules(
        messages, registry, explicit_agent_id, allowed_agent_ids
    )
    if card is not None:
        return card, {"agent_id": card.id, "reason": reason, "confidence": confidence}

    cards = [
        card
        for card in registry.all()
        if allowed_agent_ids is None or card.id in allowed_agent_ids
    ]
    if not cards:
        return None, {"agent_id": None, "reason": "no_agents", "confidence": 0.0}

    fallback = max(cards, key=_priority)
    return fallback, {"agent_id": fallback.id, "reason": "priority_fallback", "confidence": 0.1}


@dataclass(frozen=True)
class RoutingDecision:
    agent_id: str | None
    confidence: float
    reason: str  # explicit | keyword | vector | sticky | priority_fallback | no_agents
    tier: int  # 0..1 (Phase B adds 2..3)
    switched: bool


class Router:
    def __init__(
        self,
        registry: AgentRegistry,
        embeddings: Embeddings | None,
        index: EmbeddingIndex | None,
        settings: RoutingSettings,
    ) -> None:
        self._registry = registry
        self._embeddings = embeddings
        self._index = index
        self._settings = settings

    async def route(
        self,
        messages: list[dict[str, Any]],
        *,
        explicit: str | None,
        sticky: str | None,
        prior_confidence: float | None = None,  # Phase B
        turns_since_route: int = 0,  # Phase B
        centroid: list[float] | None = None,  # Phase B
        last_status: str | None = None,  # Phase B
        allowed_agents: set[str] | None = None,
    ) -> tuple[RoutingDecision, dict[str, Any]]:
        if sticky is not None and (
            self._registry.get(sticky) is None
            or (allowed_agents is not None and sticky not in allowed_agents)
        ):
            sticky = None

        card, reason, confidence = select_rules(
            messages, self._registry, explicit, allowed_agents
        )
        if card is not None:
            switched = card.id != sticky
            return RoutingDecision(card.id, confidence, reason or "keyword", 0, switched), {}

        vector = await self._vector_choice(messages, allowed_agents)
        if vector is not None:
            agent_id, similarity = vector
            switched = agent_id != sticky
            return (
                RoutingDecision(agent_id, similarity, "vector", 1, switched),
                {},
            )

        if sticky is not None:
            return (
                RoutingDecision(sticky, prior_confidence or 0.0, "sticky", 0, False),
                {},
            )

        cards = [
            card
            for card in self._registry.all()
            if allowed_agents is None or card.id in allowed_agents
        ]
        if not cards:
            return RoutingDecision(None, 0.0, "no_agents", 0, False), {}

        fallback = max(cards, key=_priority)
        return (
            RoutingDecision(fallback.id, 0.1, "priority_fallback", 0, True),
            {},
        )

    async def _vector_choice(
        self,
        messages: list[dict[str, Any]],
        allowed_agents: set[str] | None = None,
    ) -> tuple[str, float] | None:
        if self._embeddings is None or self._index is None or len(self._index) == 0:
            return None
        try:
            query = await self._embeddings.embed_query(_latest_user_text(messages))
            hits = await self._index.top_k(query, self._settings.k)
        except Exception:
            logger.exception("vector routing unavailable; falling back to rules")
            return None
        if not hits:
            return None
        for hit in hits:
            if hit.similarity < self._settings.sim_threshold:
                return None
            agent_id = hit.workflow_id.removeprefix("agent:")
            if self._registry.get(agent_id) is None:
                continue
            if allowed_agents is not None and agent_id not in allowed_agents:
                continue
            return agent_id, hit.similarity
        return None
