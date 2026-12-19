"""Agent runtime: execution policy and §12 lifecycle events (Phase 2, P2-M6).

The runtime owns per-card execution limits and lifecycle telemetry so agents stay
focused on producing output. Streaming is a delivery mode of the same lifecycle;
events go to structured logs and Langfuse, never into the SSE stream (D-14).
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from typing import Any, Protocol

from ..security.approval import ApprovalPending
from ..services.citations import (
    Citation,
    citation_from_dict,
    format_sources_footer,
)
from ..services.tracing import span
from .registry import AgentCard

logger = logging.getLogger(__name__)

ChunkHandler = Callable[[dict[str, Any]], None]


class RuntimeAgent(Protocol):
    async def run(self, messages: list[dict[str, Any]]) -> dict[str, Any]: ...

    def astream_chunks(self, messages: list[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]: ...


def emit_event(name: str, **fields: Any) -> None:
    """Record a lifecycle event in structured logs and (when enabled) Langfuse."""
    logger.info("lifecycle event=%s %s", name, fields)
    with span(name, metadata=fields):
        pass


def _agent_citations(agent: RuntimeAgent) -> list[Any]:
    value = getattr(agent, "citations", None)
    if callable(value):
        value = value()
    return list(value) if value else []


def _sources_footer(citations: list[Any]) -> str:
    records: list[Citation] = []
    for citation in citations:
        if isinstance(citation, Citation):
            records.append(citation)
        elif isinstance(citation, dict):
            records.append(citation_from_dict(citation))
    return format_sources_footer(records)


def _citations_mode(card: AgentCard, agent: RuntimeAgent) -> str:
    value = getattr(agent, "citations_mode", None)
    if callable(value):
        value = value()
    if isinstance(value, str):
        return value
    return card.execution.citations


def _content_chunk(card: AgentCard, content: str) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-{card.id}",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": None}],
    }


def _terminal_chunk(card: AgentCard, finish_reason: str) -> dict[str, Any]:
    """A terminal OpenAI chunk so a truncated stream is visible in-band (D-14)."""
    return {
        "id": f"chatcmpl-{card.id}",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
    }


async def run_agent(
    card: AgentCard,
    agent: RuntimeAgent,
    messages: list[dict[str, Any]],
    *,
    on_chunk: ChunkHandler | None = None,
) -> dict[str, Any]:
    """Run one agent within its execution policy, emitting §12 lifecycle events.

    `on_chunk` switches to streaming delivery; the same timeout and lifecycle
    apply. On timeout the run stops cleanly with a `timeout` status instead of
    raising, keeping the request from turning into a 500.
    """
    timeout = card.execution.timeout_seconds
    emit_event(
        "agent_started",
        agent_id=card.id,
        timeout_seconds=timeout,
        max_iterations=card.execution.max_iterations,
        stream=on_chunk is not None,
    )

    parts: list[str] = []
    usage: dict[str, Any] = {}
    deadline = asyncio.timeout(timeout)
    try:
        async with deadline:
            if on_chunk is None:
                result = await agent.run(messages)
            else:
                async for chunk in agent.astream_chunks(messages):
                    on_chunk(chunk)
                    choices = chunk.get("choices") or []
                    content = (choices[0].get("delta") or {}).get("content") if choices else None
                    if content:
                        parts.append(content)
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                result = {
                    "agent_id": card.id,
                    "output": "".join(parts),
                    "status": "ok",
                    "usage": usage,
                    "citations": _agent_citations(agent),
                }
    except TimeoutError:
        # Distinguish our policy deadline from an upstream request timeout, which
        # is also a TimeoutError but a different failure.
        if not deadline.expired():
            emit_event("agent_failed", agent_id=card.id, status="error")
            raise
        parts_output = "".join(parts)
        output = parts_output or f"Agent timed out after {timeout}s."
        citations = _agent_citations(agent)
        footer = "" if _citations_mode(card, agent) == "off" else _sources_footer(citations)
        footer_chunk = ""
        if footer:
            footer_chunk = footer if parts_output else footer.lstrip("\n")
            output = f"{output}{footer}"
        if on_chunk is not None:
            if footer_chunk:
                on_chunk(_content_chunk(card, footer_chunk))
            on_chunk(_terminal_chunk(card, "length"))
        emit_event("agent_failed", agent_id=card.id, status="timeout", timeout_seconds=timeout)
        return {
            "agent_id": card.id,
            "output": output,
            "status": "timeout",
            "usage": usage,
            "citations": citations,
        }
    except asyncio.CancelledError:
        emit_event("agent_failed", agent_id=card.id, status="cancelled")
        raise
    except ApprovalPending as pending:
        emit_event(
            "agent_completed",
            agent_id=card.id,
            status="approval_required",
            approval_id=pending.record.id,
        )
        raise
    except Exception:
        emit_event("agent_failed", agent_id=card.id, status="error")
        raise

    emit_event(
        "agent_completed",
        agent_id=card.id,
        status=result.get("status"),
        usage=result.get("usage"),
    )
    return result
