import json
import logging
import time
import uuid
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from starlette.types import Send

from ..security.auth import require_user
from ..security.context import UserContext
from ..services.audit import audit_security_event
from ..services.tracing import request_trace

router = APIRouter()
logger = logging.getLogger(__name__)


def _chunk_text(chunk: dict[str, Any]) -> str:
    choices = chunk.get("choices") or []
    if not choices:
        return ""
    return (choices[0].get("delta") or {}).get("content") or ""


class _ChatStream(StreamingResponse):
    """SSE response that can still return 502 before the first frame.

    Starlette sends the response start before iterating the body, so prefetch
    the first frame here first. Keeping the prefetch inside ``stream_response``
    also keeps any request-trace context in a single contextvar scope.
    """

    async def stream_response(self, send: Send) -> None:
        iterator = self.body_iterator.__aiter__()
        try:
            first = await anext(iterator)
        except StopAsyncIteration:
            first = None
        except _Forbidden:
            body = json.dumps({"error": "forbidden"}).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body, "more_body": False})
            return
        except Exception:
            logger.exception("streaming completion failed before first chunk")
            body = json.dumps({"error": "upstream failure"}).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 502,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body, "more_body": False})
            return

        await send(
            {
                "type": "http.response.start",
                "status": self.status_code,
                "headers": self.raw_headers,
            }
        )
        try:
            if first is not None:
                await self._send_chunk(send, first)
            async for chunk in iterator:
                await self._send_chunk(send, chunk)
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        finally:
            aclose = getattr(iterator, "aclose", None)
            if aclose is not None:
                await aclose()

    async def _send_chunk(self, send: Send, chunk: Any) -> None:
        if not isinstance(chunk, bytes | memoryview):
            chunk = chunk.encode(self.charset)
        await send({"type": "http.response.body", "body": chunk, "more_body": True})


class ChatRequest(BaseModel):
    model: str | None = None
    messages: list[dict[str, Any]]
    stream: bool = False
    conversation_id: str | None = None


class _Forbidden(Exception):
    pass


def _thread_id(user: UserContext, conversation_id: str) -> str:
    """Actor-scoped checkpoint/trace key so users cannot share a thread id."""
    return f"{quote(user.actor, safe='')}:{quote(conversation_id, safe='')}"


@router.post("/v1/chat/completions")
async def chat_completions(
    body: ChatRequest,
    request: Request,
    user: Annotated[UserContext, Depends(require_user)],
):
    registry = request.app.state.registry
    request_id = f"chatcmpl-{uuid.uuid4().hex}"
    conversation_id = (
        body.conversation_id or request.headers.get("X-Conversation-Id") or uuid.uuid4().hex
    )

    # Selecting by model id forces that agent (explicit selection, §5.2); the
    # `brass` gateway model is not an agent id, so it falls through to the router.
    explicit = body.model if body.model and registry.get(body.model) else None

    if not registry.all():
        return JSONResponse(status_code=503, content={"error": "no agents registered"})

    authorizer = getattr(request.app.state, "authorizer", None)
    if authorizer is not None:
        if explicit and not authorizer.can_use_agent(user, explicit):
            audit_security_event(
                event="authorization_denial",
                outcome="denied",
                user=user,
                agent_id=explicit,
                resource="agent",
                reason="agent_not_authorized",
                request_id=request_id,
                conversation_id=conversation_id,
            )
            return JSONResponse(status_code=403, content={"error": "forbidden"})
        if not any(authorizer.can_use_agent(user, card.id) for card in registry.all()):
            audit_security_event(
                event="authorization_denial",
                outcome="denied",
                user=user,
                resource="agent",
                reason="no_authorized_agents",
                request_id=request_id,
                conversation_id=conversation_id,
            )
            return JSONResponse(status_code=403, content={"error": "no authorized agents"})

    trace_user_id = user.user_id or (
        f"service:{user.service_id}" if user.service_id else None
    )
    thread_id = _thread_id(user, conversation_id)
    state = {
        "request_id": request_id,
        "conversation_id": conversation_id,
        "stream": body.stream,
        "messages": body.messages,
        "explicit_agent_id": explicit,
    }
    config = {"configurable": {"thread_id": thread_id, "user": user.to_dict()}}

    if body.stream:

        async def event_stream():
            parts: list[str] = []
            started = False
            with request_trace(
                "chat.completion",
                session_id=thread_id,
                input=body.messages,
                tags=["brass", "stream:true"],
                user_id=trace_user_id,
            ) as trace:
                try:
                    async for chunk in request.app.state.graph.astream(
                        state, config=config, stream_mode="custom"
                    ):
                        content = _chunk_text(chunk)
                        if content:
                            parts.append(content)
                        started = True
                        yield f"data: {json.dumps(chunk)}\n\n"
                except Exception as exc:
                    # Before the first frame we can still fail the HTTP request;
                    # after that headers are sent, so surface the error in-band.
                    if not started:
                        raise
                    logger.exception("streaming completion failed")
                    trace.update(level="ERROR", status_message=str(exc))
                    yield ": error\n\n"
                else:
                    # A policy timeout ends the stream cleanly, so surface it on
                    # the trace instead of letting it look like a normal finish.
                    try:
                        snapshot = await request.app.state.graph.aget_state(config)
                    except Exception:
                        logger.exception("failed to read final graph state")
                    else:
                        values = snapshot.values or {}
                        updates: dict[str, Any] = {
                            "metadata": {
                                "agent_id": values.get("agent_id"),
                                "route": values.get("route"),
                                "status": values.get("status"),
                                "citations": values.get("citations", []),
                            }
                        }
                        if values.get("status") == "timeout":
                            updates.update(level="ERROR", status_message="agent timed out")
                        trace.update(**updates)
                        if values.get("status") == "forbidden" and not started:
                            raise _Forbidden()
                finally:
                    trace.update(output="".join(parts))
            yield "data: [DONE]\n\n"

        return _ChatStream(event_stream(), media_type="text/event-stream")

    with request_trace(
        "chat.completion",
        session_id=thread_id,
        input=body.messages,
        tags=["brass", "stream:false"],
        user_id=trace_user_id,
    ) as trace:
        result = await request.app.state.graph.ainvoke(state, config=config)
        trace.update(
            output=result.get("final"),
            metadata={
                "agent_id": result.get("agent_id"),
                "route": result.get("route"),
                "status": result.get("status"),
                "citations": result.get("citations", []),
            },
        )

    if result.get("status") == "forbidden":
        audit_security_event(
            event="authorization_denial",
            outcome="denied",
            user=user,
            agent_id=result.get("agent_id"),
            resource="agent",
            reason="graph_forbidden",
            request_id=request_id,
            conversation_id=conversation_id,
        )
        return JSONResponse(status_code=403, content={"error": "forbidden"})

    card = registry.get(result.get("agent_id")) if result.get("agent_id") else None
    if card is None:
        return JSONResponse(status_code=503, content={"error": "no agents registered"})

    agent_result = (result.get("agent_results") or [{}])[-1]
    return {
        "id": request_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": card.model.name or card.id,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": result.get("final") or ""},
                "finish_reason": "stop",
            }
        ],
        "usage": agent_result.get("usage", {}),
        "brass": {
            "conversation_id": conversation_id,
            "route": result.get("route"),
            "citations": result.get("citations", []),
        },
    }
