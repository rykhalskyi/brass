from app.agents.registry import AgentRegistry
from app.config import RoutingSettings, get_settings
from app.orchestration.index import VectorHit
from app.orchestration.router import Router, select_agent


def _registry() -> AgentRegistry:
    return AgentRegistry.load(get_settings().agents_dir)


def _settings(**overrides) -> RoutingSettings:
    return RoutingSettings(_env_file=None, enabled=True, sim_threshold=0.5, **overrides)


class _StubEmbeddings:
    async def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0]


class _StubIndex:
    def __init__(self, hits: list[VectorHit]) -> None:
        self._hits = hits

    def __len__(self) -> int:
        return 1

    async def top_k(self, embedding, k: int) -> list[VectorHit]:
        return self._hits


def _messages(*contents: tuple[str, str]) -> list[dict[str, str]]:
    return [{"role": role, "content": content} for role, content in contents]


async def test_explicit_agent_wins_over_sticky():
    router = Router(_registry(), None, None, _settings())

    decision, _ = await router.route(
        _messages(("user", "kubernetes")),
        explicit="general_assistant",
        sticky="infrastructure_expert",
    )

    assert decision.agent_id == "general_assistant"
    assert decision.reason == "explicit"
    assert decision.tier == 0
    assert decision.switched is True


async def test_keyword_uses_latest_user_turn_only():
    router = Router(_registry(), None, None, _settings())

    decision, _ = await router.route(
        _messages(("user", "kubernetes pod"), ("assistant", "ok"), ("user", "hello")),
        explicit=None,
        sticky=None,
    )

    assert decision.agent_id == "general_assistant"
    assert decision.reason == "priority_fallback"


async def test_keyword_selects_specialist_and_overrides_sticky():
    router = Router(_registry(), None, None, _settings())

    decision, _ = await router.route(
        _messages(("user", "how do I debug a talos pod?")),
        explicit=None,
        sticky="general_assistant",
    )

    assert decision.agent_id == "infrastructure_expert"
    assert decision.reason == "keyword"
    assert decision.switched is True


async def test_vector_hit_above_threshold_selects_specialist():
    router = Router(
        _registry(),
        _StubEmbeddings(),
        _StubIndex([VectorHit("agent:infrastructure_expert", 0.9)]),
        _settings(),
    )

    decision, _ = await router.route(
        _messages(("user", "the node will not schedule my workload")),
        explicit=None,
        sticky=None,
    )

    assert decision.agent_id == "infrastructure_expert"
    assert decision.reason == "vector"
    assert decision.tier == 1
    assert decision.switched is True


async def test_vector_below_threshold_falls_back():
    router = Router(
        _registry(),
        _StubEmbeddings(),
        _StubIndex([VectorHit("agent:infrastructure_expert", 0.2)]),
        _settings(),
    )

    decision, _ = await router.route(
        _messages(("user", "hello there")),
        explicit=None,
        sticky=None,
    )

    assert decision.agent_id == "general_assistant"
    assert decision.reason == "priority_fallback"


async def test_sticky_kept_when_no_signal():
    router = Router(_registry(), None, None, _settings())

    decision, _ = await router.route(
        _messages(("user", "hello there")),
        explicit=None,
        sticky="infrastructure_expert",
    )

    assert decision.agent_id == "infrastructure_expert"
    assert decision.reason == "sticky"
    assert decision.switched is False


async def test_degraded_router_matches_legacy_tier_zero():
    registry = _registry()
    router = Router(registry, None, None, _settings())
    messages = _messages(("user", "how do I debug a talos pod?"))

    decision, _ = await router.route(messages, explicit=None, sticky=None)
    card, legacy = select_agent(messages, registry)

    assert decision.agent_id == card.id
    assert decision.reason == legacy["reason"]


async def test_empty_registry_returns_no_agents():
    router = Router(AgentRegistry([]), None, None, _settings())

    decision, _ = await router.route(_messages(("user", "hello")), explicit=None, sticky=None)

    assert decision.agent_id is None
    assert decision.reason == "no_agents"


async def test_keyword_tie_prefers_specialist_over_fallback():
    router = Router(_registry(), None, None, _settings())

    decision, _ = await router.route(
        _messages(("user", "explain the pod crash")), explicit=None, sticky=None
    )

    assert decision.agent_id == "infrastructure_expert"
    assert decision.reason == "keyword"


async def test_keyword_matches_whole_words_not_substrings():
    router = Router(_registry(), None, None, _settings())

    # "pod" must not match inside "podcast".
    decision, _ = await router.route(
        _messages(("user", "what podcast should I listen to")), explicit=None, sticky=None
    )

    assert decision.agent_id == "general_assistant"
    assert decision.reason == "keyword"


async def test_nested_keywords_are_not_double_counted():
    router = Router(_registry(), None, None, _settings())

    # "rewrite" must not also count as "write"; infra "ingress" then wins the tie.
    decision, _ = await router.route(
        _messages(("user", "how do I rewrite the ingress config")), explicit=None, sticky=None
    )

    assert decision.agent_id == "infrastructure_expert"
    assert decision.reason == "keyword"
