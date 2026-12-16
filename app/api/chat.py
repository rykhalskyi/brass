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

from ..orchestration.workflows import resolve_workflow_registry, workflow_agent_ids
from ..security.auth import require_user
from ..security.context import UserContext
from ..services.audit import audit_security_event
from ..services.redaction import scrub_approval_secrets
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
        except (_Forbidden, _Conflict) as exc:
            status = 403 if isinstance(exc, _Forbidden) else 409
            error = "forbidden" if status == 403 else (
                "configuration changed; start a new conversation"
            )
            body = json.dumps({"error": error}).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": status,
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


class _Conflict(Exception):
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
    workflows = resolve_workflow_registry(
        getattr(request.app.state, "workflow_registry", None)
    )
    request_id = f"chatcmpl-{uuid.uuid4().hex}"
    conversation_id = (
        body.conversation_id or request.headers.get("X-Conversation-Id") or uuid.uuid4().hex
    )

    # Selecting by model id forces that agent/workflow (explicit selection, §5.2);
    # the `brass` gateway model is not a routable id, so it uses the router.
    explicit_agent = body.model if body.model and registry.get(body.model) else None
    explicit_workflow = (
        body.model
        if body.model
        and workflows is not None
        and workflows.get(body.model) is not None
        else None
    )

    if not registry.all():
        return JSONResponse(status_code=503, content={"error": "no agents registered"})

    authorizer = getattr(request.app.state, "authorizer", None)
    if authorizer is not None:
        if explicit_agent and not authorizer.can_use_agent(user, explicit_agent):
            audit_security_event(
                event="authorization_denial",
                outcome="denied",
                user=user,
                agent_id=explicit_agent,
                resource="agent",
                reason="agent_not_authorized",
                request_id=request_id,
                conversation_id=conversation_id,
            )
            return JSONResponse(status_code=403, content={"error": "forbidden"})
        if explicit_workflow and workflows is not None:
            workflow_card = workflows.get(explicit_workflow)
            if workflow_card is not None and not all(
                authorizer.can_use_agent(user, agent_id)
                for agent_id in workflow_agent_ids(workflow_card)
            ):
                audit_security_event(
                    event="authorization_denial",
                    outcome="denied",
                    user=user,
                    agent_id=explicit_workflow,
                    resource="workflow",
                    reason="workflow_not_authorized",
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
    config_version = workflows.config_version if workflows is not None else None
    state = {
        "request_id": request_id,
        "conversation_id": conversation_id,
        "stream": body.stream,
        "messages": body.messages,
        "explicit_agent_id": explicit_agent,
        "explicit_workflow_id": explicit_workflow,
    }
    config = {"configurable": {"thread_id": thread_id, "user": user.to_dict()}}
    if config_version:
        aget_state = getattr(request.app.state.graph, "aget_state", None)
        if aget_state is not None:
            try:
                snapshot = await aget_state(config)
            except Exception:
                logger.exception(
                    "failed to read checkpoint state for config version check"
                )
                return JSONResponse(
                    status_code=503,
                    content={"error": "checkpoint state unavailable"},
                )
            previous_version = (
                (snapshot.values or {}).get("config_version") if snapshot else None
            )
            if previous_version and previous_version != config_version:
                return JSONResponse(
                    status_code=409,
                    content={"error": "configuration changed; start a new conversation"},
                )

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
                                "workflow_id": values.get("workflow_id"),
                                "sandbox_id": values.get("sandbox_id"),
                                "config_version": values.get("config_version"),
                                "route": values.get("route"),
                                "status": values.get("status"),
                                "citations": values.get("citations", []),
                                "approval_id": values.get("approval_id"),
                            }
                        }
                        if values.get("status") == "timeout":
                            updates.update(level="ERROR", status_message="agent timed out")
                        trace.update(**updates)
                        if values.get("status") == "forbidden" and not started:
                            raise _Forbidden()
                        if values.get("status") == "stale_config" and not started:
                            raise _Conflict()
                finally:
                    trace.update(output=scrub_approval_secrets("".join(parts)))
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
            output=scrub_approval_secrets(result.get("final") or ""),
            metadata={
                "agent_id": result.get("agent_id"),
                "workflow_id": result.get("workflow_id"),
                "sandbox_id": result.get("sandbox_id"),
                "config_version": result.get("config_version"),
                "route": result.get("route"),
                "status": result.get("status"),
                "citations": result.get("citations", []),
                "approval_id": result.get("approval_id"),
            },
        )

    if result.get("status") == "stale_config":
        return JSONResponse(
            status_code=409,
            content={"error": "configuration changed; start a new conversation"},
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
    workflow_card = (
        workflows.get(result.get("workflow_id"))
        if workflows is not None and result.get("workflow_id")
        else None
    )
    if card is not None:
        model_name = card.model.name or card.id
    elif workflow_card is not None:
        model_name = workflow_card.model.name or workflow_card.id
    else:
        return JSONResponse(status_code=503, content={"error": "no agents registered"})
    if result.get("workflow_id"):
        result_list = result.get("workflow_results") or result.get("agent_results")
    else:
        result_list = result.get("agent_results") or result.get("workflow_results")
    agent_result = (result_list or [{}])[-1]
    return {
        "id": request_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model_name,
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
            "workflow_id": result.get("workflow_id"),
            "route": result.get("route"),
            "citations": result.get("citations", []),
            "status": result.get("status"),
            "approval": result.get("approval"),
        },
    }
