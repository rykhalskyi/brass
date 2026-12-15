"""Source attribution for tool results (Phase 4.4).

MCP tools return text (or structured content) that may include document/source
ids. This module normalizes the known ragatool and pullini shapes into
``Citation`` records and formats compact ``[Sources]`` blocks for the model and
a deterministic footer for the final answer.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

# Keep provenance compact for the local 4K-context model.
MAX_CITATIONS_PER_RESULT = 10
MAX_CITATIONS = 12

_CITATION_REQUEST_RE = re.compile(
    r"(?i)(?:"
    r"\bcit(?:e|es|ed|ing|ation|citations?)\b"
    r"|\b(?:with|include|including|add|show|list|give|provide|need|want)\b"
    r"[^.\n]{0,40}\b(?:sources?|references?)\b"
    r"|\b(?:sources?|references?)\s+(?:please|pls)\b"
    r")"
)

_WORKFLOW_CONTEXT_PREFIX = "Workflow context from previous steps:"


def _message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict)
        )
    return ""


def citations_requested(messages: list[dict[str, Any]]) -> bool:
    """Whether the latest user turn explicitly asks for citations/sources."""
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        text = _message_text(message).strip()
        if not text:
            continue
        if text.startswith(_WORKFLOW_CONTEXT_PREFIX):
            continue
        return bool(_CITATION_REQUEST_RE.search(text))
    return False


@dataclass(frozen=True)
class Citation:
    server: str
    tool: str
    document_id: str
    title: str | None = None
    source: str | None = None
    url: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "server": self.server,
            "tool": self.tool,
            "document_id": self.document_id,
            "title": self.title,
            "source": self.source,
            "url": self.url,
            "metadata": dict(self.metadata),
        }


def citation_from_dict(data: dict[str, Any]) -> Citation:
    metadata = data.get("metadata")
    return Citation(
        id=_str_or_none(data.get("id")) or "",
        server=_str_or_none(data.get("server")) or "",
        tool=_str_or_none(data.get("tool")) or "",
        document_id=_str_or_none(data.get("document_id")) or "",
        title=_str_or_none(data.get("title")),
        source=_str_or_none(data.get("source")),
        url=_str_or_none(data.get("url")),
        metadata=dict(metadata) if isinstance(metadata, dict) else {},
    )


def _str_or_none(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    if isinstance(value, int | float):
        return str(value)
    return None


def _structured_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, dict | list):
        return value
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return dump()
    return value


def _parse_text(text: str) -> Any:
    stripped = text.strip()
    if not stripped or stripped[0] not in "[{":
        return None
    try:
        return json.loads(stripped)
    except (TypeError, ValueError):
        return None


def _as_series(value: Any) -> list[Any]:
    """Accept both Chroma's list-of-lists shape and a flat list."""
    if not isinstance(value, list):
        return []
    if len(value) == 1 and isinstance(value[0], list):
        return value[0]
    return value


def _single_dict(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    result = payload.get("result")
    if isinstance(result, dict):
        return result
    return payload


def _list_payload(payload: Any, key: str) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for container in (payload, payload.get("result")):
        if isinstance(container, list):
            return container
        if isinstance(container, dict) and isinstance(container.get(key), list):
            return container[key]
    return []


def _rag_retrieval_citations(
    payload: Any, tool_name: str, arguments: dict[str, Any]
) -> list[Citation]:
    if not isinstance(payload, dict):
        return []
    if isinstance(payload.get("result"), dict) and not isinstance(payload.get("results"), dict):
        payload = payload["result"]
    results = payload.get("results")
    data = results if isinstance(results, dict) else payload
    ids = _as_series(data.get("ids"))
    metadatas = _as_series(data.get("metadatas"))
    collection = _str_or_none(arguments.get("collection_name"))
    citations: list[Citation] = []
    for index, raw_id in enumerate(ids):
        document_id = _str_or_none(raw_id)
        if document_id is None:
            continue
        metadata_in = metadatas[index] if index < len(metadatas) else None
        metadata_in = metadata_in if isinstance(metadata_in, dict) else {}
        source = _str_or_none(metadata_in.get("source")) or _str_or_none(
            metadata_in.get("title")
        )
        title = _str_or_none(metadata_in.get("title")) or source or document_id
        metadata: dict[str, Any] = {}
        if collection:
            metadata["collection"] = collection
        for key in ("chunk", "char_start", "char_end"):
            if key in metadata_in and metadata_in[key] is not None:
                metadata[key] = metadata_in[key]
        citations.append(
            Citation(
                server="ragatool",
                tool=tool_name,
                document_id=document_id,
                title=title,
                source=source or title,
                metadata=metadata,
            )
        )
    return citations


def _rag_wiki_page_citations(payload: Any, tool_name: str) -> list[Citation]:
    page = _single_dict(payload)
    if page is None or not any(key in page for key in ("id", "title", "text")):
        return []
    document_id = _str_or_none(page.get("id")) or _str_or_none(page.get("title"))
    if document_id is None:
        return []
    title = _str_or_none(page.get("title")) or document_id
    metadata: dict[str, Any] = {}
    for key in ("collection_id", "type", "tags"):
        if page.get(key) is not None:
            metadata[key] = page[key]
    return [
        Citation(
            server="ragatool",
            tool=tool_name,
            document_id=document_id,
            title=title,
            source=f"wiki:{title}",
            metadata=metadata,
        )
    ]


def _rag_wiki_index_citations(payload: Any, tool_name: str) -> list[Citation]:
    if not isinstance(payload, dict):
        return []
    if isinstance(payload.get("result"), dict):
        payload = payload["result"]
    entries = payload.get("wiki index")
    if not isinstance(entries, list):
        return []
    citations: list[Citation] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        document_id = _str_or_none(entry.get("id"))
        if document_id is None:
            continue
        title = _str_or_none(entry.get("title")) or document_id
        metadata = {key: entry[key] for key in ("type", "tags") if entry.get(key) is not None}
        citations.append(
            Citation(
                server="ragatool",
                tool=tool_name,
                document_id=document_id,
                title=title,
                source=f"wiki:{title}",
                metadata=metadata,
            )
        )
    return citations


def _pullini_artifact_citation(item: Any, tool_name: str) -> Citation | None:
    if not isinstance(item, dict):
        return None
    slug = _str_or_none(item.get("slug"))
    if slug is None:
        return None
    title = _str_or_none(item.get("title")) or slug
    metadata: dict[str, Any] = {"kind": "artifact", "slug": slug}
    for key in ("visibility", "tags"):
        if item.get(key) is not None:
            metadata[key] = item[key]
    return Citation(
        server="pullini",
        tool=tool_name,
        document_id=slug,
        title=title,
        source=f"artifact:{slug}",
        url=_str_or_none(item.get("share_url")),
        metadata=metadata,
    )


def _pullini_page_citation(item: Any, tool_name: str) -> Citation | None:
    if not isinstance(item, dict):
        return None
    project = _str_or_none(item.get("project"))
    path = _str_or_none(item.get("path"))
    if project is None or path is None:
        return None
    title = _str_or_none(item.get("title")) or path
    return Citation(
        server="pullini",
        tool=tool_name,
        document_id=f"{project}/{path}",
        title=title,
        source=f"{project}/{path}",
        metadata={"kind": "page", "project": project, "path": path},
    )


def extract_citations(
    server_id: str,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    text: str = "",
    structured: Any = None,
) -> list[Citation]:
    """Extract normalized citations from a known MCP tool result."""
    if not server_id or not tool_name:
        return []
    args = arguments or {}
    payload = _structured_value(structured)
    if payload is None:
        payload = _parse_text(text)
    if payload is None:
        return []

    citations: list[Citation] = []
    if server_id == "ragatool":
        if tool_name in ("query_collection", "get_chunks_by_id"):
            citations = _rag_retrieval_citations(payload, tool_name, args)
        elif tool_name == "get_wiki_page":
            citations = _rag_wiki_page_citations(payload, tool_name)
        elif tool_name == "get_wiki_index":
            citations = _rag_wiki_index_citations(payload, tool_name)
    elif server_id == "pullini":
        if tool_name == "get_artifact":
            item = _single_dict(payload)
            citation = _pullini_artifact_citation(item, tool_name)
            if citation is not None:
                citations = [citation]
        elif tool_name == "list_artifacts":
            items = _list_payload(payload, "artifacts")
            citations = [
                citation
                for item in items
                if (citation := _pullini_artifact_citation(item, tool_name)) is not None
            ]
        elif tool_name == "get_page":
            item = _single_dict(payload)
            citation = _pullini_page_citation(item, tool_name)
            if citation is not None:
                citations = [citation]
        elif tool_name == "list_pages":
            items = _list_payload(payload, "pages")
            citations = [
                citation
                for item in items
                if (citation := _pullini_page_citation(item, tool_name)) is not None
            ]
    return citations[:MAX_CITATIONS_PER_RESULT]


def _describe(citation: Citation) -> str:
    name = citation.title or citation.source or citation.document_id
    details: list[str] = []
    if (
        citation.title
        and citation.source
        and citation.source != citation.title
        and not citation.source.startswith(("artifact:", "wiki:"))
    ):
        details.append(f"source: {citation.source}")
    metadata = citation.metadata
    if "collection" in metadata:
        details.append(f"collection: {metadata['collection']}")
    if "project" in metadata and "path" in metadata:
        details.append(f"{metadata['project']}/{metadata['path']}")
    if "slug" in metadata and metadata["slug"] != name:
        details.append(f"slug: {metadata['slug']}")
    if "chunk" in metadata:
        details.append(f"chunk: {metadata['chunk']}")
    if citation.url:
        details.append(citation.url)
    return f"{name} ({', '.join(details)})" if details else name


def format_sources_block(citations: list[Citation]) -> str:
    limited = citations[:MAX_CITATIONS]
    if not limited:
        return ""
    lines = ["[Sources]"]
    lines.extend(f"[{citation.id}] {_describe(citation)}" for citation in limited)
    return "\n".join(lines)


def attach_sources(text: str, citations: list[Citation]) -> str:
    block = format_sources_block(citations)
    if not block:
        return text
    return f"{block}\n\n{text}" if text else block


def format_sources_footer(citations: list[Citation]) -> str:
    limited = citations[:MAX_CITATIONS]
    if not limited:
        return ""
    lines = ["", "", "Sources:"]
    lines.extend(f"- [{citation.id}] {_describe(citation)}" for citation in limited)
    return "\n".join(lines)
