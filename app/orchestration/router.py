"""Routing: explicit -> rule trigger -> vector match -> sticky -> fallback.

Only ``routable: true`` agents are auto-lifted into single-node workflows under
``agent:<id>``; workflow-only agents remain usable as workflow node refs but are
never selected directly. Explicit workflow cards are routable multi-agent units.
Multi-agent workflows require a complexity signal and confidence above
``ABS_MIN`` (D-21).
"""

import logging
import re
from dataclasses import dataclass
from typing import Any

from ..agents.registry import AgentCard, AgentRegistry
from ..config import RoutingSettings
from ..services.embeddings import Embeddings
from .index import EmbeddingIndex
from .workflows import (
    WorkflowCard,
    WorkflowRegistry,
    WorkflowRegistryManager,
    resolve_workflow_registry,
)

logger = logging.getLogger(__name__)

_COMPLEXITY_CUES = re.compile(
    r"\b(?:and then|then|step[- ]by[- ]step|multi[- ]step|end[- ]to[- ]end|workflow|"
    r"orchestrate|coordinate|postmortem|root cause|remediation|playbook|"
    r"analy[sz]e and|plan and|compare and|research and|implement and|investigate and|"
    r"followed by)\b",
    re.IGNORECASE,
)
_CONJUNCTION = re.compile(r"\b(?:and|also|plus)\b|[;\n]", re.IGNORECASE)


def _text(messages: list[dict[str, Any]]) -> str:
    return " ".join(str(m.get("content", "")) for m in messages).lower()


def _latest_user_text(messages: list[dict[str, Any]]) -> str:
    """Only the most recent user turn drives routing (no transcript-wide hits)."""
    for message in reversed(messages):
        if message.get("role") == "user":
            return str(message.get("content", "")).lower()
    return _text(messages)


def _keyword_score(card: AgentCard | WorkflowCard, text: str) -> int:
    """Count whole-word keyword hits (optional plural), not substring hits.

    Substring matching double-counts nested keywords ("write" inside "rewrite",
    "story" inside "history") and false-matches ("pod" inside "podcast").
    """
    score = 0
    for keyword in card.activation.keywords:
        if re.search(rf"\b{re.escape(keyword.lower())}(?:e?s)?\b", text):
            score += 1
    return score


def _priority(card: AgentCard | WorkflowCard) -> int:
    return card.activation.priority


def is_complex_request(
    messages: list[dict[str, Any]],
    registry: AgentRegistry | None = None,
    workflows: WorkflowRegistry | None = None,
) -> bool:
    text = _latest_user_text(messages)
    if _COMPLEXITY_CUES.search(text):
        return True
    if registry is not None and _CONJUNCTION.search(text):
        matched = sum(
            1 for card in registry.routable_cards() if _keyword_score(card, text) > 0
        )
        if matched >= 2:
            return True
    if workflows is not None:
        for card in workflows.all():
            if _keyword_score(card, text) > 0 and _CONJUNCTION.search(text):
                return True
    return False


def _resolve_targets(
    registry: AgentRegistry,
    workflows: WorkflowRegistry | None,
    allowed_agents: set[str] | None,
    allowed_workflows: set[str] | None,
) -> tuple[list[AgentCard], list[WorkflowCard]]:
    agents = [
        card
        for card in registry.routable_cards()
        if allowed_agents is None or card.id in allowed_agents
    ]
    workflow_cards = (
        [
            card
            for card in workflows.all()
            if allowed_workflows is None or card.id in allowed_workflows
        ]
        if workflows is not None
        else []
    )
    return agents, workflow_cards


def _explicit_choice(
    registry: AgentRegistry,
    workflows: WorkflowRegistry | None,
    explicit_agent_id: str | None,
    explicit_workflow_id: str | None,
    allowed_agents: set[str] | None,
    allowed_workflows: set[str] | None,
) -> tuple[str, str] | None:
    if explicit_workflow_id and workflows is not None:
        workflow_card = workflows.get(explicit_workflow_id)
        if workflow_card is not None and (
            allowed_workflows is None or workflow_card.id in allowed_workflows
        ):
            return "workflow", workflow_card.id
    if explicit_agent_id:
        agent_card = registry.get(explicit_agent_id)
        if agent_card is not None and agent_card.is_routable and (
            allowed_agents is None or agent_card.id in allowed_agents
        ):
            return "agent", agent_card.id
        if workflows is not None:
            workflow = workflows.get(explicit_agent_id)
            if workflow is not None and (
                allowed_workflows is None or workflow.id in allowed_workflows
            ):
                return "workflow", workflow.id
    return None


def _rule_choice(
    messages: list[dict[str, Any]],
    registry: AgentRegistry,
    workflows: WorkflowRegistry | None,
    *,
    allowed_agents: set[str] | None,
    allowed_workflows: set[str] | None,
    abs_min: float = 0.0,
) -> tuple[str, str, float] | None:
    text = _latest_user_text(messages)
    agents, workflow_cards = _resolve_targets(
        registry, workflows, allowed_agents, allowed_workflows
    )

    fallback_id = max(agents, key=_priority).id if agents else None
    scored_agents = sorted(
        ((_keyword_score(card, text), card) for card in agents),
        key=lambda pair: (pair[0], pair[1].id != fallback_id, _priority(pair[1])),
        reverse=True,
    )
    best_agent = scored_agents[0] if scored_agents and scored_agents[0][0] > 0 else None

    best_workflow = None
    if workflow_cards and is_complex_request(messages, registry, workflows):
        scored_workflows = sorted(
            ((_keyword_score(card, text), card) for card in workflow_cards),
            key=lambda pair: (pair[0], _priority(pair[1])),
            reverse=True,
        )
        if scored_workflows[0][0] > 0:
            best_workflow = scored_workflows[0]

    if best_workflow is not None:
        confidence = 0.75
        if confidence > abs_min and (
            best_agent is None or best_workflow[0] >= best_agent[0]
        ):
            return "workflow", best_workflow[1].id, confidence
    if best_agent is not None:
        return "agent", best_agent[1].id, 0.6
    return None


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
        if card is not None and card.is_routable and (
            allowed_agent_ids is None or card.id in allowed_agent_ids
        ):
            return card, "explicit", 1.0

    text = _latest_user_text(messages)
    cards = [
        card
        for card in registry.routable_cards()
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
        for card in registry.routable_cards()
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
    reason: str
    tier: int
    switched: bool
    workflow_id: str | None = None


def _agent_decision(
    agent_id: str | None,
    confidence: float,
    reason: str,
    tier: int,
    switched: bool,
) -> RoutingDecision:
    workflow_id = f"agent:{agent_id}" if agent_id else None
    return RoutingDecision(agent_id, confidence, reason, tier, switched, workflow_id)


def _sticky_target(
    sticky: str | None,
    sticky_workflow: str | None,
    registry: AgentRegistry,
    workflows: WorkflowRegistry | None,
    allowed_agents: set[str] | None,
    allowed_workflows: set[str] | None,
) -> tuple[str, str] | None:
    if sticky_workflow:
        if sticky_workflow.startswith("agent:"):
            sticky = sticky or sticky_workflow.removeprefix("agent:")
        elif workflows is not None:
            workflow_card = workflows.get(sticky_workflow)
            if workflow_card is not None and (
                allowed_workflows is None or workflow_card.id in allowed_workflows
            ):
                return "workflow", workflow_card.id
    if sticky is not None:
        agent_card = registry.get(sticky)
        if agent_card is not None and agent_card.is_routable and (
            allowed_agents is None or agent_card.id in allowed_agents
        ):
            return "agent", agent_card.id
    return None


def select_basic(
    messages: list[dict[str, Any]],
    registry: AgentRegistry,
    workflows: WorkflowRegistry | None = None,
    *,
    explicit_agent_id: str | None = None,
    explicit_workflow_id: str | None = None,
    sticky: str | None = None,
    sticky_workflow: str | None = None,
    allowed_agents: set[str] | None = None,
    allowed_workflows: set[str] | None = None,
    settings: RoutingSettings | None = None,
) -> RoutingDecision:
    settings = settings or RoutingSettings()
    explicit = _explicit_choice(
        registry,
        workflows,
        explicit_agent_id,
        explicit_workflow_id,
        allowed_agents,
        allowed_workflows,
    )
    if explicit is not None:
        kind, target_id = explicit
        if kind == "workflow":
            return RoutingDecision(None, 1.0, "explicit", 0, True, target_id)
        return _agent_decision(target_id, 1.0, "explicit", 0, True)

    sticky_target = _sticky_target(
        sticky,
        sticky_workflow,
        registry,
        workflows,
        allowed_agents,
        allowed_workflows,
    )
    rule = _rule_choice(
        messages,
        registry,
        workflows,
        allowed_agents=allowed_agents,
        allowed_workflows=allowed_workflows,
        abs_min=settings.abs_min,
    )
    if rule is not None:
        kind, target_id, confidence = rule
        if kind == "workflow":
            return RoutingDecision(None, confidence, "keyword", 0, True, target_id)
        switched = sticky_target != ("agent", target_id)
        return _agent_decision(target_id, confidence, "keyword", 0, switched)

    if sticky_target is not None:
        kind, target_id = sticky_target
        if kind == "workflow":
            return RoutingDecision(None, 0.0, "sticky", 0, False, target_id)
        return _agent_decision(target_id, 0.0, "sticky", 0, False)

    agents, workflow_cards = _resolve_targets(
        registry, workflows, allowed_agents, allowed_workflows
    )
    if agents:
        fallback = max(agents, key=_priority)
        return _agent_decision(fallback.id, 0.1, "priority_fallback", 0, True)
    if workflow_cards and is_complex_request(messages, registry, workflows):
        workflow_fallback = max(workflow_cards, key=_priority)
        return RoutingDecision(
            None, 0.1, "priority_fallback", 0, True, workflow_fallback.id
        )
    if workflows is not None and workflow_cards:
        workflow_fallback = max(workflow_cards, key=_priority)
        return RoutingDecision(
            None, 0.1, "priority_fallback", 0, True, workflow_fallback.id
        )
    return RoutingDecision(None, 0.0, "no_agents", 0, False)


class Router:
    def __init__(
        self,
        registry: AgentRegistry,
        embeddings: Embeddings | None,
        index: EmbeddingIndex | None,
        settings: RoutingSettings,
        workflows: WorkflowRegistry | WorkflowRegistryManager | None = None,
    ) -> None:
        self._registry = registry
        self._embeddings = embeddings
        self._index = index
        self._settings = settings
        self._workflows = workflows

    def _workflow_registry(self) -> WorkflowRegistry | None:
        return resolve_workflow_registry(self._workflows)

    async def route(
        self,
        messages: list[dict[str, Any]],
        *,
        explicit: str | None,
        sticky: str | None,
        prior_confidence: float | None = None,
        turns_since_route: int = 0,
        centroid: list[float] | None = None,
        last_status: str | None = None,
        allowed_agents: set[str] | None = None,
        explicit_workflow: str | None = None,
        sticky_workflow: str | None = None,
        allowed_workflows: set[str] | None = None,
    ) -> tuple[RoutingDecision, dict[str, Any]]:
        workflows = self._workflow_registry()
        if not self._settings.enabled:
            return (
                select_basic(
                    messages,
                    self._registry,
                    workflows,
                    explicit_agent_id=explicit,
                    explicit_workflow_id=explicit_workflow,
                    sticky=sticky,
                    sticky_workflow=sticky_workflow,
                    allowed_agents=allowed_agents,
                    allowed_workflows=allowed_workflows,
                    settings=self._settings,
                ),
                {},
            )
        explicit_choice = _explicit_choice(
            self._registry,
            workflows,
            explicit,
            explicit_workflow,
            allowed_agents,
            allowed_workflows,
        )
        if explicit_choice is not None:
            kind, target_id = explicit_choice
            if kind == "workflow":
                switched = target_id != sticky_workflow
                return (
                    RoutingDecision(None, 1.0, "explicit", 0, switched, target_id),
                    {},
                )
            switched = target_id != sticky
            return _agent_decision(target_id, 1.0, "explicit", 0, switched), {}

        sticky_target = _sticky_target(
            sticky,
            sticky_workflow,
            self._registry,
            workflows,
            allowed_agents,
            allowed_workflows,
        )
        rule = _rule_choice(
            messages,
            self._registry,
            workflows,
            allowed_agents=allowed_agents,
            allowed_workflows=allowed_workflows,
            abs_min=self._settings.abs_min,
        )
        if rule is not None:
            kind, target_id, confidence = rule
            if kind == "workflow":
                return (
                    RoutingDecision(None, confidence, "keyword", 0, True, target_id),
                    {},
                )
            switched = sticky_target != ("agent", target_id)
            return _agent_decision(target_id, confidence, "keyword", 0, switched), {}

        vector = await self._vector_choice(
            messages,
            workflows,
            allowed_agents,
            allowed_workflows,
            sticky_target=sticky_target,
        )
        if vector is not None:
            kind, target_id, similarity = vector
            if kind == "workflow":
                return (
                    RoutingDecision(None, similarity, "vector", 1, True, target_id),
                    {},
                )
            switched = sticky_target != ("agent", target_id)
            return _agent_decision(target_id, similarity, "vector", 1, switched), {}

        if sticky_target is not None:
            kind, target_id = sticky_target
            if kind == "workflow":
                return (
                    RoutingDecision(
                        None, prior_confidence or 0.0, "sticky", 0, False, target_id
                    ),
                    {},
                )
            return (
                _agent_decision(
                    target_id, prior_confidence or 0.0, "sticky", 0, False
                ),
                {},
            )

        agents, workflow_cards = _resolve_targets(
            self._registry, workflows, allowed_agents, allowed_workflows
        )
        if agents:
            fallback = max(agents, key=_priority)
            return _agent_decision(fallback.id, 0.1, "priority_fallback", 0, True), {}
        if workflow_cards:
            workflow_fallback = max(workflow_cards, key=_priority)
            return (
                RoutingDecision(
                    None, 0.1, "priority_fallback", 0, True, workflow_fallback.id
                ),
                {},
            )
        return RoutingDecision(None, 0.0, "no_agents", 0, False), {}

    async def _vector_choice(
        self,
        messages: list[dict[str, Any]],
        workflows: WorkflowRegistry | None,
        allowed_agents: set[str] | None = None,
        allowed_workflows: set[str] | None = None,
        *,
        sticky_target: tuple[str, str] | None = None,
    ) -> tuple[str, str, float] | None:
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
        complex_request = is_complex_request(messages, self._registry, workflows)
        for hit in hits:
            if hit.similarity < self._settings.sim_threshold:
                return None
            if hit.workflow_id.startswith("agent:"):
                agent_id = hit.workflow_id.removeprefix("agent:")
                agent_card = self._registry.get(agent_id)
                if agent_card is None or not agent_card.is_routable:
                    continue
                if allowed_agents is not None and agent_id not in allowed_agents:
                    continue
                return ("agent", agent_id, hit.similarity)
            if workflows is None:
                continue
            card = workflows.get(hit.workflow_id)
            if card is None:
                continue
            if allowed_workflows is not None and card.id not in allowed_workflows:
                continue
            if not complex_request or hit.similarity <= self._settings.abs_min:
                continue
            return ("workflow", card.id, hit.similarity)
        return None
