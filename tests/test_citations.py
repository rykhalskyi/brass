import json

from app.services.citations import (
    MAX_CITATIONS,
    MAX_CITATIONS_PER_RESULT,
    Citation,
    attach_sources,
    citation_from_dict,
    citations_requested,
    extract_citations,
    format_sources_block,
    format_sources_footer,
)


def test_extract_ragatool_query_collection_from_json_text():
    payload = {
        "status": "success",
        "results": {
            "ids": [["runbook.md_123_3", "arch.md_456_0"]],
            "documents": [["pod crash loop steps", "routing overview"]],
            "metadatas": [
                [
                    {"source": "runbook.md", "chunk": 3, "char_start": 10, "char_end": 50},
                    {"source": "arch.md", "title": "Architecture", "chunk": 0},
                ]
            ],
            "distances": [[0.1, 0.2]],
        },
    }

    citations = extract_citations(
        "ragatool",
        "query_collection",
        {"collection_name": "infra"},
        text=json.dumps(payload),
    )

    assert [citation.to_dict() for citation in citations] == [
        {
            "id": "",
            "server": "ragatool",
            "tool": "query_collection",
            "document_id": "runbook.md_123_3",
            "title": "runbook.md",
            "source": "runbook.md",
            "url": None,
            "metadata": {
                "collection": "infra",
                "chunk": 3,
                "char_start": 10,
                "char_end": 50,
            },
        },
        {
            "id": "",
            "server": "ragatool",
            "tool": "query_collection",
            "document_id": "arch.md_456_0",
            "title": "Architecture",
            "source": "arch.md",
            "url": None,
            "metadata": {"collection": "infra", "chunk": 0},
        },
    ]


def test_extract_ragatool_uses_structured_content_and_flat_chunks():
    structured = {
        "status": "success",
        "results": {
            "ids": ["chunk-1"],
            "metadatas": [{"source": "notes.md", "chunk": 1}],
        },
    }

    citations = extract_citations(
        "ragatool",
        "get_chunks_by_id",
        {"collection_name": "docs"},
        structured=structured,
    )

    assert len(citations) == 1
    assert citations[0].document_id == "chunk-1"
    assert citations[0].title == "notes.md"
    assert citations[0].metadata == {"collection": "docs", "chunk": 1}


def test_extract_ragatool_wiki_page_and_index():
    page = extract_citations(
        "ragatool",
        "get_wiki_page",
        text=json.dumps(
            {
                "status": "success",
                "result": {
                    "id": "page-1",
                    "collection_id": "world",
                    "title": "Castle",
                    "type": "Location",
                    "tags": ["fort"],
                },
            }
        ),
    )
    assert [citation.to_dict()["document_id"] for citation in page] == ["page-1"]
    assert page[0].title == "Castle"
    assert page[0].metadata == {"collection_id": "world", "type": "Location", "tags": ["fort"]}

    index = extract_citations(
        "ragatool",
        "get_wiki_index",
        text=json.dumps(
            {
                "status": "success",
                "wiki index": [{"id": "page-2", "title": "Harbor", "type": "Place"}],
            }
        ),
    )
    assert [citation.document_id for citation in index] == ["page-2"]


def test_extract_pullini_artifact_and_share_url():
    citations = extract_citations(
        "pullini",
        "get_artifact",
        text=json.dumps(
            {
                "slug": "k8s-triage",
                "title": "Kubernetes Triage",
                "visibility": "unlisted",
                "share_url": "https://wiki.example.com/s/abc",
                "tags": ["k8s"],
                "content": "long markdown",
            }
        ),
    )

    assert len(citations) == 1
    citation = citations[0]
    assert citation.document_id == "k8s-triage"
    assert citation.title == "Kubernetes Triage"
    assert citation.url == "https://wiki.example.com/s/abc"
    assert citation.metadata["kind"] == "artifact"
    assert citation.metadata["slug"] == "k8s-triage"


def test_extract_pullini_lists_artifacts_and_pages():
    artifacts = extract_citations(
        "pullini",
        "list_artifacts",
        text=json.dumps(
            {
                "result": [
                    {"slug": "a1", "title": "A1"},
                    {"slug": "a2", "title": "A2"},
                ]
            }
        ),
    )
    assert [citation.document_id for citation in artifacts] == ["a1", "a2"]

    pages = extract_citations(
        "pullini",
        "list_pages",
        text=json.dumps(
            {
                "pages": [
                    {"project": "brass", "path": "plans/phase-4.md", "title": "Phase 4"}
                ]
            }
        ),
    )
    assert [citation.document_id for citation in pages] == ["brass/plans/phase-4.md"]
    assert pages[0].metadata == {
        "kind": "page",
        "project": "brass",
        "path": "plans/phase-4.md",
    }


def test_extract_pullini_page():
    citations = extract_citations(
        "pullini",
        "get_page",
        text=json.dumps(
            {
                "project": "brass",
                "path": "plans/phase-4.md",
                "title": "Phase 4",
                "content": "markdown",
            }
        ),
    )
    assert len(citations) == 1
    assert citations[0].document_id == "brass/plans/phase-4.md"
    assert citations[0].title == "Phase 4"


def test_extract_unknown_or_non_json_returns_empty():
    assert extract_citations("ragatool", "unknown", text="{}") == []
    assert extract_citations("ragatool", "query_collection", text="not json") == []
    assert extract_citations("", "query_collection", text="{}") == []


def test_format_sources_block_and_footer():
    citations = [
        Citation(
            id="S1",
            server="ragatool",
            tool="query_collection",
            document_id="runbook.md_1_3",
            title="runbook.md",
            source="runbook.md",
            metadata={"collection": "infra", "chunk": 3},
        ),
        Citation(
            id="S2",
            server="pullini",
            tool="get_artifact",
            document_id="k8s-triage",
            title="Kubernetes Triage",
            source="artifact:k8s-triage",
            url="https://wiki.example.com/s/abc",
            metadata={"kind": "artifact", "slug": "k8s-triage"},
        ),
    ]

    block = format_sources_block(citations)
    assert block.startswith("[Sources]\n[S1] runbook.md (collection: infra, chunk: 3)")
    assert "[S2] Kubernetes Triage (slug: k8s-triage, https://wiki.example.com/s/abc)" in block
    assert attach_sources("body", citations) == f"{block}\n\nbody"

    footer = format_sources_footer(citations)
    assert footer.startswith("\n\nSources:\n- [S1] runbook.md")
    assert "- [S2] Kubernetes Triage" in footer
    assert format_sources_footer([]) == ""


def test_extract_citations_caps_per_result():
    payload = {
        "status": "success",
        "results": {
            "ids": [[f"doc-{i}" for i in range(50)]],
            "metadatas": [[{"source": f"doc-{i}.md", "chunk": i} for i in range(50)]],
        },
    }

    citations = extract_citations(
        "ragatool",
        "query_collection",
        {"collection_name": "infra"},
        text=json.dumps(payload),
    )

    assert len(citations) == MAX_CITATIONS_PER_RESULT
    assert citations[0].document_id == "doc-0"
    assert citations[-1].document_id == f"doc-{MAX_CITATIONS_PER_RESULT - 1}"

    artifacts = extract_citations(
        "pullini",
        "list_artifacts",
        text=json.dumps(
            {"artifacts": [{"slug": f"a{i}", "title": f"A{i}"} for i in range(50)]}
        ),
    )
    assert len(artifacts) == MAX_CITATIONS_PER_RESULT


def test_format_helpers_cap_total_citations():
    citations = [
        Citation(
            id=f"S{i}",
            server="ragatool",
            tool="query_collection",
            document_id=f"doc-{i}",
            title=f"doc-{i}.md",
        )
        for i in range(MAX_CITATIONS + 5)
    ]

    block = format_sources_block(citations)
    footer = format_sources_footer(citations)
    assert len(block.splitlines()) == MAX_CITATIONS + 1
    assert len([line for line in footer.splitlines() if line.startswith("- [S")]) == MAX_CITATIONS


def test_citations_requested_detects_explicit_user_ask():
    assert citations_requested([{"role": "user", "content": "explain pods"}]) is False
    assert citations_requested([{"role": "user", "content": "explain pods with sources"}]) is True
    assert citations_requested([{"role": "user", "content": "please cite your sources"}]) is True
    assert citations_requested(
        [
            {"role": "user", "content": "explain pods"},
            {
                "role": "user",
                "content": "Workflow context from previous steps:\n[a]\ncite this",
            },
        ]
    ) is False
    assert citations_requested(
        [
            {"role": "user", "content": "explain pods and show references"},
            {
                "role": "user",
                "content": "Workflow context from previous steps:\n[a]\nok",
            },
        ]
    ) is True


def test_citation_from_dict_round_trips():
    citation = Citation(
        id="S1",
        server="pullini",
        tool="get_artifact",
        document_id="slug-1",
        title="Title",
        source="artifact:slug-1",
        url="https://wiki.example.com/s/abc",
        metadata={"kind": "artifact", "slug": "slug-1"},
    )

    assert citation_from_dict(citation.to_dict()) == citation
