from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import RoutingSettings
from app.services.embeddings import EmbeddingDimensionError, Embeddings


def _client(vectors: list[list[float]]) -> MagicMock:
    client = MagicMock()
    client.embeddings.create = AsyncMock(
        return_value=SimpleNamespace(data=[SimpleNamespace(embedding=vector) for vector in vectors])
    )
    return client


def _settings(**overrides) -> RoutingSettings:
    return RoutingSettings(_env_file=None, **overrides)


async def test_embed_documents_applies_prefix_and_model():
    client = _client([[1.0, 0.0, 0.0]])
    embeddings = Embeddings(
        client,
        _settings(embedding_dim=3, embedding_model="bge", document_prefix="doc: "),
    )

    vectors = await embeddings.embed_documents(["hello"])

    assert vectors == [[1.0, 0.0, 0.0]]
    client.embeddings.create.assert_awaited_once_with(model="bge", input=["doc: hello"])


async def test_embed_query_applies_query_prefix():
    client = _client([[0.0, 1.0, 0.0]])
    embeddings = Embeddings(
        client,
        _settings(embedding_dim=3, embedding_model="bge", query_prefix="query: "),
    )

    vector = await embeddings.embed_query("where")

    assert vector == [0.0, 1.0, 0.0]
    client.embeddings.create.assert_awaited_once_with(model="bge", input=["query: where"])


async def test_embed_rejects_wrong_dimension():
    client = _client([[1.0, 0.0]])
    embeddings = Embeddings(client, _settings(embedding_dim=3))

    with pytest.raises(EmbeddingDimensionError):
        await embeddings.embed_query("hello")
