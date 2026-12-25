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
    await selector.select("artifact", changed, mode="embedding", top_k=1)
    assert embeddings.document_calls == 2

    selector.clear()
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
async def test_select_empty_tools_does_not_embed():
    embeddings = _StaticEmbeddings({})
    selector = ToolSelector(embeddings)
    assert await selector.select("anything", [], mode="hybrid", top_k=3) == []
    assert embeddings.document_calls == 0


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
