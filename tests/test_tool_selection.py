import asyncio

import pytest

from app.agents.registry import AgentCard
from app.services.tool_selection import (
    ToolEntry,
    ToolSelectionUnavailable,
    ToolSelector,
)


class _StaticEmbeddings:
    def __init__(self, vectors: dict[str, list[float]]) -> None:
        self.vectors = vectors
        self.document_calls = 0
        self.query_calls = 0
        self.document_texts: list[list[str]] = []

    async def embed_documents(self, texts):
        self.document_calls += 1
        self.document_texts.append(list(texts))
        result = []
        for text in texts:
            lowered = text.lower()
            match = next(
                (vector for key, vector in self.vectors.items() if key in lowered),
                [0.0, 0.0, 1.0],
            )
            result.append(match)
        return result

    async def embed_query(self, text):
        self.query_calls += 1
        lowered = text.lower()
        return next(
            (vector for key, vector in self.vectors.items() if key in lowered),
            [0.0, 0.0, 1.0],
        )


def _entry(name: str, description: str, *, server: str = "ragatool") -> ToolEntry:
    return ToolEntry(
        name=f"{server}__{name}",
        server_id=server,
        description=description,
        input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
    )


@pytest.mark.asyncio
async def test_select_returns_top_k_by_similarity_and_filters_threshold():
    embeddings = _StaticEmbeddings(
        {"artifact": [1.0, 0.0, 0.0], "wiki": [0.0, 1.0, 0.0], "ping": [0.0, 0.0, 1.0]}
    )
    selector = ToolSelector(embeddings)
    tools = [
        _entry("ping", "Ping service"),
        _entry("get_page", "Read a wiki page"),
        _entry("save_artifact", "Save an artifact"),
    ]
    await selector.warm(tools)
    hits = await selector.select(
        "save an artifact",
        tools,
        mode="embedding",
        top_k=1,
        min_similarity=0.1,
    )
    assert [hit.entry.name for hit in hits] == ["ragatool__save_artifact"]
    assert hits[0].similarity == pytest.approx(1.0)

    no_hits = await selector.select(
        "save an artifact",
        tools,
        mode="embedding",
        top_k=3,
        min_similarity=1.1,
    )
    assert no_hits == []


@pytest.mark.asyncio
async def test_hybrid_lexical_boost_breaks_similarity_tie():
    # Every tool and query gets the same vector, so only lexical overlap can rank.
    embeddings = _StaticEmbeddings({})
    selector = ToolSelector(embeddings)
    tools = [
        _entry("ping", "Ping service"),
        _entry("create_quiz", "Create a quiz for a wiki page"),
        _entry("get_page", "Read a wiki page"),
    ]
    await selector.warm(tools)
    hits = await selector.select(
        "quiz",
        tools,
        mode="hybrid",
        top_k=1,
    )
    assert [hit.entry.name for hit in hits] == ["ragatool__create_quiz"]


@pytest.mark.asyncio
async def test_vectors_are_cached_and_invalidated_by_schema_change():
    embeddings = _StaticEmbeddings({"artifact": [1.0, 0.0, 0.0]})
    selector = ToolSelector(embeddings)
    tools = [_entry("save_artifact", "Save an artifact")]
    await selector.warm(tools)
    await selector.select("artifact", tools, mode="embedding", top_k=1)
    await selector.select("artifact", tools, mode="embedding", top_k=1)
    assert embeddings.document_calls == 1

    changed = [
        ToolEntry(
            name="ragatool__save_artifact",
            server_id="ragatool",
            description="Save an artifact to Pullini",
            input_schema={"type": "object", "properties": {}},
        )
    ]
    await selector.warm(changed)
    await selector.select("artifact", changed, mode="embedding", top_k=1)
    assert embeddings.document_calls == 2

    selector.clear()
    await selector.warm(changed)
    await selector.select("artifact", changed, mode="embedding", top_k=1)
    assert embeddings.document_calls == 3


@pytest.mark.asyncio
async def test_select_without_embeddings_raises_unavailable():
    selector = ToolSelector(None)
    with pytest.raises(ToolSelectionUnavailable):
        await selector.select(
            "artifact",
            [_entry("save_artifact", "Save an artifact")],
            mode="embedding",
            top_k=1,
        )


@pytest.mark.asyncio
async def test_lexical_mode_does_not_call_embeddings():
    embeddings = _StaticEmbeddings({"artifact": [1.0, 0.0, 0.0]})
    selector = ToolSelector(embeddings)
    tools = [_entry("save_artifact", "Save an artifact")]
    hits = await selector.select("save an artifact", tools, mode="lexical", top_k=1)
    assert [hit.entry.name for hit in hits] == ["ragatool__save_artifact"]
    assert embeddings.document_calls == 0
    assert embeddings.query_calls == 0

    no_embeddings = ToolSelector(None)
    hits = await no_embeddings.select(
        "save an artifact", tools, mode="lexical", top_k=1
    )
    assert [hit.entry.name for hit in hits] == ["ragatool__save_artifact"]


@pytest.mark.asyncio
async def test_lexical_ranking_prefers_collection_list():
    selector = ToolSelector(None)
    tools = [
        _entry("health_check", "Returns the server name and a health status."),
        _entry(
            "collection_list",
            "Returns a list of enabled collections with their names, IDs, and descriptions.",
        ),
        _entry("add_to_collection", "Adds a fact to a given collection."),
        _entry("query_collection", "Queries a collection with a given text."),
        _entry("get_table_of_contents", "Retrieves TOC for the collection."),
        _entry("get_single_summary", "Retrieves single summary from a collection."),
        _entry("add_table_of_contents", "Add TOC for the collection."),
        _entry("health_check", "Returns the server name and a health status.", server="pullini"),
    ]
    hits = await selector.select(
        "get all collections from ragatool",
        tools,
        mode="lexical",
        top_k=3,
        min_similarity=0.25,
    )
    assert hits[0].entry.name == "ragatool__collection_list"
    assert "ragatool__health_check" not in {hit.entry.name for hit in hits}


@pytest.mark.asyncio
async def test_lexical_list_tools_query_selects_no_tools():
    selector = ToolSelector(None)
    tools = [
        _entry("collection_list", "Returns a list of enabled collections."),
        _entry("list_artifacts", "List the artifacts owned by the token.", server="pullini"),
    ]
    hits = await selector.select(
        "tell me what mcp tools do you have. just give me a list. don't call tools",
        tools,
        mode="lexical",
        top_k=3,
    )
    assert hits == []


@pytest.mark.asyncio
async def test_lexical_zero_score_is_not_returned_with_zero_min_similarity():
    selector = ToolSelector(None)
    tools = [_entry("health_check", "Returns the server name and a health status.")]
    hits = await selector.select(
        "what is treasure island?",
        tools,
        mode="lexical",
        top_k=3,
        min_similarity=0.0,
    )
    assert hits == []


@pytest.mark.asyncio
async def test_select_empty_tools_does_not_embed():
    embeddings = _StaticEmbeddings({})
    selector = ToolSelector(embeddings)
    assert await selector.select("anything", [], mode="hybrid", top_k=3) == []
    assert embeddings.document_calls == 0


@pytest.mark.asyncio
async def test_cold_select_uses_lexical_fallback_and_warms_in_background():
    embeddings = _StaticEmbeddings(
        {
            "artifact": [1.0, 0.0, 0.0],
            "wiki": [0.0, 1.0, 0.0],
            "ping": [0.0, 0.0, 1.0],
        }
    )
    selector = ToolSelector(embeddings)
    tools = [
        _entry("ping", "Ping service"),
        _entry("create_quiz", "Create a quiz for a wiki page"),
        _entry("save_artifact", "Save an artifact"),
    ]

    # Cold cache must not block on embedding documents for the request.
    hits = await selector.select("create a quiz", tools, mode="hybrid", top_k=1)
    assert [hit.entry.name for hit in hits] == ["ragatool__create_quiz"]
    assert embeddings.document_calls == 0
    assert embeddings.query_calls == 0

    # The background task warms vectors for subsequent requests.
    for _ in range(3):
        await asyncio.sleep(0)
    assert embeddings.document_calls == 1
    assert selector.is_warm(tools)

    warm_hits = await selector.select(
        "save an artifact", tools, mode="hybrid", top_k=1
    )
    assert [hit.entry.name for hit in warm_hits] == ["ragatool__save_artifact"]
    assert embeddings.query_calls == 1


def test_tool_selection_config_defaults_and_validation():
    card = AgentCard.model_validate({"id": "a", "name": "A"})
    assert card.execution.tool_selection.mode == "off"
    assert card.execution.tool_selection.top_k == 6
    assert card.execution.tool_selection.meta_tool is False

    configured = AgentCard.model_validate(
        {
            "id": "a",
            "name": "A",
            "execution": {
                "tool_selection": {
                    "mode": "hybrid",
                    "top_k": 5,
                    "min_similarity": 0.2,
                    "always_include": ["ragatool:get_*", "brass:search_tools"],
                    "meta_tool": True,
                    "meta_tool_k": 4,
                }
            },
        }
    )
    selection = configured.execution.tool_selection
    assert selection.mode == "hybrid"
    assert selection.top_k == 5
    lexical = AgentCard.model_validate(
        {
            "id": "a",
            "name": "A",
            "execution": {"tool_selection": {"mode": "lexical"}},
        }
    )
    assert lexical.execution.tool_selection.mode == "lexical"
    assert selection.min_similarity == 0.2
    assert selection.always_include == ["ragatool:get_*", "brass:search_tools"]
    assert selection.meta_tool is True


@pytest.mark.parametrize(
    "selection",
    [
        {"top_k": 0},
        {"meta_tool_k": 0},
        {"min_similarity": float("inf")},
        {"always_include": ["not-a-pattern"]},
        {"always_include": ["brass:unknown"]},
        {"mode": "unknown"},
    ],
)
def test_tool_selection_config_rejects_invalid_values(selection):
    with pytest.raises(ValueError):
        AgentCard.model_validate(
            {"id": "a", "name": "A", "execution": {"tool_selection": selection}}
        )
