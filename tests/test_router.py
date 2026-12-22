from app.agents.registry import AgentCard, AgentRegistry
from app.config import RoutingSettings, get_settings
from app.orchestration.index import InMemoryIndex, VectorHit, index_registry
from app.orchestration.router import Router, is_complex_request, select_agent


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


def _mixed_registry() -> AgentRegistry:
    return AgentRegistry(
        [
            AgentCard(id="general", name="General", routable=True, activation={"priority": 1}),
            AgentCard(
                id="worker",
                name="Worker",
                activation={"keywords": ["deploy", "worker"], "priority": 99},
            ),
        ]
    )


def test_routable_false_agent_ignored_by_explicit_and_keyword_selection():
    registry = _mixed_registry()
    card, decision = select_agent(
        _messages(("user", "deploy worker")),
        registry,
        explicit_agent_id="worker",
    )
    assert card is not None
    assert card.id == "general"
    assert decision["reason"] == "priority_fallback"


async def test_routable_false_agent_ignored_by_router_and_sticky():
    registry = _mixed_registry()
    router = Router(registry, None, None, _settings())

    decision, _ = await router.route(
        _messages(("user", "deploy worker")),
        explicit="worker",
        sticky="worker",
    )

    assert decision.agent_id == "general"
    assert decision.reason == "priority_fallback"


async def test_routable_false_agent_ignored_by_vector_choice():
    registry = _mixed_registry()
    router = Router(
        registry,
        _StubEmbeddings(),
        _StubIndex([VectorHit("agent:worker", 0.99)]),
        _settings(),
    )

    decision, _ = await router.route(
        _messages(("user", "hello")), explicit=None, sticky=None
    )

    assert decision.agent_id == "general"
    assert decision.reason == "priority_fallback"


async def test_index_registry_embeds_only_routable_agents():
    class _RecordingEmbeddings:
        def __init__(self) -> None:
            self.documents: list[str] = []

        async def embed_documents(self, texts: list[str]) -> list[list[float]]:
            self.documents = list(texts)
            return [[1.0] for _ in texts]

    embeddings = _RecordingEmbeddings()
    index = InMemoryIndex(embeddings)
    await index_registry(_mixed_registry(), embeddings, index)

    assert len(index) == 1
    assert len(embeddings.documents) == 1
    assert "General" in embeddings.documents[0]


def test_routable_false_agents_do_not_trigger_complexity_gate():
    registry = AgentRegistry(
        [
            AgentCard(
                id="worker_a",
                name="Worker A",
                activation={"keywords": ["deploy"]},
            ),
            AgentCard(
                id="worker_b",
                name="Worker B",
                activation={"keywords": ["worker"]},
            ),
        ]
    )
    assert (
        is_complex_request(
            _messages(("user", "deploy and worker")),
            registry,
        )
        is False
    )
