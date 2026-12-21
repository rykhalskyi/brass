import asyncio

from app.agents.registry import AgentCard, AgentRegistry
from app.config import get_settings
from app.orchestration.graph import build_graph
from app.registries.mcp_registry import AuthRef, McpRegistry, McpServer
from app.registries.skill_registry import SkillRegistry
from app.security.policy import AccessRule, Authorizer, SecurityPolicy


class FakeAgent:
    def __init__(self, card: AgentCard, bundle=None) -> None:
        self.card = card
        self.bundle = bundle

    async def run(self, messages):
        return {
            "agent_id": self.card.id,
            "output": "fake reply",
            "status": "ok",
            "usage": {"completion_tokens": 1},
        }

    async def astream_chunks(self, messages):
        for token in ("fake", " reply"):
            yield {
                "id": "chatcmpl-fake",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {"content": token}}],
            }


class SlowAgent(FakeAgent):
    async def run(self, messages):
        await asyncio.sleep(1)
        return await super().run(messages)


class CitationAgent(FakeAgent):
    citations = [
        {
            "id": "S1",
            "server": "ragatool",
            "tool": "query_collection",
            "document_id": "doc-1",
            "title": "doc.md",
            "source": "doc.md",
            "url": None,
            "metadata": {"chunk": 0},
        }
    ]

    async def run(self, messages):
        result = await super().run(messages)
        result["citations"] = self.citations
        return result


class CitationFactory:
    def __init__(self) -> None:
        self.last_bundle = None

    def build(self, card: AgentCard, bundle=None, **kwargs) -> CitationAgent:
        self.last_bundle = bundle
        return CitationAgent(card, bundle)


class SlowFactory:
    def build(self, card: AgentCard, bundle=None, **kwargs) -> SlowAgent:
        return SlowAgent(card, bundle)


class FakeFactory:
    def __init__(self) -> None:
        self.last_bundle = None

    def build(self, card: AgentCard, bundle=None, **kwargs) -> FakeAgent:
        self.last_bundle = bundle
        return FakeAgent(card, bundle)


def _load_registries():
    settings = get_settings()
    # Decoupled from deployment config: only the ids the agent cards reference.
    mcp = McpRegistry(
        [
            McpServer(
                id="ragatool",
                name="Ragatool",
                transport="streamable-http",
                endpoint="http://ragatool/mcp",
            ),
            McpServer(
                id="pullini",
                name="Pullini",
                transport="stdio",
                command="pullini-mcp",
                auth=AuthRef(token_env="PULLINI_MCP_TOKEN", env_name="PULLINI_TOKEN"),
            ),
        ]
    )
    skills = SkillRegistry.load(settings.registries_dir / "skills.yaml", settings.config_dir)
    return mcp, skills


def _graph(registry, factory):
    mcp, skills = _load_registries()
    return build_graph(registry, factory, mcp_registry=mcp, skill_registry=skills)


async def test_graph_routes_explicit_agent():
    registry = AgentRegistry.load(get_settings().agents_dir)
    graph = _graph(registry, FakeFactory())

    result = await graph.ainvoke(
        {
            "request_id": "req-1",
            "conversation_id": "conv-1",
            "messages": [{"role": "user", "content": "hello"}],
            "explicit_agent_id": "general_assistant",
        },
        config={"configurable": {"thread_id": "conv-1"}},
    )

    assert result["route"]["reason"] == "explicit"
    assert result["agent_id"] == "general_assistant"
    assert result["final"] == "fake reply"
    assert result["status"] == "ok"
    assert result["agent_results"][0]["usage"] == {"completion_tokens": 1}


async def test_graph_falls_back_to_priority_agent():
    registry = AgentRegistry.load(get_settings().agents_dir)
    graph = _graph(registry, FakeFactory())

    result = await graph.ainvoke(
        {
            "request_id": "req-2",
            "conversation_id": "conv-2",
            "messages": [{"role": "user", "content": "hello there"}],
        },
        config={"configurable": {"thread_id": "conv-2"}},
    )

    assert result["route"]["reason"] == "priority_fallback"
    assert result["agent_id"] == "general_assistant"
    assert result["final"] == "fake reply"


async def test_graph_streams_custom_chunks_and_persists_state():
    registry = AgentRegistry.load(get_settings().agents_dir)
    graph = _graph(registry, FakeFactory())
    config = {"configurable": {"thread_id": "conv-3"}}

    chunks = [
        chunk
        async for chunk in graph.astream(
            {
                "request_id": "req-3",
                "conversation_id": "conv-3",
                "stream": True,
                "messages": [{"role": "user", "content": "hello there"}],
            },
            config=config,
            stream_mode="custom",
        )
    ]

    streamed = "".join(
        c["choices"][0]["delta"]["content"] for c in chunks if c.get("choices")
    )
    assert streamed == "fake reply"

    state = await graph.aget_state(config)
    assert state.values["final"] == "fake reply"
    assert state.values["route"]["reason"] == "priority_fallback"
    assert state.values["agent_results"][-1]["usage"] == {}


async def test_graph_stream_keeps_tool_progress_status_until_finish():
    class ProgressAgent(FakeAgent):
        def __init__(self, card, bundle, callback):
            super().__init__(card, bundle)
            self.callback = callback

        async def astream_chunks(self, messages):
            if self.callback is not None:
                self.callback("tool_started", "reading `/workspace/repo/a.py`")
            async for chunk in super().astream_chunks(messages):
                yield chunk

    class ProgressFactory(FakeFactory):
        def build(self, card, bundle=None, **kwargs):
            return ProgressAgent(card, bundle, kwargs.get("progress_callback"))

    registry = AgentRegistry.load(get_settings().agents_dir)
    graph = _graph(registry, ProgressFactory())
    chunks = [
        chunk
        async for chunk in graph.astream(
            {
                "request_id": "req-progress-agent",
                "conversation_id": "conv-progress-agent",
                "stream": True,
                "messages": [{"role": "user", "content": "hello"}],
                "explicit_agent_id": "general_assistant",
            },
            config={"configurable": {"thread_id": "conv-progress-agent"}},
            stream_mode="custom",
        )
    ]
    streamed = "".join(
        (chunk["choices"][0]["delta"] or {}).get("content") or ""
        for chunk in chunks
        if chunk.get("choices")
    )
    assert streamed == (
        "> **General Assistant** reading `/workspace/repo/a.py`\nfake reply"
    )
    statuses = [
        chunk["brass_status"]
        for chunk in chunks
        if isinstance(chunk, dict) and isinstance(chunk.get("brass_status"), dict)
    ]
    assert [status["description"] for status in statuses] == [
        "Agent General Assistant: reading /workspace/repo/a.py",
        "Agent General Assistant finished",
    ]


async def test_graph_resolves_agent_resources_into_bundle():
    settings = get_settings()
    mcp, skills = _load_registries()
    registry = AgentRegistry.load(settings.agents_dir, mcp_registry=mcp, skill_registry=skills)
    factory = FakeFactory()
    graph = build_graph(registry, factory, mcp_registry=mcp, skill_registry=skills)

    result = await graph.ainvoke(
        {
            "request_id": "req-4",
            "conversation_id": "conv-4",
            "messages": [{"role": "user", "content": "pod is crash-looping"}],
            "explicit_agent_id": "infrastructure_expert",
        },
        config={"configurable": {"thread_id": "conv-4"}},
    )

    assert result["agent_id"] == "infrastructure_expert"
    assert factory.last_bundle is not None
    assert factory.last_bundle.agent_id == "infrastructure_expert"
    assert [skill.id for skill in factory.last_bundle.skills] == ["k8s-triage"]
    assert [server.id for server in factory.last_bundle.mcp] == ["ragatool", "pullini"]
    assert factory.last_bundle.prompt
    assert factory.last_bundle.model


async def test_graph_carries_citations_into_state():
    registry = AgentRegistry.load(get_settings().agents_dir)
    graph = _graph(registry, CitationFactory())
    config = {"configurable": {"thread_id": "conv-cites"}}

    result = await graph.ainvoke(
        {
            "request_id": "req-cites",
            "conversation_id": "conv-cites",
            "messages": [{"role": "user", "content": "hello"}],
            "explicit_agent_id": "general_assistant",
        },
        config=config,
    )

    assert result["citations"][0]["id"] == "S1"
    assert result["agent_results"][0]["citations"][0]["document_id"] == "doc-1"

    chunks = [
        chunk
        async for chunk in graph.astream(
            {
                "request_id": "req-cites-stream",
                "conversation_id": "conv-cites-stream",
                "stream": True,
                "messages": [{"role": "user", "content": "hello"}],
                "explicit_agent_id": "general_assistant",
            },
            config={"configurable": {"thread_id": "conv-cites-stream"}},
            stream_mode="custom",
        )
    ]
    streamed = "".join(
        c["choices"][0]["delta"]["content"] for c in chunks if c.get("choices")
    )
    assert streamed == "fake reply"
    snapshot = await graph.aget_state(
        {"configurable": {"thread_id": "conv-cites-stream"}}
    )
    assert snapshot.values["citations"][0]["document_id"] == "doc-1"


async def test_graph_times_out_cleanly():
    registry = AgentRegistry.load(get_settings().agents_dir)
    card = registry.get("general_assistant")
    assert card is not None
    card.execution.timeout_seconds = 0
    graph = _graph(registry, SlowFactory())

    result = await graph.ainvoke(
        {
            "request_id": "req-5",
            "conversation_id": "conv-5",
            "messages": [{"role": "user", "content": "hello"}],
            "explicit_agent_id": "general_assistant",
        },
        config={"configurable": {"thread_id": "conv-5"}},
    )

    assert result["status"] == "timeout"
    assert "timed out" in result["final"]


def _authorizer(*, agents: list[str] | None = None) -> Authorizer:
    return Authorizer(
        SecurityPolicy(
            default="deny",
            authenticated=AccessRule(
                agents=list(agents) if agents is not None else ["general_assistant"],
                tools=["*"],
            ),
        )
    )


def _auth_graph(registry, factory, authorizer):
    mcp, skills = _load_registries()
    return build_graph(
        registry,
        factory,
        mcp_registry=mcp,
        skill_registry=skills,
        authorizer=authorizer,
    )


async def test_graph_routes_only_to_authorized_agents():
    settings = get_settings()
    mcp, skills = _load_registries()
    registry = AgentRegistry.load(
        settings.agents_dir, mcp_registry=mcp, skill_registry=skills
    )
    graph = _auth_graph(registry, FakeFactory(), _authorizer())

    result = await graph.ainvoke(
        {
            "request_id": "req-auth-1",
            "conversation_id": "conv-auth-1",
            "messages": [{"role": "user", "content": "kubernetes pod"}],
        },
        config={
            "configurable": {
                "thread_id": "conv-auth-1",
                "user": {"user_id": "alice", "auth_method": "forwarded"},
            }
        },
    )

    assert result["agent_id"] == "general_assistant"
    assert result["status"] == "ok"


async def test_graph_rejects_explicit_unauthorized_agent():
    settings = get_settings()
    mcp, skills = _load_registries()
    registry = AgentRegistry.load(
        settings.agents_dir, mcp_registry=mcp, skill_registry=skills
    )
    graph = _auth_graph(registry, FakeFactory(), _authorizer())

    result = await graph.ainvoke(
        {
            "request_id": "req-auth-2",
            "conversation_id": "conv-auth-2",
            "messages": [{"role": "user", "content": "hello"}],
            "explicit_agent_id": "infrastructure_expert",
        },
        config={
            "configurable": {
                "thread_id": "conv-auth-2",
                "user": {"user_id": "alice", "auth_method": "forwarded"},
            }
        },
    )

    assert result["status"] == "forbidden"
    assert result["route"]["reason"] == "forbidden"
    assert "not authorized" in result["final"]


async def test_graph_passes_identity_and_context_to_agent_factory():
    settings = get_settings()
    mcp, skills = _load_registries()
    registry = AgentRegistry.load(
        settings.agents_dir, mcp_registry=mcp, skill_registry=skills
    )
    authorizer = _authorizer()

    class ContextFactory(FakeFactory):
        def __init__(self) -> None:
            super().__init__()
            self.kwargs: dict = {}

        def build(self, card, bundle=None, **kwargs):
            self.kwargs = kwargs
            return super().build(card, bundle)

    factory = ContextFactory()
    graph = _auth_graph(registry, factory, authorizer)

    await graph.ainvoke(
        {
            "request_id": "req-auth-3",
            "conversation_id": "conv-auth-3",
            "messages": [{"role": "user", "content": "hello"}],
            "explicit_agent_id": "general_assistant",
        },
        config={
            "configurable": {
                "thread_id": "conv-auth-3",
                "user": {
                    "user_id": "alice",
                    "role": "user",
                    "auth_method": "forwarded",
                },
            }
        },
    )

    assert factory.kwargs["user"].user_id == "alice"
    assert factory.kwargs["request_id"] == "req-auth-3"
    assert factory.kwargs["conversation_id"] == "conv-auth-3"
    assert factory.kwargs["authorizer"] is authorizer
