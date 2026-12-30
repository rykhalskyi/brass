"""Langfuse tracing helpers (no-op when Langfuse is not configured).

NOTE (deviation from D-12): D-12 calls for request tracing "via a callback".
This module instead instruments the graph nodes and agent calls explicitly with
context managers. That is a Phase-1 shortcut to stay independent of LangGraph
internals and provider callbacks; it must be revisited and a follow-up decision
recorded (e.g. a LangGraph/LangChain callback handler) before Phase 2.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Literal

from langfuse import Langfuse, propagate_attributes

from ..config import get_settings

_client: Langfuse | None = None


def get_tracing_client() -> Langfuse | None:
    global _client
    settings = get_settings()
    if not settings.langfuse_enabled:
        return None
    if _client is None:
        _client = Langfuse(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key,
            host=settings.langfuse_base_url,
        )
    return _client


def shutdown_tracing() -> None:
    global _client
    if _client is not None:
        _client.flush()
        _client.shutdown()
        _client = None


def trace_url_for(trace_id: str | None) -> str | None:
    """Build the configured Langfuse trace URL when tracing links are available."""
    if not trace_id:
        return None
    settings = get_settings()
    base_url = settings.langfuse_public_url or settings.langfuse_base_url
    if not base_url:
        return None
    return f"{base_url.rstrip('/')}/trace/{trace_id}"


class _NullSpan:
    def update(self, **_: Any) -> None:
        pass

    trace_id: str | None = None


SpanType = Literal["span", "agent", "tool", "chain", "retriever", "evaluator", "guardrail"]


@contextmanager
def span(
    name: str,
    *,
    input: Any = None,
    metadata: dict[str, Any] | None = None,
    as_type: SpanType = "span",
) -> Iterator[_NullSpan | Any]:
    client = get_tracing_client()
    if client is None:
        yield _NullSpan()
        return
    with client.start_as_current_observation(
        name=name, as_type=as_type, input=input, metadata=metadata
    ) as observation:
        yield observation


@contextmanager
def generation(
    name: str,
    *,
    model: str,
    input: Any,
    metadata: dict[str, Any] | None = None,
) -> Iterator[_NullSpan | Any]:
    client = get_tracing_client()
    if client is None:
        yield _NullSpan()
        return
    with client.start_as_current_observation(
        name=name, as_type="generation", model=model, input=input, metadata=metadata
    ) as observation:
        yield observation


class _RequestTrace:
    def __init__(self, observation: _NullSpan | Any) -> None:
        self.observation = observation

    @property
    def trace_id(self) -> str | None:
        value = getattr(self.observation, "trace_id", None)
        return str(value) if value else None

    def update(self, **kwargs: Any) -> None:
        self.observation.update(**kwargs)


@contextmanager
def request_trace(
    name: str,
    *,
    session_id: str,
    input: Any,
    tags: list[str] | None = None,
    user_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> Iterator[_RequestTrace]:
    client = get_tracing_client()
    if client is None:
        yield _RequestTrace(_NullSpan())
        return
    with client.start_as_current_observation(name=name, as_type="span", input=input) as obs:
        with propagate_attributes(
            session_id=session_id,
            user_id=user_id,
            tags=tags,
            trace_name=name,
            metadata=metadata,
        ):
            yield _RequestTrace(obs)
