"""Lean Phase-1 routing: explicit selection -> keyword rules -> priority fallback.

The hybrid tiers (pgvector similarity, LLM classifier, sticky + drift gate, D-15
knobs) are additive later; this is the walking skeleton.
"""

from typing import Any

from ..agents.registry import AgentCard, AgentRegistry


def _text(messages: list[dict[str, Any]]) -> str:
    return " ".join(str(m.get("content", "")) for m in messages).lower()


def _keyword_score(card: AgentCard, text: str) -> int:
    return sum(1 for kw in card.activation.keywords if kw.lower() in text)


def select_agent(
    messages: list[dict[str, Any]],
    registry: AgentRegistry,
    explicit_agent_id: str | None = None,
) -> tuple[AgentCard | None, dict[str, Any]]:
    if explicit_agent_id:
        card = registry.get(explicit_agent_id)
        if card is not None:
            return card, {"agent_id": card.id, "reason": "explicit", "confidence": 1.0}

    text = _text(messages)
    cards = registry.all()
    if not cards:
        return None, {"agent_id": None, "reason": "no_agents", "confidence": 0.0}

    scored = sorted(
        ((_keyword_score(card, text), card) for card in cards),
        key=lambda pair: (pair[0], pair[1].activation.priority),
        reverse=True,
    )
    best_score, best = scored[0]
    if best_score > 0:
        return best, {"agent_id": best.id, "reason": "keyword", "confidence": 0.6}

    fallback = max(cards, key=lambda c: c.activation.priority)
    return fallback, {"agent_id": fallback.id, "reason": "priority_fallback", "confidence": 0.1}
