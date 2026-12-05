import json
import logging
import time
import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from ..services.tracing import request_trace

router = APIRouter()
logger = logging.getLogger(__name__)


def _chunk_text(chunk: dict[str, Any]) -> str:
    choices = chunk.get("choices") or []
    if not choices:
        return ""
    return (choices[0].get("delta") or {}).get("content") or ""


class ChatRequest(BaseModel):
    model: str | None = None
    messages: list[dict[str, Any]]
    stream: bool = False
    conversation_id: str | None = None


@router.post("/v1/chat/completions")
async def chat_completions(body: ChatRequest, request: Request):
    registry = request.app.state.registry
    request_id = f"chatcmpl-{uuid.uuid4().hex}"
    conversation_id = (
        body.conversation_id or request.headers.get("X-Conversation-Id") or uuid.uuid4().hex
    )

    # Selecting by model id forces that agent (explicit selection, §5.2).
    explicit = body.model if body.model and registry.get(body.model) else None

    if not registry.all():
        return JSONResponse(status_code=503, content={"error": "no agents registered"})

    state = {
        "request_id": request_id,
        "conversation_id": conversation_id,
        "stream": body.stream,
        "messages": body.messages,
        "agent_id": explicit,
    }
    config = {"configurable": {"thread_id": conversation_id}}

    if body.stream:

        async def event_stream():
            parts: list[str] = []
            with request_trace(
                "chat.completion",
                session_id=conversation_id,
                input=body.messages,
                tags=["brass", "stream:true"],
            ) as trace:
                try:
                    async for chunk in request.app.state.graph.astream(
                        state, config=config, stream_mode="custom"
                    ):
                        content = _chunk_text(chunk)
                        if content:
                            parts.append(content)
                        yield f"data: {json.dumps(chunk)}\n\n"
                except Exception:
                    logger.exception("streaming completion failed")
                    yield ": error\n\n"
                trace.update(output="".join(parts))
            yield "data: [DONE]\n\n"

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    with request_trace(
        "chat.completion",
        session_id=conversation_id,
        input=body.messages,
        tags=["brass", "stream:false"],
    ) as trace:
        result = await request.app.state.graph.ainvoke(state, config=config)
        trace.update(
            output=result.get("final"),
            metadata={"agent_id": result.get("agent_id"), "route": result.get("route")},
        )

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
        "brass": {"conversation_id": conversation_id, "route": result.get("route")},
    }
