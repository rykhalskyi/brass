import asyncio
import json
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from starlette.types import Send

from ..orchestration.workflows import resolve_workflow_registry, workflow_agent_ids
from ..persistence.conversations import valid_conversation_id
from ..security.auth import require_user
from ..security.context import UserContext
from ..services.audit import audit_security_event
from ..services.chat_history import record_chat_turn
from ..services.redaction import (
    sanitize_activity,
    sanitize_approval_metadata,
    scrub_approval_secrets,
)
from ..services.tracing import request_trace, trace_url_for

router = APIRouter()
logger = logging.getLogger(__name__)
_RUN_FAILED_MESSAGE = "Run failed."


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


def _explicit_agent_id(model: str | None, registry: Any) -> str | None:
    """Only routable agents may be pinned directly by model id."""
    card = registry.get(model) if model else None
    return model if card is not None and card.is_routable else None


def _thread_id(user: UserContext, conversation_id: str) -> str:
    """Actor-scoped checkpoint/trace key so users cannot share a thread id."""
    return f"{quote(user.actor, safe='')}:{quote(conversation_id, safe='')}"


def _start_run_tracking(
    request: Request,
    request_id: str,
    *,
    conversation_id: str,
    user: UserContext,
    workflow_id: str | None,
    agent_id: str | None,
    config: dict[str, Any],
    task: asyncio.Task[Any] | None = None,
) -> tuple[Any, object | None]:
    manager = getattr(request.app.state, "run_manager", None)
    if manager is None:
        return None, None
    record = manager.start(
        request_id,
        conversation_id=conversation_id,
        workflow_id=workflow_id,
        agent_id=agent_id,
        actor=user.actor,
        task=task or asyncio.current_task(),
    )
    token = record.token
    configurable = config.setdefault("configurable", {})
    configurable["sandbox_callback"] = lambda sandbox_id: manager.update_sandbox(
        request_id, sandbox_id, token=token
    )
    return manager, token


def _run_cancel_requested(manager: Any, request_id: str, token: object | None) -> bool:
    if manager is None:
        return False
    record = manager.get(request_id)
    return bool(
        record is not None and record.cancel_requested and record.token is token
    )


def _cancelled_result(
    agent_id: str | None, workflow_id: str | None
) -> dict[str, Any]:
    return {
        "status": "cancelled",
        "final": "Run cancelled.",
        "agent_id": agent_id,
        "workflow_id": workflow_id,
        "citations": [],
        "agent_results": [],
        "workflow_results": [],
    }


def _cancelled_chunks() -> list[dict[str, Any]]:
    return [
        {
            "id": "chatcmpl-cancelled",
            "object": "chat.completion.chunk",
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": "Run cancelled."},
                    "finish_reason": None,
                }
            ],
        },
        {
            "id": "chatcmpl-cancelled",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        },
    ]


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
    requested_conversation_id = (
        body.conversation_id
        if body.conversation_id is not None
        else request.headers.get("X-Conversation-Id")
    )
    if requested_conversation_id is not None and not valid_conversation_id(
        requested_conversation_id
    ):
        return JSONResponse(
            status_code=422,
            content={"error": "invalid conversation_id"},
        )
    conversation_id = requested_conversation_id or uuid.uuid4().hex
    model_selection = body.model or "brass"
    conversation_store = getattr(request.app.state, "conversation_store", None)

    # Selecting by model id forces that agent/workflow (explicit selection, §5.2);
    # the `brass` gateway model and workflow-only agents are not routable ids, so
    # they fall through to the router / workflow lookup.
    explicit_agent = _explicit_agent_id(body.model, registry)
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
            queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
            manager: Any = None
            run_token: object | None = None
            graph_task: asyncio.Task[Any] | None = None
            status = "failed"
            approval_id: str | None = None
            cancelled = False
            trace_id: str | None = None
            final_content = ""
            meta_agent_id: str | None = explicit_agent
            meta_workflow_id: str | None = explicit_workflow
            meta_citations: list[dict[str, Any]] = []
            meta_approval: dict[str, Any] | None = None
            meta_route: dict[str, Any] | None = None
            meta_activity: list[dict[str, Any]] = []
            persist = True
            persisted = False

            async def persist_turn() -> None:
                nonlocal persisted
                if (
                    persisted
                    or not persist
                    or status in ("forbidden", "stale_config")
                ):
                    return
                persisted = True
                await record_chat_turn(
                    conversation_store,
                    actor=user.actor,
                    conversation_id=conversation_id,
                    model=model_selection,
                    messages=body.messages,
                    assistant_content=final_content or None,
                    request_id=request_id,
                    trace_id=trace_id,
                    agent_id=meta_agent_id,
                    workflow_id=meta_workflow_id,
                    status=status,
                    citations=meta_citations,
                    approval=meta_approval,
                    route=meta_route,
                    activity=meta_activity,
                )

            async def run_graph_stream() -> None:
                generator = request.app.state.graph.astream(
                    state, config=config, stream_mode="custom"
                )
                try:
                    async for chunk in generator:
                        await queue.put(("chunk", chunk))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    queue.put_nowait(("error", exc))
                finally:
                    try:
                        close = getattr(generator, "aclose", None)
                        if close is not None:
                            await close()
                    except BaseException:
                        logger.debug("failed to close graph stream", exc_info=True)
                    finally:
                        queue.put_nowait(("end", None))

            try:
                with request_trace(
                    "chat.completion",
                    session_id=thread_id,
                    input=body.messages,
                    tags=["brass", "stream:true"],
                    user_id=trace_user_id,
                ) as trace:
                    trace_id = trace.trace_id
                    graph_task = asyncio.create_task(run_graph_stream())
                    manager, run_token = _start_run_tracking(
                        request,
                        request_id,
                        conversation_id=conversation_id,
                        user=user,
                        workflow_id=explicit_workflow,
                        agent_id=explicit_agent,
                        config=config,
                        task=graph_task,
                    )
                    if manager is not None:
                        manager.update_trace(
                            request_id, trace.trace_id, token=run_token
                        )
                    error: Exception | None = None
                    try:
                        while True:
                            kind, payload = await queue.get()
                            if kind == "chunk":
                                content = _chunk_text(payload)
                                if content:
                                    parts.append(content)
                                if isinstance(payload, dict):
                                    status = payload.get("brass_status")
                                    if isinstance(status, dict):
                                        description = status.get("description")
                                        if isinstance(description, str) and description.strip():
                                            meta_activity.append(
                                                {
                                                    "kind": "status",
                                                    "text": description.strip(),
                                                    "done": bool(status.get("done")),
                                                    "created_at": datetime.now(
                                                        UTC
                                                    ).isoformat(),
                                                }
                                            )
                                started = True
                                yield f"data: {json.dumps(payload)}\n\n"
                            elif kind == "error":
                                error = payload
                                break
                            else:
                                break
                        try:
                            await graph_task
                        except asyncio.CancelledError:
                            if _run_cancel_requested(manager, request_id, run_token):
                                cancelled = True
                                status = "cancelled"
                            else:
                                raise
                        except Exception as exc:
                            if error is None:
                                error = exc
                        if error is not None:
                            status = "failed"
                            logger.error("streaming completion failed: %s", error)
                            trace.update(level="ERROR", status_message=str(error))
                            streamed_content = "".join(parts)
                            final_content = streamed_content or _RUN_FAILED_MESSAGE
                            if streamed_content:
                                meta_activity.append(
                                    {
                                        "kind": "status",
                                        "text": _RUN_FAILED_MESSAGE,
                                        "done": True,
                                        "created_at": datetime.now(UTC).isoformat(),
                                    }
                                )
                            if not started:
                                raise error
                            yield ": error\n\n"
                        elif cancelled:
                            for chunk in _cancelled_chunks():
                                yield f"data: {json.dumps(chunk)}\n\n"
                            trace.update(level="ERROR", status_message="run cancelled")
                            final_content = "Run cancelled."
                        else:
                            # A policy timeout ends the stream cleanly, so surface it on
                            # the trace instead of letting it look like a normal finish.
                            try:
                                snapshot = await request.app.state.graph.aget_state(
                                    config
                                )
                            except Exception:
                                logger.exception("failed to read final graph state")
                                status = "completed"
                                final_content = "".join(parts)
                            else:
                                values = snapshot.values or {}
                                status = values.get("status") or "ok"
                                approval_id = values.get("approval_id")
                                meta_agent_id = values.get("agent_id") or meta_agent_id
                                meta_workflow_id = (
                                    values.get("workflow_id") or meta_workflow_id
                                )
                                meta_citations = values.get("citations") or []
                                meta_approval = values.get("approval")
                                meta_route = values.get("route")
                                final_content = (
                                    values.get("final") or "".join(parts)
                                )
                                if manager is not None:
                                    manager.update_route(
                                        request_id,
                                        workflow_id=values.get("workflow_id"),
                                        agent_id=values.get("agent_id"),
                                        token=run_token,
                                    )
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
                                    updates.update(
                                        level="ERROR", status_message="agent timed out"
                                    )
                                trace.update(**updates)
                                if values.get("status") == "forbidden" and not started:
                                    persist = False
                                    raise _Forbidden()
                                if values.get("status") == "stale_config" and not started:
                                    persist = False
                                    raise _Conflict()
                    finally:
                        trace.update(
                            output=scrub_approval_secrets(
                                "".join(parts) or final_content
                            )
                        )
            except asyncio.CancelledError:
                status = "cancelled"
                if not final_content:
                    final_content = "".join(parts) or "Run cancelled."
                if graph_task is not None and not graph_task.done():
                    graph_task.cancel()
                raise
            except GeneratorExit:
                status = "cancelled"
                if not final_content:
                    final_content = "".join(parts) or "Run cancelled."
                if graph_task is not None and not graph_task.done():
                    graph_task.cancel()
                raise
            finally:
                if manager is not None:
                    manager.finish(
                        request_id,
                        status,
                        approval_id=approval_id,
                        token=run_token,
                    )
                await persist_turn()
            brass_meta = {
                "conversation_id": conversation_id,
                "workflow_id": meta_workflow_id,
                "agent_id": meta_agent_id,
                "route": meta_route,
                "citations": meta_citations,
                "status": status,
                "approval": sanitize_approval_metadata(meta_approval),
                "activity": sanitize_activity(meta_activity),
                "trace_id": trace_id,
                "trace_url": trace_url_for(trace_id),
            }
            metadata_frame = {
                "id": request_id,
                "object": "chat.completion.chunk",
                "choices": [],
                "brass": brass_meta,
            }
            yield f"data: {json.dumps(metadata_frame)}\n\n"
            yield "data: [DONE]\n\n"

        return _ChatStream(event_stream(), media_type="text/event-stream")

    manager: Any = None
    run_token: object | None = None
    graph_task: asyncio.Task[Any] | None = None
    result: dict[str, Any] = {}
    status = "failed"
    cancelled = False
    failure_error: Exception | None = None
    trace_id: str | None = None
    try:
        with request_trace(
            "chat.completion",
            session_id=thread_id,
            input=body.messages,
            tags=["brass", "stream:false"],
            user_id=trace_user_id,
        ) as trace:
            trace_id = trace.trace_id
            graph_task = asyncio.create_task(
                request.app.state.graph.ainvoke(state, config=config)
            )
            manager, run_token = _start_run_tracking(
                request,
                request_id,
                conversation_id=conversation_id,
                user=user,
                workflow_id=explicit_workflow,
                agent_id=explicit_agent,
                config=config,
                task=graph_task,
            )
            if manager is not None:
                manager.update_trace(request_id, trace.trace_id, token=run_token)
            try:
                result = await graph_task
            except asyncio.CancelledError:
                if _run_cancel_requested(manager, request_id, run_token):
                    cancelled = True
                    status = "cancelled"
                    result = _cancelled_result(explicit_agent, explicit_workflow)
                    trace.update(level="ERROR", status_message="run cancelled")
                else:
                    graph_task.cancel()
                    raise
            except Exception as exc:
                failure_error = exc
                status = "failed"
                result = {
                    "status": "failed",
                    "final": _RUN_FAILED_MESSAGE,
                    "agent_id": explicit_agent,
                    "workflow_id": explicit_workflow,
                    "citations": [],
                    "agent_results": [],
                    "workflow_results": [],
                    "route": None,
                    "approval": None,
                }
                trace.update(
                    level="ERROR",
                    status_message=str(exc),
                    output=_RUN_FAILED_MESSAGE,
                    metadata={
                        "agent_id": explicit_agent,
                        "workflow_id": explicit_workflow,
                        "status": "failed",
                    },
                )
            else:
                status = result.get("status") or "ok"
                if manager is not None:
                    manager.update_route(
                        request_id,
                        workflow_id=result.get("workflow_id"),
                        agent_id=result.get("agent_id"),
                        token=run_token,
                    )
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
    except asyncio.CancelledError:
        status = "cancelled"
        if graph_task is not None and not graph_task.done():
            graph_task.cancel()
        raise
    finally:
        if manager is not None:
            manager.finish(
                request_id,
                status,
                approval_id=result.get("approval_id"),
                token=run_token,
            )

    if failure_error is not None:
        await record_chat_turn(
            conversation_store,
            actor=user.actor,
            conversation_id=conversation_id,
            model=model_selection,
            messages=body.messages,
            assistant_content=result.get("final") or _RUN_FAILED_MESSAGE,
            request_id=request_id,
            trace_id=trace_id,
            agent_id=explicit_agent,
            workflow_id=explicit_workflow,
            status="failed",
        )
        return JSONResponse(status_code=502, content={"error": "upstream failure"})

    if cancelled or result.get("status") == "cancelled":
        model_name = explicit_workflow or explicit_agent or "brass"
        cancelled_content = result.get("final") or "Run cancelled."
        await record_chat_turn(
            conversation_store,
            actor=user.actor,
            conversation_id=conversation_id,
            model=model_selection,
            messages=body.messages,
            assistant_content=cancelled_content,
            request_id=request_id,
            trace_id=trace_id,
            agent_id=explicit_agent,
            workflow_id=explicit_workflow,
            status="cancelled",
        )
        return {
            "id": request_id,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model_name,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": cancelled_content,
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {},
            "brass": {
                "conversation_id": conversation_id,
                "workflow_id": explicit_workflow,
                "route": None,
                "citations": [],
                "status": "cancelled",
                "approval": None,
                "trace_id": trace_id,
                "trace_url": trace_url_for(trace_id),
            },
        }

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

    result_agent_id = result.get("agent_id")
    result_workflow_id = result.get("workflow_id")
    card = (
        registry.get(result_agent_id)
        if isinstance(result_agent_id, str) and result_agent_id
        else None
    )
    workflow_card = (
        workflows.get(result_workflow_id)
        if workflows is not None
        and isinstance(result_workflow_id, str)
        and result_workflow_id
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
    final_content = result.get("final") or ""
    await record_chat_turn(
        conversation_store,
        actor=user.actor,
        conversation_id=conversation_id,
        model=model_selection,
        messages=body.messages,
        assistant_content=final_content or None,
        request_id=request_id,
        trace_id=trace_id,
        agent_id=result.get("agent_id"),
        workflow_id=result.get("workflow_id"),
        status=result.get("status") or "ok",
        citations=result.get("citations") or [],
        approval=result.get("approval"),
        route=result.get("route"),
    )
    return {
        "id": request_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model_name,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": final_content},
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
            "approval": sanitize_approval_metadata(result.get("approval")),
            "activity": [],
            "trace_id": trace_id,
            "trace_url": trace_url_for(trace_id),
        },
    }
